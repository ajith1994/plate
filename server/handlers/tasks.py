"""Handlers: create_task, complete_task, snooze_task."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from models import Context, Result, public


def create_task(parsed: dict, ctx: Context) -> Result:
    title = parsed.get("title") or "Untitled task"
    task_id = parsed.get("_task_id")  # already saved by the confirmation gate?
    if task_id is None:
        task_id = ctx.db.create_task(
            user_id=ctx.user["id"],
            title=title,
            intent="create_task",
            due_at=parsed.get("due_at"),  # may be None: open-ended to-do
            source=parsed.get("_source", "text"),
            raw_transcript=parsed.get("_raw"),
            uid=parsed.get("_uid"),
        )
        ctx.db.log_event(task_id, "created", public(parsed))
    return Result(message=ctx.notify.msg_added(parsed), task_id=task_id)


def find_one(parsed: dict, ctx: Context) -> tuple[dict | None, Result | None]:
    """Resolve a spoken/typed reference ("the certificates thing") to one task.
    Returns (task, None) on success or (None, error Result) otherwise."""
    reference = parsed.get("task_reference") or parsed.get("title")
    # The user already confirmed one exact task: use that, don't search again.
    if parsed.get("_target_id") is not None:
        task = ctx.db.get_task(parsed["_target_id"])
        if task and task["status"] in ("open", "snoozed"):
            return task, None
        return None, Result(message=ctx.notify.msg_not_found(reference), ok=False)
    if not reference:
        return None, Result(message=ctx.notify.msg_unknown(), ok=False)
    matches = ctx.db.find_open_tasks_by_reference(ctx.user["id"], reference)
    if not matches:
        return None, Result(message=ctx.notify.msg_not_found(reference), ok=False)
    if len(matches) > 1:
        return None, Result(message=ctx.notify.msg_ambiguous(matches), ok=False)
    return matches[0], None


def default_snooze(ctx: Context) -> str:
    """One hour from now, for a snooze that names no time."""
    now = datetime.now(ZoneInfo(ctx.config["timezone"]))
    return (now + timedelta(hours=1)).replace(microsecond=0).isoformat()


def complete_task(parsed: dict, ctx: Context) -> Result:
    task, error = find_one(parsed, ctx)
    if error:
        return error
    ctx.db.complete_task(task["id"])
    ctx.db.log_event(task["id"], "completed", public(parsed))
    return Result(message=ctx.notify.msg_completed(task), task_id=task["id"])


def snooze_task(parsed: dict, ctx: Context) -> Result:
    task, error = find_one(parsed, ctx)
    if error:
        return error
    # For snooze the brain puts the NEW time in due_at.
    new_due_at = parsed.get("due_at") or default_snooze(ctx)
    ctx.db.snooze_task(task["id"], new_due_at)
    ctx.db.log_event(task["id"], "snoozed", public(parsed))
    return Result(message=ctx.notify.msg_snoozed(task, new_due_at), task_id=task["id"])
