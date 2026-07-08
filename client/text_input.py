"""Borderless always-on-top input popup (tkinter, ships with Python).

Threading rule: tkinter widgets may only be touched from the main (UI) thread.
Network calls run on worker threads so typing never freezes; results hop back
to the UI thread via the `post` callback provided by main.py.

Text flow:  input -> thinking -> (confirm: Enter = yes, edit line = refine,
Esc = no) -> done.
Voice flow: hold the push-to-talk key -> "Recording…" -> release ->
"Transcribing…" -> the heard text lands in the entry for review -> Enter
sends it through the same confirm flow (tagged source="voice").
"""

import logging
import threading
import tkinter as tk

from api_client import EditRejected, ServerClient, ServerError

log = logging.getLogger(__name__)

# Colors (dark, launcher-style)
BG = "#1e1e2e"
FIELD = "#313244"
FG = "#cdd6f4"
DIM = "#9399b2"
ACCENT = "#89b4fa"
ERROR = "#f38ba8"
OK = "#a6e3a1"

WIDTH = 560


class TextPopup:
    def __init__(self, root: tk.Tk, post, client: ServerClient):
        self.root = root
        self.post = post          # post(fn): run fn on the UI thread
        self.client = client
        self.win: tk.Toplevel | None = None
        self.pending: dict | None = None   # {"pending_id", "preview", "editable"}
        self._hide_job = None
        self._editable_original: str | None = None
        self._source = "text"     # "voice" after a transcription fills the entry

    # ---------- window ----------

    def show(self) -> None:
        if self.win is not None:
            self.win.deiconify()
            self.entry.focus_force()
            return
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)          # borderless
        win.attributes("-topmost", True)
        win.configure(bg=BG, padx=14, pady=10)
        x = (win.winfo_screenwidth() - WIDTH) // 2
        win.geometry(f"+{x}+220")           # position only; size follows content

        self.entry = tk.Entry(win, font=("Segoe UI", 14), bg=FIELD, fg=FG,
                              insertbackground=FG, relief="flat", width=44)
        self.entry.pack(fill="x", ipady=6)
        self.status = tk.Label(win, text="Type a request — Enter to send, Esc to close",
                               font=("Segoe UI", 9), bg=BG, fg=DIM,
                               anchor="w", justify="left", wraplength=WIDTH - 30)
        self.status.pack(fill="x", pady=(6, 0))

        win.bind("<Return>", self._on_enter)
        win.bind("<Escape>", self._on_escape)
        self.entry.bind("<Key>", self._cancel_autohide)
        self.win = win
        win.after(10, lambda: (win.focus_force(), self.entry.focus_set()))

    def hide(self) -> None:
        self._cancel_autohide()
        if self.win is not None:
            self.win.destroy()
            self.win = None
        self.pending = None
        self._source = "text"

    # ---------- push-to-talk states (called via post from main.py) ----------

    def can_record(self) -> bool:
        """Don't let a recording trample an open confirmation."""
        return self.pending is None

    def show_recording(self) -> None:
        self.show()
        self._cancel_autohide()
        self.entry.config(state="disabled")
        self.status.config(text="● Recording — release the key when done.", fg=ERROR)

    def show_transcribing(self) -> None:
        if self.win is None:
            return
        self.status.config(text="Transcribing…", fg=DIM)

    def fill_with_transcript(self, text: str) -> None:
        """The server heard this. Put it in the entry for review — the user
        presses Enter to send (or edits first, or Esc to drop it)."""
        if self.win is None:
            return
        self.entry.config(state="normal")
        self.entry.delete(0, "end")
        self.entry.insert(0, text)
        self.entry.focus_set()
        self._source = "voice"
        self.status.config(text="Heard you — Enter to send, or edit first. Esc = discard.",
                           fg=OK)

    def show_note(self, message: str, error: bool = False) -> None:
        """Transient info like 'too short' or a transcription error."""
        self.show()
        self.entry.config(state="normal")
        self.status.config(text=message, fg=ERROR if error else DIM)
        self._hide_job = self.win.after(3000, self.hide)

    # ---------- events ----------

    def _on_enter(self, event=None):
        if self.pending is not None:                 # confirm state
            pending = self.pending
            edited_line = None
            if pending["editable"] is not None:
                text = self.entry.get().strip()
                if text != self._editable_original:
                    edited_line = text               # the user refined it
            self._finish(lambda: self.client.confirm(pending["pending_id"],
                                                     edited_line), pending)
            return
        text = self.entry.get().strip()
        if not text:
            return
        source, self._source = self._source, "text"
        self._set_busy("Thinking…")
        threading.Thread(target=self._run, args=(text, source), daemon=True).start()

    def _on_escape(self, event=None):
        if self.pending is not None:                 # confirm state: Esc = no
            pending = self.pending
            self._finish(lambda: self.client.cancel(pending["pending_id"]), None)
            return
        self.hide()

    # ---------- worker-thread plumbing ----------

    def _run(self, text: str, source: str) -> None:
        """Worker thread: send the request to the server."""
        try:
            outcome = self.client.send_request(text, source)
        except ServerError as e:
            outcome = {"kind": "result", "message": str(e), "ok": False}
        except Exception as e:
            log.exception("send_request failed")
            outcome = {"kind": "result", "message": f"Error: {e}", "ok": False}
        self.post(lambda: self._show_outcome(outcome))

    def _finish(self, action, retry_pending: dict | None) -> None:
        """Run confirm()/cancel() (a network call) off the UI thread.
        retry_pending: if the server rejects an edited line (bad time format),
        restore this pending state so the user can fix the line and retry."""
        self.pending = None
        self._set_busy("Saving…")

        def work():
            try:
                result = action()
            except EditRejected as e:
                self.post(lambda: self._show_edit_error(str(e), retry_pending))
                return
            except ServerError as e:
                result = {"kind": "result", "message": str(e), "ok": False}
            except Exception as e:
                log.exception("confirm/cancel failed")
                result = {"kind": "result", "message": f"Error: {e}", "ok": False}
            self.post(lambda: self._show_final(result))

        threading.Thread(target=work, daemon=True).start()

    # ---------- UI updates (main thread only) ----------

    def _show_outcome(self, outcome: dict) -> None:
        if self.win is None:
            return
        if outcome.get("kind") == "pending":
            self.pending = outcome
            if outcome["editable"] is not None:
                # Editable confirm: pre-fill the entry with the interpretation
                # so the user can refine it before pressing Enter.
                self.entry.config(state="normal")
                self.entry.delete(0, "end")
                self.entry.insert(0, outcome["editable"])
                self._editable_original = outcome["editable"]
                hint = "[Enter = confirm · edit line to refine · Esc = cancel]"
            else:
                hint = "[Enter = confirm, Esc = cancel]"
            self.status.config(fg=ACCENT, text=f"{outcome['preview']}   {hint}")
        else:
            self._show_final(outcome)

    def _show_edit_error(self, message: str, retry_pending: dict | None) -> None:
        """Bad edited line: show why and stay in the confirm state."""
        if self.win is None:
            return
        self.pending = retry_pending
        self.entry.config(state="normal")
        self.status.config(text=f"{message} — fix it, or Esc to cancel", fg=ERROR)

    def _show_final(self, result: dict) -> None:
        if self.win is None:
            return
        self.status.config(text=result.get("message") or "Done.",
                           fg=FG if result.get("ok") else ERROR)
        self.entry.config(state="normal")
        self.entry.delete(0, "end")
        # Linger so the message is readable; typing again cancels the auto-hide.
        self._hide_job = self.win.after(3000, self.hide)

    def _set_busy(self, text: str) -> None:
        self._cancel_autohide()
        self.status.config(text=text, fg=DIM)
        self.entry.config(state="disabled")

    def _cancel_autohide(self, event=None):
        if self._hide_job is not None and self.win is not None:
            self.win.after_cancel(self._hide_job)
            self._hide_job = None
