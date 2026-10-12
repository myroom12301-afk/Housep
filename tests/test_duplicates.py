import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from housekg.cache import CachedHouseParser, CycleCache
from housekg.duplicates import fingerprints
from housekg.models import Listing
from housekg.monitor import HouseMonitor
from housekg.parser import ParseError, parse_detail, parse_search
from housekg.storage import HouseStore


NOW = 1_800_000_000.0
CREATED = NOW - 600
URL = 'https://www.house.kg/snyat'
DESCRIPTION = (
    'Сдается светлая квартира с отдельной кухней, двумя балконами и видом на горы. '
    'Есть стиральная машина, холодильник, кровать и рабочий стол. Длительная аренда.'
)


def apartment(identifier='original-1', **changes):
    return replace(Listing(
        id=identifier, url=f'https://www.house.kg/details/{identifier}',
        title='2-комн. кв., 64,5 м², 4 этаж из 9', price=500, currency='USD', price_text='500 $',
        city='Бишкек', address='Бишкек, ул. Киевская, 120', description=DESCRIPTION,
        seller='Агентство', published_earliest=NOW - 60, published_latest=NOW - 60,
        fetched_at=NOW, attributes={
            'Кол-во комнат': '2', 'Общая площадь': '64,5 м²', 'Этаж': '4 из 9',
            'Серия': 'индивидуальный проект', 'Состояние': 'хорошее',
        },
    ), **changes)


def overlap(first, second):
    return bool(set(fingerprints(first)) & set(fingerprints(second)))


class FingerprintTests(unittest.TestCase):
    def test_new_id_seller_photo_and_promotion_do_not_hide_identical_parameters(self):
        first = apartment()
        second = apartment('repost-2', seller='Другое агентство', image_url='https://cdn.house.kg/new.jpg',
                           is_vip=True, description='Новый рекламный текст',
                           published_earliest=NOW - 1, published_latest=NOW - 1)
        self.assertTrue(overlap(first, second))

    def test_normalizes_case_spacing_abbreviations_and_decimal_units(self):
        second = apartment('repost-2', address='БИШКЕК, улица Киевская 120', price_text='500,00\u00a0$',
                           attributes={'Количество комнат': '2', 'Общая площадь': '64.50 м2',
                                       'Этаж': '4/9', 'Серия': 'Индивидуальный ПРОЕКТ', 'Состояние': 'ХОРОШЕЕ'})
        self.assertTrue(overlap(apartment(), second))

    def test_different_property_parameters_are_not_merged(self):
        first = apartment()
        for label, value in (('Кол-во комнат', '3'), ('Общая площадь', '65 м²'), ('Этаж', '5 из 9'),
                             ('Этаж', '4 из 10'), ('Серия', '104'), ('Состояние', 'под самоотделку')):
            with self.subTest(label=label, value=value):
                self.assertFalse(overlap(first, replace(first, attributes={**first.attributes, label: value})))
        for changes in ({'address': 'Бишкек, ул. Киевская, 122'},
                        {'price': 600, 'price_text': '600 $'},
                        {'currency': 'KGS', 'price_text': '500 сом'}):
            with self.subTest(changes=changes):
                self.assertFalse(overlap(first, replace(first, **changes)))

    def test_district_only_requires_matching_substantial_description(self):
        first = apartment(address='Бишкек, Асанбай')
        self.assertTrue(overlap(first, replace(first, id='copy-2', description=DESCRIPTION.upper())))
        self.assertFalse(overlap(first, replace(first, description=DESCRIPTION + ' Другой подъезд.')))
        for address in ('Бишкек', 'Бишкек, 2', 'Бишкек, д. 12', 'Бишкек, 12 мкр', 'Бишкек, ЖК Престиж 2'):
            with self.subTest(address=address):
                self.assertEqual(fingerprints(apartment(address=address, description='Хорошая квартира')), ())
        self.assertEqual(fingerprints(apartment(address='Бишкек', city=None)), ())

    def test_missing_parameters_do_not_group_unrelated_ads(self):
        for changes in ({'address': ''}, {'title': 'Квартира', 'attributes': {}},
                        {'price': None, 'price_text': '', 'price_addition': ''},
                        {'currency': None, 'price_text': ''}):
            with self.subTest(changes=changes):
                self.assertEqual(fingerprints(apartment(**changes)), ())

    def test_title_can_supply_dimensions_and_separate_floor_attributes_work(self):
        first = apartment(attributes={})
        second = apartment('copy-2', title='Квартира', attributes={
            'numberOfRooms': '2', 'floorSize': '64.5 м²', 'floorNumber': '4', 'numberOfFloors': '9',
        })
        self.assertTrue(overlap(first, second))

    def test_currency_conversion_does_not_break_matching_usd_price(self):
        first = apartment(price=43750, currency='KGS', price_text='43 750 сом', price_addition='500 $')
        second = replace(first, id='copy-2', price=43800, price_text='43 800 сом')
        self.assertTrue(overlap(first, second))

    def test_house_land_area_is_required_and_units_remain_distinct(self):
        house = apartment(title='Дом, 2-комн., 64,5 м², 6 соток', attributes={})
        self.assertTrue(fingerprints(house))
        self.assertFalse(overlap(house, replace(house, attributes={'Площадь участка': '6 га'})))
        self.assertFalse(overlap(house, replace(house, attributes={'Площадь участка': '6 м²'})))
        self.assertEqual(fingerprints(replace(house, title='Дом, 2-комн., 64,5 м²')), ())

    def test_current_housekg_html_produces_a_signature_even_with_short_address(self):
        fixtures = Path(__file__).parent / 'fixtures'
        item = parse_search((fixtures / 'current_category.html').read_text(encoding='utf-8'),
                            'https://www.house.kg/kupit-kvartiru', NOW)[0]
        item = parse_detail((fixtures / 'current_detail_fresh.html').read_text(encoding='utf-8'), item, NOW)
        self.assertTrue(fingerprints(item))
        self.assertTrue(overlap(item, replace(item, id='copy-2', url='https://www.house.kg/details/copy-2')))


class DuplicateMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'duplicates.db'
        self.store = await HouseStore(self.path).__aenter__()
        self.addAsyncCleanup(self.store.__aexit__, None, None, None)
        self.parser = SimpleNamespace(fetch_listings=AsyncMock(), enrich=AsyncMock(side_effect=lambda items: items))
        self.notify = AsyncMock(return_value=True)
        self.monitor = HouseMonitor(self.parser, self.store, clock=lambda: NOW)

    async def scan(self, items, tracker='tracker', monitor=None):
        self.parser.fetch_listings.return_value = items
        return await (monitor or self.monitor).check(tracker, URL, self.notify, created_at=CREATED)

    async def test_agency_burst_sends_one_oldest_original_and_counts_copies(self):
        items = [apartment('copy-3', published_earliest=NOW - 1, published_latest=NOW - 1),
                 apartment('copy-2'), apartment('original-1', published_earliest=NOW - 120, published_latest=NOW - 120)]
        result = await self.scan(items)
        self.assertEqual((result.new_ids, result.notified, result.duplicates), (3, 1, 2))
        self.assertEqual(self.notify.await_args.args[0].id, 'original-1')
        records = await self.store.records('tracker')
        self.assertEqual(records['original-1']['status'], 'sent')
        self.assertEqual(records['copy-2']['status'], 'ignored')
        self.assertEqual(records['copy-3']['status'], 'ignored')
        again = await self.scan(list(reversed(items)))
        self.assertEqual((again.notified, again.duplicates), (0, 0))

    async def test_repost_after_restart_and_disappearance_remains_suppressed(self):
        await self.scan([apartment()])
        await self.scan([])
        self.notify.reset_mock()
        async with HouseStore(self.path) as reopened:
            monitor = HouseMonitor(self.parser, reopened, clock=lambda: NOW)
            result = await self.scan([apartment('new-id')], monitor=monitor)
            self.assertEqual((result.notified, result.duplicates), (0, 1))
        self.notify.assert_not_awaited()

    async def test_failed_delivery_keeps_one_representative_for_retry(self):
        self.notify.return_value = False
        result = await self.scan([apartment('original-1'), apartment('repost-2')])
        self.assertEqual((result.notified, result.duplicates), (0, 1))
        self.notify.assert_awaited_once()
        self.notify.return_value = True
        result = await self.scan([])
        self.assertEqual(result.notified, 1)
        self.assertEqual(self.notify.await_count, 2)
        self.assertEqual({call.args[0].id for call in self.notify.await_args_list}, {'original-1'})

    async def test_original_before_tracker_creation_blocks_repost_in_first_scan(self):
        result = await self.scan([apartment('repost-2'), apartment(
            'old-original', published_earliest=CREATED - 1, published_latest=CREATED - 1,
        )])
        self.assertTrue(result.initialized)
        self.assertEqual((result.notified, result.duplicates), (0, 1))
        self.notify.assert_not_awaited()

    async def test_other_apartments_from_same_agency_are_delivered(self):
        first = apartment('floor4-1')
        second = apartment('floor5-2', attributes={**first.attributes, 'Этаж': '5 из 9'})
        third = apartment('other-building-3', address='Бишкек, ул. Киевская, 122')
        result = await self.scan([first, second, third])
        self.assertEqual((result.notified, result.duplicates), (3, 0))

    async def test_same_property_keeps_independent_delivery_for_each_tracker(self):
        for tracker in ('first', 'second'):
            result = await self.scan([apartment(), apartment('copy-2')], tracker=tracker)
            self.assertEqual((result.notified, result.duplicates), (1, 1))
        self.assertEqual(self.notify.await_count, 2)

    async def seed_legacy(self, rows):
        await self.store.tracker('tracker', URL)
        await self.store.connection.execute('DROP TABLE house_fingerprints')
        await self.store.connection.execute('UPDATE house_trackers SET is_initialized = 1')
        await self.store.connection.executemany(
            'INSERT INTO house_seen_ads VALUES (?, ?, ?, ?, ?, ?)',
            [('tracker', item.id, NOW - 100, NOW - 100, json.dumps(item.to_dict()), status)
             for item, status in rows],
        )
        await self.store.connection.commit()

    async def test_upgrade_backfills_existing_sent_history_without_network_enrichment(self):
        await self.seed_legacy([(apartment('old-sent'), 'sent')])
        async with HouseStore(self.path) as reopened:
            monitor = HouseMonitor(self.parser, reopened, clock=lambda: NOW)
            result = await self.scan([apartment('new-copy')], monitor=monitor)
            self.assertEqual((result.notified, result.duplicates), (0, 1))
            self.assertEqual((await reopened.records('tracker'))['old-sent']['status'], 'sent')
        self.assertEqual(self.parser.enrich.await_count, 1)
        self.assertEqual([item.id for item in self.parser.enrich.await_args.args[0]], ['new-copy'])

    async def test_upgrade_filters_old_pending_copies_absent_from_search(self):
        await self.seed_legacy([(apartment('a-original'), 'pending'), (apartment('b-copy'), 'pending')])
        async with HouseStore(self.path) as reopened:
            monitor = HouseMonitor(self.parser, reopened, clock=lambda: NOW)
            result = await self.scan([], monitor=monitor)
            self.assertEqual((result.notified, result.duplicates), (1, 1))
        self.assertEqual(self.notify.await_args.args[0].id, 'a-original')

    async def test_unknown_date_does_not_block_valid_copy_and_is_filtered_after_recovery(self):
        unknown = apartment('a-unknown', published_earliest=None, published_latest=None)
        result = await self.scan([unknown, apartment('b-valid')])
        self.assertEqual(result.notified, 1)
        self.assertEqual(self.notify.await_args.args[0].id, 'b-valid')
        self.parser.enrich.side_effect = lambda items: [apartment(item.id) for item in items]
        result = await self.scan([])
        self.assertEqual((result.notified, result.duplicates), (0, 1))
        self.notify.assert_awaited_once()

    async def test_property_signatures_survive_changed_search_payload(self):
        original = apartment(address='Бишкек, 2')
        await self.scan([original])
        await self.scan([replace(original, price=600, price_text='600 $', description='Короткий анонс')])
        payload = json.loads((await self.store.records('tracker'))[original.id]['payload'])
        self.assertEqual(payload['description'], DESCRIPTION)
        result = await self.scan([replace(original, id='repost-2')])
        self.assertEqual((result.notified, result.duplicates), (0, 1))

    async def test_failed_scan_does_not_reserve_properties(self):
        self.parser.fetch_listings.side_effect = ParseError('HTTP 502')
        with self.assertRaises(ParseError):
            await self.scan([apartment()])
        async with self.store.connection.execute('SELECT COUNT(*) FROM house_fingerprints') as cursor:
            self.assertEqual((await cursor.fetchone())[0], 0)
        self.assertEqual(await self.store.records('tracker'), {})

    async def test_shared_cycle_keeps_details_for_dedup_without_extra_requests(self):
        items = [apartment('original-1', address='Бишкек, 2'), apartment('repost-2', address='Бишкек, 2')]
        raw = SimpleNamespace(pages=15,
            fetch_listings=AsyncMock(side_effect=lambda url: [replace(item, attributes={}, description='Анонс') for item in items]),
            enrich=AsyncMock(side_effect=lambda listings: [next(item for item in items if item.id == value.id) for value in listings]))
        parser = CachedHouseParser(raw, self.store, CycleCache())
        monitor = HouseMonitor(parser, self.store, clock=lambda: NOW)
        for tracker in ('first', 'second'):
            result = await monitor.check(tracker, URL, self.notify, created_at=CREATED)
            self.assertEqual((result.notified, result.duplicates), (1, 1))
        raw.fetch_listings.assert_awaited_once()
        raw.enrich.assert_awaited_once()
