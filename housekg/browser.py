"""One browsing session per bot, with cookies/localStorage saved across restarts."""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from playwright.async_api import Browser, Route

logger = logging.getLogger(__name__)


async def html_only(route: Route):
    request = route.request
    if request.is_navigation_request() and request.frame == request.frame.page.main_frame:
        await route.continue_()
    else:
        await route.abort()


class BrowserSession:
    def __init__(self, browser: Browser, *, mode: str = "html", state_path: Path | None = None):
        if mode not in {"browser", "html"}:
            raise ValueError("Browser mode must be browser or html")
        self.browser = browser
        self.mode = mode
        self.state_path = Path(state_path) if state_path else None
        self.context = None
        self.last_url: str | None = None

    def _state(self):
        if self.state_path is None or not self.state_path.exists():
            return None
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or not isinstance(state.get("cookies"), list) or not isinstance(state.get("origins"), list):
                raise ValueError("Invalid browser state")
            return state
        except (OSError, ValueError):
            logger.warning("Не удалось прочитать сохранённую сессию House.kg; создаётся новая")
            return None

    async def get_context(self):
        if self.context is None:
            context = await self.browser.new_context(
                locale="ru-RU", timezone_id="Asia/Bishkek",
                viewport={"width": 1365, "height": 900},
                java_script_enabled=self.mode == "browser",
                service_workers="allow" if self.mode == "browser" else "block",
                storage_state=self._state(),
            )
            try:
                # Routing disables the browser HTTP cache. Leave ordinary
                # browsing un-routed, with its native User-Agent and resources.
                if self.mode == "html":
                    await context.route("**/*", html_only)
            except BaseException:
                await context.close()
                raise
            self.context = context
        return self.context

    async def save(self):
        if self.context is None or self.state_path is None:
            return
        temporary = self.state_path.with_name(self.state_path.name + ".tmp")
        try:
            async with asyncio.timeout(10):
                state = await self.context.storage_state()
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(state, stream, ensure_ascii=False)
            os.replace(temporary, self.state_path)
        except Exception:
            # A failed checkpoint must not replace the last good state or hide
            # the result of the scan. Never include cookies in the log.
            logger.warning("Не удалось сохранить сессию браузера House.kg")
        finally:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)

    @asynccontextmanager
    async def page(self):
        context = await self.get_context()
        page = await context.new_page()
        try:
            yield page
        finally:
            try:
                await asyncio.wait_for(page.close(), timeout=10)
            except Exception:
                logger.warning("Не удалось закрыть вкладку House.kg")
            finally:
                # Closing tabs stops background polling during the ten-minute
                # interval; the context keeps cookies (and, in browser mode,
                # its HTTP cache).
                await self.save()

    async def close(self):
        if self.context is None:
            return
        try:
            await self.save()
        finally:
            context, self.context = self.context, None
            try:
                await asyncio.wait_for(context.close(), timeout=10)
            except Exception:
                logger.warning("Не удалось закрыть сессию браузера House.kg")
