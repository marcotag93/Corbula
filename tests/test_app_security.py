"""App-level security: lock gate, CSRF, trusted-host, CSP, docs & body limits."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from corbula import config as cfg
from corbula.api import dependencies as deps
from corbula.app import create_app
from corbula.db import session as db_session
from corbula.telegram.auth import AuthState


def _csrf_headers(client: TestClient) -> dict[str, str]:
    token = client.app.state.csrf_token  # type: ignore[union-attr]
    return {"X-Corbula-Token": str(token)}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    monkeypatch.delenv("CORBULA_DEBUG", raising=False)
    monkeypatch.delenv("CORBULA_MAX_UPLOAD_BYTES", raising=False)
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    deps.get_security_service.cache_clear()
    deps.get_auth_service.cache_clear()
    deps.get_update_service.cache_clear()
    app = create_app()
    headers = {"X-Corbula-Token": app.state.csrf_token}
    with TestClient(app, base_url="http://localhost", headers=headers) as c:
        yield c


def test_lock_gate_blocks_data_settings_mount_and_auth_routes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _LoggedInAuth:
        async def status(self) -> AuthState:
            return AuthState.LOGGED_IN

    client.app.dependency_overrides[deps.get_auth_service] = _LoggedInAuth  # type: ignore[union-attr]

    assert client.post("/api/v1/security/passcode", json={"passcode": "1234"}).status_code == 204
    assert client.get("/api/v1/downloads").status_code == 200  # unlocked
    assert client.get("/api/v1/settings/storage-limit").status_code == 200

    assert client.post("/api/v1/security/lock").status_code == 204

    # All gated data, settings, mount-start/notices, lock-timeout & auth-write routes -> 423.
    assert client.get("/api/v1/downloads").status_code == 423
    assert client.get("/api/v1/tags").status_code == 423
    assert client.get("/api/v1/tags/smart-views").status_code == 423
    assert client.get("/api/v1/settings/storage-usage").status_code == 423
    assert client.get("/api/v1/settings/preferred-player").status_code == 423
    assert (
        client.put("/api/v1/settings/preferred-player", json={"player": "vlc"}).status_code == 423
    )
    assert client.get("/api/v1/settings/auto-mount").status_code == 423
    assert client.put("/api/v1/settings/auto-mount", json={"enabled": True}).status_code == 423
    assert client.get("/api/v1/settings/system-health").status_code == 423
    assert client.get("/api/v1/updates/status").status_code == 423
    assert client.post("/api/v1/updates/check", json={"force": False}).status_code == 423
    assert client.post("/api/v1/updates/install").status_code == 423
    assert client.post("/api/v1/updates/cancel").status_code == 423
    assert client.post("/api/v1/updates/open-release").status_code == 423
    assert client.get("/api/v1/media/external-players").status_code == 423
    assert (
        client.post("/api/v1/media/1/2/external-player", json={"player": "frame"}).status_code
        == 423
    )
    assert client.put("/api/v1/settings/downloads-path", json={"path": None}).status_code == 423
    assert client.post("/api/v1/mount", json={"drive": "T:"}).status_code == 423
    assert client.get("/api/v1/mount/notices").status_code == 423
    assert client.post("/api/v1/sync/channel/auto-create").status_code == 423
    assert client.put("/api/v1/sync/settings", json={"enabled": True}).status_code == 423
    assert (
        client.put("/api/v1/sync/encryption", json={"passphrase": "passphrase-123"}).status_code
        == 423
    )
    assert client.put("/api/v1/security/lock-timeout", json={"minutes": 0}).status_code == 423
    assert client.post("/api/v1/auth/logout").status_code == 423
    assert (
        client.post(
            "/api/v1/auth/credentials", json={"api_id": 123, "api_hash": "a" * 32}
        ).status_code
        == 423
    )

    # Reset is rejected while Telegram is signed in (prevents lock bypass).
    assert client.post("/api/v1/security/reset").status_code == 403

    # The unlock path stays reachable while locked.
    assert client.get("/api/v1/security/status").status_code == 200
    assert client.post("/api/v1/security/passcode/verify", json={"passcode": "1234"}).json() == {
        "ok": True
    }
    assert client.get("/api/v1/downloads").status_code == 200
    assert client.get("/api/v1/settings/storage-limit").status_code == 200


def test_no_passcode_leaves_routes_open(client: TestClient) -> None:
    assert client.get("/api/v1/downloads").status_code == 200


def test_passcode_verify_set_and_disable_share_rate_limit(client: TestClient) -> None:
    from corbula.services.security_service import _VERIFY_FREE_ATTEMPTS

    client.post("/api/v1/security/passcode", json={"passcode": "1234"})
    client.post("/api/v1/security/lock")

    for _ in range(_VERIFY_FREE_ATTEMPTS):
        r = client.post("/api/v1/security/passcode/verify", json={"passcode": "0000"})
        assert r.status_code == 200

    for path, body in (
        ("/api/v1/security/passcode/verify", {"passcode": "1234"}),
        ("/api/v1/security/passcode", {"passcode": "5678", "current": "1234"}),
        ("/api/v1/security/passcode/disable", {"current": "1234"}),
    ):
        blocked = client.post(path, json=body)
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) >= 1


def test_foreign_host_header_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    with TestClient(create_app(), base_url="http://evil.example.com") as c:
        assert c.get("/api/v1/security/status").status_code == 400


def test_document_carries_strict_self_csp_and_csrf_meta(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    csp = resp.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp  # no inline/remote script
    assert "connect-src 'self'" in csp  # exfiltration guard
    assert "frame-ancestors 'none'" in csp
    assert "font-src 'self'" in csp
    assert "fonts.googleapis.com" not in csp
    assert "fonts.gstatic.com" not in csp
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Cache-Control"] == "no-store"

    match = re.search(r'<meta name="corbula-token" content="([^"]+)" />', resp.text)
    assert match is not None
    assert match.group(1) == _csrf_headers(client)["X-Corbula-Token"]

    head = client.head("/")
    assert head.status_code == 200
    assert head.content == b""
    assert int(head.headers["Content-Length"]) == len(resp.content)
    assert head.headers["Cache-Control"] == "no-store"

    # Static root must reject unsafe methods instead of returning index.html.
    assert client.post("/").status_code == 405


def test_self_hosted_fonts_are_served_locally(client: TestClient) -> None:
    for path in (
        "/fonts/manrope-latin.woff2",
        "/fonts/manrope-latin-ext.woff2",
        "/fonts/jetbrains-mono-latin.woff2",
        "/fonts/jetbrains-mono-latin-ext.woff2",
    ):
        resp = client.get(path)
        assert resp.status_code == 200
        assert len(resp.content) > 1000


def test_csrf_middleware_blocks_forged_mutations_but_allows_safe_gets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    monkeypatch.setenv("CORBULA_PORT", "8765")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    deps.get_security_service.cache_clear()

    app = create_app(port=8765)
    valid_token = app.state.csrf_token
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        # Safe GET routes stay open without CSRF header (needed by VLC /media).
        assert c.get("/api/v1/meta/health").status_code == 200

        # Missing or wrong X-Corbula-Token -> 403.
        assert c.post("/api/v1/folders", json={"name": "A"}).status_code == 403
        assert (
            c.put("/api/v1/settings/preferred-player", json={"player": "frame"}).status_code == 403
        )
        assert c.put("/api/v1/settings/auto-mount", json={"enabled": True}).status_code == 403
        assert (
            c.post("/api/v1/media/1/2/external-player", json={"player": "frame"}).status_code == 403
        )
        assert c.post("/api/v1/sync/channel/auto-create").status_code == 403
        assert c.put("/api/v1/sync/settings", json={"enabled": True}).status_code == 403
        assert (
            c.put("/api/v1/sync/encryption", json={"passphrase": "passphrase-123"}).status_code
            == 403
        )
        assert c.post("/api/v1/updates/check", json={"force": False}).status_code == 403
        assert c.post("/api/v1/updates/install").status_code == 403
        assert c.post("/api/v1/updates/cancel").status_code == 403
        assert c.post("/api/v1/updates/open-release").status_code == 403
        assert (
            c.post(
                "/api/v1/folders",
                json={"name": "A"},
                headers={"X-Corbula-Token": "wrong-token"},
            ).status_code
            == 403
        )

        # Cross-site Sec-Fetch-Site or foreign Origin -> 403 even with valid token.
        assert (
            c.post(
                "/api/v1/folders",
                json={"name": "A"},
                headers={"X-Corbula-Token": valid_token, "Sec-Fetch-Site": "cross-site"},
            ).status_code
            == 403
        )
        assert (
            c.post(
                "/api/v1/folders",
                json={"name": "A"},
                headers={"X-Corbula-Token": valid_token, "Origin": "http://evil.example"},
            ).status_code
            == 403
        )

        # Valid same-origin mutation passes.
        ok = c.post(
            "/api/v1/folders",
            json={"name": "Allowed"},
            headers={
                "X-Corbula-Token": valid_token,
                "Sec-Fetch-Site": "same-origin",
                "Origin": "http://127.0.0.1:8765",
            },
        )
        assert ok.status_code == 201


def test_api_responses_have_no_csp(client: TestClient) -> None:
    # CSP belongs on the document, not the streaming/API responses.
    resp = client.get("/api/v1/meta/health")
    assert resp.status_code == 200
    assert "Content-Security-Policy" not in resp.headers


def test_docs_and_openapi_gated_by_debug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    monkeypatch.setenv("CORBULA_DEBUG", "0")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    with TestClient(create_app(), base_url="http://localhost") as c:
        assert c.get("/api/docs").status_code == 404
        assert c.get("/api/openapi.json").status_code == 404

    monkeypatch.setenv("CORBULA_DEBUG", "1")
    cfg.get_settings.cache_clear()
    with TestClient(create_app(), base_url="http://localhost") as c:
        assert c.get("/api/docs").status_code == 200
        assert c.get("/api/openapi.json").status_code == 200


def test_settings_host_rejects_non_loopback() -> None:
    for allowed in ("127.0.0.1", "localhost", "::1"):
        assert cfg.Settings(host=allowed).host == allowed
    for forbidden in ("0.0.0.0", "192.168.1.10", "::", "example.com"):
        with pytest.raises(ValidationError):
            cfg.Settings(host=forbidden)


@pytest.fixture
def small_body_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    monkeypatch.setenv("CORBULA_MAX_UPLOAD_BYTES", "64")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    deps.get_security_service.cache_clear()
    app = create_app()
    with TestClient(
        app, base_url="http://localhost", headers={"X-Corbula-Token": app.state.csrf_token}
    ) as c:
        yield c


def test_oversize_body_rejected_by_content_length(small_body_client: TestClient) -> None:
    resp = small_body_client.post("/api/v1/folders", json={"name": "x" * 200})
    assert resp.status_code == 413


def test_oversize_chunked_body_rejected_by_stream_count(small_body_client: TestClient) -> None:
    def gen() -> Iterator[bytes]:
        yield b'{"name":"' + b"x" * 200 + b'"}'

    resp = small_body_client.post(
        "/api/v1/folders", content=gen(), headers={"Content-Type": "application/json"}
    )
    assert resp.status_code == 413


def test_normal_body_passes_size_gate(small_body_client: TestClient) -> None:
    resp = small_body_client.post("/api/v1/folders", json={"name": "ok"})
    assert resp.status_code == 201


def test_max_body_size_differentiates_json_and_upload_paths() -> None:
    from corbula.app import _MaxBodySizeMiddleware

    mw = _MaxBodySizeMiddleware(
        lambda s, r, se: None,  # type: ignore[arg-type,return-value]
        upload_max_bytes=100 * 1024 * 1024,
        default_max_bytes=1024,
    )
    assert mw._cap_for_path("/api/v1/folders/1/upload") == 100 * 1024 * 1024
    assert mw._cap_for_path("/api/v1/folders") == 1024
    assert mw._cap_for_path("/api/v1/folders/1/upload-path") == 1024


def test_create_app_uses_explicit_port_for_cors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    monkeypatch.setenv("CORBULA_PORT", "8765")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    deps.get_security_service.cache_clear()
    with TestClient(create_app(port=8766), base_url="http://127.0.0.1:8766") as c:
        ok = c.get("/api/v1/meta/health", headers={"Origin": "http://127.0.0.1:8766"})
        assert ok.status_code == 200
        assert ok.headers.get("access-control-allow-origin") == "http://127.0.0.1:8766"
        other = c.get("/api/v1/meta/health", headers={"Origin": "http://127.0.0.1:8765"})
        assert "access-control-allow-origin" not in other.headers


def test_lifespan_isolates_shutdown_failures_so_unmount_always_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from corbula import app as app_mod

    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    deps.get_security_service.cache_clear()

    steps: list[str] = []

    async def _boom_streams() -> None:
        steps.append("shutdown_streams")
        raise RuntimeError("stream teardown error")

    class _FakeDownloads:
        async def shutdown(self) -> None:
            steps.append("downloads_shutdown")

    class _FakeMount:
        async def unmount(self) -> None:
            steps.append("unmount")
            raise RuntimeError("unmount warning")

    class _FakeUpdates:
        async def startup_sweep(self) -> None:
            return

        async def shutdown(self) -> None:
            return

        def discard_pending(self) -> None:
            steps.append("discard_pending_update")

    class _FakeClientMgr:
        async def disconnect(self) -> None:
            steps.append("disconnect")

    monkeypatch.setattr(app_mod.media_router, "shutdown_streams", _boom_streams)
    monkeypatch.setattr(app_mod, "get_download_service", _FakeDownloads)
    monkeypatch.setattr(app_mod, "get_mount_service", _FakeMount)
    monkeypatch.setattr(app_mod, "get_update_service", _FakeUpdates)
    monkeypatch.setattr(app_mod, "get_client_manager", _FakeClientMgr)

    with TestClient(create_app(), base_url="http://localhost") as c:
        assert c.get("/api/v1/meta/health").status_code == 200

    assert steps == [
        "shutdown_streams",
        "downloads_shutdown",
        "unmount",
        "discard_pending_update",
        "disconnect",
    ]


def test_lock_unmounts_drive_before_cancelling_update(client: TestClient) -> None:
    order: list[str] = []

    class _FakeMount:
        async def unmount(self) -> None:
            order.append("unmount")

    class _FakeUpdates:
        async def cancel_install(self) -> None:
            order.append("cancel_update")

    client.app.dependency_overrides[deps.get_mount_service] = _FakeMount  # type: ignore[union-attr]
    client.app.dependency_overrides[deps.get_update_service] = _FakeUpdates  # type: ignore[union-attr]
    assert client.post("/api/v1/security/lock").status_code == 204
    assert order == ["unmount", "cancel_update"]


def test_global_flood_wait_handler_returns_429(client: TestClient) -> None:
    from corbula.telegram.client import FloodWaitError

    class _FloodingBrowse:
        async def list_chats(self, **_kwargs: object) -> list[object]:
            raise FloodWaitError(request=None, capture=17)

    class _FloodingSync:
        async def ensure_sync_channel(self, **_kwargs: object) -> tuple[int, bool]:
            raise FloodWaitError(request=None, capture=23)

        async def set_settings(self, **_kwargs: object) -> tuple[object, bool]:
            raise FloodWaitError(request=None, capture=11)

        async def configure_encryption(self, *_args: object, **_kwargs: object) -> object:
            raise FloodWaitError(request=None, capture=31)

        async def reset_epoch_and_push(self) -> int:
            raise FloodWaitError(request=None, capture=29)

        async def prepare_prune_plan(self) -> object:
            raise FloodWaitError(request=None, capture=37)

    client.app.dependency_overrides[deps.get_browse_service] = _FloodingBrowse  # type: ignore[union-attr]
    client.app.dependency_overrides[deps.get_sync_service] = _FloodingSync  # type: ignore[union-attr]
    resp = client.get("/api/v1/chats")
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "17"

    resp = client.post("/api/v1/sync/channel/auto-create")
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "23"

    resp = client.put("/api/v1/sync/settings", json={"enabled": True, "auto_create_channel": True})
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "11"

    resp = client.put("/api/v1/sync/encryption", json={"passphrase": "passphrase-123"})
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "31"

    resp = client.post("/api/v1/sync/reset-epoch")
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "29"

    resp = client.post("/api/v1/sync/prune-plan")
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "37"
