"""Explicit admin-only Telegram smoke check; never opens the production DB.

Run from a UTF-8 source file, not a PowerShell pipeline containing Cyrillic.
Without --send this only checks the API and command menus.
"""

import argparse
import asyncio
import sys
from html.parser import HTMLParser

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import BotCommandScopeChat, FSInputFile, Message
from playwright.async_api import async_playwright

from bot import keyboards as kb
from bot.commands import ADMIN_COMMANDS, PUBLIC_COMMANDS
from .config import DEFAULT_ENV_FILE, load_settings
from .parser import HouseParser
from .browser import BrowserSession
from .telegram import telegram_notifier


def plain_text(value):
    # Preserve blank lines exactly; BeautifulSoup normalizes whitespace-only
    # nodes between tags, while Telegram preserves them.
    class Text(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts = []

        def handle_data(self, data):
            self.parts.append(data)

    parser = Text()
    parser.feed(value)
    parser.close()
    return ''.join(parser.parts)


class VerifiedSession(AiohttpSession):
    def __init__(self, admin_id, **kwargs):
        super().__init__(**kwargs)
        self.admin_id = admin_id
        self.verified = 0

    async def make_request(self, bot, method, timeout=None):
        if hasattr(method, 'chat_id') and method.chat_id != self.admin_id:
            raise ValueError('Smoke check can only send to ADMIN_ID')
        result = await super().make_request(bot, method, timeout=timeout)
        expected = getattr(method, 'text', None) or getattr(method, 'caption', None)
        if expected and isinstance(result, Message):
            if getattr(method, 'parse_mode', None) == 'HTML':
                expected = plain_text(expected)
            actual = result.text or result.caption
            if actual != expected or '??' in actual:
                raise AssertionError('Telegram returned unexpected message text')
            self.verified += 1
        return result


async def run(args):
    settings = load_settings(args.env_file)
    settings.validate_bot()
    session = VerifiedSession(settings.admin_id, proxy=settings.tg_proxy or None)
    async with Bot(settings.bot_token, session=session) as bot:
        await bot.get_me()
        webhook = await bot.get_webhook_info()
        if webhook.url:
            raise ValueError('Webhook is configured; this application uses polling')
        public = await bot.get_my_commands()
        admin = await bot.get_my_commands(scope=BotCommandScopeChat(chat_id=settings.admin_id))
        assert {c.command for c in public} == {name for name, _ in PUBLIC_COMMANDS}
        assert {c.command for c in admin} == {name for name, _ in PUBLIC_COMMANDS + ADMIN_COMMANDS}
        print('PASS: Telegram API, polling configuration and command menus', flush=True)
        if not args.send:
            return
        if not args.listing_only:
            await check_screen(bot, settings)
        if args.search_url:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True, channel=settings.browser_channel)
                browser_session = BrowserSession(browser, mode=settings.browser_mode)
                try:
                    parser = HouseParser(browser, pages=1, session=browser_session,
                                         delay=settings.delay_min, delay_max=settings.delay_max)
                    items = await parser.fetch_listings(args.search_url)
                    if not items:
                        raise ValueError('Search has no listings for the notification check')
                    details = await parser.enrich(items[-1:])
                    assert await telegram_notifier(
                        bot, settings.admin_id, 'ТЕСТ — пример объявления, не новое предложение',
                    )(details[0])
                finally:
                    await browser_session.close()
                    await browser.close()
        print(f'PASS: Telegram returned original Unicode text for {session.verified} responses; admin only', flush=True)


async def check_screen(bot, settings):
    screen = await bot.send_message(
        settings.admin_id, '🧪 Проверка русских букв: квартира, Бишкек, цена, объявление.',
        reply_markup=kb.go_to_trackers(),
    )
    await bot.edit_message_text(
        '✅ Кириллица и редактирование работают. Предыдущие вопросительные знаки '
        'возникли в моём временном тестовом скрипте Windows. Данные объявлений не повреждены.',
        chat_id=settings.admin_id, message_id=screen.message_id,
        reply_markup=kb.go_to_trackers(),
    )
    if settings.qr_image:
        photo = await bot.send_photo(
            settings.admin_id, FSInputFile(settings.qr_image),
            caption='🧪 Проверка платёжного QR и русской подписи. Оплачивать ничего не нужно.',
        )
        await bot.get_file(photo.photo[-1].file_id)


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--env-file', default=DEFAULT_ENV_FILE)
    cli.add_argument('--send', action='store_true', help='Send test messages only to ADMIN_ID')
    cli.add_argument('--search-url', help='With --send, send one real listing as a labelled test')
    cli.add_argument('--listing-only', action='store_true', help='Skip screen and QR checks; requires --send and --search-url')
    args = cli.parse_args()
    if args.listing_only and not (args.send and args.search_url):
        cli.error('--listing-only requires --send and --search-url')
    asyncio.run(run(args))


if __name__ == '__main__':
    main()
