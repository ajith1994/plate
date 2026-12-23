"""Confirmation gate: optionally checks the interpretation with the user
before acting. Toggleable via config (confirmation.mode).

Rules:
- query_tasks and unknown skip the gate (reading data is harmless).
- complete/snooze look the task up BEFORE asking, so the question names the real
  task, and that exact task is the one changed.
- create_* requests are saved IMMEDIATELY with status pending_confirmation —
  input is never lost, even if the user walks away. The scheduler
  auto-confirms them after the configured timeout.
- Three outcomes, all of them signals for the learning loop:
    confirm  -> proceed as parsed                      (event: confirmed)
    edit     -> user refines title/time, then proceed  (event: corrected)
    cancel   -> discard                                (event: rejected)
  'corrected' and 'rejected' events store the raw transcript next to the
  model's parse — ready-made material for new examples.yaml entries.
"""

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from dispatcher import dispatch
from handlers.tasks import default_snooze, find_one
from models import Context, Result, public

log = logging.getLogger(__name__)

GATED_INTENTS = {"create_reminder", "create_task", "complete_task", "snooze_task"}
PRESAVED_INTENTS = {"create_reminder", "create_task"}  # rows exist before the answer


# ---------- the editable one-line format: "Title @ 2026-07-04 15:00" ----------

def to_editable(parsed: dict, tz: ZoneInfo) -> str:
    """Render a parse as one editable line: 'Title @ YYYY-MM-DD HH:MM'
    (or just 'Title' when there's no due time)."""
    title = parsed.get("title") or "Untitled"
    due = parsed.get("due_at")
    if not due:
        return title
    dt = datetime.fromisoformat(due)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return f"{title} @ {dt.astimezone(tz):%Y-%m-%d %H:%M}"


def parse_editable(text: str, tz: ZoneInfo) -> tuple[str, str | None]:
    """Parse the user's edited line back into (title, due_at ISO string|None).

    Accepted: 'Title @ YYYY-MM-DD HH:MM', 'Title @ HH:MM' (= today), 'Title'.
    Deterministic string handling — no LLM involved in an explicit edit.
    Raises ValueError with a user-readable message on bad input.
    """
    text = text.strip()
    if "@" not in text:
        if not text:
            raise ValueError("The title can't be empty")
        return text, None
    title, _, when = text.rpartition("@")
    title, when = title.strip(), when.strip()
    if not title:
        raise ValueError("The title can't be empty")
    if not when:
        return title, None
    try:
        if re.fullmatch(r"\d{1,2}:\d{2}", when):  # bare time -> today
            hour, minute = map(int, when.split(":"))
            dt = datetime.now(tz).replace(hour=hour, minute=minute,
                                          second=0, microsecond=0)
        else:
            dt = datetime.fromisoformat(when)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
    except ValueError:
        raise ValueError(f"Couldn't read '{when}' — use YYYY-MM-DD HH:MM or HH:MM")
    return title, dt.isoformat()


# ---------- the gate ----------

@dataclass
class PendingConfirmation:
    """A request waiting on the user. Call confirm(), confirm_edited(), or cancel()."""
    parsed: dict
    ctx: Context
    preview: str            # e.g. "Reminder: Call Alex — today 14:00 — correct?"
    task_id: int | None = None
    editable: str | None = None   # pre-filled edit line; None = not editable

    def confirm(self) -> Result:
        if self.task_id is not None:
            task = self.ctx.db.get_task(self.task_id)
            # The scheduler may have auto-confirmed it already; don't double-log.
            if task and task["status"] == "pending_confirmation":
                self.ctx.db.set_status(self.task_id, "open")
                self.ctx.db.log_event(self.task_id, "confirmed")
        return dispatch(self.parsed, self.ctx)

    def confirm_edited(self, new_title: str, new_due_at: str | None) -> Result:
        """The user refined the interpretation before confirming. Save their
        version and log a 'corrected' event pairing the transcript with the
        original parse AND the fix — the richest kind of training data."""
        if self.task_id is None:  # nothing pre-saved to edit -> plain confirm
            return self.confirm()
        original = public(self.parsed)
        self.ctx.db.update_task(self.task_id, title=new_title, due_at=new_due_at)
        self.ctx.db.set_status(self.task_id, "open")
        self.ctx.db.log_event(self.task_id, "corrected", {
            "raw_transcript": self.parsed.get("_raw"),
            "original": original,
            "corrected": {"title": new_title, "due_at": new_due_at},
        })
        self.parsed["title"], self.parsed["due_at"] = new_title, new_due_at
        return dispatch(self.parsed, self.ctx)

    def cancel(self) -> Result:
        if self.task_id is not None:
            self.ctx.db.set_status(self.task_id, "cancelled")
            self.ctx.db.log_event(self.task_id, "rejected", {
                "raw_transcript": self.parsed.get("_raw"),
                "parsed": public(self.parsed),
            })
        return Result(message=self.ctx.notify.msg_cancelled())


def gate(parsed: dict, ctx: Context) -> Result | PendingConfirmation:
    """Either dispatches immediately (Result) or returns a PendingConfirmation
    for the API layer to hand to the client."""
    intent = parsed.get("intent")
    if not ctx.config["confirmation"]["mode"] or intent not in GATED_INTENTS:
        return dispatch(parsed, ctx)

    task_id = None
    editable = None
    if intent in PRESAVED_INTENTS:
        task_id = ctx.db.create_task(
            user_id=ctx.user["id"],
            title=parsed.get("title") or "Untitled",
            intent=intent,
            due_at=parsed.get("due_at"),
            source=parsed.get("_source", "text"),
            raw_transcript=parsed.get("_raw"),
            status="pending_confirmation",
            uid=parsed.get("_uid"),
        )
        ctx.db.log_event(task_id, "created", public(parsed))
        parsed["_task_id"] = task_id  # tells the handler not to insert again
        editable = to_editable(parsed, ZoneInfo(ctx.config["timezone"]))
    else:
        task, error = find_one(parsed, ctx)
        if error:
            return error
        parsed["_target_id"] = task["id"]
        parsed["title"] = task["title"]   # shown in the question
        if intent == "snooze_task":
            parsed["due_at"] = parsed.get("due_at") or default_snooze(ctx)

    return PendingConfirmation(
        parsed=parsed, ctx=ctx, preview=ctx.notify.msg_preview(parsed),
        task_id=task_id, editable=editable,
    )
