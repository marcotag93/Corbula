"""Tests for the append-only Telegram upload surface (the lone ``send_file``)."""

from __future__ import annotations

import io
import tempfile
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from telethon import utils
from telethon.errors import (
    ChannelsTooMuchError,
    ChatAdminRequiredError,
    FloodWaitError,
    UserRestrictedError,
)
from telethon.tl.functions.channels import CreateChannelRequest
from telethon.tl.types import (
    Channel,
    Chat,
    ChatPhotoEmpty,
    InputChannel,
    InputPeerChannel,
    InputPeerChannelFromMessage,
    InputPeerUser,
    MessageEmpty,
    MessageMediaWebPage,
    User,
    WebPageEmpty,
)

from corbula.telegram.client import FloodGate
from corbula.telegram.readers import (
    SYNC_CHANNEL_ABOUT,
    SYNC_CHANNEL_ABOUT_MARKER,
    SYNC_CHANNEL_TITLE,
    ChatNotAllowedError,
)
from corbula.telegram.uploader import (
    GC_BATCH_LIMIT,
    SyncChannelCreateError,
    SyncDeleteNotAllowedError,
    TelegramWriter,
    _NamedStream,
)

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
        self.flood_gate = FloodGate()

    async def get(self) -> _FakeClient:
        return self._client


async def test_upload_names_a_nameless_in_memory_spool() -> None:
    # An in-memory SpooledTemporaryFile has ``name is None``, which crashed
    # Telethon's get_attributes; the writer must give it a real name.
    client = _FakeClient()
    writer = TelegramWriter(manager=_FakeManager(client))  # type: ignore[arg-type]
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as spool:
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
    with tempfile.SpooledTemporaryFile(max_size=4) as spool:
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


async def test_upload_notes_flood_wait_and_clears_max_upload_cache() -> None:
    from telethon.errors import FloodWaitError

    class _FloodClient(_FakeClient):
        async def get_me(self) -> Any:
            return type("Me", (), {"premium": True})()

        async def send_file(
            self, *, entity: int, file: Any, attributes: Any, progress_callback: Any = None
        ) -> _FakeMessage:
            raise FloodWaitError(request=None, capture=12)

    mgr = _FakeManager(_FloodClient())
    writer = TelegramWriter(manager=mgr)  # type: ignore[arg-type]
    assert await writer.max_upload_size() > 0
    writer.clear_cache()
    assert writer._max_upload is None

    with pytest.raises(FloodWaitError):
        await writer.upload_file(1, io.BytesIO(b"x"), "a.bin")
    assert mgr.flood_gate._until > 0.0


def _make_channel(
    raw_id: int = 4242,
    *,
    broadcast: bool = True,
    megagroup: bool = False,
    creator: bool = True,
    left: bool = False,
    access_hash: int = 999,
) -> Channel:
    return Channel(
        id=raw_id,
        title=SYNC_CHANNEL_TITLE,
        photo=ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        broadcast=broadcast,
        megagroup=megagroup,
        creator=creator,
        left=left,
        access_hash=access_hash,
    )


class _SyncChannelClient(_FakeClient):
    def __init__(
        self,
        *,
        entity: Any = None,
        input_peer: Any = None,
        messages_by_id: dict[int, Any] | None = None,
        create_result: Any = None,
        create_error: Exception | None = None,
        delete_error: Exception | None = None,
    ) -> None:
        super().__init__()
        self.entity = entity
        self.input_peer = input_peer
        self.messages_by_id = messages_by_id or {}
        self.create_result = create_result
        self.create_error = create_error
        self.delete_error = delete_error
        self.requests: list[Any] = []
        self.get_messages_calls: list[list[int]] = []
        self.get_messages_entities: list[Any] = []

    async def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        if isinstance(request, CreateChannelRequest):
            if self.create_error is not None:
                raise self.create_error
            return self.create_result
        if self.delete_error is not None:
            raise self.delete_error
        return SimpleNamespace(pts=1, pts_count=len(getattr(request, "id", ())))

    async def get_entity(self, chat_id: int) -> Any:
        return self.entity

    async def get_input_entity(self, entity: Any) -> Any:
        return self.input_peer

    async def get_messages(self, *, entity: Any, ids: list[int]) -> list[Any]:
        self.get_messages_entities.append(entity)
        self.get_messages_calls.append(list(ids))
        return [self.messages_by_id.get(mid) for mid in ids]


class _FakeReader:
    def __init__(self, *, allowed: bool = True) -> None:
        self.allowed = allowed
        self.invalidated_dialogs = 0
        self.checked_chats: list[int] = []

    def invalidate_dialogs(self) -> None:
        self.invalidated_dialogs += 1

    async def is_allowed_chat(self, chat_id: int) -> bool:
        self.checked_chats.append(chat_id)
        return self.allowed


def _sync_msg(
    mid: int,
    *,
    chat_id: int | None,
    name: str | None = ".corbula-sync-e000001-a1b2c3d4.json",
    size: Any = 256,
    has_file: bool = True,
    media: Any = None,
) -> SimpleNamespace:
    file_obj = SimpleNamespace(name=name, size=size) if has_file else None
    return SimpleNamespace(id=mid, chat_id=chat_id, file=file_obj, media=media)


async def test_create_sync_channel_creates_private_broadcast_and_invalidates_dialogs() -> None:
    channel = _make_channel(4242)
    client = _SyncChannelClient(create_result=SimpleNamespace(chats=[channel]))
    reader = _FakeReader()
    writer = TelegramWriter(
        manager=_FakeManager(client),  # type: ignore[arg-type]
        reader=reader,  # type: ignore[arg-type]
    )

    chat_id = await writer.create_sync_channel()

    assert chat_id == int(utils.get_peer_id(channel))
    assert reader.invalidated_dialogs == 1
    assert len(client.requests) == 1
    req = client.requests[0]
    assert isinstance(req, CreateChannelRequest)
    assert req.title == SYNC_CHANNEL_TITLE
    assert req.about == SYNC_CHANNEL_ABOUT
    assert SYNC_CHANNEL_ABOUT_MARKER in req.about
    assert req.broadcast is True
    assert req.megagroup is False

    # Also succeeds without an injected reader.
    writer_no_reader = TelegramWriter(manager=_FakeManager(client))  # type: ignore[arg-type]
    assert await writer_no_reader.create_sync_channel() == chat_id


@pytest.mark.parametrize(
    "rpc_error",
    [
        ChannelsTooMuchError(request=None),
        ChatAdminRequiredError(request=None),
        UserRestrictedError(request=None),
    ],
)
async def test_create_sync_channel_translates_telegram_errors(rpc_error: Exception) -> None:
    client = _SyncChannelClient(create_error=rpc_error)
    writer = TelegramWriter(manager=_FakeManager(client))  # type: ignore[arg-type]

    with pytest.raises(SyncChannelCreateError):
        await writer.create_sync_channel()


async def test_create_sync_channel_rejects_empty_title_missing_channel_and_notes_flood() -> None:
    client = _SyncChannelClient(create_result=SimpleNamespace(chats=[]))
    mgr = _FakeManager(client)
    writer = TelegramWriter(manager=mgr)  # type: ignore[arg-type]

    with pytest.raises(SyncChannelCreateError):
        await writer.create_sync_channel(title="   ")
    assert client.requests == []

    with pytest.raises(SyncChannelCreateError):
        await writer.create_sync_channel()

    # Megagroup response is also rejected.
    client.create_result = SimpleNamespace(
        chats=[_make_channel(5000, broadcast=False, megagroup=True)]
    )
    with pytest.raises(SyncChannelCreateError):
        await writer.create_sync_channel()

    # FloodWaitError propagates and arms the shared FloodGate.
    client.create_error = FloodWaitError(request=None, capture=17)
    with pytest.raises(FloodWaitError):
        await writer.create_sync_channel()
    assert mgr.flood_gate._until > 0.0


async def test_delete_channel_sync_segments_enforces_layer1_and_layer2_gates() -> None:
    channel = _make_channel(7001)
    marked_id = int(utils.get_peer_id(channel))
    input_peer = InputPeerChannel(channel_id=7001, access_hash=999)

    # Layer 1: reader rejects disallowed chat before touching Telegram client.
    client = _SyncChannelClient(entity=channel, input_peer=input_peer)
    disallowed_reader = _FakeReader(allowed=False)
    writer = TelegramWriter(
        manager=_FakeManager(client),  # type: ignore[arg-type]
        reader=disallowed_reader,  # type: ignore[arg-type]
    )
    with pytest.raises(ChatNotAllowedError):
        await writer.delete_channel_sync_segments(marked_id, [1])
    assert disallowed_reader.checked_chats == [marked_id]
    assert client.requests == []

    # Invalid argument types.
    with pytest.raises(SyncDeleteNotAllowedError):
        await writer.delete_channel_sync_segments(True, [1])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await writer.delete_channel_sync_segments(marked_id, [1], max_bytes=0)
    with pytest.raises(ValueError):
        await writer.delete_channel_sync_segments(marked_id, [1], max_bytes=True)

    # Layer 2: Saved Messages (User), basic Chat, supergroup, non-creator, left, mismatched id,
    # and non-channel InputPeer must all be refused with SyncDeleteNotAllowedError.
    rejected_cases: list[tuple[int, Any, Any]] = [
        (999, User(id=999, is_self=True), InputPeerUser(user_id=999, access_hash=1)),
        (
            -555,
            Chat(
                id=555,
                title="Group",
                photo=ChatPhotoEmpty(),
                participants_count=2,
                date=datetime(2026, 1, 1, tzinfo=UTC),
                version=1,
            ),
            input_peer,
        ),
        (
            int(utils.get_peer_id(_make_channel(7002, broadcast=False, megagroup=True))),
            _make_channel(7002, broadcast=False, megagroup=True),
            InputPeerChannel(channel_id=7002, access_hash=999),
        ),
        (
            int(utils.get_peer_id(_make_channel(7003, creator=False))),
            _make_channel(7003, creator=False),
            InputPeerChannel(channel_id=7003, access_hash=999),
        ),
        (
            int(utils.get_peer_id(_make_channel(7004, left=True))),
            _make_channel(7004, left=True),
            InputPeerChannel(channel_id=7004, access_hash=999),
        ),
        (
            marked_id - 1,
            channel,
            input_peer,
        ),
        (
            marked_id,
            channel,
            InputPeerUser(user_id=999, access_hash=1),
        ),
        (
            marked_id,
            channel,
            InputPeerChannel(channel_id=9999, access_hash=999),
        ),
        (
            marked_id,
            channel,
            InputPeerChannelFromMessage(
                peer=InputPeerUser(user_id=999, access_hash=1),
                msg_id=1,
                channel_id=7001,
            ),
        ),
    ]
    for target_id, entity, peer in rejected_cases:
        c = _SyncChannelClient(entity=entity, input_peer=peer)
        w = TelegramWriter(manager=_FakeManager(c))  # type: ignore[arg-type]
        with pytest.raises(SyncDeleteNotAllowedError):
            await w.delete_channel_sync_segments(target_id, [10])
        assert c.requests == []
        assert c.get_messages_calls == []


async def test_delete_channel_sync_segments_verifies_every_message_before_delete() -> None:
    channel = _make_channel(8100, access_hash=12345)
    marked_id = int(utils.get_peer_id(channel))
    input_peer = InputPeerChannel(channel_id=8100, access_hash=12345)

    messages_by_id: dict[int, Any] = {
        1: _sync_msg(1, chat_id=marked_id, name=".corbula-sync-e000001-a1b2c3d4.json", size=512),
        2: _sync_msg(2, chat_id=None, name=".corbula-sync-e000012-snap-0f1e2d3c.json", size=1024),
        3: _sync_msg(3, chat_id=marked_id, name=".corbula-sync-e1234567-deadbeef.json", size=64),
        4: None,  # already deleted
        5: MessageEmpty(id=5, peer_id=None),  # already deleted
        6: _sync_msg(6, chat_id=marked_id, name="holiday.mp4", size=500),  # user media
        7: _sync_msg(7, chat_id=marked_id, has_file=False),  # plain text message
        8: _sync_msg(
            8,
            chat_id=marked_id,
            name=".corbula-sync-e000001-a1b2c3d4.json",
            media=MessageMediaWebPage(WebPageEmpty(id=0)),
        ),
        9: _sync_msg(9, chat_id=marked_id, name=".corbula-sync-badname.json", size=100),
        10: _sync_msg(
            10, chat_id=marked_id, name=".corbula-sync-e000001-a1b2c3d4.json\n", size=100
        ),
        11: _sync_msg(11, chat_id=marked_id, name=".corbula-sync-e000001-ABCDEF12.json", size=100),
        12: _sync_msg(12, chat_id=marked_id, name=".corbula-sync-e000001-a1b2c3d4.json", size=2049),
        13: _sync_msg(13, chat_id=marked_id, name=".corbula-sync-e000001-a1b2c3d4.json", size=None),
        14: _sync_msg(14, chat_id=marked_id, name=".corbula-sync-e000001-a1b2c3d4.json", size=-1),
        15: _sync_msg(15, chat_id=marked_id, name=".corbula-sync-e000001-a1b2c3d4.json", size=True),
        16: _sync_msg(
            16, chat_id=marked_id - 99, name=".corbula-sync-e000001-a1b2c3d4.json", size=100
        ),
        17: _sync_msg(999, chat_id=marked_id, name=".corbula-sync-e000001-a1b2c3d4.json", size=100),
    }
    client = _SyncChannelClient(
        entity=channel,
        input_peer=input_peer,
        messages_by_id=messages_by_id,
    )
    reader = _FakeReader(allowed=True)
    writer = TelegramWriter(
        manager=_FakeManager(client),  # type: ignore[arg-type]
        reader=reader,  # type: ignore[arg-type]
    )

    # Empty / non-positive / bool / >32-bit IDs make zero get_messages or delete calls.
    assert await writer.delete_channel_sync_segments(marked_id, [0, -3, True, 2**31]) == 0
    assert client.get_messages_calls == []
    assert client.requests == []

    deleted = await writer.delete_channel_sync_segments(
        marked_id,
        list(range(1, 18)),
        max_bytes=2048,
    )

    assert deleted == 3
    assert client.get_messages_entities == [input_peer]
    assert len(client.requests) == 1
    req = client.requests[0]
    assert type(req).__name__ == "DeleteMessagesRequest"
    assert req.channel == InputChannel(channel_id=8100, access_hash=12345)
    assert req.id == [1, 2, 3]


async def test_delete_channel_sync_segments_chunks_230_ids_and_deduplicates() -> None:
    channel = _make_channel(8200, access_hash=54321)
    marked_id = int(utils.get_peer_id(channel))
    input_peer = InputPeerChannel(channel_id=8200, access_hash=54321)
    messages_by_id = {
        mid: _sync_msg(
            mid,
            chat_id=marked_id,
            name=f".corbula-sync-e000001-{mid:08x}.json",
            size=128,
        )
        for mid in range(1, 231)
    }
    client = _SyncChannelClient(
        entity=channel,
        input_peer=input_peer,
        messages_by_id=messages_by_id,
    )
    writer = TelegramWriter(manager=_FakeManager(client))  # type: ignore[arg-type]

    # Include duplicates and invalid IDs alongside 230 unique positive IDs.
    raw_ids = [0, -5, True, *range(1, 231), 1, 50, 230]
    deleted = await writer.delete_channel_sync_segments(marked_id, raw_ids)

    assert deleted == 230
    assert [len(batch) for batch in client.get_messages_calls] == [
        GC_BATCH_LIMIT,
        GC_BATCH_LIMIT,
        30,
    ]
    assert [len(req.id) for req in client.requests] == [100, 100, 30]
    assert all(type(req).__name__ == "DeleteMessagesRequest" for req in client.requests)

    # All-skipped batch issues zero delete RPCs.
    empty_client = _SyncChannelClient(entity=channel, input_peer=input_peer, messages_by_id={})
    empty_writer = TelegramWriter(manager=_FakeManager(empty_client))  # type: ignore[arg-type]
    assert await empty_writer.delete_channel_sync_segments(marked_id, [1, 2, 3]) == 0
    assert empty_client.requests == []

    # Defensive coercion when get_messages returns None or a single Message object.
    class _SingleReturnClient(_SyncChannelClient):
        def __init__(self, returned: Any) -> None:
            super().__init__(entity=channel, input_peer=input_peer)
            self._returned = returned

        async def get_messages(self, *, entity: Any, ids: list[int]) -> Any:
            return self._returned

    none_client = _SingleReturnClient(None)
    none_writer = TelegramWriter(manager=_FakeManager(none_client))  # type: ignore[arg-type]
    assert await none_writer.delete_channel_sync_segments(marked_id, [1]) == 0
    assert none_client.requests == []

    single_client = _SingleReturnClient(messages_by_id[1])
    single_writer = TelegramWriter(manager=_FakeManager(single_client))  # type: ignore[arg-type]
    assert await single_writer.delete_channel_sync_segments(marked_id, [1]) == 1
    assert [req.id for req in single_client.requests] == [[1]]

    # FloodWaitError during delete propagates and notes flood_gate.
    flood_client = _SyncChannelClient(
        entity=channel,
        input_peer=input_peer,
        messages_by_id={1: messages_by_id[1]},
        delete_error=FloodWaitError(request=None, capture=19),
    )
    mgr = _FakeManager(flood_client)
    flood_writer = TelegramWriter(manager=mgr)  # type: ignore[arg-type]
    with pytest.raises(FloodWaitError):
        await flood_writer.delete_channel_sync_segments(marked_id, [1])
    assert mgr.flood_gate._until > 0.0
