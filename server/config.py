"""Loads the server's config.yaml into a plain dict."""

from pathlib import Path

import yaml

ROOT = Path(__file__).parent


def load(path: str | Path = ROOT / "config.yaml") -> dict:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            "server/config.yaml not found. Copy server/config.example.yaml to "
            "server/config.yaml and edit it (at minimum the database password)."
        )
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)
