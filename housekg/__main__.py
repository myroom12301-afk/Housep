import argparse
import asyncio
import json
import logging
import math
import sys
from dataclasses import replace
from pathlib import Path

from playwright.async_api import async_playwright
from .config import DEFAULT_ENV_FILE, load_settings
from .browser import BrowserSession
from .parser import HouseParser, search_url


async def run(args):
    if not args.inspect:
        from bot.application import run_bot
        await run_bot(args.settings)
        return
    urls = list(dict.fromkeys(search_url(url) for url in args.url))
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, channel=args.browser_channel)
        # Inspection uses its own session, without overwriting the running
        # bot's saved cookies/localStorage.
        session = BrowserSession(browser, mode=args.settings.browser_mode)
        try:
            parser = HouseParser(browser, pages=args.pages, session=session,
                                 delay=args.settings.delay_min, delay_max=args.settings.delay_max)
            for url in urls:
                listings = await parser.fetch_listings(url)
                enriched = await parser.enrich(listings[:args.details])
                details = {item.id: item for item in enriched}
                print(json.dumps([details.get(item.id, item).to_dict() for item in listings],
                                 ensure_ascii=False, indent=2))
        finally:
            await session.close()
            await browser.close()


def parse_args(argv=None):
    cli = argparse.ArgumentParser(description="HouseRadar: Telegram-бот с подписками и трекерами House.kg")
    cli.add_argument('--env-file', type=Path, default=DEFAULT_ENV_FILE, help='Файл настроек .env')
    cli.add_argument('--inspect', action='store_true', help='Проверить парсер: JSON без БД и Telegram')
    cli.add_argument('--url', action='append', help='URL только для --inspect; поиски пользователей задаёт администратор в боте')
    cli.add_argument('--pages', type=int, help='Максимальное число страниц')
    cli.add_argument('--db', type=Path, help='База SQLite')
    cli.add_argument('--interval', type=float, help='Пауза между обходами, минут')
    cli.add_argument('--details', type=int, default=3, help='Число детальных страниц для --inspect')
    cli.add_argument('--browser-channel', choices=['chrome','msedge'])
    args = cli.parse_args(argv)
    try:
        settings = load_settings(args.env_file)
    except ValueError as error:
        cli.error(str(error))
    args.pages = args.pages if args.pages is not None else settings.pages
    args.interval = args.interval if args.interval is not None else settings.interval
    args.db = args.db if args.db is not None else settings.db
    args.browser_channel = args.browser_channel or settings.browser_channel
    if args.inspect and not args.url:
        cli.error('Для --inspect передайте --url с поиском House.kg')
    if args.url and not args.inspect:
        cli.error('--url используется только с --inspect. В боте поиски добавляются через /addtracker.')
    if args.pages < 1 or not math.isfinite(args.interval) or args.interval <= 0 or args.details < 0:
        cli.error('pages >= 1, interval > 0, details >= 0')
    args.settings = replace(settings, pages=args.pages, interval=args.interval,
                            db=args.db, browser_channel=args.browser_channel)
    return args


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    args = parse_args()
    try:
        asyncio.run(run(args))
    except ValueError as error:
        raise SystemExit(str(error)) from error


if __name__ == '__main__':
    main()
