"""Client-side output: toast notifications (and voice later).

The server composes all message TEXT; this module only displays it.
Windows-specific code (winotify) is isolated here so porting the client to
Linux/macOS later means swapping this one file.
"""

import logging

log = logging.getLogger(__name__)

APP_NAME = "Plate"

try:
    from winotify import Notification
    HAVE_TOAST = True
except ImportError:  # not on Windows -> log only
    HAVE_TOAST = False


class Notifier:
    def toast(self, title: str, body: str = "") -> None:
        if HAVE_TOAST:
            try:
                Notification(app_id=APP_NAME, title=title, msg=body).show()
                return
            except Exception:
                log.exception("Toast failed; falling back to log")
        log.info("TOAST | %s | %s", title, body)

    def speak(self, text: str) -> None:
        """Text-to-speech placeholder — Phase 3 wires up pyttsx3/Piper."""
        log.info("SPEAK | %s", text)
