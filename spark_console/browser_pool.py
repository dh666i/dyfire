"""Process-local Chromium slots. Each slot has at most one active account."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar

from spark_console.browser_environment import credential_options

logger = logging.getLogger(__name__)
_background_slot = ContextVar("background_browser_slot", default=None)


class BrowserSlot:
    """Own the driver and recycle the whole process on any uncertain cleanup."""

    def __init__(self):
        self.manager = self.browser = self.context = None
        self.last_used = 0.0
        self._lock = asyncio.Lock()

    def connected(self):
        return self.browser is not None and getattr(self.browser, "is_connected", lambda: True)()

    async def _stop(self):
        browser, manager = self.browser, self.manager
        self.browser = self.manager = self.context = None
        try:
            if browser is not None:
                await browser.close()
        except Exception as error:
            logger.warning("browser shutdown failed type=%s", type(error).__name__)
        finally:
            if manager is not None:
                try:
                    await manager.__aexit__(None, None, None)
                except Exception as error:
                    logger.warning("driver shutdown failed type=%s", type(error).__name__)

    async def open(self, payload):
        from playwright.async_api import async_playwright

        async with self._lock:
            if self.context is not None:
                raise RuntimeError("browser slot is occupied")
            try:
                if not self.connected():
                    await self._stop()
                    # Cancellation can arrive while the driver is starting.
                    # Keep the manager reachable by the cleanup path then too.
                    self.manager = async_playwright()
                    driver = await self.manager.__aenter__()
                    self.browser = await driver.chromium.launch(headless=True)
                self.context = await self.browser.new_context(**credential_options(payload))
                cookies = payload.cookies_to_add()
                if cookies:
                    await self.context.add_cookies(cookies)
                return self.context
            except BaseException:
                await self._stop()
                raise

    async def release(self, *, retire=False):
        async with self._lock:
            try:
                if self.context is not None:
                    await self.context.close()
                self.context = None
                self.last_used = time.monotonic()
            except asyncio.CancelledError:
                await self._stop()
                raise
            except Exception as error:
                logger.warning("discarding browser after context cleanup type=%s", type(error).__name__)
                retire = True
            if retire or not self.connected():
                await self._stop()

    async def reap(self, idle_seconds):
        async with self._lock:
            if self.context is None and self.browser is not None and time.monotonic() - self.last_used >= idle_seconds:
                await self._stop()

    @asynccontextmanager
    async def background(self):
        """Bind this slot only to the maintenance task and its child tasks."""
        token = _background_slot.set(self)
        try:
            yield
        finally:
            _background_slot.reset(token)


@asynccontextmanager
async def isolated_context(payload):
    # Commands outside the long-lived dispatcher have no owner to reap a slot.
    shared = _background_slot.get()
    slot = shared or BrowserSlot()
    context = await slot.open(payload)
    try:
        yield context
    finally:
        await slot.release(retire=shared is None)
