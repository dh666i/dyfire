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
def test_sticker_identity_survives_unclassified_media_but_never_a_competing_send(browser_name):
    """Compare outcomes which previously produced identical multiple_ids diagnostics."""
    async def exercise():
        async with async_playwright() as pw:
            engine = getattr(pw, browser_name)
            if not Path(engine.executable_path).is_file():
                pytest.skip('local browser unavailable')
            browser = await engine.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                requests = []
                page.on('request', lambda _: requests.append(True))
                setup = """
                    const sent = row('data-server-message-id="receipt" data-client-message-id="local" data-status="sent"');
                    const sending = row('data-client-message-id="local" data-status="sending"');
                    const other = row('data-message-id="other" data-status="sent"');
                    const generic = n => Array.from({length:n}, (_,i) =>
                      row('data-message-id="media-'+i+'"','')).join('');
                    const later = html => setTimeout(() => { list.innerHTML=html; },40);
                """
                for scenario, peak in [
                    ('list.innerHTML=old+generic(1)+sent; later(old+sent)', 2),
                    ('list.innerHTML=old+generic(2)+sent', 3),
                    ('list.innerHTML=old+generic(3); later(old+generic(3)+sent)', 4),
                    ('list.innerHTML=old+generic(4)+sending; later(old+generic(4)+sent)', 5),
                    ('list.innerHTML=old+sent+generic(1); later(old+sent)', 2),
                ]:
                    await composer(page, setup + scenario)
                    await page.add_style_tag(content='#history img {width:48px;height:48px}')
                    async def checkpoint():
                        await page.evaluate("() => window.actions.push('checkpoint')")
                    result = await send_douyin_sticker(page, on_submitted=checkpoint, timeout=1600)
                    assert result.confirmed and result.message_id == 'receipt', scenario
                    assert result.diagnostics['sticker_peak'] == peak
                    assert result.diagnostics['sticker_exact'] == 1
                    assert result.diagnostics['sticker_states'][-1] == 'stable'
                    assert await page.evaluate('window.actions') == ['checkpoint', 'pick', 'enter']
                    assert await page.evaluate('!window.__sparkStickerWatch')
                for scenario, exact in [
                    ('list.innerHTML=old+generic(2)', 0),
                    ('list.innerHTML=old+sent+other; later(old+sent)', 2),
                    ('list.innerHTML=old+generic(1)+sent; later(old+other+sent)', 2),
                    ('list.innerHTML=old+generic(1)+sent; later(old+other)', 1),
                    ('list.innerHTML=old+sent+generic(2)', 1),
                    ('list.innerHTML=old+generic(1)+sent.replace(\'data-status="sent"\',\'\')', 1),
                    ('list.innerHTML=old+generic(1)+sent.replace("sent","failed")', 1),
                    ('list.innerHTML=old+generic(1)+sent.replace("sent","sending")', 1),
                    ('list.innerHTML=old+generic(1)+sending; later(old+sent.replace("local","wrong"))', 1),
                    ('list.innerHTML=old+generic(1)+sent; later(old+sent.replace("sent","failed"))', 1),
                    ('list.innerHTML=old+generic(1)+sent; later(old+sent.replace("receipt","other"))', 1),
                ]:
                    await composer(page, setup + scenario)
                    await page.add_style_tag(content='#history img {width:48px;height:48px}')
                    with pytest.raises(NativeStickerSubmissionError) as caught:
                        await send_douyin_sticker(page, timeout=520)
                    facts = caught.value.diagnostics
                    assert facts['sticker_exact'] == exact, (scenario, facts)
                    if exact == 2:
                        assert facts['sticker_conflict'] == 'multiple_ids'
                    if exact == 0:
                        assert facts.get('sticker_conflict') is None
                    assert 'receipt' not in str(facts) and 'local' not in str(facts)
                    assert await page.evaluate('window.actions') == ['pick', 'enter']
                    assert await page.evaluate('!window.__sparkStickerWatch')
                assert not requests
            finally:
                await browser.close()
    asyncio.run(exercise())


@pytest.mark.parametrize('browser_name', ['chromium', 'webkit'])
def test_named_images_and_pending_stickers_in_replaced_lists(browser_name):
    async def exercise():
        async with async_playwright() as pw:
            engine = getattr(pw, browser_name)
            if not Path(engine.executable_path).is_file():
                pytest.skip('local browser unavailable')
            browser = await engine.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                for scenario, expected in [
                    ("""list.innerHTML += row('data-message-type="image" data-message-id="wrapped"');""",
                     'wrapped'),
                    ("""list.innerHTML += '<div data-is-self="true" data-message-type="image" data-msg-id="named">' +
                       '<span data-emoji-name="续火花"><img alt="表情"></span></div>';""", 'named'),
                    ("""list.innerHTML = row('data-client-message-id="local" data-status="sending"');
                       queueMicrotask(() => list.innerHTML =
                         row('data-client-message-id="local" data-message-id="server" data-status="sent"'));""",
                     'server'),
                    ("""list.innerHTML = row('data-message-id="same" data-status="pending"');
                       queueMicrotask(() => list.lastElementChild.dataset.status = 'sent');""", 'same'),
                    ("""list.innerHTML = row('data-message-type="image" data-client-message-id="local" data-status="sending"');
                       queueMicrotask(() => list.innerHTML = row('data-message-type="image" data-client-message-id="local" ' +
                         'data-server-message-id="wrapped-ack" data-send-status="sent"'));""", 'wrapped-ack'),
                ]:
                    await composer(page, scenario)
                    async def checkpoint():
                        await page.evaluate("() => window.actions.push('checkpoint')")
                    result = await send_douyin_sticker(page, on_submitted=checkpoint, timeout=1000)
                    assert result.confirmed and result.message_id == expected
                    assert result.diagnostics['sticker_states'][-1] == 'stable'
                    assert await page.evaluate('window.actions') == ['checkpoint', 'pick', 'enter']
                    assert await page.evaluate('!window.__sparkStickerWatch')
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_replaced_and_image_rows_require_unambiguous_evidence():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                pytest.skip('local Chromium unavailable')
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                helpers = """
                    const image = (attrs, label) => row('data-message-type="image" ' + attrs, label);
                    const sending = row('data-client-message-id="client" data-status="sending"');
                    const sent = row('data-client-message-id="client" data-server-message-id="ack" data-status="sent"');
                """
                for scenario in [
                    """list.innerHTML += image('data-message-id="photo"', '续火花照片');""",
                    """list.innerHTML += image('data-message-id="picture" data-sticker-name="其他"', '续火花');""",
                    """list.innerHTML += image('data-message-id="bad" data-emoji-name="续火花"', '其他表情');""",
                    """list.innerHTML += image('data-message-id="00"');""",
                    """list.innerHTML += image('data-status="sent"');""",
                    """list.innerHTML += image('data-message-id="incoming"').replace('outgoing', 'incoming');""",
                    """list.innerHTML += image('data-message-id="other-chat" data-chat-id="another"');""",
                    """list.innerHTML += image('data-message-id="failed" data-status="failed"');""",
                    """list.innerHTML += image('data-message-id="cancel" data-status="cancelled"');""",
                    """list.innerHTML += image('data-message-id="hidden"').replace('<img', '<img hidden');""",
                    """list.innerHTML += image('data-message-id="history"');""",
                    """list.innerHTML += image('data-message-id="dubious"').replace('<img', '<img aria-label="其他"');""",
                    """list.innerHTML += row('data-message-type="video" data-message-id="preview"');""",
                    """list.innerHTML += row('data-message-type="text" data-message-id="text"');""",
                    """list.innerHTML += image('data-message-id="a"') + image('data-message-id="b"');""",
                    """list.innerHTML = sent;""",
                    """list.innerHTML = sending; queueMicrotask(() => list.innerHTML = sent.replace('client"','other"'));""",
                    """list.innerHTML = sending; queueMicrotask(() => list.innerHTML = sent.replace('sent','failed'));""",
                    """list.innerHTML = sending; queueMicrotask(() => list.innerHTML = sent.replace('data-status="sent"', ''));""",
                    """list.innerHTML = sending; queueMicrotask(() => list.innerHTML = sent.replace('续火花','其他表情'));""",
                    """list.innerHTML = sending; queueMicrotask(() => list.innerHTML = sent + row('data-message-id="b"'));""",
                    """list.innerHTML = row('data-message-id="pending" data-status="sending"');""",
                    """list.innerHTML = row('data-message-id="gone" data-status="sending"');
                       queueMicrotask(() => list.replaceChildren());""",
                    """list.innerHTML = sending; queueMicrotask(() => {
                       list.innerHTML = sent; document.getElementById('sub-app').dataset.chatId = 'another';
                    });""",
                ]:
                    await composer(page, helpers + scenario)
                    await page.evaluate("""() => {
                        document.getElementById('sub-app').dataset.chatId = 'current';
                        document.getElementById('history').insertAdjacentHTML('beforeend',
                          '<div class="outgoing" data-message-id="history"></div>');
                    }""")
                    with pytest.raises(NativeStickerSubmissionError):
                        await send_douyin_sticker(page, timeout=340)
                    assert await page.evaluate('window.actions') == ['pick', 'enter']
                    assert await page.evaluate('!window.__sparkStickerWatch')
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_filtered_media_reports_only_structural_evidence():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                pytest.skip('local Chromium unavailable')
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                for scenario, raw, reason in [
                    ("list.style.paddingTop = '120px';", 0, 'unchanged'),
                    ("""list.innerHTML = row('data-message-id="private"');""", 1, 'anchor_missing'),
                    ("""list.innerHTML = row('');""", 1, 'anchor_no_id'),
                    ("""list.insertAdjacentHTML('beforeend',row('data-message-type="image"'));""", 1, 'image_no_id'),
                    ("""list.insertAdjacentHTML('beforeend',
                        row('data-message-type="image" data-message-id="private"', 'private photo'));""", 1, 'image'),
                    ("""list.insertAdjacentHTML('beforeend',
                        row('data-message-id="private"').replace('outgoing','incoming'));""", 1, 'direction'),
                ]:
                    await composer(page, scenario)
                    with pytest.raises(NativeStickerSubmissionError) as caught:
                        await send_douyin_sticker(page, timeout=320)
                    facts = caught.value.diagnostics
                    assert facts['sticker_peak'] == 0
                    assert facts['sticker_raw'] == raw
                    assert facts['sticker_filter'] == reason
                    assert 'private' not in str(facts)
                    assert await page.evaluate('window.actions') == ['pick', 'enter']
            finally:
                await browser.close()
    asyncio.run(exercise())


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


@pytest.mark.parametrize('browser_name', ['chromium', 'webkit'])
def test_same_message_overlap_requires_a_stable_single_receipt(browser_name):
    """One click, two renders, one correlated receipt after the placeholder leaves."""
    async def exercise():
        async with async_playwright() as pw:
            engine = getattr(pw, browser_name)
            if not Path(engine.executable_path).is_file():
                pytest.skip('local browser unavailable')
            browser = await engine.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                for first, during, last in [
                    ("", "local + sent", "old + sent"),
                    ("old + local", "sent + local", "sent"),
                    ("old + local", "local + sent", "old + final"),
                ]:
                    await composer(page, """
                        const local = row('data-client-message-id="local-a" data-status="sending"');
                        const sent = row('data-client-message-id="local-a" data-server-message-id="platform-a" data-status="sent"');
                        const final = row('data-server-message-id="platform-a" data-status="sent"');
                        """ + (f"list.innerHTML={first};" if first else "") + """
                        queueMicrotask(() => {
                            list.innerHTML = old + """ + during + """;
                            setTimeout(() => {
                                list.innerHTML = """ + last + """;
                                window.settledAt = performance.now();
                            }, 90);
                        });
                    """)
                    async def checkpoint():
                        await page.evaluate("() => window.actions.push('checkpoint')")
                    result = await send_douyin_sticker(page, on_submitted=checkpoint, timeout=1300)
                    assert result.confirmed and result.message_id == 'platform-a'
                    assert await page.evaluate('performance.now() - window.settledAt') >= 95
                    assert await page.evaluate('window.actions') == ['checkpoint', 'pick', 'enter']
                    assert await page.evaluate('!window.__sparkStickerWatch')
                    assert result.diagnostics['sticker_peak'] == 2
                    assert result.diagnostics['sticker_last'] == 1
                    assert 'overlap' in result.diagnostics['sticker_states']
                    assert result.diagnostics['sticker_states'][-1] == 'stable'
                    assert 'platform-a' not in str(result.diagnostics)
                    assert 'local-a' not in str(result.diagnostics)
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_unresolved_or_contradictory_overlap_never_returns_a_receipt():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                pytest.skip('local Chromium unavailable')
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                for pair, settled, reason in [
                    ('local + sent', None, 'same_client'),
                    ('local + sent', 'local', 'same_client'),
                    ('local + sent', "''", 'same_client'),
                    ('local + sent', 'other', 'id_changed'),
                    ('local + sent', 'failed', 'failed_row'),
                    ('local + sent', 'unrelated', 'client_changed'),
                    ('local + sent', 'plain', 'same_client'),
                    ('local + sent', 'stillPending', 'same_client'),
                    ('local + sent', 'sent + sent', 'same_client'),
                    ('local + sent', 'foreign', 'content_changed'),
                    ('sent + other', 'sent', 'multiple_ids'),
                    ('local + unrelated', 'unrelated', 'multiple_clients'),
                    ('local + failed', 'sent', 'failed_row'),
                    ('bad + sent', 'sent', 'failed_row'),
                    ('local + sent + other', 'sent', 'multiple_ids'),
                    ('invalidLocal + invalidSent', 'invalidSent', 'unlinked'),
                    ('local + invalidRemote', 'invalidRemote', 'unlinked'),
                ]:
                    await composer(page, """
                        const local = row('data-client-message-id="local-a" data-status="sending"');
                        const sent = row('data-client-message-id="local-a" data-server-message-id="platform-a" data-status="sent"');
                        const other = sent.replace('platform-a','platform-b');
                        const unrelated = sent.replace('local-a','local-b');
                        const failed = sent.replace('sent','failed');
                        const plain = sent.replace('续火花','');
                        const stillPending = sent.replace('sent','sending');
                        const bad = local.replace('sending','failed');
                        const foreign = sent.replace('续火花','其他表情');
                        const invalidLocal = local.replace('local-a','0');
                        const invalidSent = sent.replace('local-a','0');
                        const invalidRemote = sent.replace('platform-a','00');
                        list.innerHTML = old + """ + pair + ";" + (
                            f"setTimeout(() => list.innerHTML = old + {settled}, 60);" if settled else ""
                        ))
                    with pytest.raises(NativeStickerSubmissionError) as caught:
                        await send_douyin_sticker(page, timeout=370)
                    assert caught.value.submitted
                    assert caught.value.diagnostics['sticker_conflict'] == reason, pair
                    assert caught.value.diagnostics['sticker_peak'] >= 2, pair
                    assert await page.evaluate('window.actions') == ['pick', 'enter']
                    assert await page.evaluate('!window.__sparkStickerWatch')
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_recycled_list_does_not_hide_a_competing_tail_or_reset_the_watch():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                pytest.skip('local Chromium unavailable')
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page(offline=True)
                setup = """
                    const local = row('data-client-message-id="local-a" data-status="sending"');
                    const sent = row('data-client-message-id="local-a" data-server-message-id="platform-a"');
                    const other = row('data-client-message-id="local-b" data-server-message-id="platform-b"');
                    list.innerHTML = old + local + sent;
                """
                for redraw in [
                    'other + sent',
                    'sent + other',
                    "sent.replace('local-a','local-b') + sent",
                ]:
                    await composer(page, setup + """
                        queueMicrotask(() => list.innerHTML = """ + redraw + """);
                        setTimeout(() => list.innerHTML = sent, 75);
                    """)
                    with pytest.raises(NativeStickerSubmissionError) as caught:
                        await send_douyin_sticker(page, timeout=400)
                    assert caught.value.diagnostics['sticker_conflict'] in ('multiple_ids', 'multiple_clients')
                    assert caught.value.observation == 'ambiguous_media'
                    assert caught.value.diagnostics['sticker_last'] == 2
                    assert await page.evaluate('window.actions') == ['pick', 'enter']
                await composer(page, setup + """
                    queueMicrotask(() => list.replaceChildren());
                    setTimeout(() => list.innerHTML = sent + local, 20);
                    setTimeout(() => list.innerHTML = sent, 85);
                """)
                result = await send_douyin_sticker(page, timeout=1200)
                assert result.confirmed and result.message_id == 'platform-a'
                assert await page.evaluate('window.actions') == ['pick', 'enter']
            finally:
                await browser.close()
    asyncio.run(exercise())


@pytest.mark.parametrize('browser_name', ['chromium', 'webkit'])
def test_wrapped_alt_and_conflicting_sticker_evidence(browser_name):
    async def exercise():
        async with async_playwright() as pw:
            engine = getattr(pw, browser_name)
            if not Path(engine.executable_path).is_file():
                pytest.skip('local browser unavailable')
            browser = await engine.launch()
            try:
                page = await browser.new_page(offline=True)
                wrapped = ('<div class="outgoing" data-message-id="platform" data-status="sent">'
                           '<span title="续火花"><img alt="动态图"></span></div>')
                for markup, expected in [
                    (wrapped, True),
                    (wrapped.replace('title', 'aria-label').replace('续火花', '[续火花]'), True),
                    (wrapped.replace('动态图', '[表情]'), True),
                    (wrapped.replace('动态图', '风景照片'), False),
                    (wrapped.replace('续火花', '其他'), False),
                    (wrapped.replace('sent', 'failed'), False),
                    (wrapped.replace('sent', 'pending'), False),
                    (wrapped.replace('sent', ''), False),
                    (wrapped.replace('outgoing', 'incoming'), False),
                    (wrapped.replace('platform', 'old'), False),
                    (wrapped.replace('data-message-id="platform"', ''), False),
                ]:
                    await composer(page, "list.insertAdjacentHTML('beforeend', '" + markup + "');")
                    if expected:
                        result = await send_douyin_sticker(page, timeout=900)
                        assert result.confirmed and result.message_id == 'platform'
                        assert result.diagnostics['sticker_stats']['wrapper'] == 1
                    else:
                        with pytest.raises(NativeStickerSubmissionError):
                            await send_douyin_sticker(page, timeout=320)
                    assert await page.evaluate('window.actions') == ['pick', 'enter']
                await composer(page, "list.innerHTML = '" + wrapped + "';")
                with pytest.raises(NativeStickerSubmissionError):
                    await send_douyin_sticker(page, timeout=320)
                await composer(page, """
                    list.insertAdjacentHTML('beforeend', row('data-message-id="receipt"', '照片')+
                      row('data-message-id="peer"', '动态图').replace('outgoing','incoming'));
                """)
                with pytest.raises(NativeStickerSubmissionError) as error:
                    await send_douyin_sticker(page, timeout=320)
                counts = error.value.diagnostics['sticker_stats']
                assert counts['not_sticker'] == counts['direction'] == counts['self'] == 1
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_platform_receipt_only_after_checkpoint_and_in_matching_chat():
    """All URLs intercepted in an offline browser. No external requests."""
    from core.sticker_ack import StickerAckMonitor

    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                pytest.skip('local Chromium unavailable')
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page(offline=True, service_workers='block')
                calls = []

                async def mock(route):
                    calls.append(route.request.method)
                    await route.fulfill(status=200, headers={'Access-Control-Allow-Origin': '*'},
                        json={'status': 'ok', 'client_msg_id': 'local', 'server_msg_id': 'server'})

                await page.route('**/*', mock)
                for thread, data, extra, expected in [
                    ('one', 'sticker_name:"续火花"', '', True),
                    ('one', 'sticker_name:"续火花"', 'list.innerHTML="";', True),
                    ('other', 'sticker_name:"续火花"', '', False),
                    ('one', 'text:"续火花"', '', False),
                    ('one', 'sticker_name:"其他"', '', False),
                    ('one', 'type:"sticker"', '', False),
                    ('one', 'type:"sticker"', """list.innerHTML += row('data-client-message-id="local"');""", True),
                    ('one', 'sticker_name:"续火花"', """list.innerHTML += row('data-message-id="server" data-status="failed"');""", False),
                    ('one', 'sticker_name:"续火花"', """list.innerHTML += row('data-message-id="different"');""", False),
                    ('one', 'sticker_name:"续火花"', """list.innerHTML += row('data-message-id="server"', '其他');""", False),
                    ('one', 'sticker_name:"续火花"', """document.querySelector('#sub-app').dataset.chatId='other';""", False),
                ]:
                    calls.clear()
                    await composer(page, """
                        fetch('https://imapi.douyin.com/v1/message/send', {
                          method:'POST', body:JSON.stringify({client_msg_id:'local',chat_id:'one',"""
                        + data + "})});" + extra)
                    await page.locator('#sub-app').evaluate('(el, id)=>el.dataset.chatId=id', thread)
                    monitor = StickerAckMonitor('续火花')
                    async def checkpoint():
                        assert not calls and monitor.status == 'unavailable'
                        await page.evaluate("() => window.actions.push('checkpoint')")
                    try:
                        if expected:
                            result = await send_douyin_sticker(page, network_monitor=monitor,
                                                              on_submitted=checkpoint, timeout=1100)
                            assert result.confirmed and result.message_id == 'server'
                            assert result.source == 'sticker_ack'
                            assert result.diagnostics['sticker_ack'] == 'confirmed'
                        else:
                            with pytest.raises(NativeStickerSubmissionError):
                                await send_douyin_sticker(page, network_monitor=monitor,
                                                          on_submitted=checkpoint, timeout=450)
                        assert await page.evaluate('window.actions') == ['checkpoint', 'pick', 'enter']
                        assert calls == ['POST']
                    finally:
                        monitor.detach()
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_picker_artwork_is_page_local_and_requires_an_explicit_sent_row():
    async def exercise():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                pytest.skip('local Chromium unavailable')
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page(offline=True)
                await page.route('**/*', lambda route: route.fulfill(
                    content_type='image/svg+xml',
                    body='<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48"/>'))
                for status, duplicate, ok in [('sent', False, True), ('sent', True, False),
                                               ('', False, False), ('failed', False, False)]:
                    await composer(page, """
                        const pic = document.querySelector('#pick img').cloneNode();
                        const bubble = document.createElement('div');
                        bubble.className='outgoing';
                        bubble.dataset.messageId='platform';
                        bubble.dataset.status='""" + status + """';
                        bubble.appendChild(pic); list.appendChild(bubble);
                    """)
                    await page.evaluate("""async duplicate => {
                        const pic = new Image();
                        pic.alt = '动态图'; pic.src = 'https://fixture.invalid/private-icon.svg';
                        document.querySelector('#pick').appendChild(pic);
                        if (duplicate) document.querySelector('.emojiPanel').appendChild(pic.cloneNode());
                        await pic.decode();
                    }""", duplicate)
                    if ok:
                        result = await send_douyin_sticker(page, timeout=1100)
                        assert result.confirmed and result.diagnostics['sticker_stats']['asset'] == 1
                        assert 'private' not in str(result.diagnostics)
                    else:
                        with pytest.raises(NativeStickerSubmissionError):
                            await send_douyin_sticker(page, timeout=360)
            finally:
                await browser.close()
    asyncio.run(exercise())
