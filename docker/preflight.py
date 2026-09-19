"""Validate mounted settings, storage and Chromium without contacting Telegram."""

import asyncio
import os
import tempfile
from pathlib import Path

from aiogram.utils.token import validate_token
from playwright.async_api import async_playwright

from db.database import init_db
from housekg.config import load_settings
from housekg.storage import HouseStore


async def main():
    # Direct script execution imports the installed package in site-packages;
    # Compose mounts the settings at /app/.env, not beside that package.
    settings = load_settings(Path('/app/.env'))
    settings.validate_bot()
    validate_token(settings.bot_token)
    if settings.qr_image:
        with settings.qr_image.open('rb') as qr:
            if not qr.read(1):
                raise ValueError('QR image is empty')
    with tempfile.TemporaryDirectory(prefix='preflight-', dir=settings.db.parent) as folder:
        database = Path(folder) / 'check.db'
        await init_db(database)
        async with HouseStore(database):
            pass
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, channel=settings.browser_channel)
        try:
            page = await browser.new_page()
            await page.set_content('<title>HouseRadar ready</title>')
            assert await page.title() == 'HouseRadar ready'
        finally:
            await browser.close()
    print(f'PASS: UID={os.getuid()}, interval={settings.interval:g} min, pages={settings.pages}; '
          'config, QR, SQLite and Chromium are ready. No Telegram requests were sent.')


if __name__ == '__main__':
    asyncio.run(main())
