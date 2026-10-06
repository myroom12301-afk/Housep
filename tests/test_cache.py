import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from housekg.cache import CachedHouseParser, CycleCache
from housekg.models import Listing, MAX_AGE_SECONDS
from housekg.monitor import HouseMonitor
from housekg.parser import ParseError
from housekg.storage import HouseStore


NOW = 1_800_000_000.0
CREATED = NOW - 3 * 3600
URL = 'https://www.house.kg/snyat?rooms=2'


def listing(identifier='shared-1'):
    return Listing(id=identifier, url=f'https://www.house.kg/details/{identifier}',
                   title='Flat', price=100, fetched_at=NOW, attributes={'rooms': '2'})


class CacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'cache.db'
        self.store = await HouseStore(self.path).__aenter__()
        self.addAsyncCleanup(self.store.__aexit__, None, None, None)
        self.now = NOW
        self.raw = SimpleNamespace(
            pages=8, fetch_listings=AsyncMock(side_effect=lambda url: [listing()]),
            enrich=AsyncMock(side_effect=lambda items: [replace(
                item, published_text='Добавлено 1 час назад',
                published_earliest=NOW-7200, published_latest=NOW-3600,
            ) for item in items]),
        )
        self.new_cycle()

    def new_cycle(self):
        self.cache = CycleCache()
        self.parser = CachedHouseParser(self.raw, self.store, self.cache)
        self.monitor = HouseMonitor(self.parser, self.store, clock=lambda: self.now)

    async def check(self, tracker, url, notify, *, created_at=CREATED):
        return await self.monitor.check(tracker, url, notify, created_at=created_at)

    async def initialize(self, tracker, url=URL):
        await self.store.tracker(tracker, url)
        await self.store.save_scan(tracker, [], self.now, created_at=CREATED)

    async def test_shared_search_notifies_both_trackers_and_keeps_baseline_silent(self):
        await self.initialize('a')
        await self.initialize('b')
        first, second, new_tracker = AsyncMock(return_value=True), AsyncMock(return_value=True), AsyncMock()
        await self.check('a', URL, first)
        await self.check('b', URL, second)
        await self.check('new', URL, new_tracker, created_at=NOW)
        first.assert_awaited_once()
        second.assert_awaited_once()
        new_tracker.assert_not_awaited()
        self.assertEqual(first.await_args.args[0].id, second.await_args.args[0].id)
        self.raw.fetch_listings.assert_awaited_once()
        self.raw.enrich.assert_awaited_once()
        self.assertEqual(self.cache.search_hits, 2)
        self.assertEqual(self.cache.detail_hits, 2)
        self.assertEqual((await self.store.records('a'))['shared-1']['status'], 'sent')
        self.assertEqual((await self.store.records('b'))['shared-1']['status'], 'sent')
        self.assertEqual((await self.store.records('new'))['shared-1']['status'], 'baseline')

    async def test_failed_delivery_does_not_block_other_tracker_or_duplicate_it(self):
        await self.initialize('a')
        await self.initialize('b')
        first, second = AsyncMock(return_value=False), AsyncMock(return_value=True)
        await self.check('a', URL, first)
        await self.check('b', URL, second)
        self.assertEqual((await self.store.records('a'))['shared-1']['status'], 'pending')
        self.assertEqual((await self.store.records('b'))['shared-1']['status'], 'sent')
        self.new_cycle()
        first.return_value = True
        await self.check('a', URL, first)
        await self.check('b', URL, second)
        self.assertEqual(first.await_count, 2)
        second.assert_awaited_once()
        self.raw.enrich.assert_awaited_once()

    async def test_different_searches_share_only_publication_keep_current_price_and_vip(self):
        other = URL + '&price_to=200'
        await self.initialize('a')
        await self.initialize('b', other)
        self.raw.fetch_listings.side_effect = lambda url: [replace(
            listing(), price=200 if url == other else 100, is_vip=url == other,
        )]
        first, second = AsyncMock(return_value=True), AsyncMock(return_value=True)
        await self.check('a', URL, first)
        await self.check('b', other, second)
        self.assertEqual(self.raw.fetch_listings.await_count, 2)
        self.raw.enrich.assert_awaited_once()
        self.assertEqual(first.await_args.args[0].price, 100)
        self.assertEqual(second.await_args.args[0].price, 200)
        self.assertTrue(second.await_args.args[0].is_vip)

    async def test_new_cycle_refreshes_search_and_does_not_mutate_shared_objects(self):
        items = await self.parser.fetch_listings(URL)
        items[0].attributes['rooms'] = '999'
        items[0].price = 999
        items.clear()
        again = await self.parser.fetch_listings(URL)
        self.assertEqual(again[0].attributes['rooms'], '2')
        self.assertEqual(again[0].price, 100)
        self.new_cycle()
        self.raw.fetch_listings.side_effect = lambda url: [listing('new-2')]
        self.assertEqual((await self.parser.fetch_listings(URL))[0].id, 'new-2')
        self.assertEqual(self.raw.fetch_listings.await_count, 2)

    async def test_different_filters_do_not_share_result_membership(self):
        other = URL + '&price_to=200'
        self.raw.fetch_listings.side_effect = lambda url: [
            listing('only-first' if url == URL else 'only-second'), listing(),
        ]
        first, second = AsyncMock(return_value=True), AsyncMock(return_value=True)
        await self.initialize('a')
        await self.initialize('b', other)
        await self.check('a', URL, first)
        await self.check('b', other, second)
        self.assertEqual({call.args[0].id for call in first.await_args_list}, {'only-first', 'shared-1'})
        self.assertEqual({call.args[0].id for call in second.await_args_list}, {'only-second', 'shared-1'})
        loaded = [item.id for call in self.raw.enrich.await_args_list for item in call.args[0]]
        self.assertEqual(loaded.count('shared-1'), 1)

    async def test_persistent_publication_survives_restart_and_ages_out(self):
        await self.check('baseline', URL, AsyncMock(), created_at=NOW)
        async with HouseStore(self.path) as reopened:
            parser = CachedHouseParser(self.raw, reopened, CycleCache())
            monitor = HouseMonitor(parser, reopened, clock=lambda: NOW + MAX_AGE_SECONDS)
            await reopened.tracker('later', URL)
            await reopened.save_scan('later', [], NOW, created_at=CREATED)
            notify = AsyncMock(return_value=True)
            await monitor.check('later', URL, notify, created_at=CREATED)
            notify.assert_not_awaited()
            self.assertEqual((await reopened.records('later'))['shared-1']['status'], 'ignored')
        self.raw.enrich.assert_awaited_once()

    async def test_unknown_dates_shared_only_this_cycle_then_retry_for_both(self):
        await self.initialize('a')
        await self.initialize('b')
        enrich = self.raw.enrich.side_effect
        self.raw.enrich.side_effect = lambda items: items
        notify = AsyncMock(return_value=True)
        for tracker in ('a', 'b'):
            await self.check(tracker, URL, notify)
        self.raw.enrich.assert_awaited_once()
        notify.assert_not_awaited()
        self.assertEqual(await self.store.publications(['shared-1']), {})
        self.new_cycle()
        self.raw.enrich.side_effect = enrich
        for tracker in ('a', 'b'):
            await self.check(tracker, URL, notify)
        self.assertEqual(self.raw.enrich.await_count, 2)
        self.assertEqual(notify.await_count, 2)

    async def test_old_vip_stays_silent_for_both_trackers(self):
        self.raw.fetch_listings.side_effect = lambda url: [replace(listing(), is_vip=True)]
        self.raw.enrich.side_effect = lambda items: [replace(
            item, published_earliest=NOW-30*86400, published_latest=NOW-29*86400,
        ) for item in items]
        notify = AsyncMock(return_value=True)
        for tracker in ('a', 'b'):
            await self.initialize(tracker)
            await self.check(tracker, URL, notify)
            self.assertEqual((await self.store.records(tracker))['shared-1']['status'], 'ignored')
        notify.assert_not_awaited()
        self.raw.enrich.assert_awaited_once()

    async def test_failed_search_retries_next_cycle_without_initializing_any_tracker(self):
        self.raw.fetch_listings.side_effect = [ParseError('page 8 failed'), [listing()]]
        notify = AsyncMock()
        with self.assertRaises(ParseError):
            await self.check('a', URL, notify)
        self.assertFalse(await self.store.tracker('a', URL))
        self.assertEqual(self.cache.searches, {})
        with self.assertRaises(ParseError):
            await self.check('b', URL, notify)
        self.assertFalse(await self.store.tracker('b', URL))
        self.raw.fetch_listings.assert_awaited_once()
        self.new_cycle()
        await self.check('b', URL, notify, created_at=NOW)
        self.assertEqual(self.raw.fetch_listings.await_count, 2)
        notify.assert_not_awaited()

    async def test_query_key_order_shares_search_but_repeated_value_order_does_not(self):
        await self.parser.fetch_listings('https://house.kg/snyat?rooms=1&rooms=2&region=1')
        await self.parser.fetch_listings('https://www.house.kg/snyat?region=1&rooms=1&rooms=2')
        self.raw.fetch_listings.assert_awaited_once()
        await self.parser.fetch_listings('https://www.house.kg/snyat?region=1&rooms=2&rooms=1')
        self.assertEqual(self.raw.fetch_listings.await_count, 2)

    async def test_empty_search_is_cached_and_page_limits_are_separate(self):
        self.raw.fetch_listings.side_effect = lambda url: []
        self.assertEqual(await self.parser.fetch_listings(URL), [])
        self.assertEqual(await self.parser.fetch_listings(URL), [])
        self.raw.fetch_listings.assert_awaited_once()
        self.raw.pages = 2
        await self.parser.fetch_listings(URL)
        self.assertEqual(self.raw.fetch_listings.await_count, 2)

    async def test_legacy_and_current_keyword_urls_share_search_cache(self):
        await self.parser.fetch_listings(URL + '&search=Urbis')
        await self.parser.fetch_listings(URL + '&q=Urbis')
        self.raw.fetch_listings.assert_awaited_once()
        self.assertEqual(self.cache.search_hits, 1)
