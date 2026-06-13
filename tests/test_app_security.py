"""App-level security: the lock gate and trusted-host validation in create_app."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from corbula import config as cfg
from corbula.api import dependencies as deps
from corbula.app import create_app
from corbula.db import session as db_session


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    deps.get_security_service.cache_clear()
    with TestClient(create_app(), base_url="http://localhost") as c:
        yield c


def test_lock_gate_blocks_data_routes(client: TestClient) -> None:
    client.post("/api/v1/security/passcode", json={"passcode": "1234"})
    assert client.get("/api/v1/downloads").status_code == 200  # unlocked

    assert client.post("/api/v1/security/lock").status_code == 204
    assert client.get("/api/v1/downloads").status_code == 423  # gated

    # The unlock path stays reachable while locked.
    assert client.get("/api/v1/security/status").status_code == 200
    client.post("/api/v1/security/passcode/verify", json={"passcode": "1234"})
    assert client.get("/api/v1/downloads").status_code == 200


def test_no_passcode_leaves_routes_open(client: TestClient) -> None:
    assert client.get("/api/v1/downloads").status_code == 200


def test_passcode_verify_is_rate_limited(client: TestClient) -> None:
    from corbula.services.security_service import _VERIFY_FREE_ATTEMPTS

    client.post("/api/v1/security/passcode", json={"passcode": "1234"})
    client.post("/api/v1/security/lock")

    for _ in range(_VERIFY_FREE_ATTEMPTS):
        r = client.post("/api/v1/security/passcode/verify", json={"passcode": "0000"})
        assert r.status_code == 200

    blocked = client.post("/api/v1/security/passcode/verify", json={"passcode": "1234"})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_foreign_host_header_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    with TestClient(create_app(), base_url="http://evil.example.com") as c:
        assert c.get("/api/v1/security/status").status_code == 400


def test_document_carries_security_headers(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    csp = resp.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp  # no inline/remote script
    assert "connect-src 'self'" in csp  # exfiltration guard
    assert "frame-ancestors 'none'" in csp
    assert "https://fonts.googleapis.com" in csp  # fonts still allowed
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


def test_api_responses_have_no_csp(client: TestClient) -> None:
    # CSP belongs on the document, not the streaming/API responses.
    resp = client.get("/api/v1/meta/health")
    assert resp.status_code == 200
    assert "Content-Security-Policy" not in resp.headers


@pytest.fixture
def small_body_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    monkeypatch.setenv("CORBULA_MAX_UPLOAD_BYTES", "64")
    cfg.get_settings.cache_clear()
    db_session.get_database.cache_clear()
    deps.get_security_service.cache_clear()
    with TestClient(create_app(), base_url="http://localhost") as c:
        yield c


def test_oversize_body_rejected_by_content_length(small_body_client: TestClient) -> None:
    resp = small_body_client.post("/api/v1/folders", json={"name": "x" * 200})
    assert resp.status_code == 413


def test_oversize_chunked_body_rejected_by_stream_count(small_body_client: TestClient) -> None:
    # No Content-Length: the byte counter trips mid-stream so the body is never
    # fully spooled. FastAPI wraps body parsing in a broad except, so this
    # surfaces as 400 rather than the precheck's 413 — either way it is rejected.
    def gen() -> Iterator[bytes]:
        yield b"x" * 200

    resp = small_body_client.post("/api/v1/folders", content=gen())
    assert resp.status_code in (400, 413)


def test_normal_body_passes_size_gate(small_body_client: TestClient) -> None:
    resp = small_body_client.post("/api/v1/folders", json={"name": "ok"})
    assert resp.status_code == 201
