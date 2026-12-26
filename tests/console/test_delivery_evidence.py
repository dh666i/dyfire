import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import async_playwright

from core.stickers import _SNAPSHOT_SCRIPT, _WAIT_SCRIPT, send_douyin_sticker
from spark_console.receipts import platform_message_id, message_present


@pytest.mark.parametrize("raw,expected", [
    ("data-message-id:2026", "2026"), ("data-server-message-id:one:two", "one:two"),
    ("data-msg-id:aa", "aa"), ("data-msgid:aa", "aa"), ("original", "original"),
    ("data-client-message-id:aa", None), ("data-other:aa", None), ("data-message-id:0", None),
    ("data-message-id:data-msg-id:17", None), ("", None), (" ", None), ("x"*161, None), (None, None),
])
def test_only_durable_ids(raw, expected):
    assert platform_message_id(raw) == expected


def test_sticker_timeout_preserves_pending_id_without_second_send():
    from tests.test_stickers import _Page
    page = _Page()
    page.evaluate = AsyncMock(side_effect=[{"installed":True}, {"source":"dom", "pending":True, "messageId":"record-1"}, None])
    page.wait_for_function = AsyncMock(side_effect=TimeoutError())
    checkpoint = AsyncMock()
    result = asyncio.run(send_douyin_sticker(page, on_submitted=checkpoint))
    assert result.submitted and not result.confirmed and result.message_id == "record-1"
    assert page.item.clicks == 1 and page.editor.pressed == ["Enter"]
    checkpoint.assert_awaited_once()


def test_real_chromium_receipts_match_rendered_rows_only():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).exists():
                pytest.skip("local Chromium unavailable")
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                await page.set_content('<main id="sub-app"><div class="outgoing" data-message-id="10"><img></div></main>')
                old = await page.evaluate(_SNAPSHOT_SCRIPT)
                assert await message_present(page, "data-message-id:10")
                await page.evaluate("""() => {
                  const root = document.querySelector("main");
                  root.style.paddingTop = "55px";
                  root.insertAdjacentHTML("afterbegin", '<div class="outgoing" data-message-id="9"><img></div>');
                  root.insertAdjacentHTML("beforeend", '<div class="incoming" data-message-id="11"><img></div><div class="outgoing" data-message-status="pending" data-message-id="12"><img class="avatar"></div><div class="outgoing failed" data-message-id="13"><img></div>');
                  root.insertAdjacentHTML("beforeend", '<div class="incoming" data-direction="incoming" data-message-id="20"><img></div><div class="outgoing emojiPanel"><img></div><div class="outgoing" data-status="failed" data-message-id="30"><img></div>');
                }""")
                assert not await page.evaluate(_WAIT_SCRIPT, {"baseline":old})
                for identifier in ("11", "12", "13"):
                    assert not await message_present(page, identifier)
                assert not await message_present(page, "20")
                assert not await message_present(page, "30")
                await page.evaluate("""() => document.querySelector("main").insertAdjacentHTML("beforeend",
                    '<div class="outgoing" data-status="sending" data-message-id="40"><img alt="续火花"></div>')""")
                assert not await page.evaluate(_WAIT_SCRIPT, {"baseline":old})
                pending = await page.evaluate(_WAIT_SCRIPT, {"baseline":old, "includePending":True})
                assert pending["messageId"] == "40" and pending["pending"]
                assert not await message_present(page, "40")
                await page.evaluate("""() => document.querySelector('[data-message-id="40"]').dataset.status = 'sent'""")
                assert (await page.evaluate(_WAIT_SCRIPT, {"baseline":old}))["messageId"] == "40"
                assert await message_present(page, "data-msg-id:40")
                from core.tasks import (_INSTALL_MESSAGE_CONFIRMATION_OBSERVER_SCRIPT,
                                        _WAIT_FOR_MESSAGE_CONFIRMATION_SCRIPT)
                await page.evaluate("""() => document.querySelector("main").insertAdjacentHTML("beforeend",
                    '<div class="outgoing" data-client-message-id="old" data-status="sending">test-message<img></div>')""")
                before = await page.evaluate(_SNAPSHOT_SCRIPT)
                await page.evaluate(_INSTALL_MESSAGE_CONFIRMATION_OBSERVER_SCRIPT,
                                    {"token": "fixture", "message": "test-message"})
                await page.evaluate("""() => {
                    const el = document.querySelector('[data-client-message-id="old"]');
                    el.dataset.serverMessageId = '45';
                    el.dataset.status = 'sent';
                }""")
                assert not await page.evaluate(_WAIT_SCRIPT, {"baseline": before})
                assert not await page.evaluate(_WAIT_FOR_MESSAGE_CONFIRMATION_SCRIPT, "fixture")
                await page.evaluate("""() => document.querySelector("main").insertAdjacentHTML("beforeend",
                    '<div class="outgoing" data-client-message-id="local" data-status="sending">test-message</div>')""")
                assert not await page.evaluate(_WAIT_FOR_MESSAGE_CONFIRMATION_SCRIPT, "fixture")
                await page.evaluate("""() => {
                    const el = document.querySelector('[data-client-message-id="local"]');
                    el.dataset.serverMessageId = '50';
                    el.dataset.status = 'failed';
                }""")
                assert not await page.evaluate(_WAIT_FOR_MESSAGE_CONFIRMATION_SCRIPT, "fixture")
                await page.evaluate("""() => document.querySelector('[data-client-message-id="local"]').dataset.status = 'sent'""")
                assert (await page.evaluate(_WAIT_FOR_MESSAGE_CONFIRMATION_SCRIPT, "fixture"))["messageId"] == "50"
            finally:
                await browser.close()
    asyncio.run(exercise())

def test_sticker_virtual_list_and_duplicate_nodes():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).exists():
                pytest.skip("local Chromium unavailable")
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                async def render(markup):
                    await page.evaluate("html => document.querySelector('main').innerHTML = html", markup)
                await page.set_content('<main id="sub-app"></main>')
                old = '<div class="outgoing" data-message-id="10"><img alt="续火花"></div>'
                new = '<div class="outgoing" data-message-id="11"><img alt="续火花"></div>'
                await render(old)
                args = {'baseline': await page.evaluate(_SNAPSHOT_SCRIPT)}
                for html in (old + old, new, new + old, old + new + new.replace('11','12'),
                             old + new.replace('outgoing','incoming'), old + new.replace('outgoing','outgoing failed') + new,
                             old + new.replace('outgoing','outgoing sending') + new,
                             old + new.replace('续火花','风景照片').replace('class=', 'data-message-type="image" class=')):
                    await render(html)
                    assert not await page.evaluate(_WAIT_SCRIPT, args), html
                for status in ('pending', 'failed'):
                    await render(old + new + new.replace('class=', f'data-status="{status}" class='))
                    assert not await message_present(page, '11')
                await render(old + new + new)
                assert (await page.evaluate(_WAIT_SCRIPT, args))['messageId']=='11'
                await render(old + '<div data-e2e="msg-item" class="outgoing"><img aria-label="续火花"></div>')
                assert (await page.evaluate(_WAIT_SCRIPT,args))['messageId'] is None
                await render(old + '<div data-message-id="12"><img style="float:right;width:24px;height:24px" alt="续火花"></div>')
                assert (await page.evaluate(_WAIT_SCRIPT,args))['messageId']=='12'
                assert await message_present(page, '12')
                anonymous = '<div class="outgoing"><img alt="续火花"></div>'
                await render(old + anonymous)
                snapshot = {'baseline': await page.evaluate(_SNAPSHOT_SCRIPT)}
                await page.evaluate('html => document.querySelector("main").insertAdjacentHTML("afterbegin",html)', anonymous)
                assert not await page.evaluate(_WAIT_SCRIPT, snapshot)
                await page.evaluate('html => document.querySelector("main").insertAdjacentHTML("beforeend",html)', anonymous)
                assert (await page.evaluate(_WAIT_SCRIPT, snapshot))['messageId'] is None
                await render(old + anonymous + anonymous)
                assert not await page.evaluate(_WAIT_SCRIPT, snapshot)
                await render(old)
                tracked = {'baseline': await page.evaluate(_SNAPSHOT_SCRIPT), 'token':'test'}
                row = '<div class="outgoing" data-client-message-id="a" data-status="sending"><img alt="续火花"></div>'
                await render(old+row)
                assert not await page.evaluate(_WAIT_SCRIPT,tracked)
                await render(row.replace('sending','sent').replace('class=', 'data-message-id="14" class='))
                assert (await page.evaluate(_WAIT_SCRIPT,tracked))['messageId']=='14'
            finally:
                await browser.close()
    asyncio.run(exercise())
