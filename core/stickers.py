"""Drive Douyin's first-party web composer for native dynamic stickers."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from uuid import uuid4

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
        self.observation: str | None = None
        self.diagnostics: dict = {}


@dataclass(frozen=True)
class NativeStickerSendResult:
    submitted: bool
    confirmed: bool
    reason: str = ""
    message_id: str | None = None
    diagnostics: dict = field(default_factory=dict, repr=False, compare=False)
    source: str = "native_sticker"


# DOM layout changes (including an opening/closing picker) are not receipts.
# Compare only outgoing media rows and never store fallback keys as platform IDs.
_USABLE_ID = r"""id => typeof id === 'string' && /^[A-Za-z0-9:_-]{1,160}$/.test(id) &&
  !/^(0+$|undefined$|null$|data-)/i.test(id)"""
_STICKER_ROWS = r"""(name = '续火花', watch = null) => {
  const root = document.querySelector('#sub-app') || document.body;
  if (!root) return [];
  const evidence = (""" + ROW_EVIDENCE + r""");
  const usable = (""" + _USABLE_ID + r""");
  const ids = '[data-server-message-id],[data-message-id],[data-msg-id],[data-msgid]';
  const bubbles = '[data-client-message-id],[data-direction],[data-is-self],[data-owner],[data-self],[data-e2e*="msg" i],[data-testid*="message" i],[class*="outgoing" i],[class*="bubble" i],[class*="message" i],li[role="listitem"]';
  const media = '[data-sticker],[data-emoji],[data-message-type="sticker"],[class*="sticker" i],[data-sticker-name],[data-emoji-name],[role="img"][aria-label],img,video,canvas';
  const skip = '[contenteditable="true"],textarea,[class*="chat-input-"],[class*="messageEditor"],[class*="emojiPanel" i],[class*="stickerPanel" i],[class*="avatar" i],[role="dialog"]';
  const seen = new Set(), result = [], unique = new Map();
  let raw = 0, filtered = '';
  // Count peaks per scan, not polling iterations. Persist no label, ID or URL.
  const counts = {};
  const count = key => { counts[key] = Math.min(99, (counts[key] || 0) + 1); };
  const reject = reason => { filtered = reason; count(reason); };
  // A prepended historical sticker must not make an old anonymous tail look new.
  // Weak keys track DOM identity only for the lifetime of the current document.
  const anonymous = window.__sparkStickerNodes ||= {
    nodes: new WeakMap(), prefix: 'media:' + performance.timeOrigin + ':', next: 0
  };
  const nodeKey = node => {
    if (!anonymous.nodes.has(node)) anonymous.nodes.set(node, anonymous.prefix + (++anonymous.next));
    return anonymous.nodes.get(node);
  };
  // An identifiable outgoing text row can anchor the tail when older
  // media scrolls out of the virtual list. It can never be a receipt.
  for (const item of root.querySelectorAll(media + ',' + ids + ',[data-client-message-id]')) {
    // Reserve even a partially loaded history row. Loading its picture or
    // adding an accessible name after the click cannot turn it into a send.
    if (watch && !watch.active) {
      for (const attr of ['serverMessageId','messageId','msgId','msgid','clientMessageId']) {
        const value = item.dataset[attr]?.trim();
        if (value) watch.before.add((attr === 'clientMessageId' ? 'local:' : 'id:') + value);
      }
    }
    if (item.closest(skip)) continue;
    const text = !item.matches(media);
    if (!text && watch && !watch.active) watch.media.add(item);
    const fresh = !text && watch?.active && !watch.media.has(item);
    if (fresh) raw++;
    const node = item.closest(ids) || item.closest(bubbles);
    if (!node || !root.contains(node) || !node.getClientRects().length) {
      if (fresh) reject('no_row');
      continue;
    }
    if (seen.has(node)) continue;
    if (text && (item.dataset.messageType !== 'text' || item.querySelector(media))) continue;
    const picture = item.matches('img,[role="img"]') ? item : item.querySelector('img[alt],[role="img"][aria-label]');
    const body = picture || item;
    if (!text && body.closest('[data-message-type="video"],[data-message-type="text"]')) {
      if (fresh) reject('other_type');
      continue;
    }
    if (!text && (body.closest('[hidden],[aria-hidden="true"]') || !body.getClientRects().length)) {
      if (fresh) reject('hidden');
      continue;
    }
    if (watch?.thread) {
      const owner = item.closest('[data-conversation-id],[data-chat-id]');
      const thread = owner?.dataset.conversationId || owner?.dataset.chatId;
      if (thread && thread !== watch.thread) {
        if (fresh) reject('other_chat');
        continue;
      }
    }
    const row = evidence(node, root, item);
    if (!row) {
      if (fresh) reject('direction');
      continue;
    }
    const {id, client, failed, pending} = row;
    const named = item.closest('[data-sticker-name],[data-emoji-name]') ||
                  item.querySelector('[data-sticker-name],[data-emoji-name]');
    const declared = named?.dataset.stickerName || named?.dataset.emojiName;
    const label = picture?.alt || picture?.getAttribute('aria-label') || '';
    const generic = value => ['表情','表情包','贴纸'].includes(value);
    const neutral = value => generic(value) || ['动态图','[表情]','[动画表情]'].includes(value);
    const target = value => value === name || value === '[' + name + ']';
    const direct = [named?.dataset.stickerName, named?.dataset.emojiName, picture?.alt,
                    picture?.getAttribute('aria-label')].filter(Boolean).map(value => value.trim());
    const wrappers = [];
    // Only the path from this picture to its own message can name it.
    if (!text) for (let p = body; p && node.contains(p); p = p.parentElement) {
      for (const value of [p.title, p.getAttribute('aria-label')]) {
        if (value?.trim()) wrappers.push(value.trim());
      }
      if (p === node) break;
    }
    const labels = [...direct, ...wrappers];
    const asset = !text && Boolean(watch?.asset && picture?.complete && picture.naturalWidth &&
      picture.currentSrc === watch.asset);
    const exact = !text && (asset || labels.some(target)) && labels.every(v => target(v) || neutral(v));
    const enriched = exact && !(direct.includes(name) && direct.every(v => v === name || generic(v)));
    const mismatch = !text && labels.some(v => !target(v) && !neutral(v));
    if (fresh) {
      if (asset) count('asset');
      if (row.self) count('self');
      if (usable(id)) count('server');
      if (usable(client)) count('client');
      if (row.sent) count('sent');
      if (row.sending) count('sending');
      if (row.failed) count('failed');
      if (wrappers.some(target)) count('wrapper');
      if (direct.some(target)) count('label');
      if (direct.some(neutral)) count('generic');
      if (mismatch) count('mismatch');
    }
    const image = !text && Boolean(body.closest('[data-message-type="image"]'));
    // Image is a generic transport type. Only an exact, self-authored
    // sticker with a real identity can use this path. Retain other IDs as
    // vetoes if a pending bubble later resolves into a photo.
    const excluded = image && !(exact && row.self && (id ? usable(id) : usable(client)));
    if (fresh && excluded) reject(!exact ? 'image' : !row.self ? 'direction' : 'image_no_id');
    // Keep other named stickers as non-receipts. Their IDs must still veto
    // a previously observed placeholder that resolves to different content.
    const markerOnly = text || excluded || mismatch || (!exact && Boolean(
        (declared && declared.trim() !== name) || (label && !declared && !generic(label.trim()))));
    const sticker = !markerOnly && (exact ||
      Boolean(item.closest('[data-sticker],[data-emoji],[data-message-type="sticker"],[class*="sticker" i]')));
    if (fresh && !sticker && !excluded) reject('not_sticker');
    if (!id && !client && !sticker) continue;
    const key = id ? 'id:'+id : client ? 'local:'+client : nodeKey(node);
    seen.add(node);
    const previous = unique.get(key);
    if (previous) {
      // Conflicting renders must never promote a pending or failed bubble.
      previous.renders += 1;
      if (client && previous.client && previous.client !== client) previous.conflict = 'multiple_clients';
      if (previous.markerOnly !== markerOnly || previous.sticker !== sticker)
        previous.conflict = 'content_changed';
      previous.failed ||= failed;
      previous.pending ||= pending;
      previous.client ||= client;
      continue;
    }
    const entry = {key, node: nodeKey(node), id: id || null, client, failed, pending, markerOnly, sticker,
                   exact, enriched, mismatch, image, self:row.self, sending:row.sending, sent:row.sent,
                   hasStatus:row.hasStatus, renders:1};
    if (id || client) unique.set(key, entry);
    result.push(entry);
  }
  if (watch?.active) {
    for (const [reason, n] of Object.entries(counts))
      watch.stats[reason] = Math.max(watch.stats[reason] || 0, n);
    watch.raw = Math.min(99, Math.max(watch.raw, raw));
    if (filtered) watch.filtered = filtered;
  }
  return result;
}"""
_SNAPSHOT_SCRIPT = "() => (" + _STICKER_ROWS + ")()"
# Consume only evidence from this send. An ID seen before the list recycles
# is useful for read-only reconciliation, never proof after the row vanishes.
_MATCH_STICKER = r"""(baseline, rows, state, includePending = false) => {
  const usable = (""" + _USABLE_ID + r""");
  const old = new Set(baseline.map(row => row.key));
  const clients = new Set(baseline.map(row => row.client).filter(Boolean));
  const anchor = baseline.at(-1);
  const unknown = reason => ({reason, result:false});
  const conflict = (cause, reason = 'ambiguous_media') => {
    state.conflict = cause;
    state.blocked = reason;
    return unknown(reason);
  };
  if (state.blocked) return unknown(state.blocked);

  const linked = row => (state.client && state.client === row.client) || (state.id && state.id === row.id);
  let anchored = !anchor, start = 0;
  for (const [i, row] of rows.entries()) {
    if (!old.has(row.key) && !clients.has(row.client)) continue;
    if (linked(row)) return conflict('baseline_id');
    anchored = row.key === anchor?.key || Boolean(row.client && row.client === anchor?.client);
    start = i + 1;
  }
  // When the anchor scrolls away, a known ID can locate the new tail. Do
  // not silently drop its neighbours: a second distinct send must veto it.
  const tail = rows.slice(start);
  const located = anchored || tail.some(linked);
  // If the entire list was rebuilt before the first scan, follow only an
  // explicit outgoing "sending" transition. A newly visible sent history
  // row alone is never sufficient, even if it has the expected label.
  if (!located && !state.id && !state.client && tail.some(row =>
      row.self && row.exact && row.sending && !row.sent && !row.failed &&
      (row.id ? usable(row.id) : usable(row.client)))) {
    state.recovering = true;
  }
  const candidates = located || state.recovering ? tail.filter(row => !row.markerOnly || row.conflict) : [];
  if (!located && !state.recovering && tail.some(row => row.sticker)) {
    state.filtered = tail.some(row => row.sticker && (usable(row.id) || usable(row.client)))
      ? 'anchor_missing' : 'anchor_no_id';
  }
  state.last = Math.min(99, candidates.reduce((sum, row) => sum + (row.renders || 1), 0));
  state.peak = Math.max(state.peak || 0, state.last);
  // Count distinct exact matches separately from media renders. A chat
  // redraw can introduce several unlabelled images with different IDs.
  // They cannot establish competing sends until we see content or status.
  state.exact = Math.max(state.exact || 0, Math.min(99, candidates.filter(row => row.exact).length));
  const passive = row => !row.sticker && !row.markerOnly && !row.conflict && !row.failed &&
    !row.pending && !row.hasStatus && !row.client && usable(row.id) && row.renders === 1 && !linked(row);
  const added = candidates.filter(row => !row.failed && !row.conflict && !passive(row));
  if (candidates.length > 1 && candidates.some(passive)) state.mixed = true;
  if (added.some(row => state.before?.has(row.key) || (row.client && state.before?.has('local:' + row.client))))
    return conflict('baseline_id');
  for (const row of tail) {
    if (row.conflict) return conflict(row.conflict);
    if (!row.failed && !row.markerOnly) continue;
    if (linked(row) || (row.failed && row === rows.at(-1)) ||
        (row.client && added.some(other => other.client === row.client))) {
      if (row.failed) return conflict('failed_row', 'failed_row');
      return conflict('content_changed');
    }
  }

  // A local sending bubble and its acknowledged copy can briefly coexist.
  // Pin both identifiers, but return no receipt until the local copy leaves.
  let row = added[0];
  const overlap = added.length > 1;
  if (overlap) {
    const ids = new Set(added.map(r => r.id).filter(Boolean));
    if (ids.size > 1) return conflict('multiple_ids');
    if (new Set(added.map(r => r.client).filter(Boolean)).size > 1) return conflict('multiple_clients');
    const local = added.find(r => r.client && !r.id && r.pending);
    const remote = added.find(r => r.id);
    if (added.length !== 2 || !local || !remote || local.client !== remote.client ||
        !usable(local.client) || !usable(remote.id) || !(local.sticker || remote.sticker)) {
      return conflict('unlinked');
    }
    row = remote;
  }
  if (!row) {
    const reason = !rows.length ? 'no_outgoing_media' : anchored ? 'no_new_media' : 'list_replaced';
    const result = includePending && !state.overlap && !state.strict && !state.mixed &&
      state.id && !rows.some(r => r.id === state.id)
      ? {source:'dom', reason:'observed_id', messageId:state.id, pending:true} : false;
    return {reason, result};
  }
  const trailing = added.at(-1) !== rows.at(-1);
  if (trailing && !rows.slice(rows.lastIndexOf(added.at(-1)) + 1).every(passive))
    return conflict('tail_changed');
  if (state.id && row.id && state.id !== row.id) return conflict('id_changed');
  if (state.client && row.client && state.client !== row.client) return conflict('client_changed');
  // A client placeholder can acquire a server ID in place.
  const promoted = anchored && !state.recovering && state.client && !state.id && row.id && !row.client &&
    state.node && row.node === state.node;
  const correlated = promoted || (state.id && state.id === row.id) ||
                     (state.client && state.client === row.client);
  if ((state.id || state.client) && !correlated) return conflict('unlinked');
  state.enriched ||= added.some(r => r.enriched);
  state.strict ||= state.enriched || state.mixed || state.recovering || added.some(r => r.image);
  if (state.strict) {
    if (added.some(r => !r.exact || !r.self || r.renders !== 1 ||
        (r.client && !usable(r.client)) || !(r.id ? usable(r.id) : usable(r.client))))
      return conflict('unlinked');
    if (!row.pending && !usable(row.id)) return unknown('pending_row');
  }
  if (!overlap && !row.sticker && (state.overlap || !(state.sawSticker && correlated)))
    return unknown('no_new_media');
  if (!anchor && !overlap && !row.pending && !(state.sawPending && correlated))
    return unknown('list_replaced');
  state.sawPending ||= overlap || (row.pending && Boolean(row.id || row.client));
  state.sawSticker ||= row.sticker;
  state.node = row.node;
  state.client ||= row.client;
  state.id ||= row.id;
  if (overlap) {
    state.overlap = true;
    state.conflict = 'same_client';
    return unknown('overlap');
  }
  const pending = row.pending || Boolean(state.id && !row.id);
  // Pin identity even while a later unclassified image is visible. A
  // different matching sticker in a subsequent frame must still veto it.
  // With mixed media only a stable, explicitly sent, correlated tail
  // qualifies. Never save a speculative ID for delayed reconciliation.
  if (trailing || (state.enriched && !row.sent) || (state.strict && row.hasStatus && !row.sent) ||
      (state.mixed && !(row.sent && (usable(row.client) || (state.sawPending && correlated)))))
    return unknown('pending_row');
  // Do not hand provisional IDs to the later read-only reconciler. A
  // recycled history entry could otherwise be mistaken for this send.
  if (state.strict && (pending || (state.recovering && !(row.sent && state.sawPending && correlated))))
    return unknown('pending_row');
  if (state.overlap && (pending || row.renders > 1)) return unknown('pending_row');
  return {
    key: row.key,
    reason: pending ? 'pending_row' : 'new_outgoing_sticker',
    result: pending && !(includePending && state.id) ? false :
      {source:'dom', reason:'new_outgoing_sticker', messageId:state.id || null, pending}
  };
}"""


# Arm in the capture phase of the actual picker click, after the durable
# checkpoint. A pending client row can appear and disappear before Enter
# returns, well before the first periodic poll.
_INSTALL_WATCH = r"""({token, name, panel}) => {
  window.__sparkStickerWatch?.dispose();
  const root = document.querySelector('#sub-app') || document.body;
  const rows = (""" + _STICKER_ROWS + r""");
  const match = (""" + _MATCH_STICKER + r""");
  let baseline;
  const state = {token, active:false, states:[], peak:0, last:0, raw:0, stats:{}, before:new Set(), media:new WeakSet()};
  const note = phase => {
    if (state.states.at(-1) !== phase) {
      state.states.push(phase);
      if (state.states.length > 4) state.states.shift();
    }
  };
  const scope = () => {
    const editor = root.querySelector('.messageEditorimChatEditorContainer,[contenteditable="true"],textarea');
    const owner = editor?.closest('[data-conversation-id],[data-chat-id]') || root;
    return owner.dataset.conversationId || owner.dataset.chatId || '';
  };
  const thread = scope();
  state.thread = thread;
  const observer = new MutationObserver(changes => {
    if (changes.some(change => !change.target.closest?.(panel))) state.scan();
  });
  state.scan = (includePending = false) => {
    if (!state.active || state.blocked) return {reason:state.blocked || 'not_armed',result:false};
    if (!root.isConnected || scope() !== thread) {
      state.blocked = 'list_replaced';
      state.conflict = 'thread_changed';
      note('conflict');
      return {reason:state.blocked,result:false};
    }
    const current = rows(name, state);
    state.current = current;
    const verdict = match(baseline, current, state, includePending);
    // Wait for a second stable render. Never cache a successful verdict
    // across polls: a later failing or duplicate row must veto it.
    if (verdict.result && !verdict.result.pending) {
      const key = verdict.key;
      if (state.visible !== key) {
        state.visible = key;
        state.since = performance.now();
      }
      if (performance.now() - state.since < (state.mixed ? 300 : 100)) {
        verdict.result = false;
        verdict.reason = 'pending_row';
      }
      note(verdict.result ? 'stable' : 'settling');
    } else {
      state.visible = null;
      if (state.blocked) note('conflict');
      else if (verdict.reason === 'overlap') note('overlap');
      else if (verdict.reason === 'pending_row') note('pending');
      else note('waiting');
    }
    return verdict;
  };
  const arm = event => {
    if (!event.isTrusted || !event.target.closest?.(panel)) return;
    document.removeEventListener('click',arm,true);
    if (scope() !== thread || !root.isConnected) return;
    state.clickedAt = Date.now();
    // A single fully loaded, uniquely named picker image can identify the
    // same sticker when its outgoing alt is generic. Keep the URL in this
    // page only. Shared placeholders and unrelated photos never qualify.
    const picker = event.target.closest(panel);
    for (let p = event.target; p && p !== picker; p = p.parentElement) {
      if (![p.title, p.alt, p.getAttribute('aria-label'), p.dataset.stickerName,
            p.dataset.emojiName].includes(name)) continue;
      const images = p.matches('img') ? [p] : p.querySelectorAll('img');
      const image = images[0];
      if (images.length === 1 && image.complete && image.naturalWidth >= 24 &&
          image.currentSrc.startsWith('https://') &&
          [...picker.querySelectorAll('img')].filter(other => other.currentSrc === image.currentSrc).length === 1)
        state.asset = image.currentSrc;
      break;
    }
    baseline = rows(name, state);
    state.active = true;
    observer.observe(root, {childList:true, subtree:true, attributes:true, attributeFilter:[
      'data-server-message-id','data-message-id','data-msg-id','data-msgid','data-client-message-id',
      'data-status','data-send-status','data-message-status','data-sticker-name','data-emoji-name',
      'data-message-type','data-direction','data-chat-id','data-conversation-id','data-is-self','data-owner','data-self',
      'alt','title','src','aria-label','aria-hidden','hidden','class'
    ]});
  };
  state.dispose = () => {
    observer.disconnect();
    document.removeEventListener('click', arm, true);
    clearTimeout(state.timer);
    if (window.__sparkStickerWatch === state) delete window.__sparkStickerWatch;
  };
  state.timer = setTimeout(state.dispose, 90000);
  document.addEventListener('click', arm, true);
  window.__sparkStickerWatch = state;
  return {installed:true};
}"""

_READ_WATCH = r"""({token, includePending=false, network=null}) => {
  const state = window.__sparkStickerWatch;
  if (state?.token !== token) return includePending ? {reason:'list_replaced'} : false;
  const verdict = state.scan(includePending);
  const ack = network?.receipt;
  let status = network?.status;
  // A positive response is primary evidence even when the virtual list was
  // replaced. Never let it override a conflicting ID, thread or failed row.
  if (state.active && !state.blocked && ack) {
    const linked = state.current.filter(r => r.client === ack.client || r.id === ack.id);
    if ((ack.started && ack.started < state.clickedAt) ||
        (state.thread && ack.thread && ack.thread !== state.thread) ||
        state.before.has('id:' + ack.id) || state.before.has('local:' + ack.client) ||
        (state.id && state.id !== ack.id) || (state.client && state.client !== ack.client) ||
        linked.some(r => r.failed || r.conflict || (r.client && r.client !== ack.client) ||
                    (r.id && r.id !== ack.id) || r.mismatch)) {
      state.blocked = 'ambiguous_media';
      state.conflict = 'ack_conflict';
      status = 'conflict';
    } else if (ack.named || linked.some(r => r.self && r.exact && r.client === ack.client)) {
      status = 'confirmed';
      verdict.result = {source:'sticker_ack', reason:'platform_confirmed', messageId:ack.id};
    } else {
      status = 'unnamed';
    }
  }
  if (status === 'conflict' || status === 'invalid' || status === 'request') {
    verdict.result = false;
    verdict.reason = 'ambiguous_media';
  }
  // Permanent vetoes cannot recover; only a correlated overlap keeps polling.
  if (!verdict.result && !includePending && !state.blocked) return false;
  const diagnostics = {
    sticker_peak:state.peak, sticker_last:state.last, sticker_states:state.states,
    sticker_conflict:state.conflict, sticker_stats:state.stats, sticker_ack:status
  };
  if (state.peak) diagnostics.sticker_exact = state.exact;
  if (!state.peak && state.active) {
    diagnostics.sticker_raw = state.raw;
    diagnostics.sticker_filter = state.filtered || (state.raw ? 'same_history' : 'unchanged');
  }
  const reason = verdict.reason === 'overlap' ? 'ambiguous_media' : verdict.reason;
  return {...(verdict.result || {reason}), diagnostics};
}"""

_DISPOSE_WATCH = r"""token => {
  const state = window.__sparkStickerWatch;
  if (state?.token === token) state.dispose();
}"""

_WAIT_SCRIPT = r"""({baseline, includePending=false, token='', diagnose=false}) => {
  if (!Array.isArray(baseline)) return false;
  let state = window.__sparkStickerPoll;
  if (!token || state?.token !== token) {
    state = {token};
    if (token) window.__sparkStickerPoll = state;
  }
  const rows = (""" + _STICKER_ROWS + r""")();
  const verdict = (""" + _MATCH_STICKER + r""")(baseline, rows, state, includePending);
  return diagnose ? verdict.reason : verdict.result;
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


async def _confirm(page, timeout: int, token: str, monitor):
    try:
        if monitor is not None and monitor.status != "unavailable":
            # Both sources share one time budget. A response may precede Enter.
            # Read the live watcher each poll so a later DOM veto always wins.
            async with asyncio.timeout(timeout / 1000):
                while True:
                    snapshot = monitor.snapshot()
                    value = await page.evaluate(_READ_WATCH, {"token": token, "network": snapshot})
                    if value and snapshot == monitor.snapshot():
                        return value
                    await asyncio.sleep(0.2)
        handle = await page.wait_for_function(_READ_WATCH, arg={"token": token}, polling=200, timeout=timeout)
        value = handle
        json_value = getattr(handle, 'json_value', None)
        if callable(json_value):
            try:
                value = json_value()
                if inspect.isawaitable(value):
                    value = await value
            finally:
                if hasattr(handle, "dispose"):
                    await handle.dispose()
        if isinstance(value, dict) and (value.get('source') == 'dom' or value.get('diagnostics')):
            return value
    except Exception as error:
        raise NativeStickerSubmissionError("原生续火花已进入发送步骤，但页面未能确认是否送达") from error
    raise NativeStickerSubmissionError("原生续火花已进入发送步骤，但页面未返回有效确认")


async def send_douyin_sticker(page, sticker_name: str = DOUYIN_SPARK_STICKER, *, on_submitted=None, timeout: int = 45_000, network_monitor=None) -> NativeStickerSendResult:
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
    token = uuid4().hex
    try:
        try:
            await item.click(trial=True, timeout=2500)
            watch = await page.evaluate(_INSTALL_WATCH, {
                "token": token, "name": name, "panel": ",".join(STICKER_PANEL_SELECTORS)
            })
            if not isinstance(watch, dict) or watch.get("installed") is not True:
                raise ValueError("invalid chat snapshot")
        except Exception as error:
            raise NativeStickerPreparationError("无法确认表情或聊天列表已就绪，尚未发送") from error
        return await _submit_once(page, item, on_submitted, timeout, token, network_monitor)
    finally:
        try:
            await asyncio.wait_for(page.evaluate(_DISPOSE_WATCH, token), 1)
        except Exception:
            # Navigation also destroys the observer. The page timer bounds
            # its lifetime if the cleanup command cannot reach the renderer.
            pass


async def _interrupted_receipt(page, token, error):
    """An interrupted input may already have dispatched. Only allow a later read."""
    try:
        result = await asyncio.wait_for(
            page.evaluate(_READ_WATCH, {"token": token, "includePending": True}), 1
        )
    except Exception:
        return None
    if isinstance(result, dict):
        error.diagnostics = result.get("diagnostics") or {}
        if result.get("source") == "dom" and result.get("messageId"):
            return NativeStickerSendResult(True, False, "input_interrupted", str(result["messageId"]),
                                           error.diagnostics)
    return None


async def _submit_once(page, item, on_submitted, timeout, token, monitor):
    if on_submitted is not None:
        try:
            result = on_submitted()
            if inspect.isawaitable(result):
                await result
        except Exception as error:
            raise NativeStickerPreparationError("发送前安全记录失败，本次未执行发送") from error
    if monitor is not None:
        monitor.arm(page)
    try:
        await item.click(timeout=3000)
    except Exception as error:
        uncertain = NativeStickerSubmissionError("表情点选结果不明，请先核对聊天记录，系统不会重发")
        uncertain.observation = "click_uncertain"
        observed = await _interrupted_receipt(page, token, uncertain)
        if observed:
            return observed
        raise uncertain from error
    try:
        await page.locator(CHAT_EDITOR_SELECTOR).first.press('Enter')
    except Exception as error:
        uncertain = NativeStickerSubmissionError("原生续火花已进入发送步骤，但发送按键操作中断")
        observed = await _interrupted_receipt(page, token, uncertain)
        if observed:
            return observed
        raise uncertain from error
    try:
        await page.keyboard.press('Escape')
    except Exception:
        pass
    try:
        evidence = await _confirm(page, timeout, token, monitor)
    except NativeStickerSubmissionError as error:
        # A late DOM update can arrive between Playwright's timeout and cleanup.
        # Preserve a unique pending ID for a read-only check, never retry the click.
        try:
            evidence = await asyncio.wait_for(
                page.evaluate(_READ_WATCH, {"token": token, "includePending": True,
                                            "network": monitor.snapshot() if monitor else None}),
                timeout=1,
            )
        except Exception:
            raise error
        if isinstance(evidence, dict) and evidence.get("source") == "dom" and not evidence.get("messageId"):
            raise error
    if not isinstance(evidence, dict) or evidence.get("source") not in ("dom", "sticker_ack"):
        uncertain = NativeStickerSubmissionError("表情已提交，缺少可唯一确认的发送回执，请先核对聊天记录")
        if isinstance(evidence, dict):
            uncertain.diagnostics = evidence.get("diagnostics") or {}
            reason = evidence.get("reason")
            if reason in ("no_outgoing_media", "ambiguous_media", "no_new_media",
                          "list_replaced", "failed_row", "pending_row", "not_armed"):
                uncertain.observation = reason
        raise uncertain
    return NativeStickerSendResult(
        True, not evidence.get("pending"), str(evidence.get("reason") or "new_outgoing_sticker"),
        str(evidence.get("messageId") or "") or None, evidence.get("diagnostics") or {},
        "sticker_ack" if evidence.get("source") == "sticker_ack" else "native_sticker",
    )
