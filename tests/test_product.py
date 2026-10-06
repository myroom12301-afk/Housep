import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendPhoto
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User

from bot.application import create_dispatcher
from bot.commands import set_admin_commands, set_public_commands
from db.database import init_db
from db.queries import BusinessError, Repository
from housekg.config import Settings
from housekg.models import Listing
from housekg.monitor import HouseMonitor
from housekg.parser import SiteUnavailable
from housekg.storage import HouseStore
from scheduler import check_loop, check_tracker, send_reminders
from bot.notices import payment_to_admin


class RecordingSession(BaseSession):
    """Actual aiogram dispatcher/routers with zero Telegram network access."""
    def __init__(self):
        super().__init__()
        self.methods = []
        self.counter = 1000

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.methods.append(method)
        name = method.__api_method__
        if name in {'answerCallbackQuery', 'deleteMessage', 'setMyCommands'}:
            return True
        if name in {'sendMessage','sendPhoto','sendDocument','editMessageText','editMessageCaption','editMessageReplyMarkup'}:
            self.counter += 1
            return Message(message_id=getattr(method, 'message_id', None) or self.counter,
                date=datetime.now(timezone.utc), chat=Chat(id=method.chat_id, type='private'),
                from_user=User(id=123456, is_bot=True, first_name='HouseRadar'),
                text=getattr(method, 'text', None), caption=getattr(method, 'caption', None))
        raise AssertionError(f"Unexpected Telegram method: {name}")

    async def stream_content(self, url, **kwargs):
        if False:
            yield b''


class ProductTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Settings(bot_token='123456:TEST_TOKEN_FOR_LOCAL_TESTS_ONLY',
            admin_id=999, pages=8, interval=5, db=Path(self.temp.name)/'test.db',
            browser_channel=None, payment_details='Mbank test instructions')
        await init_db(self.settings.db)
        self.day = date(2026, 9, 17)
        self.repo = Repository(self.settings, today_fn=lambda: self.day)
        self.session = RecordingSession()
        self.bot = Bot(self.settings.bot_token, session=self.session)
        self.dp = create_dispatcher(self.repo, self.settings)
        self.addAsyncCleanup(self.cleanup_dispatcher)
        self.sequence = 0

    async def cleanup_dispatcher(self):
        await self.dp.storage.close()
        await self.dp.fsm.events_isolation.close()
        await self.bot.session.close()

    async def message(self, user_id, text=None, *, photo=False):
        self.sequence += 1
        message = Message(message_id=self.sequence, date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type='private'), from_user=User(id=user_id, is_bot=False, first_name='Test'),
            text=text, photo=[PhotoSize(file_id='test_receipt', file_unique_id='receipt1', width=500, height=500)] if photo else None)
        return await self.dp.feed_update(self.bot, Update(update_id=self.sequence, message=message))

    async def callback(self, user_id, data):
        self.sequence += 1
        message = Message(message_id=100, date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type='private'), text='Screen', from_user=User(id=123456, is_bot=True, first_name='HouseRadar'))
        callback = CallbackQuery(id=str(self.sequence), from_user=User(id=user_id, is_bot=False, first_name='Test'),
            chat_instance='test', message=message, data=data)
        return await self.dp.feed_update(self.bot, Update(update_id=self.sequence, callback_query=callback))

    async def paid_user(self, user_id=10):
        await self.repo.register_user(user_id, None)
        await self.repo.activate(user_id, 30)

    async def test_admin_menu_is_private_and_start_retries_registration(self):
        await set_public_commands(self.bot)
        public_menu = self.session.methods[-1]
        self.assertEqual({c.command for c in public_menu.commands}, {'start', 'help', 'cancel'})
        await self.message(10, '/start')
        self.assertEqual(sum(m.__api_method__ == 'setMyCommands' for m in self.session.methods), 1)

        failing = SimpleNamespace(set_my_commands=AsyncMock(side_effect=TelegramNetworkError(
            method=public_menu, message='offline')))
        with self.assertLogs('bot.commands', level='WARNING'):
            await set_admin_commands(failing, 999)
        await self.message(999, '/start')
        menus = [m for m in self.session.methods if m.__api_method__ == 'setMyCommands']
        self.assertEqual(len(menus), 2)
        self.assertEqual(menus[-1].scope.type, 'chat')
        self.assertEqual(menus[-1].scope.chat_id, 999)
        self.assertTrue({'activate', 'addtracker', 'pausetracker', 'deltracker',
            'addextra', 'block', 'unblock', 'users', 'stats'} <= {c.command for c in menus[-1].commands})
        self.assertEqual(self.session.methods[-1].chat_id, 999)
        self.assertIsNotNone(self.session.methods[-1].reply_markup.keyboard)

    async def test_all_original_lalaper_admin_commands_through_dispatcher(self):
        await self.message(10, '/start')
        await self.message(999, '/activate 10 30')
        self.assertTrue(self.repo.active(await self.repo.get_user(10)))
        await self.message(999, '/addextra 10')
        self.assertEqual(self.repo.total_slots(await self.repo.get_user(10)), 4)
        await self.message(999, '/addtracker 10 https://www.house.kg/snyat Test search')
        tracker = (await self.repo.get_trackers(10))[0]
        self.assertTrue(await self.repo.can_deliver(tracker['id']))
        await self.message(999, '/users')
        self.assertTrue(any('Test search' in (getattr(m, 'text', None) or '')
                            for m in self.session.methods if getattr(m, 'chat_id', None) == 999))
        await self.message(999, '/stats')
        self.assertIn('Трекеры: 1', self.session.methods[-1].text)
        await self.message(999, '/block 10')
        self.assertTrue((await self.repo.get_user(10))['is_blocked'])
        self.assertFalse(await self.repo.can_deliver(tracker['id']))
        await self.message(999, '/unblock 10')
        self.assertFalse((await self.repo.get_user(10))['is_blocked'])
        self.assertTrue(await self.repo.can_deliver(tracker['id']))
        await self.message(999, f"/pausetracker {tracker['id']}")
        self.assertFalse(await self.repo.can_deliver(tracker['id']))
        await self.message(999, f"/deltracker {tracker['id']}")
        self.assertEqual(await self.repo.get_trackers(10), [])

    async def test_complete_purchase_request_admin_setup_and_tracker_controls(self):
        await self.message(10, '/start')
        menu = self.session.methods[-1].reply_markup
        self.assertEqual([button.text for line in menu.keyboard for button in line],
                         ['💳 Подписка', '📡 Мои трекеры', '❓ Помощь'])
        await self.message(10, '💳 Подписка')
        self.assertIn('1500', self.session.methods[-1].text.replace(' ', ''))
        await self.callback(10, 'sub:buy')
        checkout = await self.repo.open_payment(10)
        self.assertEqual(checkout['amount'], 1500)
        self.assertEqual(checkout['status'], 'awaiting_receipt')
        await self.message(10, photo=True)
        payment = await self.repo.open_payment(10)
        self.assertEqual(payment['status'], 'pending')
        self.assertEqual(self.session.methods[-1].chat_id, 999)
        await self.callback(999, f"admin:confirm:{payment['id']}")
        self.assertTrue(self.repo.active(await self.repo.get_user(10)))
        self.assertEqual((await self.repo.get_user(10))['subscription_until'], '2026-10-17')
        await self.callback(999, f"admin:confirm:{payment['id']}")
        self.assertEqual((await self.repo.get_user(10))['subscription_until'], '2026-10-17')
        await self.callback(10, 'tracker:add')
        await self.message(10, 'Снять двухкомнатную квартиру в Бишкеке до 45000 сом')
        requests = await self.repo.pending_requests()
        self.assertEqual(len(requests), 1)
        await self.message(999, '/addtracker 10 https://www.house.kg/snyat?rooms=2 Квартира <центр>')
        tracker = (await self.repo.get_trackers(10))[0]
        self.assertEqual(await self.repo.pending_requests(), [])
        self.assertIn('&lt;центр&gt;', self.session.methods[-1].text)
        await self.callback(10, f"tracker:pause:{tracker['id']}")
        self.assertFalse(await self.repo.can_deliver(tracker['id']))
        await self.callback(10, f"tracker:resume:{tracker['id']}")
        self.assertTrue(await self.repo.can_deliver(tracker['id']))
        await self.callback(10, f"tracker:delete_confirm:{tracker['id']}")
        self.assertEqual(await self.repo.get_trackers(10), [])

    async def test_renewal_after_expiration_and_permanent_slots(self):
        await self.paid_user()
        await self.repo.add_extra(10, 2)
        self.day = date(2026, 10, 20)
        await self.callback(10, 'sub:renew')
        await self.callback(10, 'renew:next:60')
        self.assertIn('19.12.2026', self.session.methods[-2].text)
        await self.callback(10, 'renew:confirm:60')
        payment = await self.repo.open_payment(10)
        self.assertEqual(payment['amount'], 3000)
        await self.message(10, photo=True)
        await self.callback(999, f"admin:confirm:{payment['id']}")
        user = await self.repo.get_user(10)
        self.assertEqual(user['subscription_until'], '2026-12-19')
        self.assertEqual(user['extra_trackers'], 2)

    async def test_multiline_admin_addtracker_with_category_and_owner_filter(self):
        await self.paid_user(7738297115)
        url = 'https://www.house.kg/kupit-kvartiru?region=1&is_owner=1&sort_by=created_date+desc'
        await self.message(999, f'/addtracker 7738297115\n{url} квартиры от овнеров')
        trackers = await self.repo.get_trackers(7738297115)
        self.assertEqual(len(trackers), 1)
        self.assertEqual(trackers[0]['house_url'], url + '&page=1')
        self.assertEqual(trackers[0]['name'], 'квартиры от овнеров')

    async def test_slot_price_tiers_and_forged_old_slot_total(self):
        await self.paid_user()
        await self.repo.add_extra(10)  # Four slots now; callback pretends three.
        await self.callback(10, 'slots:confirm:3:3')
        payment = await self.repo.open_payment(10)
        self.assertEqual((payment['base_slots'], payment['slot_count'], payment['amount']), (4, 3, 5000))
        await self.message(10, photo=True)
        await self.callback(999, f"admin:confirm:{payment['id']}")
        self.assertEqual(self.repo.total_slots(await self.repo.get_user(10)), 7)

    async def test_rejection_reason_escaped_and_cannot_approve_afterwards(self):
        await self.message(10, '/start')
        await self.callback(10, 'sub:buy')
        await self.message(10, photo=True)
        payment = await self.repo.open_payment(10)
        await self.callback(999, f"admin:deny:{payment['id']}")
        await self.message(999, 'Нет поступления <проверить>')
        result = await self.repo.get_payment(payment['id'])
        self.assertEqual(result['status'], 'rejected')
        user_messages = [m for m in self.session.methods if getattr(m, 'chat_id', None) == 10 and getattr(m, 'text', None)]
        self.assertIn('&lt;проверить&gt;', user_messages[-1].text)
        await self.callback(999, f"admin:confirm:{payment['id']}")
        self.assertFalse(self.repo.active(await self.repo.get_user(10)))

    async def test_receipt_survives_lost_fsm_state(self):
        await self.message(10, '/start')
        await self.callback(10, 'sub:buy')
        ctx = self.dp.fsm.get_context(bot=self.bot, chat_id=10, user_id=10)
        await ctx.clear()
        await self.message(10, photo=True)
        self.assertEqual((await self.repo.open_payment(10))['status'], 'pending')

    async def test_failed_admin_delivery_is_persisted_and_retried(self):
        await self.paid_user()
        payment = await self.repo.checkout(10, 'renewal', days=30)
        payment = await self.repo.submit_receipt(10, 'receipt', 'photo')
        failing = SimpleNamespace(send_photo=AsyncMock(side_effect=TelegramNetworkError(
            method=SendPhoto(chat_id=999, photo='receipt'), message='offline')))
        with self.assertLogs('bot.notices', level='WARNING'):
            self.assertFalse(await payment_to_admin(failing, self.repo, self.settings, payment))
        reopened = Repository(self.settings, today_fn=lambda: self.day)
        self.assertEqual(len(await reopened.pending_payments(unsent=True)), 1)
        working = SimpleNamespace(send_photo=AsyncMock())
        self.assertTrue(await payment_to_admin(working, reopened, self.settings, payment))
        self.assertEqual(await reopened.pending_payments(unsent=True), [])

    async def test_cancel_payment_and_new_checkout_afterwards(self):
        await self.message(10, '/start')
        await self.callback(10, 'sub:buy')
        first = await self.repo.open_payment(10)
        await self.callback(10, f"sub:cancel_payment:{first['id']}")
        self.assertIsNone(await self.repo.open_payment(10))
        await self.callback(10, 'sub:buy')
        self.assertNotEqual((await self.repo.open_payment(10))['id'], first['id'])

    async def test_invalid_and_stale_slot_operations_do_not_grant_slots(self):
        await self.paid_user()
        await self.callback(10, 'slots:confirm')
        self.assertIsNone(await self.repo.open_payment(10))
        payment = await self.repo.checkout(10, 'extra_slots', count=1)
        await self.repo.submit_receipt(10, 'receipt', 'photo')
        await self.repo.add_extra(10)
        with self.assertRaises(BusinessError):
            await self.repo.decide_payment(payment['id'], True)
        self.assertEqual(self.repo.total_slots(await self.repo.get_user(10)), 4)
        self.assertEqual((await self.repo.get_payment(payment['id']))['status'], 'pending')

    async def test_only_admin_can_approve_and_only_owner_can_control_tracker(self):
        await self.paid_user()
        tracker_id = await self.repo.add_tracker(10, 'Search', 'https://www.house.kg/snyat')
        await self.callback(20, f'tracker:pause:{tracker_id}')
        self.assertTrue(await self.repo.can_deliver(tracker_id))
        await self.message(20, '/activate 20 30')
        self.assertFalse(self.repo.active(await self.repo.get_user(20)))
        payment = await self.repo.checkout(20, 'new_sub')
        await self.repo.submit_receipt(20, 'receipt', 'photo')
        await self.callback(20, f"admin:confirm:{payment['id']}")
        self.assertEqual((await self.repo.get_payment(payment['id']))['status'], 'pending')

    async def test_concurrent_payment_approvals_grant_only_once(self):
        await self.paid_user()
        payment = await self.repo.checkout(10, 'renewal', days=30)
        await self.repo.submit_receipt(10, 'receipt', 'photo')
        results = await asyncio.gather(
            self.repo.decide_payment(payment['id'], True), self.repo.decide_payment(payment['id'], True))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual((await self.repo.get_user(10))['subscription_until'], '2026-11-16')

    async def test_capacity_subscription_url_and_blocking_rules(self):
        await self.paid_user()
        for index in range(3):
            await self.repo.add_tracker(10, f'Search {index}', f'https://www.house.kg/snyat?search={index}')
        with self.assertRaises(BusinessError):
            await self.repo.add_tracker(10, 'Fourth', 'https://www.house.kg/snyat?search=4')
        with self.assertRaises(BusinessError):
            await self.repo.request_tracker(10, 'One more search')
        with self.assertRaises(ValueError):
            await self.repo.add_tracker(10, 'Wrong host', 'https://house.kg.example.com/snyat')
        await self.repo.block(10, True)
        self.assertEqual(await self.repo.active_trackers(), [])
        await self.repo.block(10, False)
        self.assertEqual(len(await self.repo.active_trackers()), 3)
        self.day += timedelta(days=31)
        self.assertEqual(await self.repo.active_trackers(), [])

    async def test_subscription_expiry_is_exclusive_and_reminder_sent_once(self):
        await self.paid_user()
        self.day = date(2026, 10, 14)
        fake_bot = SimpleNamespace(send_message=AsyncMock())
        with patch('scheduler.asyncio.sleep', new=AsyncMock()):
            await send_reminders(fake_bot, self.repo)
            await send_reminders(fake_bot, self.repo)
        fake_bot.send_message.assert_awaited_once()
        self.day = date(2026, 10, 17)
        self.assertFalse(self.repo.active(await self.repo.get_user(10)))

    async def test_scheduler_baseline_and_pause_during_scan(self):
        await self.paid_user()
        tracker_id = await self.repo.add_tracker(10, 'Flat', 'https://www.house.kg/snyat')
        tracker = await self.repo.get_tracker(tracker_id)
        stamp = datetime.fromisoformat(tracker['created_at']).timestamp() + 3600
        def listing(identifier, age=60):
            return Listing(id=identifier, url=f'https://www.house.kg/details/{identifier}', title='Flat',
                published_earliest=stamp-age, published_latest=stamp-age, fetched_at=stamp)
        parser = SimpleNamespace(fetch_listings=AsyncMock(return_value=[listing('base-1', age=7200)]),
                                 enrich=AsyncMock(side_effect=lambda items: items))
        fake_bot = SimpleNamespace(send_message=AsyncMock())
        async with HouseStore(self.settings.db) as store:
            monitor = HouseMonitor(parser, store, clock=lambda: stamp)
            await check_tracker(fake_bot, self.repo, monitor, tracker)
            fake_bot.send_message.assert_not_awaited()

            async def paused_fetch(url):
                await self.repo.change_tracker(tracker_id, 'pause', 10)
                return [listing('fresh-2')]
            parser.fetch_listings.side_effect = paused_fetch
            await check_tracker(fake_bot, self.repo, monitor, tracker)
            fake_bot.send_message.assert_not_awaited()
            self.assertEqual((await store.records(f'tg:{tracker_id}'))['fresh-2']['status'], 'pending')
            await self.repo.change_tracker(tracker_id, 'resume', 10)
            parser.fetch_listings.side_effect = None
            parser.fetch_listings.return_value = [listing('fresh-2')]
            with patch('housekg.telegram.asyncio.sleep', new=AsyncMock()):
                result = await check_tracker(fake_bot, self.repo, monitor, tracker)
            self.assertEqual(result.notified, 1)
            fake_bot.send_message.assert_awaited_once()
            self.assertEqual(fake_bot.send_message.await_args.args[0], 10)

    async def test_tracker_creation_from_database_survives_restart_and_resume(self):
        await self.paid_user()
        created = datetime(2026, 10, 5, 16, 0, tzinfo=timezone(timedelta(hours=6)))
        with patch('db.queries.now', return_value=created.isoformat()):
            tracker_id = await self.repo.add_tracker(10, 'Flat', 'https://www.house.kg/snyat')
        tracker = await self.repo.get_tracker(tracker_id)
        cutoff = created.timestamp()
        stamp = cutoff + 600

        def listing(identifier, posted):
            return Listing(id=identifier, url=f'https://www.house.kg/details/{identifier}', title='Flat',
                           published_earliest=posted, published_latest=posted, fetched_at=stamp)

        parser = SimpleNamespace(
            fetch_listings=AsyncMock(return_value=[
                listing('before-creation', cutoff - 1), listing('first-new', cutoff + 60),
            ]),
            enrich=AsyncMock(side_effect=lambda items: items),
        )
        fake_bot = SimpleNamespace(send_message=AsyncMock())
        async with HouseStore(self.settings.db) as store:
            result = await check_tracker(fake_bot, self.repo, HouseMonitor(parser, store, clock=lambda: stamp), tracker)
            self.assertTrue(result.initialized)
            self.assertEqual(result.notified, 1)
        await self.repo.change_tracker(tracker_id, 'pause', 10)
        await self.repo.change_tracker(tracker_id, 'resume', 10)
        tracker = await self.repo.get_tracker(tracker_id)
        self.assertEqual(tracker['created_at'], created.isoformat())
        stamp += 600
        parser.fetch_listings.return_value = [
            listing('first-new', cutoff + 60),
            listing('new-before-restart', cutoff + 120),
            listing('unseen-before-creation', cutoff - 60),
        ]
        async with HouseStore(self.settings.db) as store:
            result = await check_tracker(fake_bot, self.repo, HouseMonitor(parser, store, clock=lambda: stamp), tracker)
            self.assertFalse(result.initialized)
            self.assertEqual((result.new_ids, result.notified), (2, 1))
            records = await store.records(f'tg:{tracker_id}')
            self.assertEqual(records['new-before-restart']['status'], 'sent')
            self.assertEqual(records['unseen-before-creation']['status'], 'ignored')
        self.assertEqual(fake_bot.send_message.await_count, 2)

    async def test_invalid_or_timezone_free_tracker_creation_stops_scan(self):
        await self.paid_user()
        tracker_id = await self.repo.add_tracker(10, 'Flat', 'https://www.house.kg/snyat')
        tracker = await self.repo.get_tracker(tracker_id)
        monitor = SimpleNamespace(check=AsyncMock())
        fake_bot = SimpleNamespace(send_message=AsyncMock())
        for value in ('', 'invalid', '2026-10-05T10:00:00'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                await check_tracker(fake_bot, self.repo, monitor, {**tracker, 'created_at': value})
        monitor.check.assert_not_awaited()
        fake_bot.send_message.assert_not_awaited()

    async def assert_cycle_wait(self, scan_duration, expected_delay):
        await self.paid_user()
        await self.repo.add_tracker(10, 'Flat', 'https://www.house.kg/snyat')
        settings = replace(self.settings, interval=10)
        elapsed = 0
        sleeps = []
        browser = SimpleNamespace(close=AsyncMock())
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))

        async def scan(*args):
            nonlocal elapsed
            elapsed += scan_duration

        async def sleep(delay):
            nonlocal elapsed
            sleeps.append(delay)
            elapsed += delay
            if len(sleeps) == 2:
                raise asyncio.CancelledError

        with patch('scheduler.time', SimpleNamespace(monotonic=lambda: elapsed)), \
             patch('scheduler.check_tracker', side_effect=scan), \
             patch('scheduler.asyncio.sleep', side_effect=sleep):
            with self.assertRaises(asyncio.CancelledError):
                await check_loop(SimpleNamespace(), self.repo, settings, playwright,
                                 SimpleNamespace(beat=lambda: None))
        self.assertEqual(sleeps, [2, expected_delay])
        browser.close.assert_awaited_once()

    async def test_scheduler_counts_ten_minutes_from_start_of_cycle(self):
        await self.assert_cycle_wait(scan_duration=37, expected_delay=561)

    async def test_scheduler_long_cycle_does_not_add_another_interval(self):
        await self.assert_cycle_wait(scan_duration=650, expected_delay=0)

    async def test_scheduler_stops_other_trackers_during_site_cooldown(self):
        await self.paid_user()
        await self.repo.add_tracker(10, 'One', 'https://www.house.kg/snyat?rooms=1')
        await self.repo.add_tracker(10, 'Two', 'https://www.house.kg/snyat?rooms=2')
        browser = SimpleNamespace(close=AsyncMock())
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))
        health = SimpleNamespace(beat=lambda: None)
        with patch('scheduler.check_tracker', side_effect=SiteUnavailable(429, 900)) as scan, \
             patch('scheduler.asyncio.sleep', side_effect=asyncio.CancelledError) as sleep, \
             self.assertLogs('scheduler', level='WARNING'):
            with self.assertRaises(asyncio.CancelledError):
                await check_loop(SimpleNamespace(), self.repo, self.settings, playwright, health)
        scan.assert_awaited_once()
        self.assertEqual(sleep.await_args.args[0], 30)
        browser.close.assert_awaited_once()

    async def test_scheduler_shares_browser_session_between_trackers(self):
        await self.paid_user()
        await self.repo.add_tracker(10, 'One', 'https://www.house.kg/snyat?rooms=1')
        await self.repo.add_tracker(10, 'Two', 'https://www.house.kg/snyat?rooms=2')
        browser = SimpleNamespace(close=AsyncMock(), is_connected=lambda: True)
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))
        sessions = []

        async def scan(bot, repo, monitor, tracker, delivery):
            sessions.append(monitor.parser.parser.session)
            self.assertEqual((monitor.parser.parser.delay, monitor.parser.parser.delay_max), (2, 5))

        with patch('scheduler.check_tracker', side_effect=scan), \
             patch('scheduler.asyncio.sleep', side_effect=[None, None, asyncio.CancelledError]):
            with self.assertRaises(asyncio.CancelledError):
                await check_loop(SimpleNamespace(), self.repo, self.settings, playwright, SimpleNamespace(beat=lambda: None))
        self.assertEqual(len(sessions), 2)
        self.assertIs(sessions[0], sessions[1])
        self.assertEqual(sessions[0].mode, "html")
        self.assertEqual(sessions[0].state_path, self.settings.browser_state)
        playwright.chromium.launch.assert_awaited_once()
        browser.close.assert_awaited_once()

    async def test_receipt_delivery_is_not_duplicated_by_concurrent_maintenance(self):
        await self.paid_user()
        payment = await self.repo.checkout(10, 'renewal', days=30)
        payment = await self.repo.submit_receipt(10, 'receipt', 'photo')
        bot = SimpleNamespace(send_photo=AsyncMock())
        await asyncio.gather(*(payment_to_admin(bot, self.repo, self.settings, payment) for _ in range(2)))
        bot.send_photo.assert_awaited_once()
        # Explicit /payments must still be able to redisplay an existing receipt.
        await payment_to_admin(bot, self.repo, self.settings, payment, force=True)
        self.assertEqual(bot.send_photo.await_count, 2)


if __name__ == '__main__':
    unittest.main()
