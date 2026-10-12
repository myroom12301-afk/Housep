"""Regression coverage for the live House.kg redesign captured on 2026-10-05."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bs4 import BeautifulSoup

from housekg.monitor import HouseMonitor
from housekg.parser import HouseParser, ParseError, has_next_page, parse_detail, parse_search, search_url
from housekg.storage import HouseStore

FIXTURES = Path(__file__).parent / "fixtures"
URL = "https://www.house.kg/snyat"
NOW = datetime(2026, 10, 5, 10, tzinfo=timezone.utc).timestamp()


def fixture(name):
    return (FIXTURES / f"current_{name}.html").read_text(encoding="utf-8")


class CurrentHtmlTests(unittest.TestCase):
    def test_desktop_mobile_duplicates_keep_full_ids_and_search_time_is_not_publication(self):
        items = parse_search(fixture("search"), URL, NOW)
        self.assertEqual(len(items), 2)
        first = items[0]
        self.assertEqual(first.id, "23549376abceba79fef12-27986322")
        self.assertEqual(first.title, "Дом, 6 и более комнат, 420 м², 6 соток")
        self.assertEqual((first.price, first.currency), (613130, "KGS"))
        self.assertEqual(first.price_text, "613 130 ⃀ / мес")
        self.assertEqual(first.city, "Бишкек")
        self.assertTrue(first.image_url.startswith("https://cdn.house.kg/"))
        self.assertIn("назад", first.listing_time_text)
        self.assertIsNone(first.published_earliest)
        self.assertFalse(first.is_fresh(NOW))

    def test_sale_price_does_not_include_mortgage_payment(self):
        item = parse_search(fixture("category"), "https://www.house.kg/kupit-kvartiru", NOW)[0]
        self.assertEqual((item.price, item.currency), (9196950, "KGS"))
        self.assertEqual(item.price_addition, "105 000 $")

    def test_only_card_vip_badge_sets_vip(self):
        soup = BeautifulSoup(fixture("search"), "html.parser")
        before = parse_search(str(soup), URL, NOW)
        self.assertFalse(before[0].is_vip)
        soup.select_one('svg[aria-label="Premium"]')["aria-label"] = "VIP"
        items = parse_search(str(soup), URL, NOW)
        self.assertTrue(items[0].is_vip)
        self.assertEqual(items[1].is_vip, before[1].is_vip)

    def test_wrong_page_and_missing_forward_link_are_rejected(self):
        with self.assertRaises(ParseError):
            parse_search(fixture("page2"), URL, NOW)
        self.assertEqual(len(parse_search(fixture("page2"), search_url(URL, 2), NOW)), 2)
        soup = BeautifulSoup(fixture("search"), "html.parser")
        soup.select_one('a[rel="next"]').decompose()
        with self.assertRaises(ParseError):
            parse_search(str(soup), URL, NOW)

    def test_missing_pagination_does_not_turn_large_search_into_one_page(self):
        soup = BeautifulSoup(fixture("search"), "html.parser")
        soup.select_one('nav[aria-label="Страницы"]').decompose()
        with self.assertRaises(ParseError):
            parse_search(str(soup), URL, NOW)

    def test_incomplete_cards_and_metadata_are_not_successful_results(self):
        for damage in ("card", "index", "count", "duplicate", "json"):
            with self.subTest(damage=damage):
                soup = BeautifulSoup(fixture("search"), "html.parser")
                script = soup.select_one('script[type="application/ld+json"]')
                data = json.loads(script.string)
                if damage == "card":
                    soup.select_one("article").decompose()
                elif damage == "index":
                    script.decompose()
                elif damage == "json":
                    script.string = "{"
                else:
                    if damage == "count":
                        data[0]["numberOfItems"] += 1
                    else:
                        data[0]["itemListElement"][1] = data[0]["itemListElement"][0]
                    script.string = json.dumps(data)
                with self.assertRaises(ParseError):
                    parse_search(str(soup), URL, NOW)

    def test_empty_search_requires_both_metadata_and_visible_empty_state(self):
        self.assertEqual(parse_search(fixture("empty"), URL, NOW), [])
        self.assertFalse(has_next_page(fixture("empty")))
        soup = BeautifulSoup(fixture("empty"), "html.parser")
        soup.h2.decompose()
        for html in (str(soup), '<h1>Access denied</h1>', '<article></article>'):
            with self.assertRaises(ParseError):
                parse_search(html, URL, NOW)

    def test_one_page_and_last_page_have_no_next_link(self):
        self.assertEqual(len(parse_search(fixture("one_page"), URL + "?q=Urbis", NOW)), 3)
        self.assertFalse(has_next_page(fixture("one_page")))
        self.assertEqual(len(parse_search(fixture("last_page"), search_url(URL, 189), NOW)), 3)
        self.assertFalse(has_next_page(fixture("last_page")))
        self.assertTrue(has_next_page(fixture("search")))

    def test_old_raised_ad_uses_original_publication_not_search_age(self):
        listing = parse_search(fixture("search"), URL, NOW)[0]
        item = parse_detail(fixture("detail_old"), listing, NOW)
        expected = datetime(2026, 9, 30, 10, 59, 51, tzinfo=timezone.utc).timestamp()
        self.assertEqual((item.published_earliest, item.published_latest), (expected, expected))
        self.assertFalse(item.is_fresh(NOW))
        self.assertEqual(item.attributes["Общая площадь"], "420 м²")
        self.assertIn("элитный дом", item.description)

    def test_fresh_publication_uses_bishkek_timezone_on_any_host(self):
        listing = parse_search(fixture("category"), "https://www.house.kg/kupit-kvartiru", NOW)[0]
        item = parse_detail(fixture("detail_fresh"), listing, NOW)
        expected = datetime(2026, 10, 5, 7, 53, 38, tzinfo=timezone.utc).timestamp()
        self.assertEqual((item.published_earliest, item.published_latest), (expected, expected))
        self.assertTrue(item.is_fresh(NOW))
        self.assertEqual(item.attributes["Кол-во комнат"], "3")

    def test_detail_metadata_must_match_canonical_and_requested_id(self):
        listing = parse_search(fixture("search"), URL, NOW)[0]
        with self.assertRaises(ParseError):
            parse_detail(fixture("detail_fresh"), listing, NOW)
        soup = BeautifulSoup(fixture("detail_old"), "html.parser")
        script = soup.select_one('script[type="application/ld+json"]')
        data = json.loads(script.string)
        data[0]["url"] = "https://www.house.kg/details/another-123"
        script.string = json.dumps(data)
        with self.assertRaises(ParseError):
            parse_detail(str(soup), listing, NOW)

    def detail_with_date(self, value):
        listing = parse_search(fixture("search"), URL, NOW)[0]
        soup = BeautifulSoup(fixture("detail_old"), "html.parser")
        script = soup.select_one('script[type="application/ld+json"]')
        data = json.loads(script.string)
        data[0]["datePosted"] = value
        data[0]["dateModified"] = "2026-10-05T15:00:00"
        script.string = json.dumps({"@context": "https://schema.org", "@graph": data})
        return parse_detail(str(soup), listing, NOW)

    def test_missing_or_invalid_publication_never_falls_back_to_modified_date(self):
        for value in (None, "", 123, "today", "2026-02-30T10:00:00"):
            with self.subTest(value=value), self.assertRaises(ParseError):
                self.detail_with_date(value)

    def test_publication_offsets_date_precision_and_age_boundary(self):
        values = ("2026-10-03T16:00:00", "2026-10-03T16:00:00+06:00", "2026-10-03T10:00:00Z")
        for value in values:
            with self.subTest(value=value):
                item = self.detail_with_date(value)
                self.assertTrue(item.is_fresh(NOW))
                self.assertFalse(item.is_fresh(NOW + 1))
        date_only = self.detail_with_date("2026-10-03")
        self.assertEqual(date_only.published_latest - date_only.published_earliest, 86400)
        self.assertFalse(date_only.is_fresh(NOW))
        self.assertFalse(self.detail_with_date("2026-10-06T16:00:00").is_fresh(NOW))

    def test_legacy_search_parameter_is_translated_without_losing_filters(self):
        self.assertEqual(
            search_url(URL + "?search=Urbis&rooms=1&rooms=2&is_owner=1&foo=&page=7", 2),
            URL + "?q=Urbis&rooms=1&rooms=2&is_owner=1&foo=&page=2",
        )
        self.assertEqual(search_url(URL + "?search=Urbis&q=Urbis"), URL + "?q=Urbis&page=1")
        with self.assertRaises(ValueError):
            search_url(URL + "?search=Urbis&q=other")


class CurrentBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, names, url=URL, pages=15):
        context = SimpleNamespace(new_page=AsyncMock(), close=AsyncMock(), route=AsyncMock())
        browser = SimpleNamespace(new_context=AsyncMock(return_value=context))
        parser = HouseParser(browser, pages=pages, delay=0)
        parser._html = AsyncMock(side_effect=[(fixture(name), NOW) for name in names])
        items = await parser.fetch_listings(url)
        context.close.assert_awaited_once()
        return items, [call.args[1] for call in parser._html.await_args_list]

    async def test_new_pages_are_fetched_sequentially(self):
        items, visited = await self.fetch(["search", "page2"], pages=2)
        self.assertEqual(len(items), 4)
        self.assertEqual(visited, [search_url(URL, 1), search_url(URL, 2)])

    async def test_legacy_short_and_empty_search_stop_before_page_limit(self):
        for name, count in (("one_page", 3), ("empty", 0)):
            with self.subTest(name=name):
                items, visited = await self.fetch([name], url=URL + "?search=Urbis")
                self.assertEqual(len(items), count)
                self.assertEqual(visited, [URL + "?q=Urbis&page=1"])

    async def test_current_details_are_enriched_without_legacy_added_span(self):
        context = SimpleNamespace(new_page=AsyncMock(), close=AsyncMock(), route=AsyncMock())
        parser = HouseParser(SimpleNamespace(new_context=AsyncMock(return_value=context)), delay=0)
        parser._html = AsyncMock(return_value=(fixture("detail_fresh"), NOW))
        listing = parse_search(fixture("category"), URL, NOW)[0]
        item, = await parser.enrich([listing])
        self.assertTrue(item.is_fresh(NOW))
        context.close.assert_awaited_once()


class ExistingDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_legacy_url_keeps_history_initialization_and_delivery_after_restart(self):
        old_url = URL + "?search=Urbis&page=1"
        known = parse_detail(fixture("detail_fresh"), parse_search(fixture("category"), URL, NOW)[0], NOW)
        repost = replace(known, id="copy-123", url="https://www.house.kg/details/copy-123")
        new = replace(known, id="new-123", url="https://www.house.kg/details/new-123",
                      title="3-комн. кв., 60 м², 5 этаж из 5",
                      attributes={**known.attributes, "Этаж": "5 из 5"})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "existing.db"
            async with HouseStore(path) as store:
                # Populate exactly the URL representation written before the
                # redesign; creating it via today's tracker() would hide bugs.
                await store.connection.execute(
                    "INSERT INTO house_trackers(id, url, is_initialized) VALUES (?, ?, 1)",
                    ("existing", old_url),
                )
                await store.connection.commit()
                await store.save_scan("existing", [known], NOW - 60, created_at=known.published_earliest - 60)
                await store.set_status("existing", known.id, "sent")
            async with HouseStore(path) as store:
                parser = SimpleNamespace(
                    fetch_listings=AsyncMock(return_value=[known, repost, new]),
                    enrich=AsyncMock(side_effect=lambda items: items),
                )
                notify = AsyncMock(return_value=True)
                monitor = HouseMonitor(parser, store, clock=lambda: NOW)
                result = await monitor.check("existing", old_url, notify, created_at=known.published_earliest - 60)
                self.assertFalse(result.initialized)
                self.assertEqual((result.new_ids, result.notified, result.duplicates), (2, 1, 1))
                notify.assert_awaited_once()
                self.assertEqual(notify.await_args.args[0].id, new.id)
                records = await store.records("existing")
                self.assertEqual(records[known.id]["first_seen"], NOW - 60)
                self.assertEqual(records[known.id]["status"], "sent")
                self.assertEqual(records[repost.id]["status"], "ignored")
                self.assertTrue(await store.tracker("existing", URL + "?q=Urbis"))
                async with store.connection.execute("SELECT url FROM house_trackers WHERE id = 'existing'") as cursor:
                    self.assertEqual((await cursor.fetchone())["url"], old_url)
                with self.assertRaises(ValueError):
                    await store.tracker("existing", URL + "?q=another-search")
