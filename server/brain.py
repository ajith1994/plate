"""The brain: turns free text into structured JSON via a local LLM (Ollama).

Ollama's "structured outputs" feature constrains generation to the JSON schema
below, so the reply is always valid JSON — no parsing failures possible.

Few-shot examples teach the model your phrasing. Two modes:

- RETRIEVAL (Stage 2, default when the database has pgvector): every example
  — the starters from examples.yaml plus corrections harvested automatically
  when you edit a confirmation — lives in the `examples` table with an
  embedding (a numeric "meaning fingerprint" from a local embedding model).
  Each request retrieves only the k most similar examples, so the library can
  grow forever while prompts stay small, fast, and hallucination-resistant.
  Saving a correction replaces the nearest near-duplicate (newest wins), so
  the library stays clean.

- FALLBACK: if the embedding model or the examples table is unavailable, all
  of examples.yaml is sent, exactly like Stage 1. tests/test_brain.py always
  runs in this mode, keeping the yaml file as the regression suite.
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

# Corrections closer than this (cosine distance) to an existing example
# REPLACE it instead of piling up near-duplicates.
DEDUPE_DISTANCE = 0.12

# Small words ignored when checking whether an edit introduced new entities.
_STOPWORDS = {"the", "a", "an", "to", "for", "at", "on", "in", "with", "and",
              "or", "of", "my", "me", "is", "it", "this", "that", "by"}


def introduces_new_entities(input_text: str, title: str | None) -> bool:
    """True when the corrected title contains significant words the user
    never actually said — the fingerprint of instance-specific knowledge.

    Example: spoken "call the client at 2", corrected to "Call Riccardo".
    "Riccardo" appears nowhere in the input: the user injected outside
    knowledge (WHICH client), not a parsing fix. Learning it as an example
    would make the model call every future client Riccardo — so we skip it.

    Corrections that only restore or rearrange spoken words ("apply for at
    least 5 jobs" when those words were said) still learn normally. The guard
    errs on the safe side: an edit adding a never-spoken word is skipped even
    if it was harmless.
    """
    if not title:
        return False
    input_words = set(re.findall(r"\w+", input_text.lower()))
    title_words = set(re.findall(r"\w+", title.lower()))
    novel = {w for w in title_words - input_words
             if len(w) >= 3 and w not in _STOPWORDS and not w.isdigit()}
    return bool(novel)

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
- Short imperative commands are things to DO, even without "remind me":
  "Call Alex" / "Delete the old backups" / "email the report" -> create_task
  (or create_reminder when a time is given). Do not answer unknown for these.
- Titles are short imperative phrases ("Call Alex"), not full sentences.
- Only use unknown when the text is truly garbled or meaningless — not merely terse.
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


def generalize_due(due_iso: str | None, tz: ZoneInfo,
                   now: datetime | None = None) -> str | None:
    """The inverse of resolve_placeholders, used when SAVING a correction:
    turn an absolute time back into placeholders relative to when the
    correction was made, so the stored example never goes stale.

    "2026-07-05T18:00:00+02:00" corrected today -> "<TOMORROW>T18:00:00<TZ>".
    Dates further out stay absolute (rare, and honest).
    """
    if not due_iso:
        return None
    dt = datetime.fromisoformat(due_iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    dt = dt.astimezone(tz)
    now = now or datetime.now(tz)
    delta_days = (dt.date() - now.date()).days
    if delta_days == 0:
        return f"<TODAY>T{dt:%H:%M:%S}<TZ>"
    if delta_days == 1:
        return f"<TOMORROW>T{dt:%H:%M:%S}<TZ>"
    return dt.isoformat()


class Brain:
    def __init__(self, cfg: dict, examples_path: Path = EXAMPLES_FILE, db=None):
        llm = cfg["llm"]
        self._url = llm["ollama_url"]
        self.client = Client(host=self._url)
        self.model = llm["model"]
        self.embed_model = llm.get("embed_model", "nomic-embed-text")
        self.examples_k = int(llm.get("examples_k", 6))
        self.tz = ZoneInfo(cfg["timezone"])
        self.db = db                     # None (e.g. in tests) = yaml fallback
        self._retrieval_ok = db is not None
        with open(examples_path, encoding="utf-8") as f:
            self.examples = yaml.safe_load(f) or []

    # ---------- startup ----------

    def check(self) -> None:
        """Fail fast at startup with a clear message if Ollama is down or the
        chat model isn't installed. A missing EMBEDDING model only warns —
        the brain then falls back to sending all of examples.yaml."""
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
        if self.embed_model not in installed and \
                f"{self.embed_model}:latest" not in installed:
            self._retrieval_ok = False
            log.warning(
                "Embedding model %r not installed — example retrieval disabled, "
                "falling back to all of examples.yaml. Enable with: ollama pull %s",
                self.embed_model, self.embed_model)

    def seed_examples(self) -> None:
        """Import examples.yaml entries into the examples table as shared
        starters. Runs at every startup but only inserts entries whose input
        isn't already there — so adding to the yaml file takes effect on the
        next restart (users' own harvested examples are never touched)."""
        if not self._retrieval_ok or self.db is None:
            return
        try:
            existing = self.db.shared_example_inputs()
            added = 0
            for ex in self.examples:
                if ex["input"] in existing:
                    continue
                self.db.add_example(None, ex["input"], ex["output"],
                                    self._embed(ex["input"]))
                added += 1
            if added:
                log.info("Seeded %d new shared examples from examples.yaml", added)
        except Exception:
            self._retrieval_ok = False
            log.exception("Seeding examples failed — falling back to yaml mode")

    # ---------- embeddings & retrieval ----------

    def _embed(self, text: str) -> list[float]:
        response = self.client.embed(model=self.embed_model, input=text)
        return list(response.embeddings[0])

    def _relevant_examples(self, text: str, user_id: int | None) -> list[dict]:
        """The k most similar examples for this request, or all of yaml if
        retrieval is unavailable. Any failure degrades gracefully."""
        if not self._retrieval_ok or self.db is None:
            return self.examples
        try:
            rows = self.db.similar_examples(user_id, self._embed(text),
                                            self.examples_k)
            if rows:
                return rows
        except Exception:
            log.exception("Example retrieval failed — using yaml fallback")
        return self.examples

    def learn(self, input_text: str, output: dict, user_id: int) -> None:
        """Save a user's correction as a personal example (the automatic
        harvest of the retirement loop). Newest wins: if a near-duplicate of
        this sentence already exists for this user, replace it instead of
        accumulating conflicting examples."""
        if not self._retrieval_ok or self.db is None:
            return
        # Guard: edits that inject facts the user never spoke (names, places)
        # are instance-specific, not reusable patterns — don't memorize them.
        if introduces_new_entities(input_text, output.get("title")):
            log.info("learn: skipped %r -> %r (title introduces unspoken words)",
                     input_text, output.get("title"))
            return
        try:
            embedding = self._embed(input_text)
            nearest = self.db.nearest_own_example(user_id, embedding)
            if nearest is not None and nearest["distance"] < DEDUPE_DISTANCE:
                self.db.update_example(nearest["id"], input_text, output, embedding)
                log.info("learn: replaced example %s (distance %.3f) with %r",
                         nearest["id"], nearest["distance"], input_text)
            else:
                self.db.add_example(user_id, input_text, output, embedding)
                log.info("learn: stored new example %r", input_text)
        except Exception:
            log.exception("Storing correction failed (non-fatal)")

    # ---------- parsing ----------

    def _messages(self, text: str, examples: list[dict]) -> list[dict]:
        now = datetime.now(self.tz)
        system = SYSTEM_PROMPT.format(
            now=now.strftime("%Y-%m-%d %H:%M"),
            weekday=now.strftime("%A"),
            tz=self.tz.key,
        )
        messages = [{"role": "system", "content": system}]
        # Few-shot: each example becomes a fake user/assistant exchange the
        # model imitates. This is how the assistant learns your phrasing.
        for ex in examples:
            expected = resolve_placeholders(json.dumps(ex["output"]), self.tz)
            messages.append({"role": "user", "content": ex["input"]})
            messages.append({"role": "assistant", "content": expected})
        messages.append({"role": "user", "content": text})
        return messages

    def parse(self, text: str, user_id: int | None = None) -> dict:
        """Free text in, dict like {"intent": ..., "title": ..., ...} out."""
        examples = self._relevant_examples(text, user_id)
        response = self.client.chat(
            model=self.model,
            messages=self._messages(text, examples),
            format=SCHEMA,                    # structured outputs: forces valid JSON
            options={"temperature": 0},       # deterministic parsing, no creativity
            keep_alive="30m",                 # keep model loaded so replies feel instant
        )
        content = response.message.content
        # Some models (e.g. Qwen 3) may emit a <think>...</think> block first.
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        parsed = json.loads(content)
        log.info("brain: %r -> %s (examples: %d)", text, parsed, len(examples))
        return parsed
