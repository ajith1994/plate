"""Offline tests for everything around the language model: cleaning up its
answers, clock arithmetic, and what happens when it isn't available.

Needs no model, no Ollama, no PostgreSQL:

    pytest tests/test_parsing.py
"""

import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

import main  # noqa: E402
from brain import (FIELDS, Brain, apply_relative_time, roll_past_due,  # noqa: E402
                   tidy)
from models import BrainError  # noqa: E402
from test_api import JACOB, FakeDB, api, client  # noqa: E402,F401  (fixture)

TZ = ZoneInfo("Europe/Rome")
NOW = datetime(2026, 12, 23, 21, 40, tzinfo=TZ)
CFG = {"timezone": "Europe/Rome",
       "llm": {"backend": "llamacpp", "model": "m", "ollama_url": "http://localhost:1"}}


# ---------------- cleaning up answers ----------------

def test_tidy_drops_fields_that_do_not_belong_to_the_intent():
    # A real answer from a 4B model, leftovers included.
    p = tidy({"intent": "create_reminder", "title": "Ehawk meeting",
              "due_at": "2026-12-24T09:00:00+01:00", "task_reference": "ehawk meeting",
              "filter": "today", "question": "What would you like?", "confidence": "high"})
    assert p["title"] == "Ehawk meeting" and p["due_at"].startswith("2026-12-24T09")
    assert p["task_reference"] is p["filter"] is p["question"] is None

    done = tidy({"intent": "complete_task", "title": "certificates", "due_at": "x"})
    assert done["task_reference"] == "certificates"   # the model used the wrong slot
    assert done["title"] is None and done["due_at"] is None
    assert tidy({"intent": "query_tasks", "filter": "all", "title": "t"})["filter"] == "all"
    assert tidy({"intent": "unknown", "question": "What?"})["question"] == "What?"


def test_examples_are_shown_with_every_field():
    messages = Brain(CFG)._messages("call Sara", Brain(CFG).examples)
    answers = [json.loads(m["content"]) for m in messages if m["role"] == "assistant"]
    assert answers and all(list(a) == FIELDS for a in answers)


# ---------------- clock arithmetic ----------------

@pytest.mark.parametrize("intent,text,expected", [
    ("snooze_task", "snooze the report for an hour", "2026-12-23T22:40"),
    ("snooze_task", "push the garage task by 2 hours", "2026-12-23T23:40"),
    ("snooze_task", "snooze garage 30 minutes", "2026-12-23T22:10"),
    ("snooze_task", "push the report back half an hour", "2026-12-23T22:10"),
    ("snooze_task", "snooze it 3h", "2026-12-24T00:40"),
    ("create_reminder", "remind me in 90 minutes to call Sara", "2026-12-23T23:10"),
    ("create_reminder", "remind me in an hour and a half to stretch", "2026-12-23T23:10"),
    ("create_reminder", "remind me in 2 and a half hours to stretch", "2026-12-24T00:10"),
    ("create_reminder", "remind me in 1 hour and 15 minutes to stretch", "2026-12-23T22:55"),
    # A named moment wins, and a duration that isn't "in ..." is not a due time:
    ("snooze_task", "push my 30 minute run to tomorrow", "MODEL"),
    ("snooze_task", "move the 2 hour meeting to 5", "MODEL"),
    ("snooze_task", "snooze the certificates until Monday", "MODEL"),
    ("create_reminder", "remind me at 9 to take a 30 minute walk", "MODEL"),
    ("create_reminder", "book a 30 minute call", "MODEL"),
    ("create_task", "practice guitar for an hour", "MODEL"),
])
def test_relative_times(intent, text, expected):
    p = apply_relative_time({"intent": intent, "due_at": "MODEL"}, text, NOW)
    assert p["due_at"].startswith(expected)


def test_relative_time_counts_real_hours_when_clocks_change():
    before = datetime(2026, 3, 29, 1, 30, tzinfo=TZ)   # clocks jump 02:00 -> 03:00
    p = apply_relative_time({"intent": "snooze_task"}, "snooze it for an hour", before)
    assert p["due_at"] == "2026-03-29T03:30:00+02:00"


def test_sentence_typed_earlier_is_read_as_of_then(monkeypatch):
    brain, seen = Brain(CFG), []

    def model(messages):
        seen.extend(messages)
        return json.dumps({"intent": "create_reminder", "title": "Call Alex", "due_at": None})
    monkeypatch.setattr(brain, "_chat_llamacpp", model)
    p = brain.parse("call Alex in 2 hours", now=NOW)
    assert p["due_at"].startswith("2026-12-23T23:40")
    assert "2026-12-23 21:40" in seen[0]["content"]           # the clock it is shown
    assert any("2026-12-24T09:00" in m["content"] for m in seen[1:])   # and the examples


def test_past_and_unreadable_times():
    def roll(due, text):
        return roll_past_due({"due_at": due}, text, TZ, NOW)["due_at"]
    assert roll("2026-12-23T09:00:00+01:00", "remind me at 9").startswith("2026-12-24T09")
    assert roll("2026-12-23T18:00:00+01:00", "do it today").startswith("2026-12-23T18")
    assert roll("tomorrow-ish", "do it") is None
    assert roll("tomorrow-ish", "do it today") is None


# ---------------- when the model is missing ----------------

def test_parse_turns_failures_into_brain_errors(monkeypatch):
    brain = Brain(CFG)

    def down(messages): raise ConnectionError("refused")
    monkeypatch.setattr(brain, "_chat_llamacpp", down)
    with pytest.raises(BrainError, match="isn't answering"):
        brain.parse("call Sara")
    for reply in ('{"intent": "create_ta', "[]"):   # cut off / not an object
        monkeypatch.setattr(brain, "_chat_llamacpp", lambda m, r=reply: r)
        with pytest.raises(BrainError, match="unusable"):
            brain.parse("call Sara")


def test_api_reports_missing_model_and_keeps_tasks_working(client):  # noqa: F811
    def down(text, user_id=None, now=None): raise BrainError("The language model isn't answering")
    api.brain.parse = down
    r = client.post("/api/requests", json={"text": "call Sara"}, headers=JACOB)
    assert r.status_code == 503 and "isn't answering" in r.json()["detail"]
    assert client.get("/api/tasks?filter=all", headers=JACOB).status_code == 200


def test_missing_model_names_the_real_problem(monkeypatch):
    brain = Brain({**CFG, "llm": {**CFG["llm"], "backend": "ollama", "model": "hermes3"}})
    monkeypatch.setattr(brain, "_ollama_models", lambda: {"nomic-embed-text"})
    with pytest.raises(BrainError, match="'hermes3' is not installed"):
        brain.check()
    monkeypatch.setattr(brain, "_ollama_models", lambda: {"hermes3"})
    brain.check()


def test_startup_waits_for_model_and_tells_admins_once(monkeypatch, caplog):
    class LateBrain:
        model, calls, seeded, embed_calls = "m", 0, False, 0

        def check(self):
            self.calls += 1
            if self.calls <= 5:
                raise BrainError("Model 'm' is not installed")

        def check_embeddings(self):
            self.embed_calls += 1
            return self.embed_calls > 1   # Ollama comes up a little later

        def seed_examples(self): self.seeded = True

    naps, db, brain = [], FakeDB(), LateBrain()
    monkeypatch.setattr(main.time, "sleep", naps.append)
    with caplog.at_level(logging.INFO):
        main._prepare_brain(brain, db, logging.getLogger("t"), attempts=3, delay=3)
    assert brain.seeded and naps == [3, 3, 60, 60, 60, 3]
    assert [n["user_id"] for n in db.notes] == [1]            # admin only, once
    assert "not installed" in db.notes[0]["body"]
    assert caplog.text.count("Language model not ready") == 1  # not 5 lines


def test_log_keeps_actions_and_errors_but_not_polling():
    keep = main._SkipPolling().filter

    def line(method, status, path="/api/tasks"):
        return logging.LogRecord("uvicorn.access", 20, "", 0, "%s %s %s %s %s",
                                 ("127.0.0.1", method, path, "1.1", status), None)
    assert not keep(line("GET", 200))
    assert not keep(line("POST", 200, "/api/sync"))
    assert keep(line("GET", 500)) and keep(line("POST", 200))
    assert keep(line("POST", 500, "/api/sync"))


# ---------------- complete / snooze by voice ----------------

def test_question_names_the_matched_task_and_acts_on_it(client):  # noqa: F811
    garage = api.db.create_task(user_id=1, title="Clean the garage", due_at=None,
                                source="text", raw_transcript=None)
    api.brain.next = {"intent": "snooze_task", "task_reference": "garage", "due_at": None}
    r = client.post("/api/requests", json={"text": "snooze garage"}, headers=JACOB).json()
    assert "Clean the garage" in r["preview"] and "no due date" not in r["preview"]

    # A second match appearing meanwhile must not change what was confirmed.
    api.db.create_task(user_id=1, title="Paint the garage", due_at=None,
                       source="text", raw_transcript=None)
    assert client.post(f"/api/pending/{r['pending_id']}/confirm", json={},
                       headers=JACOB).json()["ok"]
    assert api.db.tasks[garage]["status"] == "snoozed"


def test_no_match_is_reported_right_away(client):  # noqa: F811
    api.brain.next = {"intent": "complete_task", "task_reference": "piano"}
    r = client.post("/api/requests", json={"text": "piano is done"}, headers=JACOB).json()
    assert r["kind"] == "result" and not r["ok"] and "piano" in r["message"]
