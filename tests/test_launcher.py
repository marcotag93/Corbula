"""Tests for launcher PID locking, port fallback, and readiness checks."""

from __future__ import annotations

import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from corbula import __main__ as launcher
from corbula import config as cfg


def _configure_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    cfg.get_settings.cache_clear()
    return tmp_path


def test_pid_lock_acquires_overwrites_stale_file_and_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_data_dir(tmp_path, monkeypatch)
    pid_file = cfg.get_settings().pid_file
    # Simulate a stale PID file left behind after a crash or hard kill.
    pid_file.write_text("29608", encoding="ascii")

    try:
        launcher._acquire_pid_lock()
        assert pid_file.read_text(encoding="ascii").strip() == str(os.getpid())
    finally:
        launcher._release_pid_lock()

    assert not pid_file.exists()


def test_pid_lock_rejects_second_instance_even_without_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_data_dir(tmp_path, monkeypatch)
    # PyInstaller windowed builds (console=False) set sys.stderr to None on Windows.
    monkeypatch.setattr(launcher.sys, "stderr", None)

    try:
        launcher._acquire_pid_lock()
        with pytest.raises(SystemExit) as exc_info:
            launcher._acquire_pid_lock()
        assert exc_info.value.code == 1
    finally:
        launcher._release_pid_lock()


def test_bind_server_socket_uses_preferred_port_when_free() -> None:
    # Reserve a free port briefly to pick an unused preferred_port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        preferred = int(probe.getsockname()[1])

    sock, actual = launcher._bind_server_socket("127.0.0.1", preferred, fallback_attempts=5)
    try:
        assert actual == preferred
    finally:
        sock.close()


def test_bind_server_socket_falls_back_when_preferred_port_is_busy() -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = int(blocker.getsockname()[1])

    try:
        sock, actual = launcher._bind_server_socket("127.0.0.1", busy_port, fallback_attempts=5)
        try:
            assert actual != busy_port
            assert actual > 0
        finally:
            sock.close()
    finally:
        blocker.close()


def test_bind_server_socket_falls_back_to_ephemeral_when_range_is_busy() -> None:
    blockers: list[socket.socket] = []
    first = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    first.bind(("127.0.0.1", 0))
    first.listen(1)
    busy_port = int(first.getsockname()[1])
    blockers.append(first)

    try:
        # fallback_attempts=0 leaves only busy_port and then OS ephemeral (0).
        sock, actual = launcher._bind_server_socket("127.0.0.1", busy_port, fallback_attempts=0)
        try:
            assert actual != busy_port
            assert actual > 0
        finally:
            sock.close()
    finally:
        for b in blockers:
            b.close()


def test_wait_until_ready_fails_fast_when_server_thread_exits() -> None:
    class _FakeServer:
        started = False

    done_thread = threading.Thread(target=lambda: None)
    done_thread.start()
    done_thread.join()

    boom = RuntimeError("bind failed")
    with pytest.raises(RuntimeError, match="exited before becoming ready") as exc_info:
        launcher._wait_until_ready(
            _FakeServer(),  # type: ignore[arg-type]
            done_thread,
            {"error": boom},
            timeout=5.0,
        )
    assert exc_info.value.__cause__ is boom


def _serve_once(status: int, body: dict[str, Any]) -> tuple[HTTPServer, threading.Thread, str]:
    payload = json.dumps(body).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = int(httpd.server_address[1])
    return httpd, thread, f"http://127.0.0.1:{port}/"


def test_wait_until_healthy_accepts_corbula_health_and_bypasses_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    httpd, thread, url = _serve_once(200, {"status": "ok"})
    try:
        launcher._wait_until_healthy(url, timeout=2.0)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


def test_wait_until_healthy_rejects_foreign_service() -> None:
    httpd, thread, url = _serve_once(404, {"ok": False, "error": "not found"})
    try:
        with pytest.raises(RuntimeError, match="health check"):
            launcher._wait_until_healthy(url, timeout=0.3)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


def test_cleanup_runtime_joins_server_thread_before_releasing_pid_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class _FakeTray:
        def stop(self) -> None:
            events.append("tray.stop")

    class _FakeServer:
        def __init__(self) -> None:
            self._should_exit = False

        @property
        def should_exit(self) -> bool:
            return self._should_exit

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            self._should_exit = value
            if value:
                events.append("server.should_exit")

    class _FakeThread:
        def __init__(self) -> None:
            self._alive = True
            self.join_timeout: float | None = None

        def is_alive(self) -> bool:
            return self._alive

        def join(self, timeout: float | None = None) -> None:
            self.join_timeout = timeout
            events.append("thread.join")
            self._alive = False

    signals: list[int] = []
    monkeypatch.setattr(launcher, "_release_pid_lock", lambda: events.append("release_pid_lock"))
    monkeypatch.setattr(launcher.signal, "raise_signal", signals.append)
    thread = _FakeThread()
    clean = launcher._cleanup_runtime(
        _FakeServer(),  # type: ignore[arg-type]
        {"icon": _FakeTray()},
        thread,  # type: ignore[arg-type]
        shutdown_timeout=15.0,
        force_exit_on_hang=True,
    )

    assert clean is True
    assert thread.join_timeout == 15.0
    assert events == ["tray.stop", "server.should_exit", "thread.join", "release_pid_lock"]
    assert signals == []


def test_cleanup_runtime_reports_unclean_exit_when_thread_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[bool] = []
    signals: list[int] = []

    class _HungThread:
        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            return

    monkeypatch.setattr(launcher, "_release_pid_lock", lambda: released.append(True))
    monkeypatch.setattr(launcher.signal, "raise_signal", signals.append)
    clean = launcher._cleanup_runtime(
        None,
        {"icon": None},
        _HungThread(),  # type: ignore[arg-type]
        shutdown_timeout=0.01,
        force_exit_on_hang=True,
    )

    assert clean is False
    assert released == [True]
    assert signals == [launcher.signal.SIGTERM]


def test_reopen_window_locks_and_runs_js_before_show() -> None:
    events: list[str] = []

    class _FakeSecurity:
        def lock(self) -> None:
            events.append("security.lock")

    class _FakeWindow:
        def evaluate_js(self, code: str) -> None:
            events.append(f"eval:{code}")

        def show(self) -> None:
            events.append("window.show")

    launcher._reopen_window(_FakeWindow(), True, _FakeSecurity())
    assert events == [
        "security.lock",
        "eval:window.corbulaReopen(true)",
        "window.show",
    ]


def test_reopen_window_retries_js_after_show_if_hidden_eval_fails() -> None:
    events: list[str] = []
    attempts = [0]

    class _FlakyWindow:
        def evaluate_js(self, code: str) -> None:
            attempts[0] += 1
            if attempts[0] == 1:
                raise RuntimeError("hidden webview")
            events.append(f"eval:{code}")

        def show(self) -> None:
            events.append("window.show")

    launcher._reopen_window(_FlakyWindow(), False)
    assert events == ["window.show", "eval:window.corbulaReopen(false)"]


def test_main_acquires_pid_lock_before_configuring_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_data_dir(tmp_path, monkeypatch)
    order: list[str] = []

    def _lock() -> None:
        order.append("acquire_pid_lock")
        raise SystemExit(1)

    monkeypatch.setattr(launcher, "_acquire_pid_lock", _lock)
    monkeypatch.setattr(launcher, "configure_logging", lambda _s: order.append("configure_logging"))

    with pytest.raises(SystemExit):
        launcher.main()
    assert order == ["acquire_pid_lock"]


def test_posix_release_pid_lock_unlinks_before_unlocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_data_dir(tmp_path, monkeypatch)
    pid_file = cfg.get_settings().pid_file
    pid_file.write_text("123", encoding="ascii")
    events: list[str] = []

    class _FakeFH:
        def fileno(self) -> int:
            return 1

        def close(self) -> None:
            events.append("close")

    st = os.stat_result((0, 999, 1, 1, 0, 0, 3, 0, 0, 0))
    orig_stat = os.stat
    unlinked = False

    def _fake_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if path == pid_file and not unlinked:
            return st
        return orig_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(launcher.sys, "platform", "linux")
    monkeypatch.setattr(launcher.os, "fstat", lambda _fd: st)
    monkeypatch.setattr(launcher.os, "stat", _fake_stat)
    monkeypatch.setattr(launcher, "_unlock_file", lambda _fh: events.append("unlock"))
    orig_unlink = Path.unlink

    def _track_unlink(self: Path, missing_ok: bool = False) -> None:
        nonlocal unlinked
        if self == pid_file:
            events.append("unlink")
            unlinked = True
            orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _track_unlink)
    launcher._pid_lock_holder["file"] = _FakeFH()  # type: ignore[assignment]
    try:
        launcher._release_pid_lock()
    finally:
        launcher._pid_lock_holder["file"] = None

    assert events == ["unlink", "unlock", "close"]
    assert not pid_file.exists()


def test_self_check_passes_and_main_short_circuits(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []
    monkeypatch.setattr(launcher, "_acquire_pid_lock", lambda: called.append("pid_lock"))
    monkeypatch.setattr(launcher, "is_cryptg_active", lambda: True)

    with pytest.raises(SystemExit) as exc_info:
        launcher.main(["--self-check"])
    assert exc_info.value.code == 0
    assert called == []


def test_self_check_fails_when_cryptg_or_ui_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launcher, "is_cryptg_active", lambda: False)
    assert launcher._self_check() == 1

    monkeypatch.setattr(launcher, "is_cryptg_active", lambda: True)
    monkeypatch.setattr(launcher, "UI_DIR", tmp_path)
    assert launcher._self_check() == 1


def test_make_icons_pads_to_square_png_and_ico(tmp_path: Path) -> None:
    import importlib.util

    from PIL import Image

    script = Path(__file__).resolve().parents[1] / ".github" / "packaging" / "make_icons.py"
    spec = importlib.util.spec_from_file_location("corbula_make_icons", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    png_path = mod.make_png(tmp_path / "corbula.png")
    with Image.open(png_path) as png_img:
        assert png_img.size == (512, 512)

    ico_path = mod.make_ico(tmp_path / "corbula.ico")
    with Image.open(ico_path) as ico_img:
        assert ico_img.size[0] == ico_img.size[1]
        assert (256, 256) in (ico_img.info.get("sizes") or set())
    assert mod._ICNS_SIZES == [16, 32, 128, 256, 512]


def test_inno_setup_script_preserves_user_data_and_never_force_kills() -> None:
    iss_path = (
        Path(__file__).resolve().parents[1] / ".github" / "packaging" / "windows" / "corbula.iss"
    )
    iss = iss_path.read_text(encoding="utf-8")
    assert "PrivilegesRequired=lowest" in iss
    assert "PrivilegesRequiredOverridesAllowed=dialog" in iss
    assert "CloseApplications=yes" in iss
    assert "corbula.pid" in iss
    assert "CORBULA_WAIT_PID" in iss
    assert "CORBULA_PID_FILE" in iss
    assert "CORBULA_RELAUNCH" in iss
    assert "WAIT_TIMEOUT" in iss
    assert "taskkill" not in iss.lower()
    # FILE_ATTRIBUTE_NORMAL is predefined in Inno Setup 6; redeclaring aborts ISCC.
    assert "FILE_ATTRIBUTE_NORMAL =" not in iss
    assert "FILE_ATTRIBUTE_NORMAL" in iss


def test_bind_native_fullscreen_syncs_webview2_and_restores_maximized() -> None:
    class _Event:
        def __init__(self) -> None:
            self.handlers: list[Any] = []

        def __iadd__(self, fn: Any) -> _Event:
            self.handlers.append(fn)
            return self

        def fire(self, sender: Any) -> None:
            for fn in list(self.handlers):
                fn(sender, None)

    class _CoreWebView2:
        def __init__(self) -> None:
            self.ContainsFullScreenElement = False
            self.ContainsFullScreenElementChanged = _Event()

    class _FakeNative:
        def __init__(self, state: Any) -> None:
            self.is_fullscreen = False
            self.WindowState = state
            self.events: list[str] = []
            self.webview = type("_WV", (), {"CoreWebView2": _CoreWebView2()})()

        def restore(self) -> None:
            self.events.append("restore")
            self.WindowState = "Normal"

        def maximize(self) -> None:
            self.events.append("maximize")
            self.WindowState = "Maximized"

        def toggle_fullscreen(self) -> None:
            self.is_fullscreen = not self.is_fullscreen
            self.events.append("fs_on" if self.is_fullscreen else "fs_off")

    class _FakeWindow:
        def __init__(self, native: _FakeNative) -> None:
            self.native = native

    # Maximized (WinForms enum value 2) -> restore before fullscreen -> re-maximize on exit.
    native = _FakeNative(state=2)
    win = _FakeWindow(native)
    handlers: list[Any] = []
    restore_max = [False]
    assert launcher._bind_native_fullscreen(win, handlers, restore_max) is True
    assert len(handlers) == 1

    core = native.webview.CoreWebView2
    core.ContainsFullScreenElement = True
    core.ContainsFullScreenElementChanged.fire(core)
    # Duplicate enter event is a no-op.
    core.ContainsFullScreenElementChanged.fire(core)
    assert native.is_fullscreen is True
    assert native.events == ["restore", "fs_on"]

    core.ContainsFullScreenElement = False
    core.ContainsFullScreenElementChanged.fire(core)
    assert native.is_fullscreen is False
    assert native.WindowState == "Maximized"
    assert native.events == ["restore", "fs_on", "fs_off", "maximize"]

    # Normal window enters/exits without maximize, and _exit_native_fullscreen cleans up on hide.
    native.WindowState = "Normal"
    native.events.clear()
    core.ContainsFullScreenElement = True
    core.ContainsFullScreenElementChanged.fire(core)
    assert native.is_fullscreen is True
    assert native.events == ["fs_on"]
    launcher._exit_native_fullscreen(win, restore_max)
    assert native.is_fullscreen is False
    assert native.events == ["fs_on", "fs_off"]


def test_bind_native_fullscreen_enables_macos_wkwebview_element_fullscreen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(launcher.sys, "platform", "darwin")
    calls: list[tuple[str, Any]] = []

    class _Prefs:
        def setElementFullscreenEnabled_(self, enabled: bool) -> None:  # noqa: N802
            calls.append(("elementFullscreenEnabled", enabled))

    class _Cfg:
        def preferences(self) -> _Prefs:
            return _Prefs()

    class _WKWebView:
        def configuration(self) -> _Cfg:
            return _Cfg()

    class _NSWindow:
        def contentView(self) -> _WKWebView:  # noqa: N802
            return _WKWebView()

    win = type("_Win", (), {"native": _NSWindow()})()
    assert launcher._bind_native_fullscreen(win, [], [False]) is True
    assert calls == [("elementFullscreenEnabled", True)]


def test_run_app_runs_staged_update_handoff_only_after_clean_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_data_dir(tmp_path, monkeypatch)
    events: list[str] = []

    class _FakeEvents:
        class _Event:
            def __iadd__(self, _fn: Any) -> Any:
                return self

        loaded = _Event()
        closing = _Event()

    class _FakeWin:
        events = _FakeEvents()

    class _FakeUpdateSvc:
        def run_staged_handoff(self) -> bool:
            events.append("handoff")
            return True

        def discard_pending(self) -> None:
            events.append("discard_pending")

    def _run_once(*, clean: bool, still_mounted: bool = False) -> None:
        events.clear()
        monkeypatch.setattr(launcher, "_acquire_pid_lock", lambda: None)
        monkeypatch.setattr(launcher, "configure_logging", lambda _s: None)
        monkeypatch.setattr(launcher, "secure_session_file", lambda _s: None)
        monkeypatch.setattr(launcher, "_start_server", lambda _s: (None, 8765, None))
        monkeypatch.setattr(launcher, "_wait_until_healthy", lambda _u: None)
        monkeypatch.setattr(launcher, "_start_tray", lambda *_a: None)
        monkeypatch.setattr(launcher.webview, "create_window", lambda **_kw: _FakeWin())
        monkeypatch.setattr(launcher.webview, "start", lambda **_kw: events.append("webview"))
        monkeypatch.setattr(
            launcher,
            "_cleanup_runtime",
            lambda *_a, **_kw: events.append("cleanup") or clean,
        )
        fake_mount = type(
            "_FakeMount",
            (),
            {"status": lambda _self: type("_St", (), {"mounted": still_mounted})()},
        )()
        monkeypatch.setattr(launcher, "get_mount_service", lambda: fake_mount)
        monkeypatch.setattr(launcher, "get_update_service", _FakeUpdateSvc)
        launcher._run_app()

    _run_once(clean=True)
    assert events == ["webview", "cleanup", "handoff"]

    _run_once(clean=True, still_mounted=True)
    assert events == ["webview", "cleanup", "discard_pending"]

    _run_once(clean=False)
    assert events == ["webview", "cleanup"]
