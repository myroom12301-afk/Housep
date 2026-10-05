import asyncio
import json
import logging
import math
import random
import re
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag
from playwright.async_api import Browser, TimeoutError as BrowserTimeout

from .browser import BrowserSession, html_only as _filter_resources
from .models import Listing, PAGES_TO_CHECK

logger = logging.getLogger(__name__)
BASE_URL = "https://www.house.kg"
BISHKEK = timezone(timedelta(hours=6))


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
    # The October 2026 site uses q; legacy search is silently ignored there.
    # Translate at request time without changing tracker URLs or their history.
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    old_search = [v for k, v in params if k == "search"]
    new_search = [v for k, v in params if k == "q"]
    if old_search and new_search and old_search != new_search:
        raise ValueError("Параметры search и q задают разные поисковые запросы")
    params = [("q" if k == "search" else k, v) for k, v in params if k != "search" or not new_search]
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


def _structured_data(soup: BeautifulSoup, kind: str) -> list[dict]:
    """Read public JSON-LD, including arrays/@graph; never execute scripts."""
    def matching(value):
        if isinstance(value, list):
            for item in value:
                yield from matching(item)
        elif isinstance(value, dict):
            types = value.get("@type", [])
            if kind == types or isinstance(types, list) and kind in types:
                yield value
            yield from matching(value.get("@graph"))

    result = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            value = json.loads(script.get_text())
        except ValueError as error:
            raise ParseError("Повреждены структурированные данные House.kg") from error
        result.extend(matching(value))
    return result


def _price(text: str) -> tuple[int | float | None, str | None]:
    currency = "USD" if "$" in text else "KGS" if "сом" in text.lower() or "⃀" in text else None
    amount = re.search(r"\d[\d\s\u00a0]*(?:[.,]\d+)?", text)
    if not amount or not currency:
        return None, currency
    value = float(re.sub(r"\s", "", amount[0]).replace(",", "."))
    return (int(value) if value.is_integer() else value), currency


def _page_number(url: str) -> int:
    value = dict(parse_qsl(urlsplit(url).query)).get("page", "1")
    if not value.isdecimal() or int(value) < 1:
        raise ParseError("Не распознан номер страницы выдачи")
    return int(value)


def _current_pagination(soup: BeautifulSoup) -> tuple[int, bool] | None:
    pagination = soup.select_one('nav[aria-label="Страницы"]')
    if pagination is None:
        return None
    active = pagination.select_one('a[aria-current="page"][href]')
    if active is None:
        raise ParseError("Не распознана текущая страница выдачи")
    current = _page_number(active["href"])
    forward = pagination.select_one('a[rel~="next"][href]')
    if forward is None:
        if any(_page_number(a["href"]) > current for a in pagination.select('a[href]')):
            raise ParseError("Не распознана кнопка следующей страницы")
        return current, False
    current_url = urljoin(BASE_URL, active["href"])
    next_url = urljoin(BASE_URL, forward["href"])
    if _page_number(next_url) != current + 1 or search_url(next_url) != search_url(current_url):
        raise ParseError("Не распознана ссылка следующей страницы")
    return current, True


def _parse_current_search(soup: BeautifulSoup, url: str, observed_at: float) -> list[Listing]:
    indexes = _structured_data(soup, "ItemList")
    if len(indexes) != 1:
        raise ParseError("Не распознана выдача House.kg: нет .listings-wrapper или ItemList")
    index = indexes[0]
    entries, count = index.get("itemListElement"), index.get("numberOfItems")
    if not isinstance(entries, list) or type(count) is not int or count < 0 or len(entries) != count:
        raise ParseError("Неполный список объявлений в ItemList")
    pagination = _current_pagination(soup)
    actual = pagination[0] if pagination else 1
    if actual != _page_number(url):
        raise ParseError(f"Получена страница {actual} вместо {_page_number(url)}")
    if pagination is None:
        # The current site serves 20 results per page. The displayed total can
        # include an ad without a slug (e.g. q=104), so it is not an exact DOM
        # card count. But a total above 20 must have pagination.
        total = soup.find(string=re.compile(r"^\s*Найдено\s+[\d\s]+\s+объявлен"))
        if total and int(re.sub(r"\D", "", str(total))) > 20:
            raise ParseError("Не найдена пагинация многостраничной выдачи")
    if count == 0:
        empty = any(h.get_text(" ", strip=True) == "У нас ещё нет таких объявлений" for h in soup.select("h2"))
        if empty and not soup.select_one('article a[href*="/details/"]'):
            return []
        raise ParseError("Выдача пуста: требуется подтверждение разметки пустого результата")
    identifiers = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
            raise ParseError("Объявление в ItemList без URL")
        identifiers.append(listing_id(entry["url"]))
    if len(set(identifiers)) != count:
        raise ParseError("Повторяющиеся ID в ItemList")
    # Desktop and mobile cards both occur in the server HTML. Only desktop
    # cards have a separate title link. ItemList validates coverage and order.
    by_id = {}
    for card in soup.select("article"):
        link = card.select_one('a.text-house-text-link[href*="/details/"]')
        if link is None:
            continue
        identifier = listing_id(urljoin(url, link["href"]))
        if identifier not in identifiers:
            continue
        title = " ".join(link.stripped_strings)
        if not title:
            raise ParseError(f"Карточка {identifier} без названия")
        prices = [" ".join(n.stripped_strings) for n in card.select("span.text-house-text-primary-text.font-bold")]
        price_text = prices[0] if prices else ""
        price, currency = _price(price_text)
        address = _text(card, "span.text-house-text-secondary-text")
        photo = card.select_one('a[href*="/details/"] img[src]')
        by_id[identifier] = Listing(
            id=identifier, url=f"{BASE_URL}/details/{identifier}", title=title,
            price=price, currency=currency, price_text=price_text,
            price_addition=prices[1] if len(prices) > 1 else "",
            is_negotiable="договор" in price_text.lower(),
            city=address.split(",", 1)[0] or None, address=address,
            image_url=urljoin(url, photo["src"]) if photo else None,
            is_vip=card.select_one('[aria-label="VIP" i]') is not None,
            description=_text(card, "p"),
            seller=_text(card, "span.text-house-text-grey-blue:not(.absolute)"),
            listing_time_text=_text(card, ":scope > span.text-house-text-grey-blue"),
            fetched_at=observed_at,
        )
    if set(by_id) != set(identifiers):
        raise ParseError(f"Неполная выдача: прочитано {len(by_id)} из {count} объявлений")
    return [by_id[identifier] for identifier in identifiers]


def _posted_bounds(value: str) -> tuple[float, float]:
    # The site's datePosted copies created_at, in Bishkek local time (UTC+6).
    # A date without time covers a whole day; do not invent midnight precision.
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?", value):
        raise ParseError("Не распознана дата публикации datePosted")
    try:
        posted = datetime.fromisoformat(value)
    except ValueError as error:
        raise ParseError("Не распознана дата публикации datePosted") from error
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=BISHKEK)
    earliest = posted.timestamp()
    return earliest, earliest + 86400 if len(value) == 10 else earliest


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
        return _parse_current_search(soup, url, observed_at)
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
        price, currency = _price(price_text)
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
    description = _text(soup, ".description .comment .original")
    if added:
        earliest, latest = publication_bounds(added, observed_at)
    else:
        details = _structured_data(soup, "RealEstateListing")
        if len(details) != 1 or not isinstance(details[0].get("url"), str) or listing_id(details[0]["url"]) != listing.id:
            raise ParseError("Не найдены структурированные данные запрошенного объявления")
        detail = details[0]
        posted = detail.get("datePosted")
        if not isinstance(posted, str) or not posted:
            raise ParseError("Не найдена дата публикации: «Добавлено» или datePosted")
        earliest, latest = _posted_bounds(posted)
        added = f"Добавлено {posted}"
        if isinstance(detail.get("description"), str):
            description = detail["description"]
    attributes = dict(listing.attributes)
    for row in soup.select(".info-row"):
        label, value = _text(row, ".label"), _text(row, ".info")
        if label and value:
            attributes[label] = value
    for label_node in soup.select("dl dt"):
        value_node = label_node.find_next_sibling("dd")
        if value_node:
            attributes[label_node.get_text(" ", strip=True)] = value_node.get_text(" ", strip=True)
    return replace(
        listing, published_text=added,
        raised_text=_text(soup, ".added-info .upped-span"),
        published_earliest=earliest, published_latest=latest,
        description=description or listing.description,
        attributes=attributes,
    )


def has_next_page(html: str) -> bool:
    """Call only after parse_search has validated the response.

    Current HTML uses nav/rel=next; legacy HTML uses .pagination/disabled.
    """
    soup = BeautifulSoup(html, "html.parser")
    current = _current_pagination(soup)
    if current is not None:
        return current[1]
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

    def __init__(self, browser: Browser, pages: int = PAGES_TO_CHECK, delay: float = 1, progress=None,
                 *, delay_max: float | None = None, session: BrowserSession | None = None):
        delay_max = delay if delay_max is None else delay_max
        if pages < 1 or not math.isfinite(delay) or not math.isfinite(delay_max) or delay < 0 or delay_max < delay:
            raise ValueError("pages >= 1, 0 <= delay <= delay_max required")
        self.browser = browser
        self.pages = pages
        self.delay = delay
        self.delay_max = delay_max
        self.session = session
        self.progress = progress or (lambda: None)

    async def _browse(self, page):
        # Wait for ordinary resources, but don't let a slow image/analytics
        # connection hold the entire scan. Never wait for networkidle.
        try:
            await page.wait_for_load_state("load", timeout=8000)
        except BrowserTimeout:
            pass
        await asyncio.sleep(random.uniform(0.5, 1.0))
        await page.mouse.wheel(0, random.randint(180, 420))
        await asyncio.sleep(random.uniform(0.2, 0.5))

    async def _html(self, page, url: str) -> tuple[str, float]:
        for attempt in range(2):
            self.progress()
            try:
                async with asyncio.timeout(60):
                    options = {"wait_until": "domcontentloaded", "timeout": 45000}
                    if self.session and self.session.last_url:
                        options["referer"] = self.session.last_url
                    response = await page.goto(url, **options)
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
                    if self.session and self.session.mode == "browser":
                        await self._browse(page)
                        normalize_url(page.url)
                    result = await page.content()
                    if self.session:
                        self.session.last_url = page.url
                    return result, time.time()
            except SiteUnavailable:
                raise
            except Exception:
                if attempt:
                    raise
                await asyncio.sleep(2)
            finally:
                self.progress()
                await asyncio.sleep(random.uniform(self.delay, self.delay_max))

    async def _close(self, context):
        try:
            await asyncio.wait_for(context.close(), timeout=10)
        except Exception:
            logger.warning("Не удалось закрыть контекст House.kg", exc_info=True)

    @asynccontextmanager
    async def _page(self):
        if self.session:
            async with self.session.page() as page:
                yield page
            return
        # Preserve the standalone HTML-only parser API. The bot and CLI pass
        # their shared BrowserSession with explicitly configured browsing mode.
        context = await self.browser.new_context(
            locale="ru-RU", timezone_id="Asia/Bishkek", service_workers="block", java_script_enabled=False,
        )
        try:
            await context.route("**/*", _filter_resources)
            yield await context.new_page()
        finally:
            await self._close(context)

    async def fetch_listings(self, url: str) -> list[Listing]:
        urls = [search_url(url, number) for number in range(1, self.pages + 1)]
        async with self._page() as page:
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

    async def enrich(self, listings: list[Listing]) -> list[Listing]:
        if not listings:
            return []
        async with self._page() as page:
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
