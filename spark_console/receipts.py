"""Only durable platform IDs are eligible for exact, read-only reconciliation."""
import re

from core.message_rows import MESSAGE_ID_ATTRIBUTES, ROW_EVIDENCE


def platform_message_id(raw):
    if not isinstance(raw, str) or len(raw) > 192:
        return None
    prefix, separator, value = raw.partition(":")
    if separator and prefix.startswith("data-"):
        if prefix not in MESSAGE_ID_ATTRIBUTES:
            return None
        raw = value
    if raw.lower() in {"0", "undefined", "null"} or raw.startswith("data-"):
        return None
    return raw if re.fullmatch(r"[A-Za-z0-9:_-]{1,160}", raw) else None


async def message_present(page, raw):
    identifier = platform_message_id(raw)
    if not identifier:
        return False
    return await page.evaluate("""({id, keys}) => {
      const evidence = (""" + ROW_EVIDENCE + """);
      const root = document.querySelector('#sub-app') || document.body;
      const selector = keys.map(key => '[' + key + ']').join(',');
      let found = false;
      for (const n of root.querySelectorAll(selector)) {
        if (!keys.some(key => n.getAttribute(key) === id)) continue;
        const media = n.querySelector('img:not([class*="avatar" i]),video,canvas,[data-sticker],[data-emoji]');
        const row = evidence(n, root, media || n);
        if (!row) continue;
        if (row.id !== id || row.failed || row.pending) return false;
        found = true;
      }
      return found;
    }""", {"id": identifier, "keys": list(MESSAGE_ID_ATTRIBUTES)})
