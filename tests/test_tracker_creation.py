import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from housekg.models import Listing, MAX_AGE_SECONDS
from housekg.monitor import HouseMonitor
from housekg.parser import ParseError
from housekg.storage import HouseStore


NOW = 1_800_000_000.0
CREATED = NOW - 600 + 0.25
URL = 'https://www.house.kg/snyat'


def listing(identifier, posted, latest=None):
    return Listing(
        id=identifier, url=f'https://www.house.kg/details/{identifier}', title='Flat',
        published_earliest=posted, published_latest=posted if latest is None else latest,
        fetched_at=NOW,
    )


class TrackerCreationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'creation.db'
        self.store = await HouseStore(self.path).__aenter__()
        self.addAsyncCleanup(self.store.__aexit__, None, None, None)
        self.now = NOW
        self.parser = SimpleNamespace(
            fetch_listings=AsyncMock(), enrich=AsyncMock(side_effect=lambda items: items),
        )
        self.notify = AsyncMock(return_value=True)
        self.monitor = HouseMonitor(self.parser, self.store, clock=lambda: self.now)

    async def scan(self, items, *, created_at=CREATED):
        self.parser.fetch_listings.return_value = items
        return await self.monitor.check('tracker', URL, self.notify, created_at=created_at)

    async def test_first_scan_requires_the_whole_publication_interval_after_creation(self):
        result = await self.scan([
            listing('before', CREATED - 1), listing('equal', CREATED),
            listing('overlap', CREATED - 1, CREATED + 1),
            listing('after', CREATED + 1), listing('unknown', None),
            listing('future', NOW + 1),
        ])
        self.assertTrue(result.initialized)
        self.assertEqual(result.notified, 1)
        self.assertEqual(self.notify.await_args.args[0].id, 'after')
        records = await self.store.records('tracker')
        self.assertEqual(records['unknown']['status'], 'waiting')
        for identifier in ('before', 'equal', 'overlap', 'future'):
            self.assertEqual(records[identifier]['status'], 'baseline')

    async def test_shrinking_and_reordered_results_do_not_send_preexisting_or_known_ads(self):
        known = [listing(f'known-{number}', CREATED - 60) for number in range(115)]
        await self.scan(known)
        await self.scan(known[:77])
        self.assertEqual(len(await self.store.records('tracker')), 115)
        old_promoted = replace(listing('old-from-later-page', CREATED - 3600), is_vip=True)
        new = listing('new-publication', CREATED + 10)
        result = await self.scan(list(reversed(known)) + [old_promoted, new])
        self.assertEqual((result.new_ids, result.notified), (2, 1))
        self.assertEqual(self.notify.await_args.args[0].id, new.id)
        self.assertEqual((await self.store.records('tracker'))[old_promoted.id]['status'], 'ignored')
        again = await self.scan([new, old_promoted] + known[:77])
        self.assertEqual(again.notified, 0)
        self.notify.assert_awaited_once()

    async def test_first_success_after_http_error_uses_original_creation_time(self):
        self.parser.fetch_listings.side_effect = ParseError('HTTP 502')
        with self.assertRaises(ParseError):
            await self.scan([])
        self.assertFalse(await self.store.tracker('tracker', URL))
        self.assertEqual(await self.store.records('tracker'), {})
        self.now += 600
        self.parser.fetch_listings.side_effect = None
        result = await self.scan([
            listing('preexisting', CREATED - 1),
            listing('published-during-outage', CREATED + 30),
        ])
        self.assertTrue(result.initialized)
        self.assertEqual(result.notified, 1)
        self.assertEqual(self.notify.await_args.args[0].id, 'published-during-outage')

    async def test_first_scan_unknown_dates_can_recover_even_after_leaving_search(self):
        await self.scan([listing('old-unknown', None), listing('new-unknown', None)])
        self.notify.assert_not_awaited()
        dates = {'old-unknown': CREATED - 1, 'new-unknown': CREATED + 1}
        self.parser.enrich.side_effect = lambda items: [listing(item.id, dates[item.id]) for item in items]
        result = await self.scan([])
        self.assertEqual(result.notified, 1)
        self.assertEqual(self.notify.await_args.args[0].id, 'new-unknown')
        records = await self.store.records('tracker')
        self.assertEqual(records['old-unknown']['status'], 'ignored')
        self.assertEqual(records['new-unknown']['status'], 'sent')

    async def test_legacy_pending_deliveries_are_filtered_even_when_absent_from_search(self):
        # Seed the previous schema/state as written by the old 48-hour rule.
        # No creation-time column or reset of history is required on upgrade.
        await self.store.tracker('tracker', URL)
        await self.store.connection.execute("UPDATE house_trackers SET is_initialized = 1")
        legacy = [
            (listing('old-pending', CREATED - 1), 'pending'),
            (listing('new-pending', CREATED + 1), 'pending'),
            (listing('old-baseline', CREATED - 1), 'baseline'),
            (listing('already-sent', CREATED + 2), 'sent'),
        ]
        await self.store.connection.executemany(
            'INSERT INTO house_seen_ads VALUES (?, ?, ?, ?, ?, ?)',
            [('tracker', item.id, NOW - 60, NOW - 60, json.dumps(item.to_dict()), status)
             for item, status in legacy],
        )
        await self.store.connection.commit()
        async with HouseStore(self.path) as reopened:
            monitor = HouseMonitor(self.parser, reopened, clock=lambda: self.now)
            self.parser.fetch_listings.return_value = []
            result = await monitor.check('tracker', URL, self.notify, created_at=CREATED)
            self.assertFalse(result.initialized)
            self.assertEqual(result.notified, 1)
            self.assertEqual(self.notify.await_args.args[0].id, 'new-pending')
            records = await reopened.records('tracker')
            self.assertEqual(records['old-pending']['status'], 'ignored')
            self.assertEqual(records['old-baseline']['status'], 'baseline')
            self.assertEqual(records['already-sent']['status'], 'sent')
            self.assertTrue(all(record['first_seen'] == NOW - 60 for record in records.values()))

    async def test_creation_cutoff_preserves_the_48_hour_age_limit(self):
        result = await self.scan([
            listing('expired', NOW - MAX_AGE_SECONDS - 1),
            listing('at-limit', NOW - MAX_AGE_SECONDS),
        ], created_at=NOW - 3 * 86400)
        self.assertEqual(result.notified, 1)
        self.assertEqual(self.notify.await_args.args[0].id, 'at-limit')

    async def test_pending_delivery_that_ages_out_is_not_sent_after_creation(self):
        self.notify.return_value = False
        await self.scan([listing('new-but-undelivered', CREATED + 1)])
        self.notify.assert_awaited_once()
        self.notify.reset_mock()
        self.notify.return_value = True
        self.now += MAX_AGE_SECONDS
        await self.scan([])
        self.notify.assert_not_awaited()
        self.assertEqual((await self.store.records('tracker'))['new-but-undelivered']['status'], 'ignored')

    async def test_invalid_creation_time_cannot_enable_notifications(self):
        for value in (float('nan'), float('inf'), float('-inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                await self.scan([listing('new', CREATED + 1)], created_at=value)
        self.parser.fetch_listings.assert_not_awaited()
        self.notify.assert_not_awaited()
