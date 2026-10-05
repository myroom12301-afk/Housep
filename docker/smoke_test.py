"""Check browser dependencies and SQLite permissions as the container user."""

import asyncio
import os
import sqlite3
import tempfile
from contextlib import closing, suppress
from pathlib import Path

from playwright.async_api import async_playwright

from housekg.browser import BrowserSession


async def browser_session_check(playwright, directory, channel=None):
    """Exercise real Chromium, JS, HTTP cache and persisted state offline."""
    requests = []

    async def respond(reader, writer):
        try:
            header = (await reader.readuntil(b'\r\n\r\n')).decode('latin-1')
            path = header.split(' ', 2)[1]
            requests.append((path, header))
            if path == '/app.js':
                content_type = 'application/javascript'
                body = b"localStorage.setItem('visits', String(Number(localStorage.getItem('visits') || 0) + 1)); document.getElementById('ready').textContent = 'Ready';"
            elif path == '/style.css':
                content_type = 'text/css'
                body = b'h1 { color: rgb(1, 2, 3); }'
            else:
                content_type = 'text/html; charset=utf-8'
                body = b'<title>HouseRadar Docker</title><link rel="stylesheet" href="/style.css"><h1 id="ready">Waiting</h1><script src="/app.js"></script>'
            response = (f'HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\n'
                        f'Content-Length: {len(body)}\r\nCache-Control: public, max-age=3600\r\n'
                        'Set-Cookie: smoke=preserved; Path=/; SameSite=Lax\r\nConnection: close\r\n\r\n')
            writer.write(response.encode('ascii') + body)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            # Chromium may open a speculative connection without a request.
            pass
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    server = await asyncio.start_server(respond, '127.0.0.1', 0)
    base = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
    state_path = Path(directory) / 'smoke.browser-state.json'
    try:
        for paths in (('/first', '/second'), ('/restored',)):
            browser = await playwright.chromium.launch(headless=True, channel=channel)
            session = BrowserSession(browser, state_path=state_path)
            try:
                for path in paths:
                    async with session.page() as page:
                        await page.goto(base + path)
                        assert await page.locator('h1').inner_text() == 'Ready'
                        assert await page.locator('h1').evaluate('(node) => getComputedStyle(node).color') == 'rgb(1, 2, 3)'
                        visits = await page.evaluate("localStorage.getItem('visits')")
                        assert visits == {'/first': '1', '/second': '2', '/restored': '3'}[path]
                    assert not session.context.pages, 'Idle tabs must be closed'
                if paths[0] == '/first':
                    assert sum(path == '/app.js' for path, _ in requests) == 1, 'HTTP cache did not survive closing a tab'
                    assert sum(path == '/style.css' for path, _ in requests) == 1
            finally:
                await session.close()
                await browser.close()
        restored = next(header for path, header in requests if path == '/restored')
        assert 'smoke=preserved' in restored, 'Cookie was lost after restarting Chromium'
        assert state_path.is_file()
    finally:
        server.close()
        await server.wait_closed()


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
            await browser_session_check(playwright, folder)
    print('Container smoke check passed: Chromium JS/cache/session persistence and SQLite WAL work as app user.')


if __name__ == '__main__':
    asyncio.run(main())
