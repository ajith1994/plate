"""Server entry point. Run on the machine with Ollama + Postgres:

    python main.py        (from the server/ directory)

Starts: database connection (+schema), the brain (with startup checks),
the background scheduler, and the HTTP API (uvicorn).
"""

import logging
import logging.handlers
from pathlib import Path

import uvicorn

import api
import config as config_module
import scheduler as scheduler_module
from brain import Brain
from db import Database
from messages import Messages
from stt import STT

LOG_FILE = Path(__file__).parent / "logs" / "server.log"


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


def main() -> None:
    setup_logging()
    log = logging.getLogger("server")
    cfg = config_module.load()

    db = Database(cfg)
    db.apply_schema()          # also fails fast if Postgres is unreachable
    messages = Messages(cfg)
    brain = Brain(cfg, db=db)  # db enables retrieval-based examples (pgvector)
    brain.check()              # fails fast if Ollama/model is missing
    brain.seed_examples()      # first run: import examples.yaml as starters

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
