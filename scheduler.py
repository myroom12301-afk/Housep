import asyncio
import logging
import time
from datetime import date, datetime

from aiogram.exceptions import TelegramAPIError

from bot import messages as msg, keyboards as kb
from bot.notices import payment_to_admin, request_to_admin, decision_to_user
from db.database import BISHKEK
from housekg.monitor import HouseMonitor
from housekg.browser import BrowserSession
from housekg.cache import CachedHouseParser, CycleCache
from housekg.parser import HouseParser, SiteUnavailable
from housekg.storage import HouseStore
from housekg.telegram import DeliveryState, telegram_notifier

logger = logging.getLogger(__name__)


class Health:
    def __init__(self):
        self.last_progress = time.monotonic()

    def beat(self):
        self.last_progress = time.monotonic()


async def notify_admin(bot, settings, text):
    try:
        await bot.send_message(settings.admin_id, text, parse_mode='HTML')
    except TelegramAPIError:
        logger.warning("Не удалось доставить служебное сообщение администратору")


async def check_tracker(bot, repo, monitor, tracker, delivery=None):
    sender = telegram_notifier(bot, tracker['user_id'], tracker['name'], state=delivery)

    async def authorized_send(item):
        # Membership can expire or the user can pause/delete while pages load.
        if not await repo.can_deliver(tracker['id']):
            return False
        return await sender(item)

    if not await repo.can_deliver(tracker['id']):
        return None
    created_at = datetime.fromisoformat(tracker['created_at'])
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("Дата создания трекера должна содержать часовой пояс")
    return await monitor.check(
        f"tg:{tracker['id']}", tracker['house_url'], authorized_send,
        created_at=created_at.timestamp(),
    )


async def check_loop(bot, repo, settings, playwright, health):
    browser = None
    session = None
    failures = 0
    alerted = False
    delivery = DeliveryState()
    try:
        async with HouseStore(settings.db) as store:
            while True:
                cycle_started = time.monotonic()
                health.beat()
                trackers = await repo.active_trackers()
                logger.info("Начало обхода: трекеров=%s, интервал=%g мин", len(trackers), settings.interval)
                successes = 0
                cache = CycleCache()
                cooldown_until = 0
                for tracker in trackers:
                    health.beat()
                    try:
                        if not browser or not browser.is_connected():
                            if session:
                                await session.close()
                            async with asyncio.timeout(60):
                                browser = await playwright.chromium.launch(headless=True, channel=settings.browser_channel)
                            session = BrowserSession(browser, mode=settings.browser_mode, state_path=settings.browser_state)
                            logger.info("Браузер House.kg: режим=%s, паузы=%g–%g с, общая сессия",
                                        settings.browser_mode, settings.delay_min, settings.delay_max)
                        parser = HouseParser(browser, pages=settings.pages, progress=health.beat,
                                             session=session, delay=settings.delay_min, delay_max=settings.delay_max)
                        parser = CachedHouseParser(parser, store, cache)
                        result = await check_tracker(bot, repo, HouseMonitor(parser, store), tracker, delivery)
                        successes += 1
                        logger.info("Трекер #%s: %s", tracker['id'], result)
                    except SiteUnavailable as error:
                        cooldown_until = time.monotonic() + error.retry_after
                        logger.warning("Обход приостановлен: %s", error)
                        break
                    except Exception:
                        logger.exception("Ошибка трекера #%s; повтор в следующем цикле", tracker['id'])
                    health.beat()
                    await asyncio.sleep(2)
                # Empty but valid searches count as success; only failures alert.
                failures = failures+1 if trackers and not successes else 0
                if failures >= 3 and not alerted:
                    await notify_admin(bot, settings, "⚠️ Не удалось проверить трекеры три цикла подряд. Проверьте журнал и доступность House.kg.")
                    alerted = True
                elif successes and alerted:
                    await notify_admin(bot, settings, "✅ Проверка House.kg восстановилась.")
                    alerted = False
                health.beat()
                elapsed = time.monotonic() - cycle_started
                logger.info(
                    "Кеш обхода: повторных поисков=%d, карточек из кеша=%d, карточек к загрузке=%d",
                    cache.search_hits, cache.detail_hits, cache.detail_loads,
                )
                delay = max(0, settings.interval * 60 - elapsed)
                delay = max(delay, cooldown_until - time.monotonic())
                logger.info("Обход завершён за %.1f с; следующий через %.1f с", elapsed, delay)
                # Count the interval from the cycle start; never overlap scans.
                if cooldown_until:
                    # A deliberate server-requested pause is healthy. Keep the
                    # watchdog alive, but issue no more site requests meanwhile.
                    deadline = time.monotonic() + delay
                    while (remaining := deadline - time.monotonic()) > 0:
                        health.beat()
                        await asyncio.sleep(min(30, remaining))
                else:
                    await asyncio.sleep(delay)
    finally:
        if session:
            await session.close()
        if browser:
            try:
                await asyncio.wait_for(browser.close(), 10)
            except Exception:
                logger.warning("Браузер не закрылся штатно")


async def watchdog(health, settings):
    threshold = max(600, settings.interval*60*3)
    while True:
        await asyncio.sleep(30)
        if time.monotonic()-health.last_progress > threshold:
            raise RuntimeError("Планировщик перестал отвечать. Перезапустите процесс; см. журнал.")


async def send_reminders(bot, repo):
    today = repo.today()
    for user in await repo.get_users():
        if user['is_blocked'] or not user['subscription_until']:
            continue
        days = (date.fromisoformat(user['subscription_until'])-today).days
        if days not in {3, 1, 0}:
            continue
        key = user['subscription_until']
        kind = f'expiry:{days}'
        if await repo.reminder_sent(user['user_id'], kind, key):
            continue
        text = (f"⏰ <b>Подписка заканчивается через {days} дн.</b>\n"
                f"Продлите доступ до {msg.fmt_date(key)}, чтобы поиски продолжали работать." if days else
                "⏸ <b>Подписка закончилась</b>\nПоиски сохранены. Продлите доступ, чтобы снова получать объявления.")
        try:
            await bot.send_message(user['user_id'], text, reply_markup=kb.renew_sub(), parse_mode='HTML')
            await repo.mark_reminder(user['user_id'], kind, key)
        except TelegramAPIError:
            logger.warning("Не удалось отправить напоминание пользователю %s", user['user_id'])
        await asyncio.sleep(1)


async def send_promos(bot, repo, settings):
    today = repo.today()
    for user in await repo.get_users():
        if user['is_blocked'] or not user['subscription_until']:
            continue
        if user['last_promo_sent'] and (today-date.fromisoformat(user['last_promo_sent'])).days < 7:
            continue
        total = repo.total_slots(user)
        if repo.active(user) and total < settings.max_trackers:
            text = (f"📡 <b>Нужен ещё один поиск?</b>\n\nДобавьте район, другой бюджет или тип недвижимости.\n"
                    f"Следующий слот — {settings.slot_price(total)} сом, разовая покупка. Слот сохраняется после продления.")
            markup = kb.add_slot()
        elif not repo.active(user) and (today-date.fromisoformat(user['subscription_until'])).days >= 3:
            text = "🏡 <b>Продолжим поиск?</b>\nВаши трекеры сохранены. Продлите подписку, чтобы снова получать новые предложения."
            markup = kb.renew_sub()
        else:
            continue
        try:
            await bot.send_message(user['user_id'], text, reply_markup=markup, parse_mode='HTML')
            await repo.mark_promo(user['user_id'])
        except TelegramAPIError:
            logger.warning("Не удалось доставить предложение пользователю %s", user['user_id'])
        await asyncio.sleep(1)


async def maintenance_loop(bot, repo, settings):
    while True:
        try:
            for payment in await repo.pending_payments(unsent=True):
                await payment_to_admin(bot, repo, settings, payment)
                await asyncio.sleep(1)
            for request in await repo.pending_requests(unsent=True):
                await request_to_admin(bot, repo, settings, request)
                await asyncio.sleep(1)
            for payment in await repo.pending_decisions():
                await decision_to_user(bot, repo, payment)
                await asyncio.sleep(1)
            local = datetime.now(BISHKEK)
            if local.hour == 10:
                await send_reminders(bot, repo)
                if local.weekday() == 6:
                    await send_promos(bot, repo, settings)
        except Exception:
            logger.exception("Ошибка обработки заявок или напоминаний")
        await asyncio.sleep(60)
