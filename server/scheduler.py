"""Background jobs (APScheduler runs them on a thread inside the server).

Phase 1: only the pending-confirmation timeout.
Phase 3 adds: due reminders, nudges for dateless tasks, quiet hours.

Jobs never talk to clients directly — they write rows into the notifications
outbox (db.add_notification) and clients pick them up by polling.
"""

import logging

from apscheduler.schedulers.background import BackgroundScheduler

log = logging.getLogger(__name__)


def auto_confirm_pending(db, cfg, messages) -> None:
    """Unanswered confirmations become real tasks after the timeout.
    Rationale: a lost reminder is worse than an occasionally wrong one —
    the user may simply be away from the desk."""
    timeout = int(cfg["confirmation"]["timeout_seconds"])
    for task in db.pending_confirmations_older_than(timeout):
        db.set_status(task["id"], "open")
        db.log_event(task["id"], "auto_confirmed")
        db.add_notification(task["user_id"], "Auto-confirmed",
                            messages.msg_auto_confirmed(task))
        log.info("auto-confirmed task %s (%s)", task["id"], task["title"])


def start(db, cfg, messages) -> BackgroundScheduler:
    sched = BackgroundScheduler(timezone=cfg["timezone"])
    sched.add_job(auto_confirm_pending, "interval", seconds=30,
                  args=[db, cfg, messages], id="auto_confirm")
    # Phase 3 jobs register here: due_reminders (30 s), nudges (10 min).
    sched.start()
    return sched
