"""Collect structural facts only: never page text, URLs or input values."""
import asyncio
import json


async def structural_evidence(page):
    if page is None:
        return {}
    try:
        value = await asyncio.wait_for(page.evaluate("""() => {
          const visible = s => [...document.querySelectorAll(s)].some(e => {
            const r=e.getBoundingClientRect(); return r.width>0 && r.height>0;
          });
          return {
            dom_ready: document.readyState === 'complete',
            editor: visible('[contenteditable="true"],textarea'),
            password: visible('input[type="password"]'),
            challenge: visible('[class*="captcha"],[id*="captcha"],input[autocomplete="one-time-code"]')
          };
        }"""), timeout=1.5)
        return {key:value[key] for key in ('dom_ready','editor','password','challenge')
                if isinstance(value,dict) and type(value.get(key)) is bool}
    except Exception:
        return {'unavailable':True}


_FLAGS = (
    'no_outgoing_media', 'ambiguous_media', 'no_new_media', 'list_replaced', 'failed_row',
    'pending_row', 'click_uncertain', 'not_armed', 'dom_ready', 'editor', 'password',
    'challenge', 'unavailable',
)
_CONFLICTS = {
    'same_client', 'multiple_ids', 'multiple_clients', 'unlinked', 'id_changed',
    'client_changed', 'failed_row', 'content_changed', 'thread_changed', 'tail_changed',
    'baseline_id', 'ack_conflict',
}
_STATES = {'waiting', 'overlap', 'pending', 'settling', 'stable', 'conflict'}
_FILTERS = {
    'unchanged', 'same_history', 'no_row', 'other_type', 'other_chat', 'direction', 'hidden',
    'image', 'image_no_id', 'not_sticker', 'anchor_missing', 'anchor_no_id',
}


_ACKS = {'unavailable', 'none', 'request', 'unmatched', 'invalid', 'conflict',
         'matched', 'confirmed', 'unnamed', 'unreadable', 'untyped', 'unsupported', 'no_client'}
# Wire order for compact event v1. Append only. All values are bounded counts.
_STATS = ('no_row', 'other_type', 'other_chat', 'direction', 'hidden', 'image',
          'image_no_id', 'not_sticker', 'self', 'server', 'client', 'sent',
          'sending', 'failed', 'wrapper', 'label', 'generic', 'mismatch', 'asset')


def sticker_diagnostics(value):
    """Accept only bounded counters and known labels from the page."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ('sticker_peak', 'sticker_last', 'sticker_exact'):
        count = value.get(key)
        if type(count) is int and 0 <= count <= 99:
            result[key] = count
    cause = value.get('sticker_conflict')
    if isinstance(cause, str) and cause in _CONFLICTS:
        result['sticker_conflict'] = cause
    states = value.get('sticker_states')
    if isinstance(states, list):
        trace = [s for s in states[-4:] if isinstance(s, str) and s in _STATES]
        if trace:
            result['sticker_states'] = trace
    count = value.get('sticker_raw')
    if type(count) is int and 0 <= count <= 99:
        result['sticker_raw'] = count
    reason = value.get('sticker_filter')
    if isinstance(reason, str) and reason in _FILTERS:
        result['sticker_filter'] = reason
    ack = value.get('sticker_ack')
    if isinstance(ack, str) and ack in _ACKS:
        result['sticker_ack'] = ack
    stats = value.get('sticker_stats')
    if isinstance(stats, dict):
        counts = {k: stats[k] for k in _STATS if type(stats.get(k)) is int and 0 < stats[k] <= 99}
        if counts:
            result['sticker_stats'] = counts
    return result


def _clean(value):
    # TaskRunEvent.detail is 240 characters. Never let a partial JSON object
    # reach the timeline, even when reading old or malformed diagnostics.
    if not isinstance(value, dict):
        return {}
    data = sticker_diagnostics(value)
    for key in _FLAGS:
        if type(value.get(key)) is bool:
            data[key] = value[key]
    return data


_FIELDS = ('sticker_peak', 'sticker_last', 'sticker_exact', 'sticker_raw',
           'sticker_conflict', 'sticker_filter', 'sticker_states', 'sticker_ack')


def encode(value):
    data = _clean(value)
    plain = json.dumps(data, separators=(',', ':'))
    if len(plain) <= 240:
        return plain
    # Preserve all counters and both true/false flags within the event limit.
    flags = ''.join('1' if data.get(k) else '0' if k in data else '-' for k in _FLAGS)
    counts = ''.join(f"{data.get('sticker_stats', {}).get(k, 0):02}" for k in _STATS)
    return json.dumps({'v1': [data.get(k) for k in _FIELDS] + [flags, counts]}, separators=(',', ':'))


def decode(raw):
    try:
        value = json.loads(raw or '{}')
        if isinstance(value, dict) and 'v1' in value:
            items = value['v1']
            if not isinstance(items, list) or len(items) != len(_FIELDS) + 2:
                return {}
            flags, counts = items[-2:]
            if not isinstance(flags, str) or not isinstance(counts, str):
                return {}
            value = dict(zip(_FIELDS, items))
            value.update({k: v == '1' for k, v in zip(_FLAGS, flags) if v in '01'})
            value['sticker_stats'] = {k: int(counts[i*2:i*2+2]) for i, k in enumerate(_STATS)}
        return _clean(value)
    except (ValueError, TypeError):
        return {}
