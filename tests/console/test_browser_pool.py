import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from playwright.async_api import async_playwright

from spark_console.browser_pool import BrowserSlot, isolated_context
from spark_console.credentials import CredentialPayload
from spark_console.executor import DouyinExecutor


def payload():
    return CredentialPayload.parse(
        b'[{"name":"test","value":"fixture","domain":".example.invalid","path":"/"}]', 1)


def test_chromium_process_reuse_isolates_contexts_after_rotation_and_crash():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).exists():
                pytest.skip("local Chromium unavailable")
        slot = BrowserSlot()
        try:
            async with slot.background():
                async with isolated_context(payload()) as first:
                    initial = slot.browser
                    await first.set_offline(True)
                    await first.route("**/*", lambda route: route.fulfill(body="<main>fixture</main>", content_type="text/html"))
                    page = await first.new_page()
                    await page.goto("https://example.invalid/")
                    await page.evaluate("localStorage.setItem('test','one')")
                    await first.add_cookies([dict(name="first", value="fake", url="https://example.invalid/")])
                    with pytest.raises(RuntimeError, match="occupied"):
                        await slot.open(payload())
                assert page.is_closed()
                async with isolated_context(payload()) as second:
                    assert slot.browser is initial and second is not first
                    assert {cookie["name"] for cookie in await second.cookies()} == {"test"}
                    assert (await second.storage_state())["origins"] == []
                    await slot.reap(0)
                    assert initial.is_connected()
                    await initial.close()
                async with isolated_context(payload()):
                    assert slot.browser is not initial and slot.connected()
                await slot.reap(0)
                assert slot.browser is None
        finally:
            await slot.release(retire=True)
    asyncio.run(exercise())


def test_sender_rotates_on_account_change_and_credential_change():
    from core.web_chat import TargetNotFoundError
    from tests.console.test_credentials import _FakeBrowser, _FakePlaywrightManager, _FakeContext

    async def exercise():
        executor = DouyinExecutor()
        browser = _FakeBrowser()
        contexts = [_FakeContext() for _ in range(3)]
        for ctx in contexts:
            ctx.close = AsyncMock()
        browser.new_context = AsyncMock(side_effect=contexts)
        factory = Mock(return_value=_FakePlaywrightManager(browser))
        try:
            with patch("playwright.async_api.async_playwright", factory), patch(
                "spark_console.executor.require_session", AsyncMock()
            ), patch("spark_console.executor.select_web_chat_target", AsyncMock(side_effect=TargetNotFoundError("fixture"))):
                for account, marker in (("a", "x"), ("b", "x"), ("b", "y")):
                    raw = b'[{"name":"test","value":"' + marker.encode() + b'","domain":".example.invalid","path":"/"}]'
                    result = await executor.execute(raw, "fixture", "unused", session_key=account)
                    assert result.error_code == "target_not_found"
            factory.assert_called_once()
            assert browser.new_context.await_count == 3
            assert browser.close_count == 0
        finally:
            await executor.close_session()
        for ctx in contexts:
            ctx.close.assert_awaited_once()
        assert browser.close_count == 1
    asyncio.run(exercise())


def test_failed_cleanup_discards_entire_slot():
    async def exercise():
        slot = BrowserSlot()
        slot.browser = browser = AsyncMock()
        slot.context = AsyncMock()
        slot.context.close.side_effect = RuntimeError("fixture")
        await slot.release()
        assert slot.browser is None and slot.context is None
        browser.close.assert_awaited_once()
    asyncio.run(exercise())


def test_cancel_during_startup_releases_driver_and_unlocks_slot():
    async def exercise():
        slot = BrowserSlot()
        manager = AsyncMock()
        started = asyncio.Event()

        async def starting():
            started.set()
            await asyncio.Event().wait()

        manager.__aenter__.side_effect = starting
        with patch("playwright.async_api.async_playwright", return_value=manager):
            task = asyncio.create_task(slot.open(payload()))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        manager.__aexit__.assert_awaited_once()
        assert slot.browser is slot.manager is slot.context is None
        await asyncio.wait_for(slot.release(retire=True), 1)

    asyncio.run(exercise())
