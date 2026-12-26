"""HTTP integration tests for /api/v1/updates/* endpoints."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from corbula import config as cfg
from corbula.api import dependencies as deps
from corbula.app import create_app
from corbula.db import session as db_session
from corbula.services import update_service as upd


def _make_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service: upd.UpdateService,
) -> Iterator[TestClient]:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    deps.get_security_service.cache_clear()
    deps.get_update_service.cache_clear()
    app = create_app()
    app.dependency_overrides[deps.get_update_service] = lambda: service
    headers = {"X-Corbula-Token": app.state.csrf_token}
    with TestClient(app, base_url="http://localhost", headers=headers) as client:
        yield client


def test_updates_routes_portable_notifies_and_rejects_in_app_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {
        "tag_name": "v1.3.0",
        "html_url": "https://github.com/marcotag93/Corbula/releases/tag/v1.3.0",
        "body": "Portable release notes",
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": "Corbula-1.3.0-windows-x64-portable.exe",
                "browser_download_url": (
                    "https://github.com/marcotag93/Corbula/releases/download/v1.3.0/"
                    "Corbula-1.3.0-windows-x64-portable.exe"
                ),
                "size": 1234,
            }
        ],
    }
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    cfg.get_settings.cache_clear()
    svc = upd.UpdateService(
        settings=cfg.get_settings(),
        current_version="1.0.0",
        install_info=upd.InstallInfo(
            kind=upd.InstallKind.WINDOWS_PORTABLE,
            can_auto_update=False,
            reason="Portable build — download from GitHub.",
        ),
        fetch_release=lambda: payload,
    )
    opened: list[str] = []
    monkeypatch.setattr(upd, "_open_release_in_browser", lambda u: opened.append(u) or True)

    for client in _make_client(tmp_path, monkeypatch, svc):
        r = client.post("/api/v1/updates/check", json={"force": True})
        assert r.status_code == 200
        data = r.json()
        assert data["update_available"] is True
        assert data["latest_version"] == "1.3.0"
        assert data["can_auto_update"] is False
        assert data["install_kind"] == "windows_portable"

        bad = client.post("/api/v1/updates/install")
        assert bad.status_code == 400

        op = client.post("/api/v1/updates/open-release")
        assert op.status_code == 200
        assert op.json() == {
            "opened": True,
            "url": "https://github.com/marcotag93/Corbula/releases/tag/v1.3.0",
        }
        assert opened == ["https://github.com/marcotag93/Corbula/releases/tag/v1.3.0"]


def test_updates_routes_setup_install_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b"installer-content"
    digest = hashlib.sha256(body).hexdigest()
    payload = {
        "tag_name": "v1.3.0",
        "html_url": "https://github.com/marcotag93/Corbula/releases/tag/v1.3.0",
        "body": "Setup release",
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": "Corbula-1.3.0-windows-x64-setup.exe",
                "browser_download_url": (
                    "https://github.com/marcotag93/Corbula/releases/download/v1.3.0/"
                    "Corbula-1.3.0-windows-x64-setup.exe"
                ),
                "size": len(body),
                "digest": f"sha256:{digest}",
            }
        ],
    }

    def _download(
        _url: str,
        dest: Path,
        _expected: str,
        _cancel: threading.Event,
        on_progress: Any,
    ) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)
        on_progress(len(body), len(body))
        return dest

    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    cfg.get_settings.cache_clear()
    svc = upd.UpdateService(
        settings=cfg.get_settings(),
        current_version="1.0.0",
        install_info=upd.InstallInfo(
            kind=upd.InstallKind.WINDOWS_SETUP,
            can_auto_update=True,
            reason="Windows Setup",
            install_dir=tmp_path,
        ),
        fetch_release=lambda: payload,
        download_file=_download,
    )

    for client in _make_client(tmp_path, monkeypatch, svc):
        assert client.get("/api/v1/updates/status").json()["state"] == "idle"
        chk = client.post("/api/v1/updates/check", json={"force": True})
        assert chk.status_code == 200
        assert chk.json()["can_auto_update"] is True

        inst = client.post("/api/v1/updates/install")
        assert inst.status_code == 200
        assert inst.json()["state"] in {"downloading", "verifying", "ready_to_restart"}

        # Poll briefly until background staging reaches ready_to_restart.
        final = client.get("/api/v1/updates/status").json()
        for _ in range(40):
            if final["state"] == "ready_to_restart":
                break
            final = client.get("/api/v1/updates/status").json()
        assert final["state"] == "ready_to_restart"

        canc = client.post("/api/v1/updates/cancel")
        assert canc.status_code == 200
        assert canc.json()["state"] == "available"


def test_updates_install_blocks_active_mount_uploads_and_open_release_reports_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {
        "tag_name": "v1.3.0",
        "html_url": "https://github.com/marcotag93/Corbula/releases/tag/v1.3.0",
        "body": "Setup release",
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": "Corbula-1.3.0-windows-x64-setup.exe",
                "browser_download_url": (
                    "https://github.com/marcotag93/Corbula/releases/download/v1.3.0/"
                    "Corbula-1.3.0-windows-x64-setup.exe"
                ),
                "size": 100,
                "digest": f"sha256:{'a' * 64}",
            }
        ],
    }
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    cfg.get_settings.cache_clear()
    svc = upd.UpdateService(
        settings=cfg.get_settings(),
        current_version="1.0.0",
        install_info=upd.InstallInfo(
            kind=upd.InstallKind.WINDOWS_SETUP,
            can_auto_update=True,
            reason="Windows Setup",
            install_dir=tmp_path,
        ),
        fetch_release=lambda: payload,
    )
    monkeypatch.setattr(upd, "_open_release_in_browser", lambda _u: False)

    class _BusyUploads:
        def active_mount_uploads(self) -> int:
            return 2

    for client in _make_client(tmp_path, monkeypatch, svc):
        client.app.dependency_overrides[deps.get_upload_service] = _BusyUploads  # type: ignore[union-attr]
        assert client.post("/api/v1/updates/check", json={"force": True}).status_code == 200
        blocked = client.post("/api/v1/updates/install")
        assert blocked.status_code == 409
        assert "mounted-drive uploads" in blocked.json()["detail"].lower()

        op = client.post("/api/v1/updates/open-release")
        assert op.status_code == 200
        assert op.json()["opened"] is False
