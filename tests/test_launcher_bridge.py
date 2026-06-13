"""The pywebview js_api bridge exposes only an audited, user-gated surface."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from corbula.__main__ import _Bridge


def _public_methods(obj: object) -> set[str]:
    return {n for n in dir(obj) if not n.startswith("_") and callable(getattr(obj, n))}


def test_bridge_exposes_only_audited_methods() -> None:
    bridge = _Bridge(lambda: None, {})
    assert _public_methods(bridge) == {"quit", "save_file", "pick_folder", "pick_file"}


def test_quit_calls_callback() -> None:
    fired: list[bool] = []
    bridge = _Bridge(lambda: fired.append(True), {})
    bridge.quit()
    assert fired == [True]


def test_save_file_without_window_returns_none() -> None:
    bridge = _Bridge(lambda: None, {})
    assert bridge.save_file("export.json", "data") is None


def test_save_file_strips_path_from_suggested_name() -> None:
    captured: dict[str, Any] = {}

    class _FakeWindow:
        def create_file_dialog(self, _dialog: Any, save_filename: str) -> tuple[()]:
            captured["name"] = save_filename
            return ()  # user cancelled (falsy)

    bridge = _Bridge(lambda: None, {"window": _FakeWindow()})
    assert bridge.save_file("../../etc/passwd", "x") is None
    assert captured["name"] == "passwd"  # no traversal reaches the dialog


def test_save_file_writes_to_user_chosen_path(tmp_path: Path) -> None:
    dest = tmp_path / "out.json"

    class _FakeWindow:
        def create_file_dialog(self, _dialog: Any, save_filename: str) -> str:
            return str(dest)

    bridge = _Bridge(lambda: None, {"window": _FakeWindow()})
    assert bridge.save_file("export.json", "hello") == str(dest)
    assert dest.read_text(encoding="utf-8") == "hello"


def test_pick_folder_without_window_returns_none() -> None:
    bridge = _Bridge(lambda: None, {})
    assert bridge.pick_folder() is None


def test_pick_folder_returns_user_choice(tmp_path: Path) -> None:
    class _FakeWindow:
        def create_file_dialog(self, _dialog: Any) -> tuple[str]:
            return (str(tmp_path),)

    bridge = _Bridge(lambda: None, {"window": _FakeWindow()})
    assert bridge.pick_folder() == str(tmp_path)


def test_pick_folder_cancel_returns_none() -> None:
    class _FakeWindow:
        def create_file_dialog(self, _dialog: Any) -> tuple[()]:
            return ()

    bridge = _Bridge(lambda: None, {"window": _FakeWindow()})
    assert bridge.pick_folder() is None


def test_pick_file_without_window_returns_none() -> None:
    bridge = _Bridge(lambda: None, {})
    assert bridge.pick_file() is None


def test_pick_file_returns_user_choice(tmp_path: Path) -> None:
    chosen = tmp_path / "video.mkv"

    class _FakeWindow:
        def create_file_dialog(self, _dialog: Any) -> tuple[str]:
            return (str(chosen),)

    bridge = _Bridge(lambda: None, {"window": _FakeWindow()})
    assert bridge.pick_file() == str(chosen)


def test_pick_file_cancel_returns_none() -> None:
    class _FakeWindow:
        def create_file_dialog(self, _dialog: Any) -> tuple[()]:
            return ()

    bridge = _Bridge(lambda: None, {"window": _FakeWindow()})
    assert bridge.pick_file() is None
