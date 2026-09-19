"""Check browser dependencies and SQLite permissions as the container user."""

import asyncio
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from playwright.async_api import async_playwright


async def main():
    assert os.getuid() != 0, 'The application must run as a non-root user'
    with tempfile.TemporaryDirectory(dir='/data') as folder:
        with closing(sqlite3.connect(Path(folder) / 'smoke.db')) as db:
            assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
            db.execute('CREATE TABLE smoke (id INTEGER PRIMARY KEY)')
            db.execute('INSERT INTO smoke VALUES (1)')
            db.commit()
            assert db.execute('SELECT id FROM smoke').fetchone() == (1,)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<title>HouseRadar Docker</title><h1>Ready</h1>')
            assert await page.title() == 'HouseRadar Docker'
            assert await page.locator('h1').inner_text() == 'Ready'
        finally:
            await browser.close()
    print('Container smoke check passed: Chromium and SQLite WAL work as app user.')


if __name__ == '__main__':
    asyncio.run(main())
