"""The /meta endpoint exposes the app name and version for the About dialog."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from corbula import __version__
from corbula.api.v1 import meta as meta_router


def test_meta_returns_name_and_version() -> None:
    app = FastAPI()
    app.include_router(meta_router.router, prefix="/api/v1")
    with TestClient(app) as client:
        res = client.get("/api/v1/meta")
    assert res.status_code == 200
    body = res.json()
    assert body == {"name": "Corbula", "version": __version__}


def test_health_returns_ok() -> None:
    app = FastAPI()
    app.include_router(meta_router.router, prefix="/api/v1")
    with TestClient(app) as client:
        res = client.get("/api/v1/meta/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}
