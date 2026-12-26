"""Desktop launcher: starts FastAPI on a thread and opens a pywebview window.

Closing the window (X) keeps Corbula alive in the background so the Telegram
session and any mounted drive survive: on Windows/Linux it minimizes to a
system-tray icon; on macOS the window hides and the app stays in the Dock
(pystray needs the Cocoa main thread, which pywebview owns, so no tray there).
The app fully quits only via File -> Quit or the tray's Quit item.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import Any, BinaryIO

import uvicorn
import webview

from .api.dependencies import get_mount_service, get_security_service, get_update_service
from .app import create_app
from .config import get_settings
from .logging_setup import configure_logging
from .services.picker_tokens import issue_upload_token
from .telegram.client import is_cryptg_active, secure_session_file

logger = logging.getLogger(__name__)

UI_DIR = Path(__file__).parent / "ui"
_TRAY_ICON = UI_DIR / "corbula-mark-teal.png"
# Lock a 1-byte sentinel well past EOF so Windows mandatory byte-range locking
# does not block buffered reads of the ASCII PID at offset 0 (e.g. Path.read_text).
_LOCK_OFFSET = 1024 * 1024
_PID_READ_BYTES = 64
_MAX_PORT = 65535
_PORT_FALLBACK_ATTEMPTS = 20
_SERVER_SHUTDOWN_TIMEOUT = 15.0
_pid_lock_holder: dict[str, BinaryIO | None] = {"file": None}


def _try_lock_file(fh: BinaryIO) -> bool:
    """Acquire a non-blocking exclusive OS lock on ``fh`` (kernel-released on exit)."""
    if sys.platform == "win32":
        import msvcrt  # noqa: PLC0415

        fh.seek(_LOCK_OFFSET)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    else:
        import fcntl  # noqa: PLC0415

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True


def _unlock_file(fh: BinaryIO) -> None:
    if sys.platform == "win32":
        import msvcrt  # noqa: PLC0415

        with contextlib.suppress(OSError):
            fh.seek(_LOCK_OFFSET)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl  # noqa: PLC0415

        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_locked_pid(fh: BinaryIO) -> str:
    with contextlib.suppress(OSError):
        fh.seek(0)
        raw = fh.read(_PID_READ_BYTES).decode("ascii", errors="ignore").strip()
        if raw.isdigit():
            return raw
    return "unknown"


def _acquire_pid_lock() -> None:
    settings = get_settings()
    pid_file = settings.pid_file
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    # Use an OS-held file lock rather than os.kill(pid, 0): on Windows
    # os.kill(pid, 0) sends CTRL_C_EVENT and crashes headless PyInstaller builds
    # with SystemError/WinError 6, and a kernel lock auto-clears on crash/kill.
    fd = os.open(pid_file, os.O_RDWR | os.O_CREAT, 0o600)
    fh = os.fdopen(fd, "r+b", buffering=0)
    if not _try_lock_file(fh):
        existing = _read_locked_pid(fh)
        fh.close()
        msg = f"corbula already running (pid {existing}). Exiting.\n"
        logger.warning(msg.strip())
        if sys.stderr is not None:
            with contextlib.suppress(OSError):
                sys.stderr.write(msg)
        sys.exit(1)
    try:
        fh.seek(0)
        fh.truncate(0)
        fh.write(f"{os.getpid()}\n".encode("ascii"))
    except BaseException:
        _unlock_file(fh)
        fh.close()
        raise
    _pid_lock_holder["file"] = fh


def _release_pid_lock() -> None:
    fh = _pid_lock_holder.get("file")
    _pid_lock_holder["file"] = None
    if fh is None:
        return
    pid_file = get_settings().pid_file
    if sys.platform != "win32":
        # Unlink while still holding flock so a successor's newly locked file
        # can never be deleted between unlock and unlink.
        with contextlib.suppress(OSError):
            st_open = os.fstat(fh.fileno())
            st_path = os.stat(pid_file)
            if (st_open.st_dev, st_open.st_ino) == (st_path.st_dev, st_path.st_ino):
                pid_file.unlink()
        _unlock_file(fh)
        with contextlib.suppress(OSError):
            fh.close()
        return
    _unlock_file(fh)
    with contextlib.suppress(OSError):
        fh.close()
    with contextlib.suppress(OSError):
        pid_file.unlink()


def _bind_server_socket(
    host: str,
    preferred_port: int,
    *,
    fallback_attempts: int = _PORT_FALLBACK_ATTEMPTS,
) -> tuple[socket.socket, int]:
    """Bind a loopback listening socket, preferring ``preferred_port``.

    Tries ``preferred_port`` first so ``localStorage`` (scoped by origin) stays
    stable across restarts. If another process already holds that port, steps
    through the next ``fallback_attempts`` consecutive ports before falling back
    to an OS-assigned ephemeral port.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    candidates = [
        preferred_port + offset
        for offset in range(fallback_attempts + 1)
        if preferred_port + offset <= _MAX_PORT
    ]
    candidates.append(0)

    last_error: OSError | None = None
    for port in candidates:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32":
                # Refuse to double-bind a port held by another process (Windows
                # allows silent hijacking under SO_REUSEADDR).
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            actual_port = int(sock.getsockname()[1])
            if actual_port != preferred_port:
                logger.warning(
                    "Port %d on %s is already in use; falling back to port %d",
                    preferred_port,
                    host,
                    actual_port,
                )
            return sock, actual_port
        except OSError as exc:
            last_error = exc
            sock.close()
    raise RuntimeError(f"Could not bind local server on {host}") from last_error


def _run_server(
    server: uvicorn.Server,
    sock: socket.socket,
    error_holder: dict[str, BaseException | None],
) -> None:
    try:
        server.run(sockets=[sock])
    except BaseException as exc:
        error_holder["error"] = exc
        logger.exception("Uvicorn server thread exited unexpectedly")
    finally:
        with contextlib.suppress(OSError):
            sock.close()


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
    - ``pick_file`` — registers the file the user picks in the native Open
      dialog and returns ``{token, name}`` (single-use upload token; the raw
      path never crosses back from JS), or ``None`` on cancel.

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

    def pick_file(self) -> dict[str, str] | None:
        window = self._window_ref.get("window")
        if window is None:
            return None
        result = window.create_file_dialog(webview.OPEN_DIALOG)
        if not result:
            return None
        raw = result if isinstance(result, str) else result[0]
        picked = Path(raw)
        return {"token": issue_upload_token(picked), "name": picked.name}


def _start_server(settings: Any) -> tuple[uvicorn.Server, int, threading.Thread]:
    sock, port = _bind_server_socket(settings.host, settings.port)
    try:
        config = uvicorn.Config(
            create_app(port=port),
            host=settings.host,
            port=port,
            log_level=settings.log_level.lower(),
            access_log=False,
        )
        server = uvicorn.Server(config)
    except BaseException:
        sock.close()
        raise
    error_holder: dict[str, BaseException | None] = {"error": None}
    thread = threading.Thread(
        target=_run_server,
        args=(server, sock, error_holder),
        daemon=True,
    )
    thread.start()
    try:
        _wait_until_ready(server, thread, error_holder)
    except BaseException:
        server.should_exit = True
        thread.join(timeout=2.0)
        raise
    logger.info("Corbula API listening on http://%s:%d", settings.host, port)
    return server, port, thread


def _cleanup_runtime(
    server: uvicorn.Server | None,
    icon_holder: dict[str, Any],
    server_thread: threading.Thread | None = None,
    *,
    shutdown_timeout: float = _SERVER_SHUTDOWN_TIMEOUT,
    force_exit_on_hang: bool = False,
) -> bool:
    tray = icon_holder.get("icon")
    if tray is not None:
        with contextlib.suppress(Exception):
            tray.stop()
    clean_exit = True
    try:
        if server is not None:
            server.should_exit = True
        if server_thread is not None and server_thread.is_alive():
            server_thread.join(timeout=shutdown_timeout)
            if server_thread.is_alive():
                clean_exit = False
                logger.error(
                    "Local API server thread did not exit within %.1fs",
                    shutdown_timeout,
                )
    finally:
        _release_pid_lock()
    if not clean_exit and force_exit_on_hang:
        with contextlib.suppress(Exception):
            signal.raise_signal(signal.SIGTERM)
    return clean_exit


_WINFORMS_STATE_MAXIMIZED = 2  # System.Windows.Forms.FormWindowState.Maximized


def _is_maximized_state(state: Any) -> bool:
    """True when a WinForms ``WindowState`` enum/value represents Maximized."""
    if state is None:
        return False
    to_str = getattr(state, "ToString", None)
    raw = to_str() if callable(to_str) else str(state)
    if str(raw).rsplit(".", 1)[-1].lower() == "maximized":
        return True
    try:
        return int(state) == _WINFORMS_STATE_MAXIMIZED
    except (TypeError, ValueError):
        return False


def _run_on_winforms_ui(control: Any, fn: Any) -> Any:
    """Invoke ``fn`` on the WinForms STA UI thread when required."""
    if getattr(control, "InvokeRequired", False) and hasattr(control, "Invoke"):
        from System import Action  # type: ignore[import-not-found]  # noqa: PLC0415

        result_box: list[Any] = [False]

        def _wrapped() -> None:
            result_box[0] = fn()

        control.Invoke(Action(_wrapped))
        return result_box[0]
    return fn()


def _exit_native_fullscreen(window: Any, restore_maximized: list[bool]) -> None:
    """Exit OS window fullscreen cleanly if currently active."""
    native = getattr(window, "native", None)
    if not getattr(native, "is_fullscreen", False):
        return
    toggle = getattr(native, "toggle_fullscreen", None) or getattr(
        window, "toggle_fullscreen", None
    )
    if callable(toggle):
        with contextlib.suppress(Exception):
            toggle()
    if restore_maximized and restore_maximized[0]:
        restore_maximized[0] = False
        maximize = getattr(native, "maximize", None) or getattr(window, "maximize", None)
        if callable(maximize):
            with contextlib.suppress(Exception):
                maximize()


def _bind_webview2_fullscreen(
    window: Any,
    native: Any,
    bound_handlers: list[Any],
    restore_maximized: list[bool],
) -> bool:
    webview_ctrl = getattr(native, "webview", None)
    core = getattr(webview_ctrl, "CoreWebView2", None)
    if core is None or not hasattr(core, "ContainsFullScreenElementChanged"):
        return False

    def _on_fullscreen_changed(sender: Any, _args: Any) -> None:
        want_fs = bool(getattr(sender, "ContainsFullScreenElement", False))
        currently_fs = bool(getattr(native, "is_fullscreen", False))
        if want_fs == currently_fs:
            return
        toggle = getattr(native, "toggle_fullscreen", None) or getattr(
            window, "toggle_fullscreen", None
        )
        if not callable(toggle):
            return
        if want_fs:
            was_maximized = _is_maximized_state(getattr(native, "WindowState", None))
            restore_maximized[0] = was_maximized
            if was_maximized:
                restore = getattr(native, "restore", None)
                if callable(restore):
                    with contextlib.suppress(Exception):
                        restore()
            toggle()
        else:
            _exit_native_fullscreen(window, restore_maximized)

    try:
        core.ContainsFullScreenElementChanged += _on_fullscreen_changed
        bound_handlers.append(_on_fullscreen_changed)
        return True
    except Exception:
        logger.warning("Failed to bind WebView2 fullscreen handler", exc_info=True)
        return False


def _enable_macos_fullscreen(native: Any) -> bool:
    content_view = getattr(native, "contentView", None)
    wk_view = content_view() if callable(content_view) else None
    config_fn = getattr(wk_view, "configuration", None)
    cfg = config_fn() if callable(config_fn) else None
    prefs_fn = getattr(cfg, "preferences", None)
    prefs = prefs_fn() if callable(prefs_fn) else None
    if prefs is None:
        return False
    setter = getattr(prefs, "setElementFullscreenEnabled_", None)
    if callable(setter):
        try:
            setter(True)
            return True
        except Exception:
            logger.debug("WKPreferences.setElementFullscreenEnabled_ failed", exc_info=True)
    kv_setter = getattr(prefs, "setValue_forKey_", None)
    if callable(kv_setter):
        try:
            kv_setter(True, "fullScreenEnabled")
            return True
        except Exception:
            logger.debug("WKPreferences fullScreenEnabled failed", exc_info=True)
    return False


def _bind_native_fullscreen(
    window: Any,
    bound_handlers: list[Any],
    restore_maximized: list[bool],
) -> bool:
    """Sync HTML5 element fullscreen (e.g. ``<video>``) with real OS window fullscreen.

    pywebview's WebView2 host (Windows) does not subscribe to
    ``CoreWebView2.ContainsFullScreenElementChanged``, so HTML5 fullscreen only
    fills the app viewport; macOS ``WKWebView`` also leaves element fullscreen
    disabled by default. Keeping a strong reference in ``bound_handlers`` stops
    pythonnet GC from collecting the event delegate.
    """
    native = getattr(window, "native", None)
    if native is None:
        return False
    if getattr(native, "webview", None) is not None:
        try:
            return bool(
                _run_on_winforms_ui(
                    native,
                    lambda: _bind_webview2_fullscreen(
                        window, native, bound_handlers, restore_maximized
                    ),
                )
            )
        except Exception:
            logger.warning("Failed to marshal WebView2 fullscreen setup", exc_info=True)
            return False
    if sys.platform == "darwin":
        return _enable_macos_fullscreen(native)
    return False


def _install_fullscreen_hook(window: Any) -> tuple[list[Any], list[bool]]:
    """Attach a one-shot ``loaded`` hook that enables native OS fullscreen."""
    handlers: list[Any] = []
    restore_maximized: list[bool] = [False]
    bound = threading.Event()

    def _on_loaded() -> None:
        if not bound.is_set() and _bind_native_fullscreen(window, handlers, restore_maximized):
            bound.set()

    window.events.loaded += _on_loaded
    return handlers, restore_maximized


def _hide_window_to_background(window: Any, restore_maximized: list[bool]) -> None:
    """Exit fullscreen if active, hide the window, and lock on macOS (no tray hook)."""
    _exit_native_fullscreen(window, restore_maximized)
    window.hide()
    if sys.platform == "darwin":
        get_security_service().lock()
        try:
            window.evaluate_js("window.corbulaReopen(false)")
        except Exception:
            logger.warning("Failed to lock hidden macOS window", exc_info=True)


def _reopen_window(
    window: Any,
    open_settings: bool,
    security: Any | None = None,
) -> None:
    """Lock server-side and trigger UI re-lock before revealing the window."""
    if security is not None:
        security.lock()
    js = f"window.corbulaReopen({json.dumps(open_settings)})"
    reopened = False
    try:
        window.evaluate_js(js)
        reopened = True
    except Exception:
        logger.warning("Failed to run corbulaReopen before showing window", exc_info=True)
    window.show()
    if not reopened:
        try:
            window.evaluate_js(js)
        except Exception:
            logger.warning("Failed to run corbulaReopen after showing window", exc_info=True)


def _write_stream(stream: Any, text: str) -> None:
    if stream is not None:
        with contextlib.suppress(OSError):
            stream.write(text)


def _self_check() -> int:
    """Verify bundled runtime dependencies and UI assets without starting GUI or mount."""
    failures: list[str] = []
    for mod in ("cryptg", "cryptography.hazmat.primitives.ciphers.aead", "uvicorn", "webview"):
        try:
            importlib.import_module(mod)
        except Exception as exc:
            failures.append(f"import {mod}: {exc}")
    if not failures:
        try:
            if not is_cryptg_active():
                failures.append("telethon did not activate cryptg")
        except Exception as exc:
            failures.append(f"cryptg check: {exc}")
    index_html = UI_DIR / "index.html"
    if not index_html.is_file():
        failures.append(f"missing UI entry: {index_html}")

    if failures:
        _write_stream(sys.stderr, "Corbula self-check FAILED:\n" + "\n".join(failures) + "\n")
        return 1
    _write_stream(sys.stdout, "Corbula self-check OK\n")
    return 0


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if "--self-check" in args:
        raise SystemExit(_self_check())
    _run_app()


def _maybe_run_staged_handoff() -> None:
    """Spawn a staged installer only if no mounted drive remains active."""
    mounted = False
    with contextlib.suppress(Exception):
        mounted = bool(get_mount_service().status().mounted)
    if mounted:
        logger.error("Skipping staged update handoff because drive is still mounted")
        with contextlib.suppress(Exception):
            get_update_service().discard_pending()
        return
    with contextlib.suppress(Exception):
        get_update_service().run_staged_handoff()


def _run_app() -> None:
    settings = get_settings()
    _acquire_pid_lock()
    configure_logging(settings)
    secure_session_file(settings)

    server: uvicorn.Server | None = None
    server_thread: threading.Thread | None = None
    icon_holder: dict[str, Any] = {"icon": None}
    try:
        server, port, server_thread = _start_server(settings)

        # Tray and quit state shared between the tray thread and the window events.
        quitting = threading.Event()

        def _quit() -> None:
            quitting.set()
            tray = icon_holder.get("icon")
            if tray is not None:
                with contextlib.suppress(Exception):
                    tray.stop()
            if window is not None:
                with contextlib.suppress(Exception):
                    window.destroy()

        url = f"http://{settings.host}:{port}/"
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
        _fullscreen_handlers, restore_maximized = _install_fullscreen_hook(window)

        def _on_closing() -> bool:
            # X hides to the tray (Dock on macOS); allow the close only on an
            # explicit quit.
            if quitting.is_set():
                return True
            _hide_window_to_background(window, restore_maximized)
            return False

        window.events.closing += _on_closing

        def _show(open_settings: bool) -> None:
            _reopen_window(window, open_settings, get_security_service())

        _start_tray(_show, _quit, icon_holder)

        # Persist web storage (localStorage: graph layout, view prefs) across
        # restarts;
        storage_path = settings.data_dir / "webview"
        storage_path.mkdir(parents=True, exist_ok=True)
    except BaseException:
        _cleanup_runtime(server, icon_holder, server_thread)
        raise

    try:
        webview.start(private_mode=False, storage_path=str(storage_path))
    finally:
        clean_exit = _cleanup_runtime(server, icon_holder, server_thread, force_exit_on_hang=True)
        # Launch any staged installer only after unmount, sync flush, and PID release.
        if clean_exit:
            _maybe_run_staged_handoff()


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


def _wait_until_ready(
    server: uvicorn.Server,
    thread: threading.Thread,
    error_holder: dict[str, BaseException | None],
    timeout: float = 10.0,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if getattr(server, "started", False):
            return
        if not thread.is_alive():
            err = error_holder.get("error")
            raise RuntimeError("Local API server exited before becoming ready") from err
        time.sleep(0.05)
    raise RuntimeError(f"Local API server did not start within {timeout:.1f}s")


def _wait_until_healthy(url: str, timeout: float = 10.0) -> None:
    """Poll the readiness endpoint so the window only loads once our API answers.

    Bypasses system HTTP proxies (loopback traffic must never route via a proxy)
    and verifies the JSON payload so a foreign service can never be mistaken for
    Corbula.
    """
    health_url = f"{url}api/v1/meta/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(health_url, timeout=1.0) as resp:
                if resp.status == HTTPStatus.OK:
                    payload = json.loads(resp.read().decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("status") == "ok":
                        return
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(0.1)
    raise RuntimeError(f"Corbula API health check at {health_url} failed within {timeout:.1f}s")


if __name__ == "__main__":
    main()
