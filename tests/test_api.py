"""Offline API + scheduler tests: exercise the HTTP surface and the reminder
engine with fake db/brain/stt.

Needs no PostgreSQL, no Ollama, no microphone — runs anywhere:

    pytest tests/test_api.py
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

import api  # noqa: E402
import prefs  # noqa: E402
import scheduler  # noqa: E402
from messages import Messages  # noqa: E402

JACOB = {"Authorization": "Bearer tok-jacob"}   # admin
ANNA = {"Authorization": "Bearer tok-anna"}     # regular user


class FakeDB:
    def __init__(self):
        self.tz = timezone.utc
        self.users = {"tok-jacob": {"id": 1, "name": "Jacob", "is_admin": True},
                      "tok-anna": {"id": 2, "name": "Anna", "is_admin": False}}
        self.settings = {}
        self.tasks, self.events, self.notes, self.n = {}, [], [], 0

    # users
    def get_user_by_token(self, t): return self.users.get(t)

    def create_user(self, name, token, is_admin=False):
        if any(u["name"] == name for u in self.users.values()):
            raise ValueError("duplicate")
        uid = len(self.users) + 1
        self.users[token] = {"id": uid, "name": name, "is_admin": is_admin}
        return uid

    def list_users(self): return sorted(self.users.values(), key=lambda u: u["id"])
    def get_settings(self, uid): return self.settings.get(uid, {})
    def save_settings(self, uid, s): self.settings[uid] = s

    # tasks
    def create_task(self, **kw):
        self.n += 1
        if isinstance(kw.get("due_at"), str):   # real db converts ISO strings
            kw["due_at"] = datetime.fromisoformat(kw["due_at"])
        kw.setdefault("status", "open")
        kw.setdefault("intent", "create_task")
        kw.setdefault("last_reminded_at", None)
        kw.setdefault("reminded_count", 0)
        kw.setdefault("nudge_count", 0)
        kw.setdefault("last_nudged_at", None)
        kw.setdefault("priority", "medium")   # real db column default
        kw.setdefault("notes", None)
        kw.setdefault("checklist", [])
        kw.setdefault("updated_at", datetime.now(timezone.utc))
        kw.setdefault("created_at", datetime.now(timezone.utc))
        self.tasks[self.n] = dict(id=self.n, **kw)
        return self.n

    def get_task(self, i): return self.tasks.get(i)
    def set_status(self, i, s): self.tasks[i]["status"] = s
    def set_priority(self, i, p): self.tasks[i]["priority"] = p
    def set_notes(self, i, n): self.tasks[i]["notes"] = n
    def set_checklist(self, i, items): self.tasks[i]["checklist"] = items
    def complete_task(self, i): self.set_status(i, "done")

    def reopen_task(self, i):
        self.tasks[i].update(status="open", last_reminded_at=None, reminded_count=0)

    def snooze_task(self, i, d):
        self.tasks[i].update(due_at=d, status="snoozed",
                             last_reminded_at=None, reminded_count=0)

    def update_task(self, i, *, title, due_at):
        if isinstance(due_at, str):
            due_at = datetime.fromisoformat(due_at)
        self.tasks[i].update(title=title, due_at=due_at,
                             last_reminded_at=None, reminded_count=0)

    def list_tasks(self, uid, f="today"):
        mine = [t for t in self.tasks.values() if t["user_id"] == uid]
        if f == "done":
            return [t for t in mine if t["status"] == "done"]
        if f == "dismissed":
            return [t for t in mine if t["status"] == "cancelled"]
        if f == "everything":
            return mine
        return [t for t in mine if t["status"] in ("open", "snoozed")]

    def find_open_tasks_by_reference(self, uid, ref, limit=5):
        return [t for t in self.tasks.values() if t["user_id"] == uid
                and t["status"] in ("open", "snoozed")
                and ref.lower() in t["title"].lower()]

    def pending_confirmations_older_than(self, s):
        return [t for t in self.tasks.values() if t["status"] == "pending_confirmation"]

    # scheduler support
    def due_tasks_within(self, minutes):
        limit = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        return [t for t in self.tasks.values()
                if t["status"] in ("open", "snoozed")
                and t.get("due_at") and t["due_at"] <= limit]

    def dateless_open_tasks(self):
        return [t for t in self.tasks.values()
                if t["status"] == "open" and not t.get("due_at")]

    def tasks_between(self, uid, start, end):
        return sorted(
            [t for t in self.tasks.values() if t["user_id"] == uid
             and t.get("due_at") and start <= t["due_at"] < end],
            key=lambda t: t["due_at"])

    def mark_reminded(self, i):
        self.tasks[i]["last_reminded_at"] = datetime.now(timezone.utc)
        self.tasks[i]["reminded_count"] += 1

    def mark_nudged(self, i):
        self.tasks[i]["last_nudged_at"] = datetime.now(timezone.utc)
        self.tasks[i]["nudge_count"] += 1

    # events / reviews
    def list_review_events(self, uid, limit=50): return []
    def log_event(self, i, t, d=None): self.events.append((i, t, d))

    # notification stream (cursor model)
    def add_notification(self, uid, title, body="", task_id=None):
        self.notes.append(dict(id=len(self.notes) + 1, user_id=uid,
                               title=title, body=body,
                               created_at=datetime.now(timezone.utc)))

    def latest_notification_id(self, uid):
        mine = [n["id"] for n in self.notes if n["user_id"] == uid]
        return max(mine) if mine else 0

    def notifications_after(self, uid, after_id, limit=50):
        return [n for n in self.notes
                if n["user_id"] == uid and n["id"] > after_id][:limit]


class FakeBrain:
    def __init__(self):
        self.next = {"intent": "create_task", "title": "T", "due_at": None,
                     "confidence": "high"}
        self.learned = []

    def parse(self, text, user_id=None, now=None): return dict(self.next)

    def learn(self, input_text, output, user_id):
        self.learned.append((input_text, output, user_id))


class FakeSTT:
    def available(self): return True
    def transcribe(self, audio): return "remind me to call Alex at 2"


CFG = {"timezone": "UTC", "confirmation": {"mode": True, "timeout_seconds": 120}}


@pytest.fixture()
def client():
    api.db = FakeDB()
    api.brain = FakeBrain()
    api.config = CFG
    api.messages = Messages(CFG)
    api.stt = FakeSTT()
    api._pending.clear()
    return TestClient(api.app)


# ---------------- HTTP surface ----------------

def test_health_and_auth(client):
    assert client.get("/api/health").json() == {"status": "ok"}
    assert client.post("/api/requests", json={"text": "x"}).status_code == 401
    assert client.get("/api/me", headers=JACOB).json() == {
        "id": 1, "name": "Jacob", "is_admin": True}


def test_sign_in_with_a_code(client, monkeypatch):
    api._codes.clear()
    def new(who=JACOB): return client.post("/api/login/code", headers=who).json()["code"]
    def login(code): return client.post("/api/login", json={"code": code})

    assert client.post("/api/login/code").status_code == 401     # signed-in devices only
    code = new()
    assert login(f"{code[:3]} {code[3:]}").json() == {"token": "tok-jacob"}
    assert login(code).status_code == 400                        # works once

    old, code, anna = new(), new(), new(ANNA)                    # a new code replaces the old
    if old not in (code, anna):
        assert login(old).status_code == 400
    assert login(anna).json() == {"token": "tok-anna"}
    now = api.time.time()
    monkeypatch.setattr(api.time, "time", lambda: now + 301)
    assert login(code).status_code == 400                        # expired
    monkeypatch.undo()

    code = new()
    wrong = [f"{n:06d}" for n in range(10) if f"{n:06d}" != code][:5]
    assert all(login(w).status_code == 400 for w in wrong)
    assert login(code).status_code == 400                        # guessing cancels it


def test_pending_confirm_edit_and_isolation(client):
    api.brain.next = {"intent": "create_task", "title": "Apply for jobs",
                      "due_at": None, "confidence": "medium"}
    r = client.post("/api/requests", json={"text": "apply for jobs"}, headers=JACOB).json()
    assert r["kind"] == "pending" and r["editable"] == "Apply for jobs"
    pid = r["pending_id"]

    assert client.post(f"/api/pending/{pid}/confirm", json={}, headers=ANNA).status_code == 404
    bad = client.post(f"/api/pending/{pid}/confirm",
                      json={"edited_line": "Jobs @ half past nine"}, headers=JACOB)
    assert bad.status_code == 400
    good = client.post(f"/api/pending/{pid}/confirm",
                       json={"edited_line": "Apply for at least 5 jobs @ 18:00"},
                       headers=JACOB).json()
    assert good["ok"]
    task = api.db.tasks[1]
    assert task["status"] == "open" and task["title"] == "Apply for at least 5 jobs"
    assert any(e[1] == "corrected" for e in api.db.events)
    # The correction was harvested into the example library (auto-learning).
    assert len(api.brain.learned) == 1
    text, output, uid = api.brain.learned[0]
    assert text == "apply for jobs" and uid == 1
    assert output["title"] == "Apply for at least 5 jobs"
    assert output["due_at"].startswith("<TODAY>T18:00")  # generalized, not absolute


def test_task_filters_and_overdue_flag(client):
    now = datetime.now(timezone.utc)
    api.db.create_task(user_id=1, title="Old thing",
                       due_at=now - timedelta(hours=2), source="text",
                       raw_transcript=None)
    api.db.create_task(user_id=1, title="Finished",
                       due_at=None, source="text", raw_transcript=None, status="done")
    assert client.get("/api/tasks?filter=bogus", headers=JACOB).status_code == 400
    open_rows = client.get("/api/tasks?filter=all", headers=JACOB).json()["tasks"]
    assert len(open_rows) == 1 and open_rows[0]["overdue"] is True
    assert open_rows[0]["editable"].startswith("Old thing @ ")
    done_rows = client.get("/api/tasks?filter=done", headers=JACOB).json()["tasks"]
    assert len(done_rows) == 1 and done_rows[0]["status"] == "done"
    everything = client.get("/api/tasks?filter=everything", headers=JACOB).json()["tasks"]
    assert len(everything) == 2


def test_edit_task(client):
    now = datetime.now(timezone.utc)
    tid = api.db.create_task(user_id=1, title="Call Alex",
                             due_at=now + timedelta(hours=1), source="text",
                             raw_transcript=None, reminded_count=2)
    # another user can't edit it
    assert client.put(f"/api/tasks/{tid}", headers=ANNA,
                      json={"edited_line": "Hijacked"}).status_code == 404
    # bad time is rejected with a readable message
    bad = client.put(f"/api/tasks/{tid}", headers=JACOB,
                     json={"edited_line": "Call Alex @ half nine"})
    assert bad.status_code == 400
    # good edit changes title + time, resets reminder counters, logs 'edited'
    r = client.put(f"/api/tasks/{tid}", headers=JACOB,
                   json={"edited_line": "Call Alexandra @ 2030-01-05 09:30"}).json()
    assert r["ok"] and "Alexandra" in r["message"]
    task = api.db.tasks[tid]
    assert task["title"] == "Call Alexandra"
    assert task["due_at"].year == 2030 and task["reminded_count"] == 0
    assert any(e[1] == "edited" and e[2]["before"]["title"] == "Call Alex"
               for e in api.db.events)
    # done tasks can't be edited
    api.db.set_status(tid, "done")
    assert client.put(f"/api/tasks/{tid}", headers=JACOB,
                      json={"edited_line": "X"}).status_code == 400


def test_notification_stream_cursor(client):
    # First call without a cursor: returns the starting point, no replay.
    r = client.get("/api/notifications", headers=JACOB).json()
    assert r == {"latest_id": 0, "notifications": []}

    api.db.add_notification(1, "Reminder", "Call Alex — today 14:00")
    api.db.add_notification(1, "Reminder", "Stretch — today 15:00")
    api.db.add_notification(2, "Reminder", "Anna's thing")

    # Two devices, each with their own cursor, both get both notifications.
    for _device in ("tray", "browser"):
        r = client.get("/api/notifications?after=0", headers=JACOB).json()
        assert [n["body"] for n in r["notifications"]] == \
            ["Call Alex — today 14:00", "Stretch — today 15:00"]
        assert r["latest_id"] == 2

    # Advancing the cursor stops re-delivery; Anna only sees her own.
    r = client.get("/api/notifications?after=2", headers=JACOB).json()
    assert r["notifications"] == [] and r["latest_id"] == 2
    r = client.get("/api/notifications?after=0", headers=ANNA).json()
    assert len(r["notifications"]) == 1 and r["notifications"][0]["body"] == "Anna's thing"


def test_settings_roundtrip_and_validation(client):
    s = client.get("/api/settings", headers=JACOB).json()["settings"]
    assert s["notify_from"] == "08:00" and s["reremind_max"] == 3
    r = client.put("/api/settings", headers=JACOB,
                   json={"settings": {"notify_from": "07:30", "reremind_max": 5}}).json()
    assert r["settings"]["notify_from"] == "07:30" and r["settings"]["reremind_max"] == 5
    assert client.put("/api/settings", headers=JACOB,
                      json={"settings": {"notify_from": "25:99"}}).status_code == 400


def test_calendar_endpoint(client):
    # a done task on the 10th and an open one on the 20th of a fixed month
    api.db.create_task(user_id=1, title="Past thing", status="done",
                       due_at=datetime(2030, 5, 10, 9, 0, tzinfo=timezone.utc),
                       source="text", raw_transcript=None)
    api.db.create_task(user_id=1, title="Future thing",
                       due_at=datetime(2030, 5, 20, 15, 30, tzinfo=timezone.utc),
                       source="text", raw_transcript=None)
    api.db.create_task(user_id=2, title="Anna's",
                       due_at=datetime(2030, 5, 20, 10, 0, tzinfo=timezone.utc),
                       source="text", raw_transcript=None)
    r = client.get("/api/calendar?year=2030&month=5", headers=JACOB).json()
    assert len(r["tasks"]) == 2  # Anna's excluded
    days = {t["day"]: t for t in r["tasks"]}
    assert days[10]["status"] == "done" and days[20]["time"] == "15:30"
    # empty month + validation
    assert client.get("/api/calendar?year=2030&month=6", headers=JACOB).json()["tasks"] == []
    assert client.get("/api/calendar?year=2030&month=13", headers=JACOB).status_code == 400


def test_week_endpoint_and_quick_add(client):
    # a timed task inside the week, one outside, and a dateless one
    api.db.create_task(user_id=1, title="In week",
                       due_at=datetime(2030, 5, 8, 14, 30, tzinfo=timezone.utc),
                       source="text", raw_transcript=None)
    api.db.create_task(user_id=1, title="Next week",
                       due_at=datetime(2030, 5, 15, 9, 0, tzinfo=timezone.utc),
                       source="text", raw_transcript=None)
    api.db.create_task(user_id=1, title="Dateless", due_at=None,
                       source="text", raw_transcript=None)
    r = client.get("/api/week?start=2030-05-06", headers=JACOB).json()  # Mon 6 May 2030
    assert len(r["tasks"]) == 1
    t = r["tasks"][0]
    assert t["date"] == "2030-05-08" and t["hour"] == 14 and t["minute"] == 30
    assert [d["title"] for d in r["dateless"]] == ["Dateless"]
    assert client.get("/api/week?start=notadate", headers=JACOB).status_code == 400

    # quick-add: deterministic creation from the slot-click line
    r = client.post("/api/tasks", headers=JACOB,
                    json={"edited_line": "Water plants @ 2030-05-07 08:00"}).json()
    assert r["ok"] and "Water plants" in r["message"]
    created = api.db.tasks[r["task_id"]]
    assert created["intent"] == "create_reminder" and created["due_at"].hour == 8
    # bad line -> 400 with readable message
    assert client.post("/api/tasks", headers=JACOB,
                       json={"edited_line": " @ 2030-05-07 08:00"}).status_code == 400


def test_transcribe(client):
    r = client.post("/api/transcribe", content=b"fake-audio", headers=JACOB)
    assert r.status_code == 200 and "Alex" in r.json()["text"]
    api.stt = None
    assert client.post("/api/transcribe", content=b"x", headers=JACOB).status_code == 501


def test_checklist(client):
    tid = api.db.create_task(user_id=1, title="Pack for trip", due_at=None,
                             source="text", raw_transcript=None)
    # default: empty checklist in serialization
    row = client.get("/api/tasks?filter=all", headers=JACOB).json()["tasks"][0]
    assert row["checklist"] == []
    # ownership
    assert client.post(f"/api/tasks/{tid}/checklist",
                       json={"items": [{"text": "socks"}]}, headers=ANNA).status_code == 404
    # set items — blanks dropped, types coerced, all_done computed
    r = client.post(f"/api/tasks/{tid}/checklist", headers=JACOB, json={"items": [
        {"text": "  socks  ", "done": False},
        {"text": "", "done": True},              # dropped
        {"text": "charger", "done": 1},          # coerced to bool
    ]}).json()
    assert r["ok"] and r["all_done"] is False
    assert r["checklist"] == [{"text": "socks", "done": False},
                              {"text": "charger", "done": True}]
    assert api.db.tasks[tid]["checklist"][0]["text"] == "socks"
    # all done → all_done true
    r2 = client.post(f"/api/tasks/{tid}/checklist", headers=JACOB, json={"items": [
        {"text": "socks", "done": True}, {"text": "charger", "done": True}]}).json()
    assert r2["all_done"] is True
    # bad payload
    assert client.post(f"/api/tasks/{tid}/checklist",
                       json={"items": "nope"}, headers=JACOB).status_code == 400
    # carried in week + calendar payloads
    api.db.create_task(user_id=1, title="Timed",
                       due_at=datetime(2030, 5, 8, 9, 0, tzinfo=timezone.utc),
                       source="text", raw_transcript=None,
                       checklist=[{"text": "a", "done": True}])
    wk = client.get("/api/week?start=2030-05-06", headers=JACOB).json()["tasks"][0]
    assert wk["checklist"] == [{"text": "a", "done": True}]


def test_reopen(client):
    tid = api.db.create_task(user_id=1, title="Finished thing", status="done",
                             due_at=None, source="text", raw_transcript=None,
                             reminded_count=4)
    # ownership + only-closed rules
    assert client.post(f"/api/tasks/{tid}/reopen", json={}, headers=ANNA).status_code == 404
    r = client.post(f"/api/tasks/{tid}/reopen", json={}, headers=JACOB).json()
    assert r["ok"] and "Finished thing" in r["message"]
    t = api.db.tasks[tid]
    assert t["status"] == "open" and t["reminded_count"] == 0
    # already-open can't be reopened
    assert client.post(f"/api/tasks/{tid}/reopen", json={}, headers=JACOB).status_code == 400
    # dismissed can be reopened too
    d = api.db.create_task(user_id=1, title="Nope", status="cancelled",
                           due_at=None, source="text", raw_transcript=None)
    assert client.post(f"/api/tasks/{d}/reopen", json={}, headers=JACOB).json()["ok"]
    assert api.db.tasks[d]["status"] == "open"


def test_priority_and_notes(client):
    tid = api.db.create_task(user_id=1, title="Ship it",
                             due_at=datetime(2030, 5, 8, 9, 0, tzinfo=timezone.utc),
                             source="text", raw_transcript=None)
    # default priority is medium, no notes
    row = client.get("/api/tasks?filter=all", headers=JACOB).json()["tasks"][0]
    assert row["priority"] == "medium" and row["notes"] == ""

    # set priority (valid), ownership + validation enforced
    assert client.post(f"/api/tasks/{tid}/priority", json={"priority": "high"},
                       headers=ANNA).status_code == 404
    assert client.post(f"/api/tasks/{tid}/priority", json={"priority": "urgent"},
                       headers=JACOB).status_code == 400
    r = client.post(f"/api/tasks/{tid}/priority", json={"priority": "high"},
                    headers=JACOB).json()
    assert r["ok"] and api.db.tasks[tid]["priority"] == "high"

    # notes: set, then reflected in serialization; clear allowed
    assert client.post(f"/api/tasks/{tid}/notes", json={"notes": "waiting on approval"},
                       headers=ANNA).status_code == 404
    client.post(f"/api/tasks/{tid}/notes", json={"notes": "waiting on approval"},
                headers=JACOB)
    assert api.db.tasks[tid]["notes"] == "waiting on approval"
    row = client.get("/api/tasks?filter=all", headers=JACOB).json()["tasks"][0]
    assert row["priority"] == "high" and row["notes"] == "waiting on approval"
    client.post(f"/api/tasks/{tid}/notes", json={"notes": ""}, headers=JACOB)
    assert api.db.tasks[tid]["notes"] == ""

    # week + calendar payloads carry priority/notes too
    wk = client.get("/api/week?start=2030-05-06", headers=JACOB).json()["tasks"][0]
    assert wk["priority"] == "high" and "notes" in wk
    cal = client.get("/api/calendar?year=2030&month=5", headers=JACOB).json()["tasks"][0]
    assert cal["priority"] == "high" and "notes" in cal


def test_admin_guard(client):
    assert client.get("/api/admin/users", headers=ANNA).status_code == 403
    r = client.post("/api/admin/users", json={"name": "Bob"}, headers=JACOB).json()
    assert r["name"] == "Bob" and len(r["token"]) > 20


def test_admin_restart(client):
    fired = []
    api.restart_fn = lambda: fired.append(1)   # never exec the test process!
    assert client.post("/api/admin/restart", headers=ANNA).status_code == 403
    r = client.post("/api/admin/restart", headers=JACOB).json()
    assert r["ok"] and "Restarting" in r["message"]


# ---------------- reminder engine ----------------

ALWAYS = {"notify_from": "00:00", "notify_until": "23:59"}  # window pinned open
# (tests must not depend on the wall-clock time they run at)


def make_env():
    db = FakeDB()
    db.save_settings(1, dict(ALWAYS))
    return db, prefs.build_defaults(CFG), Messages(CFG)


def test_due_reminder_fires_and_repeats():
    db, defaults, messages = make_env()
    tid = db.create_task(user_id=1, title="Call Alex", intent="create_reminder",
                         due_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                         source="text", raw_transcript=None)
    scheduler.due_reminders(db, defaults, messages)
    assert db.tasks[tid]["reminded_count"] == 1
    assert len(db.notes) == 1 and db.notes[0]["title"] == "Reminder"
    scheduler.due_reminders(db, defaults, messages)
    assert db.tasks[tid]["reminded_count"] == 1
    db.tasks[tid]["last_reminded_at"] = datetime.now(timezone.utc) - timedelta(minutes=16)
    scheduler.due_reminders(db, defaults, messages)
    assert db.tasks[tid]["reminded_count"] == 2
    db.tasks[tid]["reminded_count"] = 4
    db.tasks[tid]["last_reminded_at"] = datetime.now(timezone.utc) - timedelta(hours=5)
    before = len(db.notes)
    scheduler.due_reminders(db, defaults, messages)
    assert len(db.notes) == before


def test_reminder_respects_quiet_hours_and_lead():
    db, defaults, messages = make_env()
    tid = db.create_task(user_id=1, title="Early bird", intent="create_reminder",
                         due_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                         source="text", raw_transcript=None)
    hour = (datetime.now(timezone.utc).hour + 3) % 24
    db.save_settings(1, {"notify_from": f"{hour:02d}:00",
                         "notify_until": f"{hour:02d}:01"})
    scheduler.due_reminders(db, defaults, messages)
    assert db.tasks[tid]["reminded_count"] == 0 and not db.notes
    db.save_settings(1, dict(ALWAYS, remind_lead_minutes=15))
    db.tasks[tid]["due_at"] = datetime.now(timezone.utc) + timedelta(minutes=10)
    scheduler.due_reminders(db, defaults, messages)
    assert db.tasks[tid]["reminded_count"] == 1


def test_nudges_backoff_and_toggle():
    db, defaults, messages = make_env()
    tid = db.create_task(user_id=1, title="Dateless",
                         due_at=None, source="text", raw_transcript=None)
    scheduler.nudge_dateless(db, defaults, messages)
    assert db.tasks[tid]["nudge_count"] == 0
    db.tasks[tid]["updated_at"] = datetime.now(timezone.utc) - timedelta(hours=4)
    scheduler.nudge_dateless(db, defaults, messages)
    assert db.tasks[tid]["nudge_count"] == 1
    db.tasks[tid]["last_nudged_at"] = datetime.now(timezone.utc) - timedelta(hours=4)
    scheduler.nudge_dateless(db, defaults, messages)
    assert db.tasks[tid]["nudge_count"] == 1
    db.save_settings(1, dict(ALWAYS, nudges_enabled=False))
    db.tasks[tid]["last_nudged_at"] = datetime.now(timezone.utc) - timedelta(days=2)
    scheduler.nudge_dateless(db, defaults, messages)
    assert db.tasks[tid]["nudge_count"] == 1


def test_learn_guard_against_unspoken_entities():
    from brain import introduces_new_entities
    # User replaced "the client" with a name never spoken -> must NOT learn.
    assert introduces_new_entities("call the client at 2", "Call Marco")
    # All corrected words were actually spoken -> safe to learn.
    assert not introduces_new_entities(
        "I have to apply for at least 5 jobs by the end of today",
        "Apply for at least 5 jobs")
    # Case and small words don't trip the guard.
    assert not introduces_new_entities("remind me to call Alex at 2", "Call Alex")
    assert not introduces_new_entities("buy milk", None)


def test_generalize_due():
    from brain import generalize_due
    tz = timezone.utc
    now = datetime(2026, 7, 5, 10, 0, tzinfo=tz)
    assert generalize_due(None, tz, now) is None
    assert generalize_due("2026-07-05T18:00:00+00:00", tz, now) == "<TODAY>T18:00:00<TZ>"
    assert generalize_due("2026-07-06T09:30:00+00:00", tz, now) == "<TOMORROW>T09:30:00<TZ>"
    # further out stays absolute
    assert generalize_due("2026-08-01T09:00:00+00:00", tz, now) == "2026-08-01T09:00:00+00:00"


def test_notify_window_helper():
    s = {"notify_from": "08:00", "notify_until": "21:00"}
    assert prefs.in_notify_window(datetime(2026, 7, 4, 12, 0), s)
    assert not prefs.in_notify_window(datetime(2026, 7, 4, 23, 0), s)
    crossing = {"notify_from": "22:00", "notify_until": "07:00"}
    assert prefs.in_notify_window(datetime(2026, 7, 4, 23, 30), crossing)
    assert not prefs.in_notify_window(datetime(2026, 7, 4, 12, 0), crossing)
    # start == end means "always allowed", not a zero-length window
    always = {"notify_from": "00:00", "notify_until": "00:00"}
    assert prefs.in_notify_window(datetime(2026, 7, 4, 3, 0), always)
    assert prefs.in_notify_window(datetime(2026, 7, 4, 15, 0), always)


def test_web_page_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Plate" in r.text
    assert "saveEdit" in r.text and "startSync" in r.text
    assert f'VERSION = "{api._page_version()}"' in r.text   # so open pages can update
    # What the page needs to open without the server. Browsers refuse a service
    # worker that isn't served as JavaScript.
    for name in ("offline.js", "sw.js"):
        assert client.get("/" + name).headers["content-type"].startswith("text/javascript")
    assert client.get("/manifest.webmanifest").json()["start_url"] == "./"
