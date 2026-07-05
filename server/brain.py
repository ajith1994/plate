"""The brain: turns free text into structured JSON via a local LLM (Ollama).

Ollama's "structured outputs" feature constrains generation to the JSON schema
below, so the reply is always valid JSON — no parsing failures possible.

Few-shot examples (input sentence -> expected JSON) load from examples.yaml.
That file is the personalization layer: every misparse you correct becomes a
new example, and tests/test_brain.py replays them all as a regression test.
"""

import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from ollama import Client

log = logging.getLogger(__name__)

EXAMPLES_FILE = Path(__file__).parent / "examples.yaml"

# Closed enum: the model physically cannot output an intent outside this list.
SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {
            "enum": ["create_reminder", "create_task", "complete_task",
                     "snooze_task", "query_tasks", "unknown"]
        },
        "title": {"type": ["string", "null"]},
        "due_at": {
            "type": ["string", "null"],
            "description": "ISO 8601 with timezone offset. For snooze_task this is the NEW time.",
        },
        "task_reference": {"type": ["string", "null"]},
        "filter": {"type": ["string", "null"], "enum": ["today", "all", "overdue", None]},
        "question": {"type": ["string", "null"]},
        "confidence": {"enum": ["high", "medium", "low"]},
    },
    # Require EVERY field: otherwise lazy models omit title/due_at entirely.
    # Nullable types mean "present but null" is still valid where n/a.
    "required": ["intent", "title", "due_at", "task_reference",
                 "filter", "question", "confidence"],
}

SYSTEM_PROMPT = """You are the intent parser of a personal task assistant. \
Convert the user's sentence into JSON matching the given schema. Output ONLY JSON.

Current date/time: {now} ({weekday}), timezone {tz}.

Intents:
- create_reminder: time-anchored ("call Alex at 2") -> title, due_at
- create_task: to-do with loose or no deadline -> title, due_at (null if none)
- complete_task: user says something is done -> task_reference (words identifying the task)
- snooze_task: push an existing task back -> task_reference, due_at = the new time
- query_tasks: user asks what is open -> filter: today | all | overdue
- unknown: you are unsure or the text is garbled -> question (what to ask the user)

Time conventions (all times in the current timezone, as ISO 8601 with offset):
- Bare small numbers during a workday mean the afternoon: "at 2" -> 14:00 today.
- "today" with no time -> 18:00 today. "morning" -> 09:00, "afternoon" -> 14:00, "evening" -> 19:00.
- If a resolved time is already in the past, assume the next occurrence (usually tomorrow).

Rules:
- Always output every field; set fields that don't apply to null.
- Titles are short imperative phrases ("Call Alex"), not full sentences.
- Never force a garbled sentence into a real intent — use unknown with a question.
- confidence: high = obvious, medium = plausible guess, low = shaky.
"""


def resolve_placeholders(text: str, tz: ZoneInfo) -> str:
    """Replace <TODAY>, <TOMORROW>, <TZ> in example JSON with real values.

    Examples use placeholders so they stay valid forever and for any timezone.
    <TZ> becomes the current UTC offset, e.g. "+02:00" (it changes with
    daylight saving time, so it must be computed, not hard-coded).
    """
    now = datetime.now(tz)
    offset = now.strftime("%z")  # e.g. "+0200"
    offset = offset[:3] + ":" + offset[3:]  # -> "+02:00"
    return (text
            .replace("<TODAY>", now.date().isoformat())
            .replace("<TOMORROW>", (now.date() + timedelta(days=1)).isoformat())
            .replace("<TZ>", offset))


class Brain:
    def __init__(self, cfg: dict, examples_path: Path = EXAMPLES_FILE):
        self._url = cfg["llm"]["ollama_url"]
        self.client = Client(host=self._url)
        self.model = cfg["llm"]["model"]
        self.tz = ZoneInfo(cfg["timezone"])
        with open(examples_path, encoding="utf-8") as f:
            self.examples = yaml.safe_load(f) or []

    def check(self) -> None:
        """Fail fast at startup with a clear message if Ollama is down or the
        configured model isn't installed."""
        try:
            installed = [m.model for m in self.client.list().models]
        except Exception as e:
            raise SystemExit(
                f"\nCannot reach Ollama at {self._url}:\n  {e}\n\n"
                "Is Ollama running? Start it, or install it from https://ollama.com\n"
            ) from e
        if self.model not in installed and f"{self.model}:latest" not in installed:
            raise SystemExit(
                f"\nModel '{self.model}' is not installed in Ollama.\n"
                f"Installed models: {', '.join(installed) or '(none)'}\n\n"
                f"Either download it:            ollama pull {self.model}\n"
                "or set llm.model in server/config.yaml to one of the installed models.\n"
            )

    def _messages(self, text: str) -> list[dict]:
        now = datetime.now(self.tz)
        system = SYSTEM_PROMPT.format(
            now=now.strftime("%Y-%m-%d %H:%M"),
            weekday=now.strftime("%A"),
            tz=self.tz.key,
        )
        messages = [{"role": "system", "content": system}]
        # Few-shot: each example becomes a fake user/assistant exchange the
        # model imitates. This is how the assistant learns your phrasing.
        for ex in self.examples:
            expected = resolve_placeholders(json.dumps(ex["output"]), self.tz)
            messages.append({"role": "user", "content": ex["input"]})
            messages.append({"role": "assistant", "content": expected})
        messages.append({"role": "user", "content": text})
        return messages

    def parse(self, text: str) -> dict:
        """Free text in, dict like {"intent": ..., "title": ..., ...} out."""
        response = self.client.chat(
            model=self.model,
            messages=self._messages(text),
            format=SCHEMA,                    # structured outputs: forces valid JSON
            options={"temperature": 0},       # deterministic parsing, no creativity
            keep_alive="30m",                 # keep model loaded so replies feel instant
        )
        content = response.message.content
        # Some models (e.g. Qwen 3) may emit a <think>...</think> block first.
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        parsed = json.loads(content)
        log.info("brain: %r -> %s", text, parsed)
        return parsed
