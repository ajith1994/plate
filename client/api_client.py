"""The only file that talks to the server. Thin wrapper around HTTP calls.

Responses come back as plain dicts:
  {"kind": "result", "message": str, "ok": bool}
  {"kind": "pending", "pending_id": str, "preview": str, "editable": str|None}
"""

import logging

import requests

log = logging.getLogger(__name__)


class ServerError(Exception):
    """Anything that should be shown to the user as an error message."""


class EditRejected(ServerError):
    """The server couldn't parse an edited confirmation line (retryable)."""


class ServerClient:
    def __init__(self, cfg: dict):
        self.base = cfg["server_url"].rstrip("/")
        self.headers = {"Authorization": f"Bearer {cfg['token']}"}

    def _request(self, method: str, path: str, json=None, timeout=60) -> dict:
        try:
            r = requests.request(method, self.base + path, json=json,
                                 headers=self.headers, timeout=timeout)
        except requests.exceptions.RequestException as e:
            raise ServerError(
                f"Can't reach the server at {self.base} — is it running? "
                f"({e.__class__.__name__})"
            ) from e
        if r.status_code == 400:
            raise EditRejected(r.json().get("detail", "The server rejected the input"))
        if r.status_code == 401:
            raise ServerError("Invalid token — check client/config.yaml")
        if r.status_code == 404:
            raise ServerError(r.json().get("detail", "Not found"))
        r.raise_for_status()
        return r.json()

    def health(self) -> None:
        self._request("GET", "/api/health", timeout=5)

    def send_request(self, text: str, source: str = "text") -> dict:
        # Generous timeout: the server may be loading the LLM (cold start).
        return self._request("POST", "/api/requests",
                             json={"text": text, "source": source}, timeout=120)

    def confirm(self, pending_id: str, edited_line: str | None = None) -> dict:
        return self._request("POST", f"/api/pending/{pending_id}/confirm",
                             json={"edited_line": edited_line})

    def cancel(self, pending_id: str) -> dict:
        return self._request("POST", f"/api/pending/{pending_id}/cancel", json={})

    def poll_notifications(self) -> list[dict]:
        return self._request("GET", "/api/notifications", timeout=10)["notifications"]
