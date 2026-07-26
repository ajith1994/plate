"""Per-user notification preferences.

Each user's overrides live in users.settings (a JSONB column); anything they
haven't set falls back to the defaults below (optionally seeded from the
server's config.yaml). Users edit these in the web UI's Settings tab.

Semantics:
- notify_from / notify_until: notifications are delivered only inside this
  daily window ("quiet hours" outside it). A reminder that comes due during
  quiet hours fires when the window opens again.
- remind_lead_minutes: how many minutes BEFORE the due time to remind (0 = at
  the due time). Capped at 60.
- reremind_minutes / reremind_max: an unanswered reminder repeats every N
  minutes, at most reremind_max extra times, then the task just shows as
  overdue in lists.
- nudges_*: dateless open tasks get a periodic "still open" poke with a
  growing interval (first_hours, then *backoff, *backoff², ...).
"""

import re
from datetime import datetime

DEFAULTS = {
    "notify_from": "08:00",
    "notify_until": "21:00",
    "remind_lead_minutes": 0,
    "reremind_minutes": 15,
    "reremind_max": 3,
    "nudges_enabled": True,
    "nudge_first_hours": 3.0,
    "nudge_backoff": 2.0,
}

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


def build_defaults(cfg: dict) -> dict:
    """Server-wide defaults, optionally seeded from config.yaml's old
    notifications/nudges sections so existing configs keep working."""
    d = dict(DEFAULTS)
    quiet = (cfg.get("notifications") or {}).get("quiet_hours") or {}
    if quiet.get("start"):
        d["notify_from"] = quiet["start"]
    if quiet.get("end"):
        d["notify_until"] = quiet["end"]
    nudges = cfg.get("nudges") or {}
    if nudges.get("first_after_hours"):
        d["nudge_first_hours"] = float(nudges["first_after_hours"])
    if nudges.get("backoff_multiplier"):
        d["nudge_backoff"] = float(nudges["backoff_multiplier"])
    return d


def merge(defaults: dict, user_settings: dict | None) -> dict:
    merged = dict(defaults)
    for key, value in (user_settings or {}).items():
        if key in DEFAULTS:
            merged[key] = value
    return merged


def clean(raw: dict) -> dict:
    """Validate settings from the API. Returns only known keys with sane
    values; raises ValueError with a user-readable message otherwise."""
    out = {}
    for key, value in (raw or {}).items():
        if key not in DEFAULTS:
            continue  # silently drop unknown keys
        if key in ("notify_from", "notify_until"):
            if not isinstance(value, str) or not _TIME_RE.match(value):
                raise ValueError(f"{key} must be a time like 08:00")
            out[key] = value
        elif key == "nudges_enabled":
            out[key] = bool(value)
        elif key in ("remind_lead_minutes", "reremind_minutes", "reremind_max"):
            try:
                n = int(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be a whole number")
            limits = {"remind_lead_minutes": (0, 60),
                      "reremind_minutes": (1, 1440),
                      "reremind_max": (0, 20)}[key]
            if not limits[0] <= n <= limits[1]:
                raise ValueError(f"{key} must be between {limits[0]} and {limits[1]}")
            out[key] = n
        else:  # nudge_first_hours, nudge_backoff
            try:
                f = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be a number")
            if not 0.1 <= f <= 168:
                raise ValueError(f"{key} must be between 0.1 and 168")
            out[key] = f
    return out


def in_notify_window(now: datetime, settings: dict) -> bool:
    """Is `now` inside the user's allowed notification window?
    Handles windows that cross midnight (e.g. 22:00 -> 07:00).
    Identical start and end (e.g. 00:00 -> 00:00) means "always allowed" —
    that's what a user setting both to the same time invariably intends."""
    current = now.strftime("%H:%M")
    start, end = settings["notify_from"], settings["notify_until"]
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end
