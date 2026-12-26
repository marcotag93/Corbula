"""HTTP tests for /api/v1/thumbs endpoints."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from corbula.api.dependencies import get_reader, get_thumbnail_cache
from corbula.api.v1 import thumbs as thumbs_router
from corbula.services.thumbnail_cache import ThumbnailCache


class _FakeThumbReader:
    def __init__(self, payload: bytes | None) -> None:
        self.payload = payload

    async def download_thumb(self, chat_id: int, message_id: int, dest: Path) -> Path | None:
        if self.payload is None:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.payload)
        return dest


def _make_client(tmp_path: Path, payload: bytes | None) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(thumbs_router.router, prefix="/api/v1")
    cache = ThumbnailCache(tmp_path / "thumbs", max_bytes=1024 * 1024, max_concurrent=2)
    reader = _FakeThumbReader(payload)
    app.dependency_overrides[get_reader] = lambda: reader
    app.dependency_overrides[get_thumbnail_cache] = lambda: cache
    with TestClient(app) as client:
        yield client


def test_get_thumb_returns_jpeg_and_immutable_cache_header(tmp_path: Path) -> None:
    for client in _make_client(tmp_path, b"\xff\xd8\xffthumb"):
        r = client.get("/api/v1/thumbs/10/42")
        assert r.status_code == 200
        assert r.content == b"\xff\xd8\xffthumb"
        assert r.headers["content-type"] == "image/jpeg"
        assert "immutable" in r.headers["cache-control"]


def test_get_thumb_returns_404_when_missing(tmp_path: Path) -> None:
    for client in _make_client(tmp_path, None):
        r = client.get("/api/v1/thumbs/10/99")
        assert r.status_code == 404


def test_get_thumb_sniffs_webp_png_and_gif_media_types(tmp_path: Path) -> None:
    cases = [
        (b"RIFF\x10\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "image/png"),
        (b"GIF89a\x01\x00\x01\x00", "image/gif"),
    ]
    for idx, (payload, expected_mime) in enumerate(cases):
        for client in _make_client(tmp_path / f"case_{idx}", payload):
            r = client.get("/api/v1/thumbs/10/55")
            assert r.status_code == 200
            assert r.content == payload
            assert r.headers["content-type"] == expected_mime
