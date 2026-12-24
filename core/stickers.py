"""Drive Douyin's first-party web composer for native dynamic stickers."""

from __future__ import annotations

import asyncio
import inspect
from uuid import uuid4
from dataclasses import dataclass

from core.message_rows import ROW_EVIDENCE
from core.web_chat import CHAT_EDITOR_SELECTOR

DOUYIN_SPARK_STICKER = "续火花"

# Generated class names have changed between Douyin web releases. Semantic
# attributes are preferred, with the known current class names as fallbacks.
STICKER_BUTTON_SELECTORS = (
    'button[aria-label*="表情"]',
    '[role="button"][aria-label*="表情"]',
    '[title*="表情"]',
    'button[aria-label*="emoji" i]',
    '[role="button"][aria-label*="emoji" i]',
    '[class*="messageMsgInputiconAction"]',
    '[class*="emoji"][role="button"]',
)
STICKER_PANEL_SELECTORS = (
    '.componentsemojiemojiPanel',
    '[class*="emojiPanel"]',
    '[class*="EmojiPanel"]',
    '[class*="stickerPanel"]',
    '[class*="StickerPanel"]',
)


class NativeStickerError(RuntimeError):
    """Base error with the send-boundary state attached."""

    def __init__(self, message: str, *, submitted: bool = False):
        super().__init__(message)
        self.submitted = submitted


class NativeStickerPreparationError(NativeStickerError):
    """The sticker was not ready; retrying is safe."""


class NativeStickerSubmissionError(NativeStickerError):
    """The item was selected, but delivery could not be confirmed."""

    def __init__(self, message: str):
        super().__init__(message, submitted=True)


@dataclass(frozen=True)
class NativeStickerSendResult:
    submitted: bool
    confirmed: bool
    reason: str = ""
    message_id: str | None = None


# DOM layout changes (including an opening/closing picker) are not receipts.
# Compare only outgoing media rows and never store fallback keys as platform IDs.
_STICKER_ROWS = r"""() => {
  const root = document.querySelector('#sub-app') || document.body;
  if (!root) return [];
  const evidence = (""" + ROW_EVIDENCE + r""");
  const ids = '[data-server-message-id],[data-message-id],[data-msg-id],[data-msgid]';
  const bubbles = '[data-client-message-id],[data-direction],[data-is-self],[data-owner],[data-self],[data-e2e*="msg" i],[data-testid*="message" i],[class*="outgoing" i],[class*="bubble" i],[class*="message" i],li[role="listitem"]';
  const media = '[data-sticker],[data-emoji],[data-message-type="sticker"],[class*="sticker" i],[data-sticker-name],[data-emoji-name],img,video,canvas';
  const skip = '[contenteditable="true"],textarea,[class*="chat-input-"],[class*="messageEditor"],[class*="emojiPanel" i],[class*="stickerPanel" i],[class*="avatar" i],[role="dialog"]';
  const seen = new Set(), result = [], unique = new Map();
  // A prepended historical sticker must not make an old anonymous tail look new.
  // Weak keys track DOM identity only for the lifetime of the current document.
  const anonymous = window.__sparkStickerNodes ||= {
    nodes: new WeakMap(), prefix: 'media:' + performance.timeOrigin + ':', next: 0
  };
  const nodeKey = node => {
    if (!anonymous.nodes.has(node)) anonymous.nodes.set(node, anonymous.prefix + (++anonymous.next));
    return anonymous.nodes.get(node);
  };
  for (const item of root.querySelectorAll(media)) {
    const node = item.closest(ids) || item.closest(bubbles);
    if (!node || !root.contains(node) || seen.has(node) || item.closest(skip) || !node.getClientRects().length) continue;
    if (item.closest('[data-message-type="image"],[data-message-type="video"],[data-message-type="text"]')) continue;
    // A full-width row is often centered; the actual bubble is aligned right.
    const row = evidence(node, root, item);
    if (!row) continue;
    const {id, client, failed, pending} = row;
    const sticker = item.closest('[data-sticker],[data-emoji],[data-message-type="sticker"],[class*="sticker" i]') ||
                    [item.alt, item.title, item.getAttribute('aria-label'), item.dataset.stickerName,
                     item.dataset.emojiName, node.getAttribute('aria-label')].some(label => label?.includes('续火花'));
    if (!id && !client && !sticker) continue;
    const key = id ? 'id:'+id : client ? 'local:'+client : nodeKey(node);
    seen.add(node);
    const previous = unique.get(key);
    if (previous) {
      // Conflicting renders must never promote a pending or failed bubble.
      previous.failed ||= failed;
      previous.pending ||= pending;
      previous.client ||= client;
      continue;
    }
    const entry = {key, id: id || null, client, failed, pending};
    if (id || client) unique.set(key, entry);
    result.push(entry);
  }
  return result;
}"""
_SNAPSHOT_SCRIPT = _STICKER_ROWS
_WAIT_SCRIPT = r"""({baseline, includePending=false, token='', diagnose=false}) => {
  if (!Array.isArray(baseline)) return false;
  const before = new Map();
  const clients = new Set(baseline.map(row => row.client).filter(Boolean));
  for (const entry of baseline) before.set(entry.key, (before.get(entry.key)||0)+1);
  const rows = (""" + _STICKER_ROWS + r""")();
  // Keep a single bounded correlation across polls on this page. A recycled
  // list is safe only if we saw this same new client row pending at the tail.
  let state = window.__sparkStickerPoll;
  if (!token || state?.token !== token) {
    state = {token, client:''};
    if (token) window.__sparkStickerPoll = state;
  }
  const added = [];
  let anchorSeen = !baseline.length;
  for (const entry of rows) {
    const count = before.get(entry.key) || 0;
    if (count || clients.has(entry.client)) {
      if (count) before.set(entry.key, count-1);
      anchorSeen = entry.key === baseline.at(-1)?.key ||
        Boolean(entry.client && entry.client === baseline.at(-1)?.client);
      added.length = 0;
      continue;
    }
    if (entry.failed && entry !== rows.at(-1)) continue;
    if (anchorSeen || (state.client && entry.client === state.client)) added.push(entry);
  }
  const entry = added.length === 1 ? added[0] : null;
  const reason = !rows.length ? 'no_outgoing_media' :
    added.length > 1 ? 'ambiguous_media' : !entry ? (anchorSeen ? 'no_new_media' : 'list_replaced') :
    entry.failed ? 'failed_row' : entry.pending ? 'pending_row' : 'new_outgoing_sticker';
  if (diagnose) return reason;
  if (!entry || entry.failed || rows.at(-1) !== entry) {
    if (added.length || anchorSeen) state.client = '';
    return false;
  }
  if (entry.pending && anchorSeen && entry.client) state.client = entry.client;
  if (entry.pending && !(includePending && entry.id)) return false;
  return {source:'dom', reason:'new_outgoing_sticker', messageId:entry.id, pending:entry.pending};
}"""


async def _first_visible(page, selectors):
    for selector in selectors:
        try:
            candidate = page.locator(selector).first
            if await candidate.count() and await candidate.is_visible():
                return candidate
        except Exception:
            continue
    raise NativeStickerPreparationError("未找到抖音表情按钮")


async def _wait_panel(page, name: str, timeout: int = 8_000):
    deadline = asyncio.get_running_loop().time() + timeout / 1000
    while asyncio.get_running_loop().time() < deadline:
        for selector in STICKER_PANEL_SELECTORS:
            try:
                panels = page.locator(selector)
                for index in range(await panels.count()):
                    panel = panels.nth(index)
                    if await panel.is_visible():
                        return panel
            except Exception:
                continue
        await page.wait_for_timeout(100)
    raise NativeStickerPreparationError(f"抖音表情面板未打开，无法选择“{name}”")


def _css_quote(value: str) -> str:
    return str(value).replace('\\', '\\\\').replace('"', '\\"')


async def _find_item(panel, name: str):
    escaped = _css_quote(name)
    selectors = (
        f'[aria-label="{escaped}"]', f'[title="{escaped}"]', f'[alt="{escaped}"]',
        f'[data-emoji-name="{escaped}"]', f'[data-sticker-name="{escaped}"]',
    )
    for selector in selectors:
        try:
            candidates = panel.locator(selector)
            for index in range(await candidates.count()):
                candidate = candidates.nth(index)
                if await candidate.is_visible():
                    return candidate
        except Exception:
            continue
    try:
        items = panel.locator('.emojiEmojiItememojiItem')
        for index in range(await items.count()):
            candidate = items.nth(index)
            if not await candidate.is_visible():
                continue
            description = candidate.locator('[class*="emojiItemDesc"], [class*="EmojiItemDesc"], [data-emoji-name]').first
            if await description.count() and (await description.inner_text()).strip() == name:
                return candidate
    except Exception:
        pass
    for role in ('img', 'button'):
        try:
            candidate = panel.get_by_role(role, name=name, exact=True)
            for index in range(await candidate.count()):
                item = candidate.nth(index)
                if await item.is_visible():
                    return item
        except Exception:
            continue
    try:
        candidate = panel.get_by_text(name, exact=True)
        for index in range(await candidate.count()):
            item = candidate.nth(index)
            if await item.is_visible():
                return item
    except Exception:
        pass
    return None


async def _editor_has_payload(page) -> bool:
    try:
        return bool(await page.evaluate("""(selector) => { const e = document.querySelector(selector); return Boolean(e && (String(e.innerHTML || '').trim() || String(e.innerText || e.textContent || '').trim() || e.querySelector('img,[data-emoji],[data-sticker]'))); }""", CHAT_EDITOR_SELECTOR))
    except Exception:
        return False


async def _confirm(page, baseline, timeout: int, token: str):
    if not isinstance(baseline, list):
        raise NativeStickerSubmissionError("发送前消息列表未能读取，暂时无法核实结果")
    try:
        handle = await page.wait_for_function(_WAIT_SCRIPT, arg={"baseline": baseline, "token": token}, polling=200, timeout=timeout)
        value = handle
        json_value = getattr(handle, 'json_value', None)
        if callable(json_value):
            value = json_value()
            if inspect.isawaitable(value):
                value = await value
        if isinstance(value, dict) and value.get('source') == 'dom':
            return value
    except Exception as error:
        raise NativeStickerSubmissionError("原生续火花已进入发送步骤，但页面未能确认是否送达") from error
    raise NativeStickerSubmissionError("原生续火花已进入发送步骤，但页面未返回有效确认")


async def send_douyin_sticker(page, sticker_name: str = DOUYIN_SPARK_STICKER, *, on_submitted=None, timeout: int = 45_000) -> NativeStickerSendResult:
    """Select the named native sticker and send it through the web composer."""
    name = str(sticker_name or '').strip()
    if not name:
        raise NativeStickerPreparationError("原生表情名称不能为空")
    button = await _first_visible(page, STICKER_BUTTON_SELECTORS)
    try:
        await button.click(force=True)
    except Exception as error:
        raise NativeStickerPreparationError("无法打开抖音表情面板") from error
    panel = await _wait_panel(page, name)
    item = await _find_item(panel, name)
    if item is None:
        raise NativeStickerPreparationError(f"在抖音表情面板中找不到“{name}”")
    # Some composer versions dispatch immediately on click. Verify actionability
    # without clicking, then commit the durable boundary before either action.
    try:
        await item.click(trial=True, timeout=2500)
        baseline = await page.evaluate(_SNAPSHOT_SCRIPT)
        if not isinstance(baseline, list):
            raise ValueError("invalid chat snapshot")
    except Exception as error:
        raise NativeStickerPreparationError("无法确认表情或聊天列表已就绪，尚未发送") from error
    if on_submitted is not None:
        try:
            result = on_submitted()
            if inspect.isawaitable(result):
                await result
        except Exception as error:
            raise NativeStickerPreparationError("发送前安全记录失败，本次未执行发送") from error
    try:
        await item.click(timeout=3000)
    except Exception as error:
        raise NativeStickerSubmissionError("表情点选结果不明，请先核对聊天记录，系统不会重发") from error
    try:
        await page.locator(CHAT_EDITOR_SELECTOR).first.press('Enter')
    except Exception as error:
        raise NativeStickerSubmissionError("原生续火花已进入发送步骤，但发送按键操作中断") from error
    try:
        await page.keyboard.press('Escape')
    except Exception:
        pass
    token = uuid4().hex
    try:
        evidence = await _confirm(page, baseline, timeout, token)
    except NativeStickerSubmissionError as error:
        # A late DOM update can arrive between Playwright's timeout and cleanup.
        # Preserve a unique pending ID for a read-only check, never retry the click.
        try:
            evidence = await asyncio.wait_for(
                page.evaluate(_WAIT_SCRIPT, {"baseline": baseline, "token": token, "includePending": True}),
                timeout=1,
            )
        except Exception:
            raise error
        if not isinstance(evidence, dict) or evidence.get("source") != "dom" or not evidence.get("messageId"):
            try:
                reason = await asyncio.wait_for(page.evaluate(
                    _WAIT_SCRIPT, {"baseline": baseline, "token": token, "diagnose": True}), 1)
                if reason in ("no_outgoing_media", "ambiguous_media", "no_new_media",
                              "list_replaced", "failed_row", "pending_row"):
                    error.observation = reason
            except Exception:
                pass
            raise error
    return NativeStickerSendResult(
        True, not evidence.get("pending"), str(evidence.get("reason") or "new_outgoing_sticker"),
        str(evidence.get("messageId") or "") or None,
    )
