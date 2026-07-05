"""Loads the client's config.yaml into a plain dict."""

from pathlib import Path

import yaml

ROOT = Path(__file__).parent


def load(path: str | Path = ROOT / "config.yaml") -> dict:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            "client/config.yaml not found. Copy client/config.example.yaml to "
            "client/config.yaml and fill in server_url and your token."
        )
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)
