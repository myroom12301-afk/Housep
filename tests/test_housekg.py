import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from housekg.models import Listing, MAX_AGE_SECONDS
from housekg.monitor import HouseMonitor
from housekg.parser import (
    HouseParser, ParseError, SiteUnavailable, _filter_resources, listing_id, parse_detail, parse_search,
    publication_bounds, search_url,
)
from housekg.storage import HouseStore
from housekg.telegram import notification_text
from housekg.config import load_settings
from housekg.__main__ import parse_args

FIXTURES = Path(__file__).parent / "fixtures"
NOW = 1_800_000_000.0
URL = "https://www.house.kg/snyat"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def ad(identifier, age=3600, **kwargs):
    return Listing(
        id=identifier, url=f"https://www.house.kg/details/{identifier}",
        title=identifier, fetched_at=NOW,
        published_earliest=NOW-age if age is not None else None,
        published_latest=NOW-age if age is not None else None,
        **kwargs,
    )


class HtmlTests(unittest.TestCase):
    def test_calendar_months_and_years_are_known_old_dates(self):
        for value in ('1 месяц', '5 месяцев', '2 месяца', '1 год', '2 года', '5 лет'):
            with self.subTest(value=value):
                oldest, newest = publication_bounds(f'Добавлено {value} назад', NOW)
                self.assertIsNotNone(oldest)
                self.assertLessEqual(oldest, newest)
                self.assertLess(newest, NOW - MAX_AGE_SECONDS)

    def test_real_search_data_and_opaque_id(self):
        listings = parse_search(fixture("search.html"), search_url(URL), NOW)
        first = listings[0]
        self.assertEqual(first.id, "85644326a86d899ea6af1-58836593")
        self.assertEqual(first.price, 2800)
        self.assertEqual(first.currency, "USD")
        self.assertTrue(first.is_vip)
        self.assertTrue(first.image_url.startswith("https://cdn.house.kg/"))
        self.assertIsNone(first.created_time)  # Search time is never publication time.

    def test_real_old_vip_ignores_recent_raise_time(self):
        listing = parse_search(fixture("search.html"), search_url(URL), NOW)[0]
        detail = parse_detail(fixture("detail_old_vip.html"), listing, NOW)
        self.assertIn("28", detail.published_text)
        self.assertIn("32", detail.raised_text)
        self.assertFalse(detail.is_fresh(NOW))

    def test_relative_age_bounds_and_unknown_format(self):
        oldest, newest = publication_bounds("Добавлено 23 часа назад", NOW)
        self.assertEqual((oldest, newest), (NOW-86400, NOW-23*3600))
        self.assertEqual(publication_bounds("Поднято 5 минут назад", NOW), (None, None))
        self.assertEqual(publication_bounds("Добавлено вчера", NOW), (None, None))
        self.assertEqual(publication_bounds("Добавлено 31 минуту назад", NOW),
                         (NOW-32*60, NOW-31*60))

    def test_age_boundary_future_and_missing_date(self):
        self.assertTrue(ad("at-limit", MAX_AGE_SECONDS).is_fresh(NOW))
        self.assertFalse(ad("too-old", MAX_AGE_SECONDS+1).is_fresh(NOW))
        self.assertFalse(ad("future", -1).is_fresh(NOW))
        self.assertFalse(ad("unknown", None).is_fresh(NOW))
        item = ad("rounded-day")
        item.published_earliest, item.published_latest = publication_bounds("Добавлено 2 дня назад", NOW)
        self.assertFalse(item.is_fresh(NOW))  # May already be almost 72h old.

    def test_empty_search_is_distinct_from_broken_dom(self):
        self.assertEqual(parse_search(fixture("empty.html"), URL, NOW), [])
        for html in ["<h1>Access denied</h1>", '<div class="listings-wrapper"></div>']:
            with self.assertRaises(ParseError):
                parse_search(html, URL, NOW)

    def test_bad_card_and_wrong_page_are_errors(self):
        with self.assertRaises(ParseError):
            parse_search('<div class="listings-wrapper"><div class="listing"></div></div>', URL, NOW)
        with self.assertRaises(ParseError):
            parse_search(fixture("search.html"), search_url(URL, 8), NOW)
        self.assertEqual(len(parse_search(fixture("page8.html"), search_url(URL, 8), NOW)), 2)

    def test_mismatched_detail_id_is_rejected(self):
        with self.assertRaises(ParseError):
            parse_detail(fixture("detail_old_vip.html"), ad("different-id"), NOW)

    def test_empty_link_card_does_not_block_other_listings(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(fixture("search.html"), "html.parser")
        cards = soup.select(".listing")
        cards[0].select_one(".title a")["href"] = ""
        cards[0].select_one('meta[itemprop="url"]').decompose()
        with self.assertLogs("housekg.parser", level="WARNING"):
            result = parse_search(str(soup), search_url(URL), NOW)
        self.assertEqual(len(result), 1)
        cards[1].decompose()
        with self.assertLogs("housekg.parser", level="WARNING"), self.assertRaises(ParseError):
            parse_search(str(soup), search_url(URL), NOW)

    def test_empty_title_link_uses_verified_url_metadata(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(fixture("search.html"), "html.parser")
        soup.select_one(".title a")["href"] = ""
        self.assertEqual(len(parse_search(str(soup), search_url(URL), NOW)), 2)

    def test_preserves_filters_and_validates_hosts(self):
        value = search_url("https://house.kg/snyat?rooms=1&rooms=2&foo=&page=7#result", 8)
        self.assertEqual(value, URL+"?rooms=1&rooms=2&foo=&page=8")
        self.assertEqual(listing_id("https://m.house.kg/details/abc123-456?utm_source=test"), "abc123-456")
        for url in ["https://house.kg.evil.com/snyat", "file:///snyat", "https://house.kg/details/abc-123"]:
            with self.assertRaises(ValueError):
                search_url(url)

    def test_notification_escapes_external_text(self):
        item = ad("a-b")
        item.title = "Дом <b> & квартира"
        text = notification_text(item, "<tracker>")
        self.assertIn("&lt;tracker&gt;", text)
        self.assertNotIn("<tracker>", text)
        self.assertIn("Дом &lt;b&gt; &amp; квартира", text)

    def test_category_search_urls_preserve_owner_filter_sort_and_pagination(self):
        for deal in ('kupit', 'snyat'):
            for category in ('kvartiru', 'komnatu', 'dom', 'dachu', 'uchastok',
                             'parking-garaj', 'kommercheskaia-nedvijimost'):
                with self.subTest(deal=deal, category=category):
                    url = f'https://www.house.kg/{deal}-{category}?region=1&is_owner=1&sort_by=created_date+desc'
                    self.assertEqual(search_url(url, 8), url + '&page=8')
        for path in ('/kupit-unknown', '/snyatanything', '/kupit-kvartirux', '/login/'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                search_url('https://www.house.kg' + path)


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_main_html_navigation_is_allowed(self):
        class Frame:
            pass
        main = Frame()
        main.page = SimpleNamespace(main_frame=main)
        child = Frame()
        child.page = main.page
        for navigation, frame, allowed in ((True, main, True), (True, child, False), (False, main, False)):
            request = SimpleNamespace(is_navigation_request=lambda: navigation, frame=frame)
            route = SimpleNamespace(request=request, abort=AsyncMock(), continue_=AsyncMock())
            await _filter_resources(route)
            self.assertEqual(route.continue_.await_count, int(allowed))
            self.assertEqual(route.abort.await_count, int(not allowed))

    async def test_site_limits_are_not_retried_and_retry_after_is_respected(self):
        from email.utils import formatdate
        for status, header, expected in ((403, '', 600), (429, '900', 900),
                                          (429, formatdate(NOW+1200, usegmt=True), 1200),
                                          (429, 'invalid', 600), (429, 'inf', 600)):
            with self.subTest(status=status, header=header):
                page = SimpleNamespace(goto=AsyncMock(return_value=SimpleNamespace(
                    status=status, headers={'retry-after': header})))
                with patch('housekg.parser.time.time', return_value=NOW):
                    with self.assertRaises(SiteUnavailable) as caught:
                        await HouseParser(None, delay=0)._html(page, URL)
                self.assertEqual(caught.exception.retry_after, expected)
                page.goto.assert_awaited_once()

    async def test_detail_limit_propagates_and_closes_context(self):
        context = SimpleNamespace(new_page=AsyncMock(), close=AsyncMock(), route=AsyncMock())
        parser = HouseParser(SimpleNamespace(new_context=AsyncMock(return_value=context)), delay=0)
        parser._html = AsyncMock(side_effect=SiteUnavailable(429, 900))
        with self.assertRaises(SiteUnavailable):
            await parser.enrich([ad('one-1'), ad('two-2')])
        parser._html.assert_awaited_once()
        context.close.assert_awaited_once()

    async def fetch_short_search(self, pages):
        visited = []

        class Page:
            url = ""

            async def goto(self, url, **kwargs):
                self.url = url
                visited.append(url)
                if len(visited) > len(pages):
                    raise AssertionError("Requested a page beyond the end of search")
                return SimpleNamespace(status=200)

            async def content(self):
                return pages[len(visited)-1]

        context = SimpleNamespace(new_page=AsyncMock(return_value=Page()), close=AsyncMock(), route=AsyncMock())
        browser = SimpleNamespace(new_context=AsyncMock(return_value=context))
        result = await HouseParser(browser, delay=0).fetch_listings(URL)
        context.close.assert_awaited_once()
        return result, visited

    async def test_one_page_without_pagination_stops_successfully(self):
        items, visited = await self.fetch_short_search([fixture("one_page.html")])
        self.assertEqual(len(items), 3)
        self.assertEqual(visited, [search_url(URL)])

    async def test_final_page_disables_forward_and_stops_before_eight(self):
        items, visited = await self.fetch_short_search([
            fixture("search.html"), fixture("last_page.html"),
        ])
        self.assertTrue(items)
        self.assertEqual(visited, [search_url(URL, 1), search_url(URL, 2)])

    async def test_empty_search_stops_after_first_page(self):
        items, visited = await self.fetch_short_search([fixture("empty.html")])
        self.assertEqual(items, [])
        self.assertEqual(len(visited), 1)

    async def test_malformed_pagination_is_not_a_successful_end(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(fixture("search.html"), "html.parser")
        soup.select_one('a[aria-label="Вперед"]').decompose()
        with self.assertRaises(ParseError):
            await self.fetch_short_search([str(soup)])

    async def test_all_eight_pages_are_fetched_despite_duplicate_ids(self):
        from bs4 import BeautifulSoup

        visited = []
        class Page:
            url = ""

            async def goto(self, url, **kwargs):
                self.url = url
                visited.append(url)
                return SimpleNamespace(status=200)

            async def content(self):
                if self.url.endswith("page=8"):
                    return fixture("page8.html")
                soup = BeautifulSoup(fixture("search.html"), "html.parser")
                soup.select_one(".pagination .active a")["href"] = self.url
                return str(soup)

        context = SimpleNamespace(new_page=AsyncMock(return_value=Page()), close=AsyncMock(), route=AsyncMock())
        browser = SimpleNamespace(new_context=AsyncMock(return_value=context))
        result = await HouseParser(browser, delay=0).fetch_listings(URL)
        self.assertEqual(visited, [search_url(URL, n) for n in range(1, 9)])
        expected = {
            item.id for file, number in [("search.html", 1), ("page8.html", 8)]
            for item in parse_search(fixture(file), search_url(URL, number), NOW)
        }
        self.assertEqual({item.id for item in result}, expected)
        self.assertEqual(len(result), len(expected))
        context.close.assert_awaited_once()


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/"test.db"
        self.addCleanup(self.temp.cleanup)
        self.store = await HouseStore(self.path).__aenter__()
        self.addAsyncCleanup(self.store.__aexit__, None, None, None)
        self.parser = SimpleNamespace(fetch_listings=AsyncMock(), enrich=AsyncMock(side_effect=lambda x: x))
        self.now = NOW
        self.created_at = NOW - 2 * 3600
        self.monitor = HouseMonitor(self.parser, self.store, clock=lambda: self.now)
        self.notify = AsyncMock(return_value=True)

    async def scan(self, items, tracker_id="tracker", *, created_at=None):
        self.parser.fetch_listings.return_value = items
        return await self.monitor.check(tracker_id, URL, self.notify,
                                        created_at=self.created_at if created_at is None else created_at)

    async def test_initial_baseline_then_fresh_middle_and_last_old_vip(self):
        initial = await self.scan([ad("known-1", age=3*3600), ad("known-2", age=3*3600)])
        self.assertTrue(initial.initialized)
        self.notify.assert_not_awaited()
        result = await self.scan([
            ad("old-vip", age=28*86400, is_vip=True),
            ad("known-1"), ad("new-middle"), ad("known-2"), ad("new-last"),
        ])
        self.assertEqual((result.new_ids, result.notified), (3, 2))
        self.assertEqual({call.args[0].id for call in self.notify.await_args_list}, {"new-middle", "new-last"})
        records = await self.store.records("tracker")
        self.assertEqual(records["old-vip"]["status"], "ignored")
        self.assertEqual(records["new-last"]["status"], "sent")
        self.assertEqual(json.loads(records["old-vip"]["payload"])["is_vip"], True)
        again = await self.scan([ad("new-last"), ad("known-1"), ad("old-vip", age=1, is_vip=True)])
        self.assertEqual(again.notified, 0)

    async def test_restart_preserves_ids_and_initialization(self):
        await self.scan([ad("first-ad", age=3*3600)])
        async with HouseStore(self.path) as reopened:
            monitor = HouseMonitor(self.parser, reopened, clock=lambda: NOW)
            self.parser.fetch_listings.return_value = [ad("first-ad"), ad("second-ad")]
            result = await monitor.check("tracker", URL, self.notify, created_at=self.created_at)
        self.assertFalse(result.initialized)
        self.assertEqual(result.notified, 1)
        self.assertEqual(self.notify.await_args.args[0].id, "second-ad")

    async def test_new_tracker_gets_its_own_baseline(self):
        await self.scan([])
        await self.scan([ad("new-ad")])
        self.notify.reset_mock()
        await self.scan([ad("new-ad")], tracker_id="another-tracker", created_at=NOW)
        self.notify.assert_not_awaited()

    async def test_failed_search_does_not_initialize(self):
        self.parser.fetch_listings.side_effect = ParseError("page 8 failed")
        with self.assertRaises(ParseError):
            await self.monitor.check("tracker", URL, self.notify, created_at=self.created_at)
        self.assertFalse(await self.store.tracker("tracker", URL))
        self.assertEqual(await self.store.records("tracker"), {})
        self.parser.fetch_listings.side_effect = None
        result = await self.scan([ad("already-existing", age=3*3600)])
        self.assertTrue(result.initialized)
        self.notify.assert_not_awaited()

    async def test_unknown_date_records_id_and_retries_without_reinitializing(self):
        await self.scan([])
        await self.scan([ad("unknown-ad", None)])
        self.notify.assert_not_awaited()
        self.assertEqual((await self.store.records("tracker"))["unknown-ad"]["status"], "waiting")
        self.parser.enrich.side_effect = lambda items: [ad(item.id) for item in items]
        result = await self.scan([])  # No longer in the first eight pages.
        self.assertEqual(result.notified, 1)

    async def test_first_scan_unknown_date_before_creation_never_notifies_after_recovery(self):
        await self.scan([ad("baseline-ad", None)])
        self.parser.enrich.side_effect = lambda items: [ad(item.id, age=3*3600) for item in items]
        await self.scan([ad("baseline-ad", None)])
        self.notify.assert_not_awaited()
        self.assertEqual((await self.store.records("tracker"))["baseline-ad"]["status"], "ignored")

    async def test_failed_delivery_remains_pending_then_retries(self):
        await self.scan([])
        self.notify.return_value = False
        result = await self.scan([ad("new-ad")])
        self.assertEqual(result.notified, 0)
        self.assertEqual((await self.store.records("tracker"))["new-ad"]["status"], "pending")
        self.notify.return_value = True
        result = await self.scan([])
        self.assertEqual(result.notified, 1)
        self.assertEqual((await self.store.records("tracker"))["new-ad"]["status"], "sent")

    async def test_expired_pending_is_not_sent(self):
        self.created_at = NOW - MAX_AGE_SECONDS - 1
        await self.scan([])
        self.notify.return_value = False
        await self.scan([ad("new-ad", age=47*3600)])
        self.now += 2*3600
        self.notify.reset_mock()
        await self.scan([])
        self.notify.assert_not_awaited()
        self.assertEqual((await self.store.records("tracker"))["new-ad"]["status"], "ignored")

    async def test_unknown_date_retry_expires_after_two_days(self):
        await self.scan([])
        await self.scan([ad("unknown-ad", None)])
        self.now += MAX_AGE_SECONDS+1
        await self.scan([])
        self.assertEqual((await self.store.records("tracker"))["unknown-ad"]["status"], "ignored")

    async def test_changed_filter_requires_a_new_baseline(self):
        await self.scan([ad("baseline-ad")])
        with self.assertRaises(ValueError):
            await self.monitor.check("tracker", URL+"?rooms=2", self.notify, created_at=self.created_at)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env_file = Path(self.temp.name)/".env"
        self.env_file.write_text(
            'BOT_TOKEN=test-token\nADMIN_ID=123\nPAYMENT_DETAILS=Test payment details\n'
            'HOUSE_PAGES=8\nCHECK_INTERVAL_MINUTES=5\nDB_PATH=state.db\n'
            'BROWSER_CHANNEL=msedge\n', encoding="utf-8",
        )
        env_patch = patch.dict("os.environ", {}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_loads_env_and_resolves_database_beside_env_file(self):
        settings = load_settings(self.env_file)
        self.assertEqual(settings.bot_token, "test-token")
        self.assertEqual(settings.admin_id, 123)
        self.assertFalse(hasattr(settings, 'chat_id'))
        self.assertFalse(hasattr(settings, 'url'))
        self.assertEqual(settings.db, self.env_file.parent/"state.db")
        self.assertNotIn("test-token", repr(settings))

    def test_process_environment_overrides_file(self):
        with patch.dict("os.environ", {"HOUSE_PAGES": "3"}):
            self.assertEqual(load_settings(self.env_file).pages, 3)

    def test_cli_overrides_env_and_supports_start_without_url_argument(self):
        args = parse_args(["--env-file", str(self.env_file)])
        self.assertEqual(args.pages, 8)
        self.assertEqual(args.browser_channel, "msedge")
        self.assertIsNone(args.url)
        self.assertFalse(args.inspect)
        args = parse_args([
            "--env-file", str(self.env_file), "--url", URL+"?rooms=3",
            "--pages", "2", "--interval", "1", "--browser-channel", "chrome", "--inspect",
        ])
        self.assertEqual((args.pages, args.interval, args.browser_channel), (2, 1, "chrome"))
        self.assertEqual(args.url, [URL+"?rooms=3"])

    def test_invalid_settings_fail_early(self):
        for key, value in [("HOUSE_PAGES", "0"), ("CHECK_INTERVAL_MINUTES", "nan"),
                           ("BROWSER_CHANNEL", "unknown")]:
            with self.subTest(key=key), patch.dict("os.environ", {key: value}):
                with self.assertRaises(ValueError):
                    load_settings(self.env_file)

    def test_browser_defaults_and_state_path_follow_database(self):
        settings = load_settings(self.env_file)
        self.assertEqual(settings.browser_mode, "html")
        self.assertEqual((settings.delay_min, settings.delay_max), (2, 5))
        self.assertEqual(settings.browser_state, self.env_file.parent / "state.browser-state.json")

    def test_optional_browser_mode_and_custom_delays(self):
        with patch.dict("os.environ", {"HOUSE_BROWSER_MODE": "browser", "HOUSE_DELAY_MIN_SECONDS": "0", "HOUSE_DELAY_MAX_SECONDS": "1.5"}):
            settings = load_settings(self.env_file)
        self.assertEqual(settings.browser_mode, "browser")
        self.assertEqual((settings.delay_min, settings.delay_max), (0, 1.5))

    def test_invalid_browser_mode_and_delay_ranges_fail_early(self):
        for values in (
            {"HOUSE_BROWSER_MODE": "unknown"}, {"HOUSE_DELAY_MIN_SECONDS": "-1"},
            {"HOUSE_DELAY_MIN_SECONDS": "nan"}, {"HOUSE_DELAY_MAX_SECONDS": "inf"},
            {"HOUSE_DELAY_MIN_SECONDS": "6", "HOUSE_DELAY_MAX_SECONDS": "5"},
        ):
            with self.subTest(values=values), patch.dict("os.environ", values), self.assertRaises(ValueError):
                load_settings(self.env_file)


if __name__ == "__main__":
    unittest.main()
