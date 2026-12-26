"""Offline composer fixtures. No user sessions, network access or real sends."""
import asyncio
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from core.stickers import NativeStickerSubmissionError, send_douyin_sticker


async def composer(page, on_click):
    await page.set_content("""
      <main id="sub-app">
        <section id="history"><div class="outgoing" data-message-id="old"><img alt="续火花"></div></section>
        <button aria-label="表情">选择</button>
        <div class="emojiPanel"><button title="续火花" id="pick">续火花</button></div>
        <div class="messageEditorimChatEditorContainer" contenteditable="true"></div>
      </main>
    """)
    await page.evaluate("""() => {
      const list = document.getElementById('history');
      const old = list.innerHTML;
      const row = (attrs, label='续火花') =>
        '<div class="outgoing" '+attrs+'><img alt="'+label+'"></div>';
      window.actions = [];
      document.addEventListener('keydown', e => {
        if (e.key === 'Enter') { e.preventDefault(); window.actions.push('enter'); }
      });
      document.getElementById('pick').onclick = () => {
        window.actions.push('pick');
        """ + on_click + """
      };
    }""")


@pytest.mark.parametrize('browser_name', ['chromium', 'webkit'])
def test_transient_receipt_during_rerender(browser_name):
    async def exercise():
        async with async_playwright() as pw:
            engine = getattr(pw, browser_name)
            if not Path(engine.executable_path).is_file():
                pytest.skip('local browser unavailable')
            browser = await engine.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                await composer(page, """list.innerHTML = list.lastElementChild.outerHTML + row('data-message-id="after-text"');""")
                await page.evaluate("""() => document.getElementById('history').insertAdjacentHTML('beforeend',
                    '<div class="outgoing" data-message-id="anchor" data-message-type="text">上条消息</div>')""")
                after_text = await send_douyin_sticker(page, timeout=900)
                assert after_text.confirmed and after_text.message_id == 'after-text'
                for scenario, expected_id, confirmed in [
                    ("""
                     list.insertAdjacentHTML('beforeend',row('data-client-message-id="a" data-status="sending"'));
                     queueMicrotask(() => list.innerHTML = row('data-client-message-id="a" data-server-message-id="42" data-status="sent"'));
                     """, '42', True),
                    ("""
                     list.insertAdjacentHTML('beforeend',row('data-message-id="43" data-status="pending"'));
                     queueMicrotask(() => list.innerHTML = row('data-message-id="43" data-status="sent"'));
                     """, '43', True),
                    ("""
                     list.insertAdjacentHTML('beforeend',row('data-client-message-id="a" data-status="pending"'));
                     queueMicrotask(() => {
                       const node=list.lastElementChild;
                       node.removeAttribute('data-client-message-id');
                       node.dataset.serverMessageId='in-place';
                       node.dataset.status='sent';
                     });
                     """, 'in-place', True),
                    ("""
                     list.insertAdjacentHTML('beforeend',row('data-message-id="44" data-status="pending"'));
                     queueMicrotask(() => list.innerHTML = '');
                     """, '44', False),
                    ("""
                     list.insertAdjacentHTML('beforeend',row('data-message-id="45" data-sticker-name="其他表情"', '其他表情') +
                         row('data-server-message-id="46"'));
                     """, '46', True),
                    ("""
                     list.insertAdjacentHTML('beforeend','<div data-direction="outgoing" data-msg-id="47"><span role="img" aria-label="续火花">★</span></div>');
                     """, '47', True),
                ]:
                    await composer(page, scenario)
                    async def checkpoint():
                        await page.evaluate("() => window.actions.push('checkpoint')")
                    result = await send_douyin_sticker(page, on_submitted=checkpoint, timeout=600)
                    assert result.confirmed is confirmed and result.message_id == expected_id
                    assert await page.evaluate('window.actions') == ['checkpoint','pick','enter']
                    assert await page.evaluate("!window.__sparkStickerWatch")
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_ambiguous_stale_and_failed_rows_never_confirm_or_queue():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                pytest.skip('local Chromium unavailable')
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                for scenario in [
                    """list.innerHTML = row('data-message-id="16"');""",
                    """list.innerHTML += '<div data-message-id="28" class="outgoing sticker"><img alt="其他表情"></div>';""",
                    """list.innerHTML += '<div data-message-id="29" class="outgoing"><img></div>';""",
                    """list.innerHTML += '<div data-message-id="30" data-message-type="text" class="outgoing">续火花</div>';""",
                    """list.innerHTML += row('data-message-id="17"') + row('data-message-id="18"');""",
                    """list.innerHTML += row('data-message-id="19" data-sticker-name="其他表情"', '其他表情');""",
                    """list.innerHTML += row('data-message-id="20" data-status="pending"');
                       queueMicrotask(() => list.innerHTML = row('data-message-id="20" data-status="failed"'));""",
                    """list.innerHTML += row('data-client-message-id="x" data-status="pending"');
                       queueMicrotask(() => list.innerHTML = row('data-message-id="21" data-client-message-id="y"'));""",
                    """list.innerHTML += row('data-message-id="22" data-status="pending"');
                       queueMicrotask(() => list.innerHTML = old + row('data-message-id="23"'));""",
                    """list.innerHTML = row('data-message-id="24"') + old;""",
                    """list.innerHTML += row('data-message-id="25"', '无关图片');""",
                    """list.innerHTML += row('data-message-id="26"');
                       document.getElementById('sub-app').dataset.chatId='changed';""",
                    """list.innerHTML += row('data-message-id="31" data-client-message-id="x" data-status="sending"');
                       queueMicrotask(() => list.innerHTML = row('data-message-id="32" data-client-message-id="x"'));""",
                    """list.innerHTML += row('data-message-id="33" data-client-message-id="x"') +
                                         row('data-message-id="33" data-client-message-id="y"');""",
                    """list.innerHTML += '<div class="outgoing sticker" data-message-id="34"><span data-sticker-name="其他表情"><img></span></div>';""",
                    """list.innerHTML += row('data-message-id="35" data-status="pending"');
                       queueMicrotask(() => list.innerHTML = row('data-message-id="35" data-sticker-name="其他表情"', '其他表情'));""",
                    """list.innerHTML += row('data-message-id="27"');
                       setTimeout(() => list.lastElementChild.dataset.status='failed', 15);""",
                ]:
                    await composer(page, scenario)
                    with pytest.raises(NativeStickerSubmissionError):
                        await send_douyin_sticker(page,timeout=300)
                    assert await page.evaluate('window.actions') == ['pick','enter']
                    assert await page.evaluate('!window.__sparkStickerWatch')
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_first_chat_requires_a_correlated_submission_before_confirmation():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                pytest.skip('local Chromium unavailable')
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                empty = "() => document.getElementById('history').replaceChildren()"
                await composer(page, """list.innerHTML = row('data-message-id="history"');""")
                await page.evaluate(empty)
                with pytest.raises(NativeStickerSubmissionError):
                    await send_douyin_sticker(page, timeout=450)
                assert await page.evaluate('window.actions') == ['pick', 'enter']
                await composer(page, """
                    list.innerHTML = row('data-client-message-id="first" data-status="pending"');
                    queueMicrotask(() => list.innerHTML =
                      row('data-client-message-id="first" data-server-message-id="first-id" data-status="sent"'));
                """)
                await page.evaluate(empty)
                result = await send_douyin_sticker(page, timeout=900)
                assert result.confirmed and result.message_id == 'first-id'
                assert await page.evaluate('window.actions') == ['pick', 'enter']
                assert await page.evaluate('!window.__sparkStickerWatch')
            finally:
                await browser.close()
    asyncio.run(exercise())
