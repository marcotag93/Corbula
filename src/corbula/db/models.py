"""SQLAlchemy ORM models for local persistence."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _new_uid() -> str:
    """A globally-unique, machine-independent folder identity for cross-machine sync."""
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone_e164: Mapped[str] = mapped_column(String(32), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    session_path: Mapped[str] = mapped_column(String(1024))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class VirtualFolder(Base):
    __tablename__ = "virtual_folders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Machine-independent identity, stable across the cross-machine sync. The
    # integer `id` is local-only (autoincrement differs per machine); sync ops
    # reference folders by `uid`. Nullable so older DBs backfill on startup.
    uid: Mapped[str | None] = mapped_column(
        String(32), unique=True, index=True, nullable=True, default=_new_uid
    )
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("virtual_folders.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    icon: Mapped[str | None] = mapped_column(String(64), nullable=True)
    color: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Telegram channel uploads into this folder land in; inherited from the
    # parent chain when unset. None = no bound channel.
    upload_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Hybrid-logical-clock stamp of the last mutation to this folder; drives
    # last-writer-wins conflict resolution during sync merges.
    last_hlc: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    parent: Mapped[VirtualFolder | None] = relationship(
        "VirtualFolder",
        remote_side="VirtualFolder.id",
        back_populates="children",
    )
    children: Mapped[list[VirtualFolder]] = relationship(
        "VirtualFolder",
        back_populates="parent",
        cascade="all, delete-orphan",
    )
    items: Mapped[list[FolderItem]] = relationship(
        "FolderItem", cascade="all, delete-orphan", back_populates="folder"
    )


class FolderItem(Base):
    """Pointer from a virtual folder to a real Telegram message.

    The Telegram message is *not* moved or copied — only referenced.
    """

    __tablename__ = "folder_items"
    __table_args__ = (
        UniqueConstraint("folder_id", "chat_id", "message_id", name="uq_folder_chat_message"),
        # Storage-usage dedup + unlink-by-ref look up by the (chat, message) pair.
        Index("ix_folder_items_chat_message", "chat_id", "message_id"),
        # Covers list_by_folder (WHERE folder_id = ? ORDER BY added_at DESC, id DESC).
        Index("ix_folder_items_folder_added", "folder_id", "added_at", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    folder_id: Mapped[int] = mapped_column(ForeignKey("virtual_folders.id", ondelete="CASCADE"))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    # HLC stamp of the last link/unlink for this (folder, chat, message); drives
    # last-writer-wins on item membership during sync merges.
    last_hlc: Mapped[str | None] = mapped_column(String(40), nullable=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    folder: Mapped[VirtualFolder] = relationship("VirtualFolder", back_populates="items")


class PinnedOverride(Base):
    __tablename__ = "pinned_overrides"
    __table_args__ = (UniqueConstraint("chat_id", "message_id", name="uq_pinned_chat_message"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    message_id: Mapped[int] = mapped_column(BigInteger, index=True)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    custom_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class CachedMessage(Base):
    __tablename__ = "cached_messages"
    __table_args__ = (UniqueConstraint("chat_id", "message_id", name="uq_cached_chat_message"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    message_id: Mapped[int] = mapped_column(BigInteger, index=True)
    mime: Mapped[str | None] = mapped_column(String(128), nullable=True)
    file_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    thumb_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    preview_json: Mapped[str | None] = mapped_column(String(4096), nullable=True)
    cached_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(4096))


class SyncOp(Base):
    """A pending local structure mutation, queued for upload to the Saved
    Messages write-ahead log. Rows are deleted once pushed; remote ops are
    applied straight to the live tables and never stored here."""

    __tablename__ = "sync_ops"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    op_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    hlc: Mapped[str] = mapped_column(String(40), index=True)
    op_type: Mapped[str] = mapped_column(String(32))
    payload: Mapped[str] = mapped_column(String(4096))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class SyncTombstone(Base):
    """Deletion record for last-writer-wins merges: a folder (``kind='folder'``,
    ``ref`` = folder uid) or an item membership (``kind='item'``,
    ``ref`` = ``f'{folder_uid}:{chat_id}:{message_id}'``). The stamped ``hlc``
    suppresses any earlier-dated create/link and is overridden by a later one."""

    __tablename__ = "sync_tombstones"
    __table_args__ = (UniqueConstraint("kind", "ref", name="uq_tombstone_kind_ref"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    ref: Mapped[str] = mapped_column(String(128), index=True)
    hlc: Mapped[str] = mapped_column(String(40))


class ItemTag(Base):
    """Local tag attached to a Telegram message ``(chat_id, message_id)``."""

    __tablename__ = "item_tags"
    __table_args__ = (
        UniqueConstraint("chat_id", "message_id", "tag", name="uq_item_tag"),
        Index("ix_item_tags_tag", "tag"),
        Index("ix_item_tags_chat_message", "chat_id", "message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    tag: Mapped[str] = mapped_column(String(64))
    last_hlc: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class SmartView(Base):
    """Saved local library filter (query, kind, size bounds, required tags)."""

    __tablename__ = "smart_views"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(32), unique=True, index=True, default=_new_uid)
    name: Mapped[str] = mapped_column(String(128))
    query: Mapped[str] = mapped_column(String(256), default="")
    kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    min_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    max_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    tags_json: Mapped[str] = mapped_column(String(1024), default="[]")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    color: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_hlc: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
