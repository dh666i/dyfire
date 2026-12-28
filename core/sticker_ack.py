"""Passively observe the web composer's own send. Never initiate a request."""

import asyncio
import re

from core.tasks import (
    _CLIENT_MESSAGE_ID_KEYS,
    _SERVER_MESSAGE_ID_KEYS,
    _decode_structured_payload,
    _is_candidate_message_send_url,
    _iter_payload_objects,
    _normalized_payload_key,
    _parse_douyin_send_response,
    _payload_has_explicit_success,
    _payload_ids,
    _send_request_content,
)


def _valid_id(value):
    return bool(value and re.fullmatch(r'[a-zA-Z0-9:_-]{1,160}', value)
                and not re.match(r'^(0+$|undefined$|null$|none$|true$|false$|data-)', value, re.I))


def _sticker_request(payload, name):
    """Require a typed sticker, never a same-named text or a quoted message."""
    envelope = _send_request_content(payload)
    content = _decode_structured_payload(envelope[0] if envelope else payload)
    if not content:
        return 'unsupported'
    clients = _payload_ids(content, _CLIENT_MESSAGE_ID_KEYS)
    if envelope:
        clients.add(envelope[1])
    if len(clients) != 1 or not _valid_id(client := next(iter(clients))):
        return 'no_client'
    labels, typed = set(), False
    for item in _iter_payload_objects(content):
        fields = {_normalized_payload_key(k): v for k, v in item.items()}
        if any(k in fields for k in ('reply', 'quote', 'quotedmessage', 'forward', 'messages')):
            return 'unmatched'
        if any(str(fields.get(k, '')).lower() in ('text', 'video', 'photo')
               for k in ('type', 'messagetype', 'msgtype')):
            return 'unmatched'
        explicit = any(str(fields.get(k, '')).lower() in ('sticker', 'emoji', 'emoticon')
                       for k in ('type', 'messagetype', 'msgtype'))
        for key in ('stickername', 'emojiname', 'emoticonname'):
            if key in fields:
                typed = True
                labels.add(str(fields[key]).strip())
        for key in ('sticker', 'emoji', 'emoticon', 'stickerinfo', 'emojiinfo'):
            nested = fields.get(key)
            if isinstance(nested, dict):
                typed = True
                labels.update(str(nested[k]).strip() for k in ('name', 'title', 'label', 'display_name') if k in nested)
        if explicit:
            typed = True
            labels.update(str(fields[k]).strip() for k in ('name', 'title', 'label', 'displayname') if k in fields)
        if fields.get('text'):
            labels.add(str(fields['text']).strip())
    if not typed:
        return 'untyped'
    if labels - {name, '[' + name + ']'}:
        return 'unmatched'
    threads = _payload_ids(content, {'conversationid', 'chatid'})
    if len(threads) > 1:
        return 'unmatched'
    return client, bool(labels), next(iter(threads), '')


def _confirmed_id(body, client):
    known = _parse_douyin_send_response(body, client)
    if known:
        return known[0]
    data = _decode_structured_payload(body)
    if not _payload_has_explicit_success(data) or _payload_ids(data, _CLIENT_MESSAGE_ID_KEYS) != {client}:
        return None
    ids = _payload_ids(data, _SERVER_MESSAGE_ID_KEYS)
    if len(ids) == 1 and _valid_id(value := next(iter(ids))) and value != client:
        return value
    return None


class StickerAckMonitor:
    """One page, one submit checkpoint, one request/response pair."""

    def __init__(self, name):
        self.name = name
        self.status = 'unavailable'
        self._page = self._request = self._task = self._ack = None

    def arm(self, page):
        try:
            self._page = page
            page.on('request', self._start)
            page.on('response', self._finish)
            self.status = 'none'
        except Exception:
            self.detach()

    def _start(self, request):
        if self._page is None or request.method != 'POST' or not _is_candidate_message_send_url(request.url):
            return
        try:
            match = _sticker_request(request.post_data_buffer, self.name)
            if isinstance(match, str):
                if self._request is None:
                    self.status = match
                return
            if self._request is not None:
                self.status = 'conflict'
                return
            self._client, self._named, self._thread = match
            self._request = request
            self.status = 'request'
        except Exception:
            if self._request is None:
                self.status = 'unreadable'

    def _finish(self, response):
        if self.status == 'request' and response.request is self._request and self._task is None:
            self._task = asyncio.create_task(self._read(response))

    async def _read(self, response):
        try:
            message_id = None
            if 200 <= response.status < 300 and _is_candidate_message_send_url(response.url):
                message_id = _confirmed_id(await response.body(), self._client)
            if self.status != 'request' or self._page is None:
                return
            if not message_id:
                self.status = 'invalid'
                return
            timing = getattr(self._request, 'timing', {}) or {}
            self._ack = dict(client=self._client, id=message_id, named=self._named,
                             thread=self._thread, started=timing.get('startTime', 0))
            self.status = 'matched'
        except Exception:
            if self.status == 'request':
                self.status = 'unreadable'

    def snapshot(self):
        return {'status': self.status, 'receipt': self._ack if self.status == 'matched' else None}

    def detach(self):
        page, self._page = self._page, None
        for event, listener in (('request', self._start), ('response', self._finish)):
            try:
                page.remove_listener(event, listener)
            except Exception:
                pass
        if self._task and not self._task.done():
            self._task.cancel()
        self._request = self._ack = None
