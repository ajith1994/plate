"""Handler: query_tasks ("what's on my plate today?")."""

from models import Context, Result


def query_tasks(parsed: dict, ctx: Context) -> Result:
    filter_ = parsed.get("filter") or "today"
    rows = ctx.db.list_tasks(ctx.user["id"], filter_)
    return Result(message=ctx.notify.msg_task_list(rows, filter_))
