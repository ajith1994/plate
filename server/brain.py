"""The brain: turns free text into structured JSON via a local LLM.

The LLM runs on llama.cpp or Ollama (llm.backend in config.yaml). Embeddings
always come from Ollama. Both offer "structured outputs", which constrain
generation to the JSON schema below, so the reply is valid JSON.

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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import yaml
from ollama import Client

from models import BrainError, UnusableReply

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

    Example: spoken "call the client at 2", corrected to "Call Marco".
    "Marco" appears nowhere in the input: the user injected outside
    knowledge (WHICH client), not a parsing fix. Learning it as an example
    would make the model call every future client Marco — so we skip it.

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
FIELDS = list(SCHEMA["properties"])


def all_fields(output: dict) -> dict:
    """An example's answer with every field present, unused ones as null.

    Examples are stored short, but the model copies their SHAPE: shown answers
    with fields missing, it fills those fields with leftovers from other
    examples (once even the title of a different task)."""
    return {field: output.get(field) for field in FIELDS}


def tidy(parsed: dict) -> dict:
    """Keep only the fields that mean something for this intent."""
    p = all_fields(parsed)
    title, reference, due = p["title"], p["task_reference"], p["due_at"]
    query_filter, question = p["filter"], p["question"]
    p.update(title=None, task_reference=None, due_at=None, filter=None, question=None)
    if p["intent"] in ("create_task", "create_reminder"):
        p.update(title=title or reference, due_at=due)
    elif p["intent"] == "complete_task":
        p.update(task_reference=reference or title)
    elif p["intent"] == "snooze_task":
        p.update(task_reference=reference or title, due_at=due)
    elif p["intent"] == "query_tasks":
        p.update(filter=query_filter)
    else:
        p.update(question=question)
    return p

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


# Small models miscount weekdays, so the prompt spells the dates out and the
# model only has to look them up.
CALENDAR_DAYS = 10


def calendar_block(now: datetime) -> str:
    """Prompt text listing the next days with their dates, plus one rule
    about exact times."""
    lines = []
    for i in range(CALENDAR_DAYS):
        day = now.date() + timedelta(days=i)
        note = (" (today)" if i == 0 else " (tomorrow)" if i == 1
                else " (next week)" if i >= 7 else "")
        lines.append(f"- {day:%A}{note} = {day.isoformat()}")
    return ("\nCalendar (use it for weekday names, never calculate them yourself):\n"
            + "\n".join(lines)
            + '\n\nAn exact clock time always wins over words like "evening": '
              '"at 8 in the evening" -> 20:00.\n')


_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
            "six": 6, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30,
            "forty": 40, "half": 0.5, "half a": 0.5, "half an": 0.5}
_DURATION = re.compile(
    r"\b(?P<n>\d+(?:\.\d+)?|half(?: an?)?|"
    + "|".join(w for w in _NUMBERS if not w.startswith("half")) + r")"
    r"(?P<half1> and a half)?\s*(?P<unit>hours?|hrs?|h|minutes?|mins?)\b"
    r"(?P<half2> and a half)?(?: and (?P<extra>\d+) ?min(?:ute)?s?\b)?", re.I)
# These words mean the user named a moment, so a duration nearby is not the answer.
_NAMES_A_MOMENT = re.compile(
    r"\b(today|tomorrow|tonight|morning|noon|afternoon|evening|night|midnight|"
    r"(mon|tues|wednes|thurs|fri|satur|sun)day|next|until|till|before|after|"
    r"days?|weeks?|months?|(at|to|by) \d+(?! ?(h|m)))\b|\d:\d\d", re.I)


def apply_relative_time(parsed: dict, text: str, now: datetime) -> dict:
    """Do the clock arithmetic for "in 90 minutes" or "snooze it for an hour".

    Small models get these sums wrong, so the code adds the duration to the
    current time and overrules the model's answer. Snoozing counts from now,
    like the Snooze button in the web UI."""
    intent = parsed.get("intent")
    if intent not in ("create_reminder", "snooze_task") or _NAMES_A_MOMENT.search(text):
        return parsed
    matches = list(_DURATION.finditer(text))
    if intent == "create_reminder":  # "in an hour", but not "a 30 minute call"
        matches = [m for m in matches if re.search(r"\bin $", text[:m.start()], re.I)]
    if not matches:
        return parsed
    m = matches[-1]
    word = m["n"].lower()
    amount = _NUMBERS[word] if word in _NUMBERS else float(word)
    if m["half1"] or m["half2"]:
        amount += 0.5
    minutes = amount * (60 if m["unit"].lower().startswith("h") else 1) + int(m["extra"] or 0)
    # Via UTC, so the hour is a real hour even when the clocks change.
    due = (now.astimezone(timezone.utc) + timedelta(minutes=minutes)).astimezone(now.tzinfo)
    parsed["due_at"] = due.replace(microsecond=0).isoformat()
    return parsed


# The user named today explicitly, so a passed time must not move to tomorrow.
_SAYS_TODAY = re.compile(r"\b(today|tonight|this (morning|afternoon|evening))\b", re.I)


def roll_past_due(parsed: dict, text: str, tz: ZoneInfo,
                  now: datetime | None = None) -> dict:
    """Move a time that already passed earlier today to tomorrow:
    "remind me at 9", said at 10:15, means 9:00 tomorrow.

    Dates before today are left alone: those are misreadings, and guessing a
    new date would hide them from the confirmation step."""
    due = parsed.get("due_at")
    if not due:
        return parsed
    try:
        dt = datetime.fromisoformat(due)
    except ValueError:
        # Unreadable time: drop it, so the confirmation shows "no due date".
        log.warning("brain: ignoring unreadable due_at %r", due)
        parsed["due_at"] = None
        return parsed
    dt = dt.replace(tzinfo=tz) if dt.tzinfo is None else dt.astimezone(tz)
    now = now or datetime.now(tz)
    if dt.date() == now.date() and dt <= now and not _SAYS_TODAY.search(text):
        parsed["due_at"] = (dt + timedelta(days=1)).isoformat()
        log.info("brain: %s already passed, moved to %s", due, parsed["due_at"])
    return parsed


def resolve_placeholders(text: str, tz: ZoneInfo, now: datetime | None = None) -> str:
    """Replace <TODAY>, <TOMORROW>, <TZ> in example JSON with real values.

    Examples use placeholders so they stay valid forever and for any timezone.
    <TZ> becomes the current UTC offset, e.g. "+02:00" (it changes with
    daylight saving time, so it must be computed, not hard-coded).
    """
    now = now or datetime.now(tz)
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
        # "ollama" (default) or "llamacpp" (a llama-server, OpenAI-style API).
        self.backend = str(llm.get("backend", "ollama")).lower()
        if self.backend not in ("ollama", "llamacpp"):
            raise SystemExit(f"llm.backend must be 'ollama' or 'llamacpp', not {self.backend!r}")
        self._llama_url = str(llm.get("llamacpp_url", "http://127.0.0.1:8082")).rstrip("/")
        self.embed_model = llm.get("embed_model", "nomic-embed-text")
        self.examples_k = int(llm.get("examples_k", 6))
        self.tz = ZoneInfo(cfg["timezone"])
        self.db = db                     # None (e.g. in tests) = yaml fallback
        self._retrieval_ok = False       # check_embeddings() switches it on
        with open(examples_path, encoding="utf-8") as f:
            self.examples = yaml.safe_load(f) or []

    # ---------- startup ----------

    def check(self) -> None:
        """Raise BrainError, saying what is wrong, unless the chat model is
        ready. main.py calls this in the background until it passes."""
        if self.backend == "llamacpp":
            self._check_llamacpp()
            return
        try:
            installed = self._ollama_models()
        except Exception as e:
            raise BrainError(
                f"Cannot reach Ollama at {self._url} ({e}). Is it running? "
                "Start it, or install it from https://ollama.com") from e
        if self.model not in installed:
            raise BrainError(
                f"Model '{self.model}' is not installed in Ollama. Either run "
                f"'ollama pull {self.model}' or set llm.model in server/config.yaml "
                f"to one of: {', '.join(sorted(installed)) or '(none installed)'}")

    def check_embeddings(self) -> bool:
        """Switch example retrieval on if the embedding model is there. Without
        it the brain still works, sending all of examples.yaml instead.
        Returns False only when Ollama can't be reached (worth retrying)."""
        if self.db is None:
            return True
        try:
            installed = self._ollama_models()
        except Exception:
            return False
        self._retrieval_ok = self.embed_model in installed
        if not self._retrieval_ok:
            log.warning(
                "Embedding model %r not installed — example retrieval disabled, "
                "falling back to all of examples.yaml. Enable with: ollama pull %s",
                self.embed_model, self.embed_model)
        return True

    def _ollama_models(self) -> set[str]:
        """Installed model names, with and without the ':latest' suffix."""
        names = {m.model for m in self.client.list().models}
        return names | {n.removesuffix(":latest") for n in names}

    def _check_llamacpp(self) -> None:
        """The llama.cpp server must be up with its model loaded. A different
        model than the configured one only warns: it still works."""
        try:
            # 503 here means "still loading"; main.py tries again.
            httpx.get(f"{self._llama_url}/health", timeout=5).raise_for_status()
            reply = httpx.get(f"{self._llama_url}/v1/models", timeout=5)
            reply.raise_for_status()
            serving = [m["id"] for m in reply.json()["data"]]
        except Exception as e:
            raise BrainError(
                f"The llama.cpp server at {self._llama_url} is not ready ({e}). "
                "Is it running? If it runs in Docker, check with: docker ps -a") from e
        if self.model not in serving:
            log.warning("llama.cpp serves %s, but config.yaml names %r. Using what it serves.",
                        ", ".join(serving) or "(no model)", self.model)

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

    def _messages(self, text: str, examples: list[dict],
                  now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(self.tz)
        system = SYSTEM_PROMPT.format(
            now=now.strftime("%Y-%m-%d %H:%M"),
            weekday=now.strftime("%A"),
            tz=self.tz.key,
        ) + calendar_block(now)
        messages = [{"role": "system", "content": system}]
        # Few-shot: each example becomes a fake user/assistant exchange the
        # model imitates. This is how the assistant learns your phrasing.
        for ex in examples:
            expected = resolve_placeholders(json.dumps(all_fields(ex["output"])), self.tz, now)
            messages.append({"role": "user", "content": ex["input"]})
            messages.append({"role": "assistant", "content": expected})
        messages.append({"role": "user", "content": text})
        return messages

    def parse(self, text: str, user_id: int | None = None,
              now: datetime | None = None) -> dict:
        """Free text in, dict like {"intent": ..., "title": ..., ...} out.
        now: when the user wrote it, if that was earlier (typed offline), so
        "tomorrow" means the day after THAT. Raises BrainError when the model
        can't be reached, UnusableReply when it answers nonsense."""
        now = now.astimezone(self.tz) if now else datetime.now(self.tz)
        examples = self._relevant_examples(text, user_id)
        messages = self._messages(text, examples, now)
        try:
            content = (self._chat_llamacpp(messages) if self.backend == "llamacpp"
                       else self._chat_ollama(messages))
        except Exception as e:
            log.error("brain: the language model did not answer: %r", e)
            raise BrainError("The language model isn't answering right now.") from e
        # Some models (e.g. Qwen 3) may emit a <think>...</think> block first.
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        try:
            parsed = tidy(json.loads(content))
        except (ValueError, AttributeError) as e:
            log.error("brain: unusable reply to %r: %r", text, content[:500])
            raise UnusableReply("The language model gave an unusable answer, so "
                                "nothing was saved. Try rephrasing.") from e
        parsed = apply_relative_time(parsed, text, now)
        parsed = roll_past_due(parsed, text, self.tz, now)
        log.info("brain: %r -> %s (examples: %d)", text, parsed, len(examples))
        return parsed

    def _chat_ollama(self, messages: list[dict]) -> str:
        response = self.client.chat(
            model=self.model,
            messages=messages,
            format=SCHEMA,                    # structured outputs: forces valid JSON
            options={"temperature": 0},       # deterministic parsing, no creativity
            keep_alive="30m",                 # keep model loaded so replies feel instant
        )
        return response.message.content

    def _chat_llamacpp(self, messages: list[dict]) -> str:
        response = httpx.post(
            f"{self._llama_url}/v1/chat/completions",
            json={
                "model": self.model,
                "messages": messages,
                "temperature": 0,
                "max_tokens": 400,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "intent", "schema": SCHEMA},
                },
                # Replies are quicker without thinking, and the calendar fixes the dates.
                "chat_template_kwargs": {"enable_thinking": False},
            },
            timeout=120,  # the first request after an idle period reloads the model
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"]
