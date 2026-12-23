# Plate

*"What's on my plate today?"*

Plate is a fully local, private voice/text task assistant with a client-server design. Press a hotkey on any of your machines, and say or type things like:

- "Remind me to call Alex at 2"
- "I have to request new certificates today"
- "What's on my plate today?"

One **server** (your main machine) runs the language model via [Ollama](https://ollama.com) or [llama.cpp](https://github.com/ggml-org/llama.cpp), stores everything in PostgreSQL, and fires reminders. Thin **clients** (any machine — desktop, laptop) provide the hotkey popup and toast notifications. Multiple users are supported, each with their own tasks and a personal API token. **No cloud AI — your requests never leave your machines** (use a private network like [Tailscale](https://tailscale.com) to connect clients from outside your home).

## How it works

<img src="assets/architecture.svg" alt="Plate architecture: tray app, web UI and phone browser talk over HTTPS with tokens (Tailscale) to one server running the FastAPI API, the LLM parsing pipeline (brain, confirmation gate, handlers), a reminder scheduler, PostgreSQL with pgvector for the learning example library, Ollama for chat and embedding models, and faster-whisper for local transcription." width="860">

Data flows one direction: an input surface hands over plain text (or audio), the brain turns it into structured intent JSON, the confirmation gate optionally checks with you, one handler per intent does the work — through shared database and messaging modules only.

Adding a capability = one handler function + one line in the handler table + a few examples in `examples.yaml`. Handlers never write SQL or compose notifications themselves — they go through `ctx.db` and `ctx.notify`.

## Server setup (the machine with a GPU)

Prerequisites: Windows/Linux/macOS, Python 3.10+, [Docker](https://docs.docker.com/desktop/) (for PostgreSQL), [Ollama](https://ollama.com) with a small instruct model:

```
ollama pull qwen3:8b            # or any fast 4B–8B instruct model
ollama pull nomic-embed-text    # embeddings for the learning/retrieval feature
```

**Prefer llama.cpp for the chat model?** Start its `llama-server`, then set `llm.backend: "llamacpp"` and `llm.llamacpp_url` in `server/config.yaml`. Ollama is then only used for the embedding model.

Then:

```
git clone https://github.com/ajith1994/plate.git
cd plate
python -m venv .venv
.venv\Scripts\activate      # Linux/macOS: source .venv/bin/activate
python -m pip install -r requirements-server.txt
```

> Tip: use `python -m pip` (not bare `pip`) so packages always land in the
> active environment. If you use [uv](https://docs.astral.sh/uv/):
> `uv pip install -r requirements-server.txt`.

1. **Database:** create a file named `.env` next to `docker-compose.yml` containing `POSTGRES_PASSWORD=yourpassword`, then `docker compose up -d`. (Tables are created automatically on first run.)
2. **Configure:** copy `server/config.example.yaml` to `server/config.yaml`; set the same password, your model name, and your [IANA timezone](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones).
3. **Create your user** (from the `server/` directory):

   ```
   cd server
   python create_user.py YourName
   ```

   This prints an API token — you'll paste it into each of your clients.
4. **Run:**

   ```
   python main.py
   ```

## Client setup (any machine you type from)

```
python -m pip install -r requirements-client.txt
```

1. Copy `client/config.example.yaml` to `client/config.yaml`.
2. Set `server_url` — `http://localhost:8765` on the server machine itself, or `http://<tailscale-ip>:8765` from another machine (install [Tailscale](https://tailscale.com) on both, free for personal use; the IP is shown in the Tailscale app).
3. Paste your token from `create_user.py`.
4. From the `client/` directory (the server may be off, see [Works without a connection](#works-without-a-connection)):

   ```
   python main.py
   ```

A tray icon appears. Press **Ctrl+Shift+Space** (configurable) to open the typed popup — or **hold Ctrl+Space and speak**: a live waveform shows it's hearing you, and on release the recording is transcribed on the server and the heard text appears in the popup for review. Enter sends it through the normal confirmation flow.

(Windows: allow microphone access for desktop apps under Settings → Privacy & security → Microphone.)

## Web UI (no install needed)

The server also serves a browser interface (left-rail navigation with live counts; on phones: tabs at the bottom, one-line tasks you tick off or tap to open, and a month-plus-list calendar) at `http://<server>:8765` (from other devices: `http://<tailscale-ip>:8765`). Sign in with your API token. On every further device a 6-digit code is enough: press **Show code** under Settings on a signed-in device and type it on the new one (works once, for 5 minutes). It offers:

- **Tasks** — view today / all open / overdue / done / dismissed / everything, add requests in natural language (same brain + confirm/edit flow as the popup), and Done / Snooze / **Edit** / Dismiss buttons (with date and time pickers; editing resets the reminder cycle for the new time). Each task has a **color-coded priority** (high/medium/low, default medium — shown as a card edge and a dot on the calendar). Click a task's header to expand it: a **subtask checklist** (add by typing or dictation, tick items off, with a progress counter by the title and a "mark task done?" prompt when all are checked) and an **expandable notes area** you can type into or **dictate** with a mic button. All transcription is local.
- **Calendar** — Outlook-style **week view** (hour grid with status-colored blocks, a "now" line, dateless tasks as an all-day strip, and a mini month navigator with busy-day dots) plus a classic **month view**, with a Week/Month switcher. Click any empty slot to add a task at exactly that time — no LLM involved, instant. Colors: blue open, red overdue, yellow snoozed, green done, struck-through dismissed.
- **Settings** — your personal reminder behavior (notification window, lead time, repeats, nudges)
- **Training review** — every rejected or corrected parse with a ready-to-paste `examples.yaml` suggestion
- **Users** (admins only) — create users and issue tokens from the browser

The first user created with `create_user.py` is automatically an admin.

### Works without a connection

Phone, laptop and tray app each keep their own copy of your tasks, so Plate keeps working when they can't reach the server (no VPN, no internet, server off). The first time a device connects it copies everything; after that it only exchanges changes, every 15 seconds and right after each edit.

- **Adding, editing, ticking off, snoozing, notes, subtasks and the calendar** work offline. Tasks that haven't reached the server yet are marked *not synced*.
- **Sentences** ("call Alex tomorrow") need the language model, so they wait on the device. When the server is back it reads them as of the moment you wrote them and asks you to confirm.
- **Reminders** come from the device itself while it is offline, as long as the page is open or the tray app is running.
- **The same task changed in two places?** Each field is settled on its own and the newest change wins: ticking it off on the phone and editing its notes on the laptop keeps both.
- **Needs the server:** voice transcription, training review, changing settings, managing users.

For the web page, open it once over **HTTPS or localhost** (see `tailscale serve` below); on a plain `http://` address browsers don't allow opening a page offline. On a phone, use the browser's *Add to home screen* to get it as an app. *Sign out* removes the copy from the device.

### Voice input

Click the 🎤 button, speak, click again to stop. A live waveform reflects your voice's loudness while recording, so you can see the assistant is listening. The browser records and uploads the audio; the server transcribes it locally with [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (nothing leaves your machines) and drops the text into the request box for review before sending.

Two notes:

- Browsers only allow microphone access on **HTTPS or localhost**. On the server machine, `http://localhost:8765` works as-is. From other devices over Tailscale, run `tailscale serve --bg 8765` on the server once — Tailscale gives it a private `https://…ts.net` address with a valid certificate, and the mic works from any device including phones.
- Transcription runs on CPU by default (`stt.device` in `server/config.yaml`); the `small` model is fast enough on a modern CPU. Set `device: "cuda"` to use an NVIDIA GPU (requires the CUDA libraries described in the faster-whisper README).

## Usage

Type a request and press Enter. With confirmation mode on (the default), the popup pre-fills the input line with the interpretation in an editable form (`Title @ 2026-07-04 15:00`). Three options:

- **Enter** — confirm as-is
- **edit the line, then Enter** — save your refined version (logged as a `corrected` event: the best training data)
- **Esc** — cancel (logged as `rejected`, also training data)

Unanswered confirmations auto-confirm after 2 minutes, so nothing gets lost.

### Reminders & nudges

The server watches the clock: when a task's due time arrives (or your configured lead time before it), a reminder lands as a toast on every machine running your tray client, within ~45 seconds (30 s server check + 15 s client poll). Unanswered reminders repeat (default: every 15 min, 3 times), then the task just shows as **overdue** in lists. Tasks *without* a due date get an occasional "still open" nudge with a growing interval (3 h → 6 h → 12 h …) so they never rot silently. Nothing fires outside your notification window (default 08:00–21:00) — reminders that come due at night wait for morning.

All of this is configurable per user in the web UI's **Settings** tab: notification window, lead time before due, repeat interval and count, and nudges on/off.

Delivery works per device: each tray client and each open browser tab reads the notification stream with its own cursor, so **every device gets every reminder** — Windows toasts from the tray client, browser notifications from the web page (it asks for permission once; if declined, reminders appear as in-page pop-ups instead).

### Multiple users

Run `python create_user.py <name>` on the server once per person. Each user sees only their own tasks. Tokens work like passwords — anyone holding one can act as that user.

### Teaching it your phrasing (the learning loop)

The model never changes — its "learning" is an evolving example library shown to it with every request (in-context learning):

- `server/examples.yaml` holds the starter examples and doubles as the regression test suite. On first run they're imported into the database as shared examples.
- **Every time you edit a confirmation, the correction is harvested automatically** into your personal example library — dates generalized (`<TODAY>T18:00:00<TZ>`) so examples never go stale, and near-duplicate corrections replace the older version (newest wins) instead of piling up.
- Per request, the brain embeds your sentence (a local embedding model turns it into a "meaning fingerprint") and retrieves only the **k most similar** examples via pgvector — so the library can grow forever while prompts stay small, fast, and reliable.

This needs the embedding model (`ollama pull nomic-embed-text`) and the pgvector database image (already in docker-compose.yml). Without them, the brain quietly falls back to sending all of `examples.yaml`, exactly like before. Tune `llm.examples_k` in the server config.

Rejected parses remain queryable for manual review (also visible in the web UI's Training review tab):

```sql
SELECT details FROM events WHERE event_type IN ('corrected', 'rejected');
```

## Testing

```
pytest
```

`tests/test_brain.py` replays every `examples.yaml` entry through the LLM and checks the output (needs the model running; otherwise it skips) — run it after changing models. `tests/test_api.py` (the whole HTTP API, with fakes), `tests/test_parsing.py` (cleaning up the model's answers, clock arithmetic, a missing model) and `tests/test_offline_client.py` (the tray app without a server) run anywhere, no services needed. `tests/test_sync.py` checks syncing in PostgreSQL, using a temporary database called `plate_test`; it never touches your tasks.

## Project layout

```
server/
  main.py          entry point: wires services, starts scheduler + API
  api.py           HTTP endpoints (FastAPI); token auth
  core.py          handle_request(text, source) — the one door for all inputs
  brain.py         LLM parsing (schema-constrained JSON) + example retrieval/learning
  confirm.py       confirmation gate (confirm / edit / cancel)
  dispatcher.py    intent -> handler table
  handlers/        one file per capability area
  db.py            ALL database access (multi-user)
  messages.py      ALL user-facing text (server composes, clients display)
  scheduler.py     background jobs -> notifications outbox
  prefs.py         per-user settings: defaults, validation, notify-window logic
  sync.py          offline sync: merges changes from devices
  stt.py           faster-whisper wrapper (local speech-to-text)
  create_user.py   CLI: add a user, print their token
  static/          the web UI, no build step: index.html, offline.js (local copy
                   and sync), sw.js (opens the page without the server)
  schema.sql       tables + idempotent ALTER upgrades (applied automatically)
  examples.yaml    few-shot examples = personalization + regression tests
client/
  main.py          entry point: tray, hotkeys, notification polling
  api_client.py    the only file that talks to the server
  offline.py       local copy (SQLite), sync, reminders without the server
  text_input.py    the popup (tkinter) with the recording waveform
  audio.py         push-to-talk capture + loudness metering
  notify.py        toasts (Windows-specific bits isolated here)
tests/             test_brain.py needs the model, test_sync.py PostgreSQL, the rest nothing
scripts/           start / stop / restart server, start client (see below)
assets/            app icon + architecture diagram
docker-compose.yml PostgreSQL 16 + pgvector
```

## Roadmap

- **Done:** typed pipeline; confirmation gate with edit-and-confirm; client-server split; multi-user; voice everywhere (web mic + push-to-talk, with a live loudness waveform, all transcribed locally); the follow-up loop (due reminders with repeats, dateless nudges with backoff, per-user quiet hours) delivered per-device (tray toasts + browser notifications); retrieval-based learning (pgvector example library that grows from your corrections)
- **Done — web UI:** left-rail app shell with live counts; Tasks with filters, inline edit, color-coded priority, expandable notes and subtask checklists (type or dictate), reopen for closed tasks; Outlook-style week calendar + month view with click-a-slot quick-add; training review; per-user settings; user admin with a restart-server button; startup scripts
- **Done — offline:** every device keeps a copy, works without the server, and syncs when it can
- **Next:** spoken replies (TTS)
- **Later / ideas:** fuzzy matching upgrades (pg_trgm), recurring tasks, per-subtask due dates, Telegram bot, Obsidian sync

## Run at Windows startup

`scripts/` contains launchers:

- `start_server.bat` — starts the server in a visible console
- `start_server_hidden.vbs` — same, but with no window (logs go to `server/logs/server.log`)
- `stop_server.bat` — stops the server, hidden or not (kills only the process on the server port)
- `restart_server.bat` — stop + start hidden again (handy after `git pull`)
- `start_client.bat` — starts the tray client

To auto-start the server at login: press **Win+R**, type `shell:startup`, Enter — then right-drag `scripts\start_server_hidden.vbs` into that folder and choose "Create shortcuts here". Also enable Docker Desktop's own "Start when you sign in" setting (it hosts the database); Ollama starts with Windows by default. The same trick with `start_client.bat` auto-starts the tray client on any machine.

## Troubleshooting

Read `server/logs/server.log` first: it names the exact problem. Without the database the server retries for about 2 minutes, then stops. Without the language model it runs anyway: tasks, calendar and reminders work, new typed or spoken requests don't, and it picks the model up as soon as it appears. Common issues:

- **Port 5432 already in use** when starting Docker: another PostgreSQL is running. This project maps the container to host port **5433** for exactly that reason; keep `database.port: 5433` in `server/config.yaml` in sync with `docker-compose.yml`.
- **Password mismatch / can't connect after changing the password:** PostgreSQL bakes the password into the data volume on FIRST start. Changing `.env` later has no effect until you reset: `docker compose down -v && docker compose up -d` (deletes the container's data).
- **Model not found:** run `ollama list` and either `ollama pull <model>` or set `llm.model` in `server/config.yaml` to a model you have. Prefer plain instruct models — "thinking" models (e.g. Qwen 3) answer correctly but take 20–60 s per request in Ollama. With the llama.cpp backend, Plate turns thinking off.
- **Slow responses despite a good GPU:** something else may be occupying video memory. Check `ollama ps` — you want "100% GPU". The first request after startup is always slower (model loading).
- **Remote client can't reach the server:** Windows Firewall on the server must allow Python to accept connections (allow for private networks when prompted). Verify with a browser: `http://<tailscale-ip>:8765/api/health` should show `{"status":"ok"}`.
- **`pip install` succeeded but imports fail:** your `pip` and `python` point to different Pythons. Use `python -m pip install ...` inside the activated venv.

## Privacy & security

The language model, transcription, and storage all run on your server. Clients talk to it over your private network — with Tailscale, traffic is end-to-end encrypted and nothing is exposed to the public internet. Don't port-forward the server to the open internet: the token auth here is designed for a private network, not for hostile traffic.

## License

[MIT](LICENSE) — use it, fork it, build on it.
