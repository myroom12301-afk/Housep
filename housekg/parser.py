import asyncio
import logging
import math
import re
import time
from dataclasses import replace
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag
from playwright.async_api import Browser, Route

from .models import Listing, PAGES_TO_CHECK

logger = logging.getLogger(__name__)
BASE_URL = "https://www.house.kg"


async def _filter_resources(route: Route):
    # Verified against the live site: listings and publication dates are in
    # server-rendered HTML. Do not download scripts, frames or other assets.
    request = route.request
    if request.is_navigation_request() and request.frame == request.frame.page.main_frame:
        await route.continue_()
    else:
        await route.abort()


class ParseError(ValueError):
    """Unexpected page or incomplete response; must not initialize a tracker."""


class SiteUnavailable(ParseError):
    """Stop this scan and let the scheduler respect the site's cooldown."""

    def __init__(self, status: int, retry_after: float):
        super().__init__(f"House.kg HTTP {status}; pause {retry_after:g}s")
        self.retry_after = retry_after


def normalize_url(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme not in {"http", "https"}
        or parts.hostname not in {"house.kg", "www.house.kg", "m.house.kg"}
        or parts.username or parts.password or parts.port not in {None, 80, 443}
    ):
        raise ValueError("Ожидается URL House.kg")
    return urlunsplit(("https", "www.house.kg", parts.path, parts.query, ""))


def search_url(url: str, page: int = 1) -> str:
    parts = urlsplit(normalize_url(url))
    # House.kg uses category routes as well as the general buy/rent searches.
    # These slugs are linked from the site's search navigation.
    if not re.fullmatch(
        r"/(?:snyat|kupit)(?:-(?:kvartiru|komnatu|dom|dachu|uchastok|"
        r"parking-garaj|kommercheskaia-nedvijimost))?(?:/[^?#]*)?", parts.path
    ):
        raise ValueError("Нужна ссылка на поиск House.kg: например /kupit-kvartiru или /snyat с фильтрами")
    if page < 1:
        raise ValueError("Номер страницы должен быть положительным")
    # Preserve repeated/blank filters, replacing only pagination.
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    params.append(("page", str(page)))
    return urlunsplit(parts._replace(query=urlencode(params)))


def listing_id(url: str) -> str:
    path = urlsplit(normalize_url(url)).path
    match = re.fullmatch(r"/(?:kg/|en/)?details/([A-Za-z0-9]+-[A-Za-z0-9]+)/?", path)
    if not match:
        raise ParseError(f"Неизвестный формат URL объявления: {path}")
    return match[1]


def _text(node: Tag | BeautifulSoup, selector: str) -> str:
    found = node.select_one(selector)
    return " ".join(found.stripped_strings) if found else ""


def publication_bounds(text: str, observed_at: float) -> tuple[float | None, float | None]:
    """Parse only publication labels, never an age copied from search results.

    A displayed 'N hours' has one hour of uncertainty; '2 days' cannot prove
    that the ad is still within 48 hours. Unknown formats fail closed.
    """
    value = " ".join(text.lower().split())
    if not value.startswith("добавлено "):
        return None, None
    value = value.removeprefix("добавлено ")
    if value in {"только что", "сейчас"}:
        return observed_at - 60, observed_at
    match = re.fullmatch(
        r"(\d+) (секунд[ауы]?|минут[ауы]?|час(?:а|ов)?|день|дня|дней|недел[яьи]|месяц(?:а|ев)?|год|года|лет) назад",
        value,
    )
    if not match:
        return None, None
    amount = int(match[1])
    unit = match[2]
    if unit.startswith('месяц') or unit in {'год', 'года', 'лет'}:
        # Calendar lengths vary. These conservative bounds are sufficient to
        # prove an ad older than 48h, without inventing an exact timestamp.
        minimum, maximum = (28, 31) if unit.startswith('месяц') else (365, 366)
        return observed_at - (amount + 1) * maximum * 86400, observed_at - amount * minimum * 86400
    seconds = (
        1 if unit.startswith("секунд") else
        60 if unit.startswith("минут") else
        3600 if unit.startswith("час") else
        7 * 86400 if unit.startswith("недел") else 86400
    )
    return observed_at - (amount + 1) * seconds, observed_at - amount * seconds


def parse_search(html: str, url: str, observed_at: float) -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    wrapper = soup.select_one(".listings-wrapper")
    if wrapper is None:
        raise ParseError("Нет .listings-wrapper: ошибка загрузки или изменилась разметка")
    cards = wrapper.select(".listing")
    if not cards:
        empty = _text(wrapper, ".no-data")
        if "По такому запросу объявления еще не разместили" in empty:
            return []
        raise ParseError("Выдача пуста: требуется подтверждение разметки пустого результата")
    active = soup.select_one(".pagination .active a")
    if active:
        expected = dict(parse_qsl(urlsplit(url).query)).get("page", "1")
        actual = dict(parse_qsl(urlsplit(active.get("href", "")).query)).get("page", "1")
        if actual != expected:
            raise ParseError(f"Получена страница {actual} вместо {expected}")
    listings = []
    for card in cards:
        link = card.select_one(".title a[href]")
        if not link:
            raise ParseError("Карточка без ссылки; обход неполон")
        href = link["href"].strip()
        if not href:
            meta_url = card.select_one('meta[itemprop="url"][content]')
            href = meta_url["content"].strip() if meta_url else ""
        if not href:
            # Observed on the real search=104 page: a video card with empty
            # hrefs and no URL metadata. There is no reliable ID to invent.
            logger.warning("House.kg: пропущена карточка без URL и ID на %s", url)
            continue
        ad_url = normalize_url(urljoin(url, href))
        identifier = listing_id(ad_url)
        title = " ".join(link.stripped_strings)
        if not title:
            raise ParseError(f"Карточка {identifier} без названия")
        price_text = _text(card, ".listing-prices-block .main .price")
        currency = "USD" if "$" in price_text else "KGS" if "сом" in price_text else None
        amount = re.search(r"\d[\d\s\u00a0]*(?:[.,]\d+)?", price_text)
        price = None
        if amount and currency:
            value = float(re.sub(r"\s", "", amount[0]).replace(",", "."))
            price = int(value) if value.is_integer() else value
        photo = card.select_one('meta[itemprop="photo"]')
        address = _text(card, ".address")
        attrs = {
            meta["itemprop"]: meta["content"]
            for meta in card.select("meta[itemprop][content]")
            if meta["itemprop"] not in {"url", "description", "photo"}
        }
        listings.append(Listing(
            id=identifier, url=f"{BASE_URL}/details/{identifier}", title=title,
            price=price, currency=currency, price_text=price_text,
            price_addition=_text(card, ".listing-prices-block .main .price-addition"),
            is_negotiable="договор" in price_text.lower(),
            city=address.split(",", 1)[0] or None, address=address,
            image_url=photo.get("content") if photo else None,
            is_vip=card.select_one(".is-vip") is not None,
            description=_text(card, ".description"), seller=_text(card, ".ownership"),
            listing_time_text=_text(card, ".additional-info .left-side > span:first-child"),
            fetched_at=observed_at, attributes=attrs,
        ))
    if not listings:
        raise ParseError("Ни у одной карточки не найден ID; выдача не считается пустой")
    return listings


def parse_detail(html: str, listing: Listing, observed_at: float) -> Listing:
    soup = BeautifulSoup(html, "html.parser")
    canonical = soup.select_one('link[rel="canonical"][href]')
    if canonical is None or listing_id(canonical["href"]) != listing.id:
        raise ParseError("Страница объявления не соответствует запрошенному ID")
    added = _text(soup, ".added-info .added-span")
    if not added:
        raise ParseError("Не найдено поле «Добавлено»")
    earliest, latest = publication_bounds(added, observed_at)
    attributes = dict(listing.attributes)
    for row in soup.select(".info-row"):
        label, value = _text(row, ".label"), _text(row, ".info")
        if label and value:
            attributes[label] = value
    return replace(
        listing, published_text=added,
        raised_text=_text(soup, ".added-info .upped-span"),
        published_earliest=earliest, published_latest=latest,
        description=_text(soup, ".description .comment .original") or listing.description,
        attributes=attributes,
    )


def has_next_page(html: str) -> bool:
    """Call only after parse_search has validated the response.

    Verified on House.kg: a single-page result has no .pagination; on the
    final page, the parent of the forward link has class 'disabled'.
    """
    soup = BeautifulSoup(html, "html.parser")
    pagination = soup.select_one(".pagination")
    if pagination is None:
        return False
    forward = pagination.select_one('a[aria-label="Вперед"]')
    if forward is None or forward.find_parent("li") is None:
        raise ParseError("Не распознана кнопка следующей страницы")
    if "disabled" in forward.find_parent("li").get("class", []):
        return False
    if not forward.get("href", "").startswith(("/", "https://www.house.kg/")):
        raise ParseError("Не распознана ссылка следующей страницы")
    return True


class HouseParser:
    """Use the caller's long-lived browser. All page requests are sequential."""

    def __init__(self, browser: Browser, pages: int = PAGES_TO_CHECK, delay: float = 1, progress=None):
        if pages < 1 or delay < 0:
            raise ValueError("pages >= 1, delay >= 0 required")
        self.browser = browser
        self.pages = pages
        self.delay = delay
        self.progress = progress or (lambda: None)

    async def _html(self, page, url: str) -> tuple[str, float]:
        for attempt in range(2):
            self.progress()
            try:
                async with asyncio.timeout(60):
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    if response is not None and response.status in {403, 429}:
                        retry_after = 600.0
                        value = response.headers.get('retry-after', '')
                        try:
                            retry_after = max(retry_after, float(value))
                        except ValueError:
                            try:
                                retry_after = max(retry_after, parsedate_to_datetime(value).timestamp() - time.time())
                            except (ValueError, TypeError, OverflowError):
                                pass
                        if not math.isfinite(retry_after):
                            retry_after = 600.0
                        raise SiteUnavailable(response.status, retry_after)
                    if response is None or response.status != 200:
                        raise ParseError(f"HTTP {response.status if response else 'no response'}")
                    normalize_url(page.url)
                    result = await page.content()
                    return result, time.time()
            except SiteUnavailable:
                raise
            except Exception:
                if attempt:
                    raise
                await asyncio.sleep(2)
            finally:
                self.progress()
                await asyncio.sleep(self.delay)

    async def _close(self, context):
        try:
            await asyncio.wait_for(context.close(), timeout=10)
        except Exception:
            logger.warning("Не удалось закрыть контекст House.kg", exc_info=True)

    async def fetch_listings(self, url: str) -> list[Listing]:
        urls = [search_url(url, number) for number in range(1, self.pages + 1)]
        context = await self.browser.new_context(
            locale="ru-RU", timezone_id="Asia/Bishkek", service_workers="block", java_script_enabled=False,
        )
        try:
            await context.route("**/*", _filter_resources)
            page = await context.new_page()
            by_id: dict[str, Listing] = {}
            for number, page_url in enumerate(urls, 1):
                html, observed_at = await self._html(page, page_url)
                items = parse_search(html, page_url, observed_at)
                for item in items:
                    previous = by_id.get(item.id)
                    if previous:
                        item.is_vip = item.is_vip or previous.is_vip
                    by_id[item.id] = item
                logger.info("House.kg: страница %d/%d, %d объявлений", number, self.pages, len(items))
                if not items or not has_next_page(html):
                    logger.info("House.kg: конец выдачи на странице %d", number)
                    break
            return list(by_id.values())
        finally:
            await self._close(context)

    async def enrich(self, listings: list[Listing]) -> list[Listing]:
        if not listings:
            return []
        context = await self.browser.new_context(
            locale="ru-RU", timezone_id="Asia/Bishkek", service_workers="block", java_script_enabled=False,
        )
        try:
            await context.route("**/*", _filter_resources)
            page = await context.new_page()
            result = []
            for item in listings:
                try:
                    html, observed_at = await self._html(page, item.url)
                    item = parse_detail(html, item, observed_at)
                except SiteUnavailable:
                    raise
                except Exception:
                    # The ID must still be recorded. An unknown date is never
                    # sufficient evidence for sending a notification.
                    logger.warning("Не удалось прочитать «Добавлено» у %s", item.id, exc_info=True)
                result.append(item)
            return result
        finally:
            await self._close(context)
