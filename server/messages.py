"""Every user-facing STRING lives here (the server composes text; clients
just display it). One place to edit wording also makes a future localization
(e.g. Italian) trivial.

Handlers never format their own strings — they call methods on ctx.notify,
which is an instance of this class.
"""

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)


class Messages:
    def __init__(self, cfg: dict):
        self.tz = ZoneInfo(cfg["timezone"])

    # ---------- formatting helpers ----------

    def format_due(self, due_at) -> str:
        """'today 14:00', 'tomorrow 09:00', 'Mon 06 Jul 09:00', or 'no due date'."""
        if due_at is None:
            return "no due date"
        if isinstance(due_at, str):
            due_at = datetime.fromisoformat(due_at)
        if due_at.tzinfo is None:
            due_at = due_at.replace(tzinfo=self.tz)
        due = due_at.astimezone(self.tz)
        today = datetime.now(self.tz).date()
        if due.date() == today:
            return f"today {due:%H:%M}"
        if due.date() == today + timedelta(days=1):
            return f"tomorrow {due:%H:%M}"
        return f"{due:%a %d %b %H:%M}"

    def describe(self, parsed: dict) -> str:
        """One-line description of a parsed request, for previews and toasts."""
        intent = parsed.get("intent")
        title = parsed.get("title") or parsed.get("task_reference") or "?"
        due = self.format_due(parsed.get("due_at"))
        if intent == "create_reminder":
            return f"Reminder: {title} — {due}"
        if intent == "create_task":
            return f"Task: {title} — {due}"
        if intent == "complete_task":
            return f"Mark done: {title}"
        if intent == "snooze_task":
            return f"Snooze: {title} — until {due}"
        return title

    # ---------- message templates ----------

    def msg_preview(self, parsed: dict) -> str:
        return f"{self.describe(parsed)} — correct?"

    def msg_added(self, parsed: dict) -> str:
        return f"Added — {self.describe(parsed)}"

    def msg_edited(self, parsed: dict) -> str:
        return f"Updated — {self.describe(parsed)}"

    def msg_cancelled(self) -> str:
        return "Cancelled — nothing saved."

    def msg_completed(self, task: dict) -> str:
        return f"Done: {task['title']}"

    def msg_snoozed(self, task: dict, new_due_at) -> str:
        return f"Snoozed: {task['title']} — until {self.format_due(new_due_at)}"

    def msg_not_found(self, reference: str) -> str:
        return f"Couldn't find an open task matching '{reference}'."

    def msg_ambiguous(self, matches: list[dict]) -> str:
        titles = "; ".join(t["title"] for t in matches)
        return f"Which one did you mean? {titles}"

    def msg_task_list(self, rows: list[dict], filter_: str) -> str:
        if not rows:
            return "Nothing open — you're all clear."
        label = {"today": "today", "overdue": "overdue", "all": "open"}.get(filter_, filter_)
        lines = [f"{len(rows)} item(s) {label}:"]
        for t in rows:
            lines.append(f"• {t['title']} — {self.format_due(t['due_at'])}")
        return "\n".join(lines)

    def msg_unknown(self) -> str:
        return "Sorry, I didn't catch that — could you rephrase?"

    def msg_error(self) -> str:
        return "Something went wrong — check the server log for details."

    def msg_auto_confirmed(self, task: dict) -> str:
        return f"Auto-confirmed (no answer): {task['title']} — {self.format_due(task['due_at'])}"

    def msg_reminder(self, task: dict) -> str:
        return f"{task['title']} — {self.format_due(task['due_at'])}"

    def msg_nudge(self, task: dict) -> str:
        return f"{task['title']} — still open, no due date. Do, snooze, or dismiss it."
