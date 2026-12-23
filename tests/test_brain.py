"""Regression test: replays every examples.yaml entry through the brain and
checks the model's answer.

This is an INTEGRATION test — it needs the model from your server config to be
running (in Ollama or llama.cpp). If it isn't, the tests skip rather than fail.

Run from the repo root:  pytest
"""

import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))  # make server modules importable

from brain import Brain, resolve_placeholders, roll_past_due  # noqa: E402
from models import BrainError  # noqa: E402

# Use the real config if present, otherwise the example (works anywhere).
_cfg_path = SERVER_DIR / "config.yaml"
if not _cfg_path.exists():
    _cfg_path = SERVER_DIR / "config.example.yaml"
CFG = yaml.safe_load(_cfg_path.read_text(encoding="utf-8"))
TZ = ZoneInfo(CFG["timezone"])

EXAMPLES = yaml.safe_load((SERVER_DIR / "examples.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def brain():
    b = Brain(CFG, examples_path=SERVER_DIR / "examples.yaml")
    try:
        b.check()
    except BrainError as e:
        pytest.skip(str(e))
    return b


@pytest.mark.parametrize("example", EXAMPLES,
                         ids=[e["input"][:40] for e in EXAMPLES])
def test_example(brain, example):
    expected = json.loads(resolve_placeholders(json.dumps(example["output"]), TZ))
    # parse() moves times that already passed to tomorrow; expect the same.
    expected = roll_past_due(expected, example["input"], TZ)
    actual = brain.parse(example["input"])

    assert actual["intent"] == expected["intent"], \
        f"intent {actual['intent']!r} != {expected['intent']!r}"

    if expected.get("due_at"):
        assert actual.get("due_at"), "model returned no due_at"
        assert (datetime.fromisoformat(actual["due_at"])
                == datetime.fromisoformat(expected["due_at"])), \
            f"due_at {actual['due_at']} != {expected['due_at']}"

    if expected.get("title"):
        actual_title = (actual.get("title") or "").lower()
        assert actual_title, "model returned no title"
        # Loose check: wording may vary, but it must share a word with ours.
        assert set(expected["title"].lower().split()) & set(actual_title.split()), \
            f"title {actual_title!r} shares no words with {expected['title']!r}"

    if expected.get("filter"):
        assert actual.get("filter") == expected["filter"]

    if expected.get("task_reference"):
        # Handlers accept the reference in task_reference OR title (models
        # sometimes swap the slot), so the test accepts either too.
        assert actual.get("task_reference") or actual.get("title"), \
            "model returned neither task_reference nor title"

    if expected["intent"] == "unknown":
        assert actual.get("question"), "unknown intent must include a question"
