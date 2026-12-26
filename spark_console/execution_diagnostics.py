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
    'baseline_id',
}
_STATES = {'waiting', 'overlap', 'pending', 'settling', 'stable', 'conflict'}


def sticker_diagnostics(value):
    """Accept only bounded counters and known labels from the page."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ('sticker_peak', 'sticker_last'):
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
    return result


def encode(value):
    # TaskRunEvent.detail is 240 characters. Never let a partial JSON object
    # reach the timeline, even when reading old or malformed diagnostics.
    if not isinstance(value, dict):
        return '{}'
    data = sticker_diagnostics(value)
    for key in _FLAGS:
        if type(value.get(key)) is bool:
            data[key] = value[key]
    encoded = json.dumps(data, separators=(',', ':'))
    while len(encoded) > 240:
        data.popitem()
        encoded = json.dumps(data, separators=(',', ':'))
    return encoded


def decode(raw):
    try:
        value=json.loads(raw or '{}')
        return json.loads(encode(value)) if isinstance(value,dict) else {}
    except (ValueError,TypeError):
        return {}
