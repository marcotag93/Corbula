"""Tests for the append-only Telegram upload surface (the lone ``send_file``)."""

from __future__ import annotations

import io
import tempfile
from typing import Any

import pytest

from corbula.telegram.uploader import TelegramWriter, _NamedStream

pytestmark = pytest.mark.asyncio


class _FakeMessage:
    id = 42


class _FakeClient:
    def __init__(self) -> None:
        self.sent: dict[str, Any] | None = None

    async def send_file(
        self, *, entity: int, file: Any, attributes: Any, progress_callback: Any = None
    ) -> _FakeMessage:
        # Read here, while the stream is still open, to prove the bytes survive.
        self.sent = {
            "entity": entity,
            "file": file,
            "data": file.read(),
            "attributes": attributes,
            "progress_callback": progress_callback,
        }
        return _FakeMessage()


class _FakeManager:
    def __init__(self, client: _FakeClient) -> None:
        self._client = client

    async def get(self) -> _FakeClient:
        return self._client


async def test_upload_names_a_nameless_in_memory_spool() -> None:
    # An in-memory SpooledTemporaryFile has ``name is None``, which crashed
    # Telethon's get_attributes; the writer must give it a real name.
    client = _FakeClient()
    writer = TelegramWriter(manager=_FakeManager(client))  # type: ignore[arg-type]
    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)  # noqa: SIM115
    spool.write(b"payload")
    spool.seek(0)
    assert getattr(spool, "name", None) is None

    message_id = await writer.upload_file(123, spool, "clip.mkv")  # type: ignore[arg-type]

    assert message_id == 42
    assert client.sent is not None
    assert isinstance(client.sent["file"], _NamedStream)
    assert client.sent["file"].name == "clip.mkv"
    assert client.sent["data"] == b"payload"


async def test_upload_names_a_spool_rolled_to_disk() -> None:
    # On POSIX a SpooledTemporaryFile rolled to disk is fd-backed, so its
    # ``name`` is an *int*; Telethon's os.path.splitext(int) crashed. The
    # writer must wrap any stream whose name is not a str. On Windows the
    # rolled spool already carries its temp path (a str), which Telethon
    # accepts unwrapped — the explicit DocumentAttributeFilename still names
    # the upload.
    client = _FakeClient()
    writer = TelegramWriter(manager=_FakeManager(client))  # type: ignore[arg-type]
    spool = tempfile.SpooledTemporaryFile(max_size=4)  # noqa: SIM115
    spool.write(b"payload bigger than the spool threshold")
    spool.seek(0)

    message_id = await writer.upload_file(123, spool, "clip.mkv")  # type: ignore[arg-type]

    assert message_id == 42
    assert client.sent is not None
    sent_file = client.sent["file"]
    assert isinstance(sent_file.name, str)
    if isinstance(sent_file, _NamedStream):
        assert sent_file.name == "clip.mkv"
    assert client.sent["data"] == b"payload bigger than the spool threshold"


async def test_upload_passes_named_stream_through_unwrapped() -> None:
    client = _FakeClient()
    writer = TelegramWriter(manager=_FakeManager(client))  # type: ignore[arg-type]
    named = io.BytesIO(b"x")
    named.name = "a.bin"  # type: ignore[attr-defined]

    await writer.upload_file(1, named, "a.bin")

    assert client.sent is not None
    assert client.sent["file"] is named


async def test_upload_forwards_progress_callback() -> None:
    client = _FakeClient()
    writer = TelegramWriter(manager=_FakeManager(client))  # type: ignore[arg-type]

    def on_progress(sent: int, total: int) -> None:
        pass

    await writer.upload_file(1, io.BytesIO(b"x"), "a.bin", progress=on_progress)

    assert client.sent is not None
    assert client.sent["progress_callback"] is on_progress
