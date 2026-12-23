"""The tray app without a server: saving, syncing, reminding. Runs anywhere."""

import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("requests")
sys.path.append(str(Path(__file__).resolve().parents[1] / "client"))

from api_client import ModelMissing, ServerError, Unreachable  # noqa: E402
from offline import SAVED, OfflineClient  # noqa: E402

SETTINGS = {"notify_from": "00:00", "notify_until": "00:00", "remind_lead_minutes": 0,
            "reremind_minutes": 15, "reremind_max": 1}


def task(uid, title, due=None, status="open", **extra):
    return {"uid": uid, "title": title, "status": status, "created_at": 1,
            "due_at": due.isoformat() if due else None, "reminded_count": 0,
            "last_reminded_at": None, **extra}


class FakeServer:
    def __init__(self):
        self.up, self.answer = True, None
        self.tasks, self.notes, self.changes, self.asked, self.confirmed = [], [], [], [], []

    def _check(self):
        if not self.up:
            raise Unreachable("no server")

    def sync(self, since, now, changes, notifications_after):
        self._check()
        self.changes += changes
        tasks, self.tasks = self.tasks, []
        notes, self.notes = self.notes, []
        return {"reset": False, "tasks": tasks, "cursor": since + len(tasks), "more": False,
                "rejected": [], "timezone": "UTC", "settings": SETTINGS,
                "latest_id": 1, "notifications": notes}

    def send_request(self, text, source, **kw):
        self._check()
        self.asked.append((text, kw))
        if isinstance(self.answer, Exception):
            raise self.answer
        return dict(self.answer)

    def confirm(self, pid, line=None):
        self._check()
        self.confirmed.append(pid)
        return {"kind": "result", "ok": True, "message": "ok"}


@pytest.fixture()
def tray(tmp_path):
    server, shown = FakeServer(), []
    client = OfflineClient(server, "tok", tmp_path / "t.db")
    client.tick(lambda *a: shown.append(a))
    return client, server, shown, lambda: client.tick(lambda *a: shown.append(a))


def test_starts_and_shows_tasks_without_a_server(tray, tmp_path):
    client, server, _, tick = tray
    server.tasks = [task("a", "Garage"), task("b", "Old", status="done")]
    tick()
    server.up = False
    again = OfflineClient(server, "tok", tmp_path / "t.db")   # restart while offline
    again.tick(print)
    text = again.today_text()
    assert "Garage — no due date" in text and "Old" not in text and "Offline" in text


def test_exact_line_becomes_a_task_right_away(tray):
    client, server, _, tick = tray
    server.up = False
    r = client.send_request("Buy milk @ 23:59")
    assert r["ok"] and "today 23:59" in r["message"]
    assert "Buy milk — today 23:59" in client.today_text()
    # Not a time, or not a real one: that is a sentence for the model.
    for text in ("mail bob @ work", "meet @", "party @ 2026-02-31 10:00", "x @ 27:00"):
        assert client.send_request(text)["message"] == SAVED
    server.up, server.answer = True, {"kind": "result", "ok": True, "message": "ok"}
    tick(); tick()
    assert [c["fields"]["title"] for c in server.changes] == ["Buy milk"]   # sent once
    assert server.changes[0]["create"] and client.waiting == 0


def test_sentence_waits_and_is_sent_with_its_time(tray):
    client, server, shown, tick = tray
    server.up = False
    before = int(time.time() * 1000)
    assert client.send_request("call Alex tomorrow")["message"] == SAVED
    tick()
    assert client.waiting == 1
    server.up = True
    server.answer = {"kind": "pending", "pending_id": "p", "editable": "Call Alex @ …",
                     "preview": "Task: Call Alex — correct?"}
    tick()
    text, sent = server.asked[0]
    assert text == "call Alex tomorrow" and before <= sent["typed_at"] <= sent["now"]
    assert client.waiting == 0 and "Call Alex" in shown[-1][1]
    assert client.waiting_question()["pending_id"] == "p"   # popup offers to change it


def test_done_and_snooze_wait_until_you_confirm(tray):
    client, server, shown, tick = tray
    server.up = False
    client.send_request("garage is done")
    server.up = True
    server.answer = {"kind": "pending", "pending_id": "p1", "editable": None,
                     "preview": "Mark done: Garage — correct?"}
    tick(); tick(); tick()
    assert len(server.asked) == 1 and len(shown) == 1 and client.waiting == 1   # no nagging
    q = client.waiting_question()        # opening the popup asks again
    assert server.asked[0][1]["request_id"] == server.asked[1][1]["request_id"]
    client.confirm(q["pending_id"])
    assert client.waiting == 0 and client.waiting_question() is None


def test_missing_model_and_unreadable_sentence(tray):
    client, server, shown, tick = tray
    server.answer = ModelMissing("down")
    assert client.send_request("buy eggs")["message"] == SAVED
    tick(); tick()
    assert len(server.asked) == 2 and client.waiting == 1   # retried once, then a pause
    client._retry_queue_at, server.answer = 0, ServerError("unusable answer")
    tick()
    assert client.waiting_question() == {"kind": "retype", "text": "buy eggs",
                                         "message": "unusable answer"}
    assert client.waiting == 0


def test_offline_reminders_and_no_echo_afterwards(tray):
    client, server, shown, tick = tray
    soon = datetime.now(timezone.utc) - timedelta(minutes=1)
    server.tasks = [task("a", "Pill", soon), task("b", "Later", soon + timedelta(days=2)),
                    task("c", "Done", soon, status="done"),
                    task("d", "Had enough", soon, reminded_count=2, last_reminded_at=1)]
    tick()
    server.up = False
    tick(); tick()
    assert [s[1].split(" — ")[0] for s in shown] == ["Pill"]
    shown.clear()
    server.up = True

    def note(uid, body, title="Reminder"):
        return {"title": title, "body": body, "task_uid": uid,
                "created_at": int(time.time() * 1000) - 1}
    server.notes = [note("a", "Pill"), note("b", "Later 1"), note("b", "Later 2"),
                    note("c", "Done"), note(None, "Model down", "Info")]
    time.sleep(0.01)
    client._offline_until = int(time.time() * 1000)
    client._offline_since = None
    tick()
    assert [s[1] for s in shown] == ["Later 2", "Model down"]


def test_wrong_token_does_not_count_as_offline(tray):
    client, server, shown, _ = tray

    def refuse(*a, **kw): raise ServerError("Invalid token")
    server.send_request = refuse
    with pytest.raises(ServerError):
        client.send_request("x")
    assert client.waiting == 0
