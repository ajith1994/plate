"""The single entry point every input source calls: handle_request().

Inputs (the HTTP API today, maybe a Telegram bot later) know nothing about
the brain's internals — they hand over plain text plus a source tag and
present whatever comes back.
"""

import logging
from datetime import datetime

from brain import Brain
from confirm import PendingConfirmation, gate
from models import Context, Result

log = logging.getLogger(__name__)


def handle_request(text: str, source: str, brain: Brain,
                   ctx: Context, typed_at: datetime | None = None,
                   uid: str | None = None) -> Result | PendingConfirmation:
    """typed_at / uid: for sentences written offline and sent later. The time is
    when it was written; the uid makes sending it twice harmless."""
    text = (text or "").strip()
    if not text:
        return Result(message="", ok=False)
    log.info("request from %s (user %s): %r", source, ctx.user["name"], text)
    parsed = brain.parse(text, user_id=ctx.user["id"], now=typed_at)
    # Internal bookkeeping travels inside parsed under _-prefixed keys.
    parsed["_raw"] = text
    parsed["_source"] = source
    parsed["_typed_at"] = typed_at
    parsed["_uid"] = uid
    return gate(parsed, ctx)
