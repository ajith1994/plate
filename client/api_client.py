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


class Unreachable(ServerError):
    """The server didn't answer: no connection, no VPN, or not running."""


class ModelMissing(ServerError):
    """The server is fine, but its language model isn't. Worth trying later."""


class EditRejected(ServerError):
    """The server couldn't parse an edited confirmation line (retryable)."""


class ServerClient:
    def __init__(self, cfg: dict):
        self.base = cfg["server_url"].rstrip("/")
        self.headers = {"Authorization": f"Bearer {cfg['token']}"}

    def _request(self, method: str, path: str, json=None, data=None,
                 timeout=60) -> dict:
        try:
            # Two limits: 4 s to connect (without the VPN it would hang for
            # long), then `timeout` for the answer.
            r = requests.request(method, self.base + path, json=json, data=data,
                                 headers=self.headers, timeout=(4, timeout))
        except requests.exceptions.RequestException as e:
            raise Unreachable(
                f"Can't reach the server at {self.base} — is it running? "
                f"({e.__class__.__name__})"
            ) from e
        try:
            answer = r.json()
        except ValueError:   # e.g. Tailscale's own error page: Plate isn't behind it
            raise Unreachable(f"No Plate server at {self.base} (HTTP {r.status_code}).")
        if r.ok:
            return answer
        detail = str(answer.get("detail") or f"Server error {r.status_code}")
        if r.status_code == 401:
            raise ServerError("Invalid token — check client/config.yaml")
        raise {400: EditRejected, 503: ModelMissing}.get(r.status_code, ServerError)(detail)

    def sync(self, since: int, now: int, changes: list[dict],
             notifications_after: int | None) -> dict:
        """Exchange changes and fetch new reminders (see server/sync.py)."""
        return self._request("POST", "/api/sync", timeout=15, json={
            "since": since, "now": now, "changes": changes,
            "notifications_after": notifications_after})

    def send_request(self, text: str, source: str = "text", **offline) -> dict:
        """offline: request_id, typed_at and now, see RequestIn in server/api.py."""
        # Generous timeout: the server may be loading the LLM (cold start).
        return self._request("POST", "/api/requests",
                             json={"text": text, "source": source, **offline}, timeout=120)

    def confirm(self, pending_id: str, edited_line: str | None = None) -> dict:
        return self._request("POST", f"/api/pending/{pending_id}/confirm",
                             json={"edited_line": edited_line})

    def cancel(self, pending_id: str) -> dict:
        return self._request("POST", f"/api/pending/{pending_id}/cancel", json={})

    def transcribe(self, audio_bytes: bytes) -> str:
        """Upload recorded audio; the server's Whisper model returns text.
        Long timeout: the first call loads the model on the server."""
        return self._request("POST", "/api/transcribe", data=audio_bytes,
                             timeout=120)["text"]
