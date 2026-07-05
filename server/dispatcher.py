"""Routes a parsed intent to its handler.

Adding a capability = write one handler function + one line in HANDLERS.
Handlers are wrapped in try/except so a crashing handler can never take
down the whole app — failures surface as an error message instead.
"""

import logging

from handlers import queries, reminders, tasks, unknown
from models import Context, Result

log = logging.getLogger(__name__)

HANDLERS = {
    "create_reminder": reminders.create_reminder,
    "create_task": tasks.create_task,
    "complete_task": tasks.complete_task,
    "snooze_task": tasks.snooze_task,
    "query_tasks": queries.query_tasks,
    "unknown": unknown.handle,
}


def dispatch(parsed: dict, ctx: Context) -> Result:
    handler = HANDLERS.get(parsed.get("intent"), unknown.handle)
    try:
        return handler(parsed, ctx)
    except Exception:
        log.exception("Handler for %r crashed", parsed.get("intent"))
        return Result(message=ctx.notify.msg_error(), ok=False)
