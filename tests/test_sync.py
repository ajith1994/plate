"""Offline sync against a real PostgreSQL, because the rules live partly in the
database (see the trigger in schema.sql).

Uses the server from your config.yaml but its OWN database, "plate_test", which
is created and deleted by the test. Your tasks are never touched. Skips when
PostgreSQL isn't running.
"""

import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest
import yaml
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

import api  # noqa: E402
import scheduler  # noqa: E402
from db import Database  # noqa: E402
from messages import Messages  # noqa: E402
from models import BrainError, UnusableReply  # noqa: E402

TEST_DB = "plate_test"
TZ = ZoneInfo("Europe/Rome")
CFG = {"timezone": "Europe/Rome", "confirmation": {"mode": True, "timeout_seconds": 120}}


def ms(): return int(time.time() * 1000)
def new_uid(): return str(uuid.uuid4())


@pytest.fixture(scope="session")
def database():
    path = SERVER_DIR / "config.yaml"
    if not path.exists():
        pytest.skip("no server/config.yaml")
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    d = cfg["database"]
    try:
        admin = psycopg.connect(host=d["host"], port=d["port"], dbname=d["dbname"],
                                user=d["user"], password=d["password"],
                                autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as e:
        pytest.skip(f"PostgreSQL is not running: {e}")
    admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
    # template0 = PostgreSQL's untouched blueprint. The usual one, template1, is
    # refused after a Docker image update that changed its sorting rules.
    admin.execute(f"CREATE DATABASE {TEST_DB} TEMPLATE template0")
    db = Database({**cfg, **CFG, "database": {**d, "dbname": TEST_DB}})
    db.apply_schema()
    db.apply_schema()   # every start applies it again
    yield db
    db.close()
    admin.execute(f"DROP DATABASE {TEST_DB} WITH (FORCE)")
    admin.close()


class FakeBrain:
    def __init__(self): self.next, self.calls, self.learned = {}, [], []

    def parse(self, text, user_id=None, now=None):
        self.calls.append((text, now))
        if isinstance(self.next, Exception):
            raise self.next
        return dict(self.next)

    def learn(self, *a): self.learned.append(a)


class Device:
    """A phone or laptop: a cursor and a login."""
    def __init__(self, token):
        self.http = TestClient(api.app, headers={"Authorization": f"Bearer {token}"})
        self.since = 0

    def sync(self, *changes, clock=0, **extra):
        r = self.http.post("/api/sync", json={
            "since": self.since, "now": ms() + clock, "changes": list(changes), **extra})
        assert r.status_code == 200, r.text
        out = r.json()
        self.since = out["cursor"]
        out["by_uid"] = {t["uid"]: t for t in out["tasks"]}
        return out


@pytest.fixture()
def world(database):
    api.db, api.brain, api.config = database, FakeBrain(), CFG
    api.messages, api.stt = Messages(CFG), None
    api._pending.clear()
    token = new_uid()
    uid = database.create_user(f"user-{token}", token)
    return database, uid, token


def change(uid, at=None, **fields):
    return {"uid": uid, "at": at or ms(), "fields": fields}


def test_first_sync_sends_everything_then_only_changes(world):
    db, user, token = world
    a = db.create_task(user_id=user, title="A", intent="create_task", due_at=None,
                       source="text", raw_transcript=None)
    db.create_task(user_id=user, title="B", intent="create_task", due_at=None,
                   source="text", raw_transcript=None)
    phone = Device(token)
    first = phone.sync()
    assert [t["title"] for t in first["tasks"]] == ["A", "B"] and not first["more"]
    assert first["timezone"] == "Europe/Rome" and "notify_from" in first["settings"]
    assert phone.sync()["tasks"] == []
    db.complete_task(a)   # any change on the server, through any function
    assert [t["status"] for t in phone.sync()["tasks"]] == ["done"]


def test_batches(world, monkeypatch):
    db, user, token = world
    monkeypatch.setattr(api.sync_module, "BATCH", 2)
    for i in range(5):
        db.create_task(user_id=user, title=str(i), intent="create_task", due_at=None,
                       source="text", raw_transcript=None)
    phone, got = Device(token), []
    while True:
        r = phone.sync()
        got += [t["title"] for t in r["tasks"]]
        if not r["more"]:
            break
    assert got == list("01234")


def test_task_created_offline_reaches_other_devices_once(world):
    db, user, token = world
    phone, laptop = Device(token), Device(token)
    uid, at = new_uid(), ms() - 3_600_000
    due = (datetime.now(TZ) + timedelta(hours=3)).isoformat()
    made = {**change(uid, at, title="Buy milk", due_at=due, priority="high", notes="2 l",
                     checklist=[{"text": "oat", "done": False}]), "create": True}
    phone.sync(made)
    phone.sync(made)   # the answer got lost: the phone sends it again
    tasks = laptop.sync()["tasks"]
    assert len(tasks) == 1
    t = tasks[0]
    assert (t["title"], t["priority"], t["notes"]) == ("Buy milk", "high", "2 l")
    assert t["checklist"] == [{"text": "oat", "done": False}]
    assert abs(t["created_at"] - at) < 2000
    assert db.get_task_by_uid(user, uid)["intent"] == "create_reminder"


def test_different_fields_merge_and_newest_wins_per_field(world):
    db, user, token = world
    phone, laptop = Device(token), Device(token)
    uid = new_uid()
    phone.sync({**change(uid, ms() - 60_000, title="Report"), "create": True})
    laptop.sync(change(uid, ms() - 10_000, notes="laptop", title="Report v2"))
    # The phone was offline and edited EARLIER; it only syncs now.
    out = phone.sync(change(uid, ms() - 30_000, notes="phone", status="done"))
    t = out["by_uid"][uid]
    assert t["notes"] == "laptop"        # newer edit kept
    assert t["title"] == "Report v2"
    assert t["status"] == "done"         # nobody else touched it: applied


def test_offline_edit_does_not_beat_newer_change_made_on_the_server(world):
    db, user, token = world
    phone, uid = Device(token), new_uid()
    phone.sync({**change(uid, ms() - 60_000, title="Old"), "create": True})
    old = ms() - 30_000
    db.update_task(db.get_task_by_uid(user, uid)["id"], title="From tray", due_at=None)
    assert phone.sync(change(uid, old, title="From phone"))["by_uid"][uid]["title"] == "From tray"
    assert phone.sync(change(uid, title="Later"))["by_uid"][uid]["title"] == "Later"


def test_wrong_device_clock_is_corrected(world):
    db, user, token = world
    phone, uid, day = Device(token), new_uid(), 86_400_000
    phone.sync({**change(uid, ms() + day - 60_000, title="X"), "create": True}, clock=day)
    phone.sync(change(uid, ms() + day - 30_000, title="fast clock"), clock=day)
    # Without correction the change above would win until tomorrow.
    assert Device(token).sync(change(uid, title="now"))["by_uid"][uid]["title"] == "now"


def test_bad_changes_are_rejected_without_blocking_good_ones(world):
    db, user, token = world
    other_token = new_uid()
    other = db.create_user(f"other-{other_token}", other_token)
    foreign = new_uid()
    db.create_task(user_id=other, title="Private", intent="create_task", due_at=None,
                   source="text", raw_transcript=None, uid=foreign)
    good = new_uid()
    out = Device(token).sync(
        change(foreign, title="Hijacked"),
        {**change(foreign, title="Hijacked"), "create": True},
        change(new_uid(), title="ghost"),
        {**change(new_uid(), title="  "), "create": True},
        {"uid": "<script>", "at": ms(), "fields": {}},
        change(new_uid(), user_id=other),
        "nonsense",
        {**change(good, title="Good"), "create": True},
        change(good, status="nope"),
        change(good, notes="zero \x00 byte"),
        change(good, due_at="2026-01-01T10:00:00"))
    assert len(out["rejected"]) == 10
    assert [t["title"] for t in out["tasks"]] == ["Good"]
    assert db.get_task_by_uid(other, foreign)["title"] == "Private"


def test_cursor_from_another_database_starts_over(world):
    db, user, token = world
    phone = Device(token)
    phone.sync({**change(new_uid(), title="A"), "create": True})
    phone.since = 10**9
    out = phone.sync()
    assert out["reset"] and [t["title"] for t in out["tasks"]] == ["A"]


def test_new_due_time_earns_new_reminders_and_notifications_name_the_task(world):
    db, user, token = world
    phone, uid = Device(token), new_uid()
    start = phone.sync({**change(uid, title="Stretch",
                        due_at=datetime.now(TZ).isoformat()), "create": True})["latest_id"]
    prefs = {**api.prefs.DEFAULTS, "notify_from": "00:00", "notify_until": "00:00"}
    scheduler.due_reminders(db, prefs, api.messages)
    out = phone.sync(notifications_after=start)
    assert [n["task_uid"] for n in out["notifications"]] == [uid]
    assert out["by_uid"][uid]["reminded_count"] == 1
    later = (datetime.now(TZ) + timedelta(hours=1)).isoformat()
    t = phone.sync(change(uid, due_at=later, status="snoozed"))["by_uid"][uid]
    assert (t["reminded_count"], t["status"]) == (0, "snoozed")


# ---------------- sentences typed offline ----------------

def ask(device, text, rid, **extra):
    return device.http.post("/api/requests", json={"text": text, "request_id": rid, **extra})


def test_sentence_is_read_as_of_when_it_was_typed(world):
    db, user, token = world
    api.brain.next = {"intent": "create_task", "title": "Call Alex", "due_at": None}
    typed = ms() - 26 * 3_600_000
    r = ask(Device(token), "call Alex", new_uid(), typed_at=typed, now=ms()).json()
    assert abs(api.brain.calls[0][1].timestamp() * 1000 - typed) < 2000
    # Learning from a correction uses that day too: "tomorrow" stays "tomorrow".
    day_after = datetime.fromtimestamp(typed / 1000, TZ) + timedelta(days=1)
    ok = Device(token).http.post(f"/api/pending/{r['pending_id']}/confirm", json={
        "edited_line": f"Call Alex @ {day_after:%Y-%m-%d} 09:00"})
    assert ok.json()["ok"] and api.brain.learned[0][1]["due_at"].startswith("<TOMORROW>")


def test_sending_a_sentence_twice_saves_it_once(world):
    db, user, token = world
    phone, rid = Device(token), new_uid()
    api.brain.next = {"intent": "create_task", "title": "Call Alex", "due_at": None}
    first, again = ask(phone, "call Alex", rid).json(), ask(phone, "call Alex", rid).json()
    assert first == again and first["kind"] == "pending"
    phone.http.post(f"/api/pending/{first['pending_id']}/confirm", json={})
    third = ask(phone, "call Alex", rid).json()
    assert third["kind"] == "result" and third["ok"]
    assert len(db.list_tasks(user, "everything")) == 1


def test_missing_model_means_try_later_but_bad_reply_does_not(world):
    phone = Device(world[2])
    api.brain.next = BrainError("down")
    assert ask(phone, "x", new_uid()).status_code == 503
    api.brain.next = UnusableReply("bad")
    assert ask(phone, "x", new_uid()).status_code == 422
