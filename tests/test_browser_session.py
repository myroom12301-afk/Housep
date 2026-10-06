import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from playwright.async_api import TimeoutError as BrowserTimeout

from housekg.browser import BrowserSession
from housekg.parser import HouseParser, ParseError, SiteUnavailable

URL = "https://www.house.kg/snyat?page=1"
STATE = {
    "cookies": [{"name": "test", "value": "saved", "domain": ".house.kg", "path": "/",
                 "expires": -1, "httpOnly": False, "secure": True, "sameSite": "Lax"}],
    "origins": [{"origin": "https://www.house.kg", "localStorage": [{"name": "lang", "value": "ru"}]}],
}


class BrowserSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "house.browser-state.json"
        self.tabs = [SimpleNamespace(close=AsyncMock()), SimpleNamespace(close=AsyncMock())]
        self.context = SimpleNamespace(
            new_page=AsyncMock(side_effect=self.tabs), close=AsyncMock(), route=AsyncMock(),
            storage_state=AsyncMock(return_value=STATE),
        )
        self.browser = SimpleNamespace(new_context=AsyncMock(return_value=self.context))
        self.session = BrowserSession(self.browser, mode="browser", state_path=self.path)
        self.addAsyncCleanup(self.session.close)

    async def test_shared_session_preserves_state_across_tabs_and_restart(self):
        for tab in self.tabs:
            async with self.session.page() as page:
                self.assertIs(page, tab)
            tab.close.assert_awaited_once()
            self.context.close.assert_not_awaited()
        self.browser.new_context.assert_awaited_once()
        options = self.browser.new_context.await_args.kwargs
        self.assertTrue(options["java_script_enabled"])
        self.assertEqual((options["locale"], options["timezone_id"]), ("ru-RU", "Asia/Bishkek"))
        self.assertEqual(options["viewport"], {"width": 1365, "height": 900})
        self.assertNotIn("user_agent", options)
        self.context.route.assert_not_awaited()  # Native HTTP cache stays enabled.
        await self.session.close()
        self.context.close.assert_awaited_once()
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), STATE)
        restarted = BrowserSession(self.browser, mode="browser", state_path=self.path)
        await restarted.get_context()
        self.assertEqual(self.browser.new_context.await_args.kwargs["storage_state"], STATE)
        await restarted.close()

    async def test_default_html_mode_keeps_the_same_session_with_assets_blocked(self):
        session = BrowserSession(self.browser)
        await session.get_context()
        await session.get_context()
        self.context.route.assert_awaited_once()
        options = self.browser.new_context.await_args.kwargs
        self.assertFalse(options["java_script_enabled"])
        self.assertEqual(options["service_workers"], "block")
        await session.close()

    async def test_corrupt_state_file_recovers_without_logging_its_contents(self):
        self.path.write_text('invalid-sensitive-content', encoding="utf-8")
        with self.assertLogs("housekg.browser", level="WARNING") as logs:
            await self.session.get_context()
        self.assertIsNone(self.browser.new_context.await_args.kwargs["storage_state"])
        self.assertNotIn("invalid-sensitive-content", " ".join(logs.output))

    async def test_failed_atomic_checkpoint_preserves_previous_state(self):
        await self.session.get_context()
        await self.session.save()
        original = self.path.read_bytes()
        self.context.storage_state.return_value = {"cookies": [], "origins": []}
        with patch("housekg.browser.os.replace", side_effect=OSError), self.assertLogs("housekg.browser", level="WARNING"):
            await self.session.save()
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(self.path.with_name(self.path.name + ".tmp").exists())

    async def test_cleanup_failures_do_not_hide_site_cooldown(self):
        self.tabs[0].close.side_effect = RuntimeError("Closed connection")
        self.context.storage_state.side_effect = RuntimeError("Closed connection")
        with self.assertLogs("housekg.browser", level="WARNING"), self.assertRaises(SiteUnavailable) as caught:
            async with self.session.page():
                raise SiteUnavailable(429, 900)
        self.assertEqual(caught.exception.retry_after, 900)
        self.context.close.assert_not_awaited()
        self.context.storage_state.side_effect = None

    async def test_parse_failure_closes_tab_but_preserves_context_for_next_scan(self):
        parser = HouseParser(self.browser, session=self.session, delay=0)
        empty = (Path(__file__).parent / 'fixtures' / 'current_empty.html').read_text(encoding='utf-8')
        parser._html = AsyncMock(side_effect=[ParseError("Broken page"), (empty, 1_800_000_000)])
        with self.assertRaises(ParseError):
            await parser.fetch_listings(URL)
        self.assertEqual(await parser.fetch_listings(URL), [])
        self.browser.new_context.assert_awaited_once()
        for tab in self.tabs:
            tab.close.assert_awaited_once()

    async def test_cancellation_closes_tab_without_clearing_session(self):
        with self.assertRaises(asyncio.CancelledError):
            async with self.session.page():
                raise asyncio.CancelledError
        self.tabs[0].close.assert_awaited_once()
        self.context.close.assert_not_awaited()


class BrowsingTests(unittest.IsolatedAsyncioTestCase):
    def make_page(self, status=200):
        return SimpleNamespace(
            url=URL, goto=AsyncMock(return_value=SimpleNamespace(status=status, headers={})),
            wait_for_load_state=AsyncMock(), mouse=SimpleNamespace(wheel=AsyncMock()),
            content=AsyncMock(return_value="<main>Page</main>"),
        )

    async def test_browsing_uses_previous_url_load_wait_scroll_and_bounded_delays(self):
        page = self.make_page()
        session = BrowserSession(None, mode="browser")
        session.last_url = "https://www.house.kg/snyat?page=2"
        parser = HouseParser(None, session=session, delay=2, delay_max=5)
        with patch("housekg.parser.asyncio.sleep", new_callable=AsyncMock) as sleep, \
             patch("housekg.parser.random.uniform", side_effect=lambda a, b: (a + b) / 2), \
             patch("housekg.parser.random.randint", return_value=240):
            html, observed = await parser._html(page, URL)
        self.assertEqual(html, "<main>Page</main>")
        self.assertGreater(observed, 0)
        self.assertEqual(page.goto.await_args.kwargs["referer"], "https://www.house.kg/snyat?page=2")
        page.wait_for_load_state.assert_awaited_once_with("load", timeout=8000)
        page.mouse.wheel.assert_awaited_once_with(0, 240)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [0.75, 0.35, 3.5])
        self.assertEqual(session.last_url, URL)

    async def test_slow_resource_does_not_retry_successful_document(self):
        page = self.make_page()
        page.wait_for_load_state.side_effect = BrowserTimeout("Slow image")
        with patch("housekg.parser.asyncio.sleep", new_callable=AsyncMock):
            await HouseParser(None, session=BrowserSession(None, mode="browser"), delay=0)._html(page, URL)
        page.goto.assert_awaited_once()
        page.content.assert_awaited_once()

    async def test_site_cooldown_prevents_scrolling_and_immediate_retry(self):
        for status in (403, 429):
            page = self.make_page(status)
            with self.subTest(status=status), self.assertRaises(SiteUnavailable):
                await HouseParser(None, session=BrowserSession(None, mode="browser"), delay=0)._html(page, URL)
            page.goto.assert_awaited_once()
            page.wait_for_load_state.assert_not_awaited()
            page.mouse.wheel.assert_not_awaited()
            page.content.assert_not_awaited()

    async def test_default_html_mode_avoids_browser_interactions(self):
        page = self.make_page()
        await HouseParser(None, session=BrowserSession(None), delay=0)._html(page, URL)
        page.mouse.wheel.assert_not_awaited()
        page.wait_for_load_state.assert_not_awaited()
