"""Client entry point. Run on any machine that can reach the server:

    python main.py        (from the client/ directory)

Starts: tray icon, global hotkeys (typed popup + push-to-talk), the popup,
and a background thread that polls the server for reminder notifications.

Push-to-talk: hold the key combo, speak, release. The recording goes to the
server for transcription; the heard text lands in the popup for review, and
Enter sends it through the normal confirmation flow.
"""

import logging
import logging.handlers
import queue
import threading
import tkinter as tk
from pathlib import Path

import keyboard
import pystray
from PIL import Image, ImageDraw

import config as config_module
from api_client import ServerClient, ServerError
from audio import AudioRecorder
from notify import Notifier
from text_input import TextPopup

LOG_FILE = Path(__file__).parent / "logs" / "client.log"


def setup_logging() -> None:
    LOG_FILE.parent.mkdir(exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    logging.basicConfig(
        level=logging.INFO,
        handlers=[file_handler, logging.StreamHandler()],
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _plate_image(size: int = 64) -> Image.Image:
    """The Plate icon (ceramic plate + done-check), drawn in code so the
    client has no image file to ship. Mirrors assets/icon.svg."""
    s = size / 128  # the SVG is designed on a 128x128 grid
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, size - 1, size - 1), radius=int(28 * s),
                        fill=(30, 30, 46, 255))
    d.ellipse((16 * s, 16 * s, 112 * s, 112 * s),
              fill=(227, 231, 241, 255), outline=(170, 179, 201, 255),
              width=max(1, int(2 * s)))
    d.ellipse((31 * s, 31 * s, 97 * s, 97 * s),
              fill=(205, 212, 228, 255), outline=(183, 192, 212, 255),
              width=max(1, int(2.5 * s)))
    d.line([(49 * s, 66 * s), (60 * s, 77 * s), (81 * s, 53 * s)],
           fill=(47, 162, 92, 255), width=max(2, int(10.5 * s)),
           joint="curve")
    return img


def make_tray_icon(post, popup: TextPopup, on_quit) -> pystray.Icon:
    img = _plate_image()
    menu = pystray.Menu(
        pystray.MenuItem("Open Plate", lambda icon, item: post(popup.show),
                         default=True),
        pystray.MenuItem("Quit", on_quit),
    )
    return pystray.Icon("plate", img, "Plate", menu)


def poll_notifications(client: ServerClient, notifier: Notifier,
                       stop: threading.Event, seconds: int) -> None:
    """Background thread: ask the server for due reminders every N seconds.

    Uses a cursor (the last notification id this device has seen), so every
    device — this tray client, the browser tab — receives every notification
    exactly once each. The first successful call only sets the cursor; old
    notifications are never replayed."""
    log = logging.getLogger("poll")
    cursor: int | None = None
    warned = False
    while not stop.wait(seconds):
        try:
            data = client.poll_notifications(cursor)
            if cursor is None:
                log.info("Notification stream connected (starting at id %s)",
                         data["latest_id"])
            else:
                for n in data["notifications"]:
                    log.info("Notification: %s — %s", n["title"], n["body"])
                    notifier.toast(n["title"], n["body"])
            cursor = data["latest_id"]
            warned = False
        except Exception as e:
            if not warned:  # warn once, not every 15 s
                log.warning("Notification poll failing: %s — retrying quietly. "
                            "(Server offline, or server/client versions mismatch?)", e)
                warned = True


def wire_push_to_talk(cfg: dict, post, popup: TextPopup,
                      client: ServerClient, notifier: Notifier) -> None:
    """Hold the combo to record; releasing the combo's main key stops it."""
    log = logging.getLogger("ptt")
    combo = cfg["hotkeys"].get("push_to_talk", "ctrl+space")
    release_key = combo.split("+")[-1]   # e.g. "space" out of "ctrl+space"
    recorder = AudioRecorder()

    def on_press():
        if recorder.recording or not popup.can_record():
            return
        try:
            recorder.start()
        except Exception as e:
            log.exception("Microphone failed")
            notifier.toast("Microphone error",
                           f"{e} — check Settings > Privacy > Microphone.")
            return
        # pass the level source so the popup can draw a live waveform
        post(lambda: popup.show_recording(recorder.levels))

    def on_release(event):
        if not recorder.recording:
            return
        wav = recorder.stop()
        if wav is None:
            post(lambda: popup.show_note(
                "Too short — hold the key while you speak."))
            return
        post(popup.show_transcribing)

        def work():
            try:
                text = client.transcribe(wav)
                post(lambda: popup.fill_with_transcript(text))
            except ServerError as e:
                post(lambda: popup.show_note(str(e), error=True))
            except Exception as e:
                log.exception("Transcription failed")
                post(lambda: popup.show_note(f"Error: {e}", error=True))

        threading.Thread(target=work, daemon=True).start()

    keyboard.add_hotkey(combo, on_press)
    keyboard.on_release_key(release_key, on_release)
    log.info("Push-to-talk on %s (hold to record)", combo)


def main() -> None:
    setup_logging()
    log = logging.getLogger("client")
    cfg = config_module.load()

    client = ServerClient(cfg)
    try:
        client.health()   # fail fast with a clear message
    except ServerError as e:
        raise SystemExit(
            f"\n{e}\n\nStart the server first (python main.py in server/), "
            "and check server_url in client/config.yaml.\n"
        )
    notifier = Notifier()

    # UI thread machinery: hidden root window + a queue other threads post to.
    root = tk.Tk()
    root.withdraw()  # no main window — only the popup and the tray icon
    ui_queue: queue.Queue = queue.Queue()

    def post(fn):
        ui_queue.put(fn)

    def poll_ui():
        try:
            while True:
                ui_queue.get_nowait()()
        except queue.Empty:
            pass
        root.after(50, poll_ui)

    poll_ui()

    popup = TextPopup(root, post, client)

    stop = threading.Event()
    threading.Thread(target=poll_notifications,
                     args=(client, notifier, stop, int(cfg.get("poll_seconds", 15))),
                     daemon=True).start()

    def shutdown():
        log.info("Shutting down")
        try:
            stop.set()
            keyboard.unhook_all()
            tray.stop()
        finally:
            root.destroy()

    tray = make_tray_icon(post, popup, on_quit=lambda icon, item: post(shutdown))
    tray.run_detached()  # tray runs on its own thread

    text_hotkey = cfg["hotkeys"]["text_popup"]
    keyboard.add_hotkey(text_hotkey, lambda: post(popup.show))
    wire_push_to_talk(cfg, post, popup, client, notifier)

    log.info("Client started. Popup on %s, server %s", text_hotkey, cfg["server_url"])
    notifier.toast("Plate connected",
                   f"{text_hotkey} to type · hold "
                   f"{cfg['hotkeys'].get('push_to_talk', 'ctrl+space')} to speak.")
    root.mainloop()


if __name__ == "__main__":
    main()
