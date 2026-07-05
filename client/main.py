"""Client entry point. Run on any machine that can reach the server:

    python main.py        (from the client/ directory)

Starts: tray icon, global hotkey, the popup, and a background thread that
polls the server for reminder notifications.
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


def make_tray_icon(post, popup: TextPopup, on_quit) -> pystray.Icon:
    # Simple blue dot drawn in code — no image file to ship.
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((8, 8, 56, 56), fill=(137, 180, 250, 255))
    menu = pystray.Menu(
        pystray.MenuItem("Open Plate", lambda icon, item: post(popup.show),
                         default=True),
        pystray.MenuItem("Quit", on_quit),
    )
    return pystray.Icon("plate", img, "Plate", menu)


def poll_notifications(client: ServerClient, notifier: Notifier,
                       stop: threading.Event, seconds: int) -> None:
    """Background thread: ask the server for due reminders every N seconds."""
    log = logging.getLogger("poll")
    while not stop.wait(seconds):
        try:
            for n in client.poll_notifications():
                notifier.toast(n["title"], n["body"])
        except Exception:
            log.debug("Notification poll failed (server offline?)", exc_info=True)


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

    hotkey = cfg["hotkeys"]["text_popup"]
    keyboard.add_hotkey(hotkey, lambda: post(popup.show))

    log.info("Client started. Text popup on %s, server %s", hotkey, cfg["server_url"])
    notifier.toast("Plate connected",
                   f"Press {hotkey} to type a request.")
    root.mainloop()


if __name__ == "__main__":
    main()
