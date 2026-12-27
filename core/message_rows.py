"""Shared DOM evidence for sender confirmations and read-only reconciliation."""

MESSAGE_ID_ATTRIBUTES = ("data-server-message-id", "data-message-id", "data-msg-id", "data-msgid")

# Inspect only presentation metadata. The caller identifies the message body.
ROW_EVIDENCE = r"""(node, root, content = node) => {
  if (!node || !root || !root.contains(node) || !node.getClientRects().length ||
      node.closest('[hidden],[aria-hidden="true"],[contenteditable="true"],[role="dialog"],[class*="emojiPanel" i],[class*="stickerPanel" i],[class*="avatar" i],[class*="conversationItem" i]')) return null;
  const keys = __KEYS__;
  const valid = value => value && !/^(?:0|undefined|null)$/i.test(value);
  let marker = '', status = '', id = '', client = '';
  for (let p = node, i = 0; p && p !== root && i < 6; p = p.parentElement, i++) {
    marker += ' ' + [p.className, p.dataset.direction, p.dataset.owner, p.dataset.testid].join(' ').toLowerCase();
    status += ' ' + [p.dataset.status, p.dataset.sendStatus, p.dataset.messageStatus].join(' ').toLowerCase();
    const self = p.dataset.isSelf ?? p.dataset.self;
    if (self === 'false' || self === '0') return null;
    if (self === 'true' || self === '1') marker += ' outgoing';
    client ||= p.getAttribute('data-client-message-id') || '';
    if (!id) id = keys.map(key => (p.getAttribute(key) || '').trim()).find(valid) || '';
  }
  if (/(^|[\s_-])(incoming|received|other|left)([\s_-]|$)/.test(marker)) return null;
  if (!/(^|[\s_-])(outgoing|sent|mine|self|right|from-me)([\s_-]|$)/.test(marker)) {
    const box = content.getBoundingClientRect();
    const ref = (root.querySelector('[contenteditable="true"],textarea') || root).getBoundingClientRect();
    if (!box.width || !box.height || box.left + box.width / 2 <= ref.left + ref.width / 2) return null;
  }
  const flags = marker + ' ' + status;
  const failed = /(^|[\s_-])(failed|failure|error|rejected)([\s_-]|$)/.test(flags);
  const pending = /(^|[\s_-])(sending|pending|uploading|queued)([\s_-]|$)/.test(flags);
  // Recovery after a list replacement needs stronger evidence than placement
  // on the right, or a client ID that has not received a server ID yet.
  const self = /(^|[\s_-])(outgoing|mine|self|from-me)([\s_-]|$)/.test(marker);
  const sending = /(^|\s)(sending|pending|uploading|queued)(\s|$)/.test(status);
  const sent = /(^|\s)(sent|delivered|read)(\s|$)/.test(status);
  return {id, client, failed, pending: pending || Boolean(client && !id),
          self, sending, sent, hasStatus:Boolean(status.trim())};
}""".replace("__KEYS__", str(list(MESSAGE_ID_ATTRIBUTES)))
