"""Fallback handler: the brain wasn't sure, so ask instead of guessing."""

from models import Context, Result


def handle(parsed: dict, ctx: Context) -> Result:
    question = parsed.get("question") or ctx.notify.msg_unknown()
    return Result(message=question, ok=False)
