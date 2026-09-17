import asyncio
import logging

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from playwright.async_api import async_playwright

from db.database import init_db
from db.queries import Repository
from bot import messages as msg, keyboards as kb
from bot.middleware import AccessMiddleware
from bot.commands import set_public_commands, set_admin_commands
from bot.handlers import admin, start, subscription, tracker
from scheduler import Health, check_loop, maintenance_loop, watchdog

logger = logging.getLogger(__name__)


def create_dispatcher(repo, settings):
    dp = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation(), repo=repo, settings=settings)
    dp.message.outer_middleware(AccessMiddleware())
    dp.callback_query.outer_middleware(AccessMiddleware())
    dp.include_router(admin.build_router())
    dp.include_router(start.build_router())
    dp.include_router(subscription.build_router())
    dp.include_router(tracker.build_router())
    fallback = Router(name='fallback')

    @fallback.message()
    async def unknown_message(message):
        await message.answer(msg.FALLBACK, reply_markup=kb.reply_menu())

    @fallback.callback_query()
    async def unknown_callback(call):
        await call.answer("Откройте меню заново через /start.")

    dp.include_router(fallback)
    return dp


async def run_bot(settings):
    settings.validate_bot()
    settings.db.parent.mkdir(parents=True, exist_ok=True)
    await init_db(settings.db)
    repo = Repository(settings)
    session = AiohttpSession(proxy=settings.tg_proxy or None)
    bot = Bot(settings.bot_token, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = create_dispatcher(repo, settings)
    tasks = []
    try:
        me = await bot.get_me()
        logger.info("Запуск @%s: пользователи и трекеры из SQLite", me.username)
        await set_public_commands(bot)
        await set_admin_commands(bot, settings.admin_id)
        async with async_playwright() as playwright:
            health = Health()
            tasks = [
                asyncio.create_task(dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), close_bot_session=False)),
                asyncio.create_task(check_loop(bot, repo, settings, playwright, health)),
                asyncio.create_task(maintenance_loop(bot, repo, settings)),
                asyncio.create_task(watchdog(health, settings)),
            ]
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await dp.storage.close()
        await dp.fsm.events_isolation.close()
        await bot.session.close()
