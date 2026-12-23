"""Handler: create_reminder (time-anchored, e.g. "call Alex at 2")."""

from models import Context, Result, public


def create_reminder(parsed: dict, ctx: Context) -> Result:
    title = parsed.get("title") or "Untitled reminder"
    # _task_id is set when the confirmation gate already saved the row
    # (status pending_confirmation -> open). Only insert if it didn't.
    task_id = parsed.get("_task_id")
    if task_id is None:
        task_id = ctx.db.create_task(
            user_id=ctx.user["id"],
            title=title,
            intent="create_reminder",
            due_at=parsed.get("due_at"),
            source=parsed.get("_source", "text"),
            raw_transcript=parsed.get("_raw"),
            uid=parsed.get("_uid"),
        )
        ctx.db.log_event(task_id, "created", public(parsed))
    return Result(message=ctx.notify.msg_added(parsed), task_id=task_id)
