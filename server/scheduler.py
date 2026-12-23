"""Background jobs (APScheduler runs them on threads inside the server).

The follow-up loop — the part that makes Plate an assistant rather than a
task log:

1. auto_confirm_pending (30 s): unanswered confirmations become real tasks.
2. due_reminders (30 s): fire reminders for due tasks, honoring each user's
   lead time, re-remind pacing, and notification window (see prefs.py).
3. nudge_dateless (10 min): poke about open tasks without a due date, with a
   growing interval so it never becomes spam.

Jobs never talk to clients directly — they write rows into the notifications
outbox (db.add_notification) and clients pick them up by polling.
"""

import logging
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler

import prefs

log = logging.getLogger(__name__)


def _user_prefs(db, defaults: dict, cache: dict, user_id: int) -> dict:
    if user_id not in cache:
        cache[user_id] = prefs.merge(defaults, db.get_settings(user_id))
    return cache[user_id]


def auto_confirm_pending(db, cfg, messages) -> None:
    """Unanswered confirmations become real tasks after the timeout.
    Rationale: a lost reminder is worse than an occasionally wrong one —
    the user may simply be away from the desk."""
    timeout = int(cfg["confirmation"]["timeout_seconds"])
    for task in db.pending_confirmations_older_than(timeout):
        db.set_status(task["id"], "open")
        db.log_event(task["id"], "auto_confirmed")
        db.add_notification(task["user_id"], "Auto-confirmed",
                            messages.msg_auto_confirmed(task), task_id=task["id"])
        log.info("auto-confirmed task %s (%s)", task["id"], task["title"])


def due_reminders(db, defaults: dict, messages) -> None:
    """Fire reminders for tasks at (or near) their due time.

    Per task: first reminder at due_at minus the user's lead time; then a
    repeat every reremind_minutes while unanswered, up to reremind_max extra
    times; after that the task just shows as overdue in lists. Nothing fires
    outside the user's notification window — it fires when the window opens.
    """
    now = datetime.now(db.tz)
    cache: dict = {}
    for task in db.due_tasks_within(60):  # 60 = max supported lead time
        p = _user_prefs(db, defaults, cache, task["user_id"])
        if not prefs.in_notify_window(now, p):
            continue
        lead = timedelta(minutes=p["remind_lead_minutes"])
        if task["due_at"] - lead > now:
            continue  # not yet time, even with the lead

        count = task["reminded_count"]
        if count == 0:
            fire = True
        elif count <= p["reremind_max"]:
            gap = timedelta(minutes=p["reremind_minutes"])
            fire = task["last_reminded_at"] is not None and \
                now - task["last_reminded_at"] >= gap
        else:
            fire = False  # gave up; lists show it as overdue

        if fire:
            db.add_notification(task["user_id"], "Reminder",
                                messages.msg_reminder(task), task_id=task["id"])
            db.log_event(task["id"], "reminded", {"count": count + 1})
            db.mark_reminded(task["id"])
            log.info("reminded task %s (%s), count %s",
                     task["id"], task["title"], count + 1)


def nudge_dateless(db, defaults: dict, messages) -> None:
    """Poke about open tasks with no due date. The interval grows:
    first after nudge_first_hours, then *backoff each time (3h, 6h, 12h...)."""
    now = datetime.now(db.tz)
    cache: dict = {}
    for task in db.dateless_open_tasks():
        p = _user_prefs(db, defaults, cache, task["user_id"])
        if not p["nudges_enabled"] or not prefs.in_notify_window(now, p):
            continue
        interval = timedelta(
            hours=p["nudge_first_hours"] * (p["nudge_backoff"] ** task["nudge_count"]))
        anchor = task["last_nudged_at"] or task["updated_at"] or task["created_at"]
        if now - anchor < interval:
            continue
        db.add_notification(task["user_id"], "Still open",
                            messages.msg_nudge(task), task_id=task["id"])
        db.log_event(task["id"], "nudged", {"count": task["nudge_count"] + 1})
        db.mark_nudged(task["id"])
        log.info("nudged task %s (%s)", task["id"], task["title"])


def start(db, cfg, messages) -> BackgroundScheduler:
    defaults = prefs.build_defaults(cfg)
    sched = BackgroundScheduler(timezone=cfg["timezone"])
    sched.add_job(auto_confirm_pending, "interval", seconds=30,
                  args=[db, cfg, messages], id="auto_confirm")
    sched.add_job(due_reminders, "interval", seconds=30,
                  args=[db, defaults, messages], id="due_reminders")
    sched.add_job(nudge_dateless, "interval", minutes=10,
                  args=[db, defaults, messages], id="nudges")
    sched.start()
    return sched
