"""The single entry point every input source calls: handle_request().

Inputs (the HTTP API today, maybe a Telegram bot later) know nothing about
the brain's internals — they hand over plain text plus a source tag and
present whatever comes back.
"""

import logging

from brain import Brain
from confirm import PendingConfirmation, gate
from models import Context, Result

log = logging.getLogger(__name__)


def handle_request(text: str, source: str, brain: Brain,
                   ctx: Context) -> Result | PendingConfirmation:
    text = (text or "").strip()
    if not text:
        return Result(message="", ok=False)
    log.info("request from %s (user %s): %r", source, ctx.user["name"], text)
    parsed = brain.parse(text, user_id=ctx.user["id"])
    # Internal bookkeeping travels inside parsed under _-prefixed keys.
    parsed["_raw"] = text
    parsed["_source"] = source
    return gate(parsed, ctx)
