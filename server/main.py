"""Server entry point. Run on the machine with Ollama + Postgres:

    python main.py        (from the server/ directory)

Starts: database connection (+schema), the background scheduler, and the HTTP
API (uvicorn). The language model is checked in the background: without it only
typed and spoken requests fail, while tasks, calendar and reminders still work.
"""

import logging
import logging.handlers
import threading
import time
from pathlib import Path

import uvicorn

import api
import config as config_module
import scheduler as scheduler_module
from brain import Brain
from db import Database
from messages import Messages
from models import BrainError
from stt import STT

LOG_FILE = Path(__file__).parent / "logs" / "server.log"


class _SkipPolling(logging.Filter):
    """Drop successful GET and sync lines: every open device asks every few
    seconds, which would push the useful lines out of the rotating log within a day."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args   # uvicorn: (client, method, path, http version, status)
        return not (isinstance(args, tuple) and len(args) == 5 and int(args[4]) < 400
                    and (args[1] == "GET" or args[2] == "/api/sync"))


def setup_logging() -> None:
    """Rotating log file — background services fail silently without one."""
    LOG_FILE.parent.mkdir(exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    logging.basicConfig(
        level=logging.INFO,
        handlers=[file_handler, logging.StreamHandler()],
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Two jobs every 30 s and every model call: only their problems matter.
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").addFilter(_SkipPolling())


def _await_dependency(step, label: str, log, attempts: int, delay: int) -> None:
    """Run a startup step the server can't live without, retrying if it isn't
    ready: at Windows login the server can start before Docker's Postgres.
    The reason is logged, because a hidden console shows it to nobody. When
    the attempts run out, the original SystemExit is raised."""
    for i in range(1, attempts + 1):
        try:
            step()
            return
        except SystemExit as e:
            if i == attempts:
                log.error("%s still unavailable after %d attempts (~%ds); giving up.\n%s",
                          label, attempts, attempts * delay, e)
                raise
            if i == 1:
                log.warning("%s: %s", label, str(e).strip())
            log.warning("%s not ready yet (attempt %d/%d) — retrying in %ds…",
                        label, i, attempts, delay)
            time.sleep(delay)


def _prepare_brain(brain, db, log, attempts: int, delay: int) -> None:
    """Background thread: wait for the language model, then for embeddings.

    Never gives up, so starting the model later fixes Plate without a restart.
    After the startup budget it tells the admins once and checks each minute."""
    tries, last_reason = 0, None
    while True:
        try:
            brain.check()
            break
        except BrainError as e:
            tries += 1
            if str(e) != last_reason:
                last_reason = str(e)
                log.warning("Language model not ready: %s", e)
            if tries == attempts:
                log.error("Language model still not ready; checking every minute.")
                for user in db.list_users():
                    if user.get("is_admin"):
                        db.add_notification(
                            user["id"], "Language model unavailable",
                            "New typed or spoken requests won't work. "
                            f"Tasks and reminders still do. {e}")
            time.sleep(delay if tries < attempts else 60)
    log.info("Language model ready (%s)", brain.model)

    for _ in range(attempts):
        if brain.check_embeddings():
            brain.seed_examples()   # imports new examples.yaml entries
            return
        time.sleep(delay)
    log.warning("Ollama is not reachable, so example retrieval stays off until the "
                "next restart. Using all of examples.yaml instead.")


def main() -> None:
    setup_logging()
    log = logging.getLogger("server")
    cfg = config_module.load()

    # How long to wait for Docker/Ollama at startup (covers a cold-boot race).
    startup = cfg.get("startup", {}) or {}
    attempts = int(startup.get("dependency_attempts", 40))   # 40 × 3s ≈ 2 min
    delay = int(startup.get("dependency_retry_seconds", 3))

    db = Database(cfg)
    _await_dependency(db.apply_schema, "PostgreSQL", log, attempts, delay)
    messages = Messages(cfg)
    brain = Brain(cfg, db=db)  # db enables retrieval-based examples (pgvector)
    threading.Thread(target=_prepare_brain, args=(brain, db, log, attempts, delay),
                     daemon=True, name="prepare-brain").start()

    if not db.list_users():
        log.warning("No users exist yet — create one with: python create_user.py <name>")

    stt = STT(cfg)
    if stt.available():
        log.info("Speech-to-text ready (model %r on %s; loads on first use)",
                 stt.model_size, stt.device)
    else:
        log.warning("faster-whisper not installed — voice input disabled. "
                    "Enable with: pip install faster-whisper")

    # Wire the shared services into the API module.
    api.db, api.brain, api.config, api.messages, api.stt = db, brain, cfg, messages, stt

    sched = scheduler_module.start(db, cfg, messages)

    server_cfg = cfg.get("server", {})
    host = server_cfg.get("host", "0.0.0.0")
    port = int(server_cfg.get("port", 8765))
    log.info("Plate server listening on %s:%s", host, port)
    try:
        uvicorn.run(api.app, host=host, port=port, log_config=None)
    finally:
        sched.shutdown(wait=False)
        db.close()


if __name__ == "__main__":
    main()
