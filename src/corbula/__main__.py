"""Desktop launcher: starts FastAPI on a thread and opens a pywebview window.

Closing the window (X) keeps Corbula alive in the background so the Telegram
session and any mounted drive survive: on Windows/Linux it minimizes to a
system-tray icon; on macOS the window hides and the app stays in the Dock
(pystray needs the Cocoa main thread, which pywebview owns, so no tray there).
The app fully quits only via File -> Quit or the tray's Quit item.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import Any

import uvicorn
import webview

from .app import create_app
from .config import get_settings
from .logging_setup import configure_logging
from .telegram.client import secure_session_file

logger = logging.getLogger(__name__)

UI_DIR = Path(__file__).parent / "ui"
_TRAY_ICON = UI_DIR / "corbula-mark-teal.png"


def _acquire_pid_lock() -> None:
    settings = get_settings()
    pid_file = settings.pid_file
    if pid_file.exists():
        try:
            existing = int(pid_file.read_text().strip())
        except (OSError, ValueError):
            existing = -1
        if existing > 0 and _pid_alive(existing):
            sys.stderr.write(f"corbula already running (pid {existing}). Exiting.\n")
            sys.exit(1)
    pid_file.write_text(str(os.getpid()))


def _release_pid_lock() -> None:
    pid_file = get_settings().pid_file
    with contextlib.suppress(FileNotFoundError):
        pid_file.unlink()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _run_server(server: uvicorn.Server) -> None:
    server.run()


class _Bridge:
    """JS API exposed to the page.

    pywebview exposes every non-underscore method to JS, so the public surface is
    deliberately the four methods below — all user-gated and none taking a
    caller-supplied path, so injected script can't read or write arbitrary files:

    - ``quit`` — triggers the same shutdown as File -> Quit.
    - ``save_file`` — writes export ``content`` to a location the user picks in
      the native Save dialog (the web blob/``<a download>`` path is a no-op
      inside pywebview). The destination comes from the OS dialog, never from JS.
    - ``pick_folder`` — returns a directory the user picks in the native folder
      dialog (used by Settings -> Set Download Path), or ``None`` on cancel.
    - ``pick_file`` — returns a file the user picks in the native Open dialog
      (used by folder uploads; the webview's own file input drops double-click
      selections on some hosts), or ``None`` on cancel.

    The window reference lives in a private holder filled after window creation,
    so no internal setter is exposed on the bridge.
    """

    def __init__(self, quit_cb: Any, window_ref: dict[str, Any]) -> None:
        self._quit_cb = quit_cb
        self._window_ref = window_ref

    def quit(self) -> None:
        self._quit_cb()

    def save_file(self, suggested_name: str, content: str) -> str | None:
        window = self._window_ref.get("window")
        if window is None:
            return None
        # Strip any path components a caller put in the suggested name
        name = Path(str(suggested_name or "")).name or "corbula-export.json"
        result = window.create_file_dialog(webview.SAVE_DIALOG, save_filename=name)
        if not result:
            return None
        path = result if isinstance(result, str) else result[0]
        Path(path).write_text(str(content), encoding="utf-8")
        return path

    def pick_folder(self) -> str | None:
        window = self._window_ref.get("window")
        if window is None:
            return None
        result = window.create_file_dialog(webview.FOLDER_DIALOG)
        if not result:
            return None
        return result if isinstance(result, str) else result[0]

    def pick_file(self) -> str | None:
        window = self._window_ref.get("window")
        if window is None:
            return None
        result = window.create_file_dialog(webview.OPEN_DIALOG)
        if not result:
            return None
        return result if isinstance(result, str) else result[0]


def _start_server(settings: Any) -> uvicorn.Server:
    config = uvicorn.Config(
        create_app(),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=False,
    )
    server = uvicorn.Server(config)
    threading.Thread(target=_run_server, args=(server,), daemon=True).start()
    _wait_until_ready(server)
    return server


def main() -> None:
    settings = get_settings()
    configure_logging(settings)
    secure_session_file(settings)
    _acquire_pid_lock()

    server = _start_server(settings)

    # Tray and quit state shared between the tray thread and the window events.
    quitting = threading.Event()
    icon_holder: dict[str, Any] = {"icon": None}

    def _quit() -> None:
        quitting.set()
        tray = icon_holder.get("icon")
        if tray is not None:
            with contextlib.suppress(Exception):
                tray.stop()
        if window is not None:
            with contextlib.suppress(Exception):
                window.destroy()

    url = f"http://{settings.host}:{settings.port}/"
    _wait_until_healthy(url)
    window_ref: dict[str, Any] = {}
    bridge = _Bridge(_quit, window_ref)
    window = webview.create_window(
        title="Corbula",
        url=url,
        width=1200,
        height=780,
        min_size=(900, 560),
        js_api=bridge,
    )
    if window is None:
        raise RuntimeError("Failed to create pywebview window")
    window_ref["window"] = window

    def _on_closing() -> bool:
        # X hides to the tray (Dock on macOS); allow the close only on an
        # explicit quit.
        if quitting.is_set():
            return True
        window.hide()
        if sys.platform == "darwin":
            # No tray reopen hook on macOS: lock now so the hidden session
            with contextlib.suppress(Exception):
                window.evaluate_js("window.corbulaReopen(false)")
        return False

    window.events.closing += _on_closing

    def _show(open_settings: bool) -> None:
        window.show()
        # Re-apply the passcode lock (and optionally open Settings) on every
        # re-open, so a minimized unlocked session can't leak.
        with contextlib.suppress(Exception):
            window.evaluate_js(f"window.corbulaReopen({json.dumps(open_settings)})")

    _start_tray(_show, _quit, icon_holder)

    # Persist web storage (localStorage: graph layout, view prefs) across
    # restarts;
    storage_path = settings.data_dir / "webview"
    storage_path.mkdir(parents=True, exist_ok=True)

    try:
        webview.start(private_mode=False, storage_path=str(storage_path))
    finally:
        tray = icon_holder.get("icon")
        if tray is not None:
            with contextlib.suppress(Exception):
                tray.stop()
        server.should_exit = True
        _release_pid_lock()
        with contextlib.suppress(Exception):
            signal.raise_signal(signal.SIGTERM)


def _start_tray(show_cb: Any, quit_cb: Any, holder: dict[str, Any]) -> None:
    """Start the tray thread on Windows/Linux; macOS hides to the Dock instead."""
    if sys.platform == "darwin":
        return
    threading.Thread(target=_run_tray, args=(show_cb, quit_cb, holder), daemon=True).start()


def _run_tray(show_cb: Any, quit_cb: Any, holder: dict[str, Any]) -> None:
    """Run the system-tray icon (blocking) on its own thread.

    Windows/Linux only — on macOS the tray would need the Cocoa main thread,
    which pywebview holds, so the launcher hides to the Dock instead.
    """
    try:
        import pystray  # noqa: PLC0415 (lazy: tray is optional at runtime)
        from PIL import Image  # noqa: PLC0415 (lazy: tray is optional at runtime)
    except Exception:  # pragma: no cover - tray is optional at runtime
        logger.warning("pystray/Pillow unavailable; tray icon disabled")
        return

    try:
        image = Image.open(_TRAY_ICON)
    except Exception:
        logger.warning("Tray icon image missing at %s", _TRAY_ICON)
        return

    def _spawn(action: Any) -> Any:
        # On Linux the appindicator menu callbacks are dispatched on the GTK
        # main loop; a blocking call there (evaluate_js waits on that same
        # loop) deadlocks the whole UI. Run every action on a worker thread —
        # pywebview marshals show/destroy/evaluate_js back via glib.idle_add.
        def _cb(*_args: Any) -> None:
            threading.Thread(target=action, daemon=True).start()

        return _cb

    menu = pystray.Menu(
        pystray.MenuItem("Open Corbula", _spawn(lambda: show_cb(False)), default=True),
        pystray.MenuItem("Settings", _spawn(lambda: show_cb(True))),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", _spawn(quit_cb)),
    )
    try:
        icon = pystray.Icon("corbula", image, "Corbula", menu)
        holder["icon"] = icon
        icon.run()
    except Exception:  # pragma: no cover - tray backend is optional at runtime
        # A missing/broken tray backend (e.g. appindicator) must never take down
        # the app;
        logger.warning("Tray backend unavailable; tray icon disabled", exc_info=True)
        holder["icon"] = None


def _wait_until_ready(server: uvicorn.Server, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if getattr(server, "started", False):
            return
        time.sleep(0.05)
    logger.warning("Uvicorn did not signal start within %.1fs", timeout)


def _wait_until_healthy(url: str, timeout: float = 10.0) -> None:
    """Poll the readiness endpoint so the window only loads once the API answers.

    Replaces the implicit "server is up by the time the page loads" assumption
    with an explicit check (and a clean log if the port is taken or startup threw).
    """
    health_url = f"{url}api/v1/meta/health"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            # Loopback http URL built from settings — not a user-supplied scheme.
            with urllib.request.urlopen(health_url, timeout=1.0) as resp:  # noqa: S310
                if resp.status == HTTPStatus.OK:
                    return
        except (urllib.error.URLError, OSError):
            time.sleep(0.1)
    logger.warning("API health check did not pass within %.1fs", timeout)


if __name__ == "__main__":
    main()
