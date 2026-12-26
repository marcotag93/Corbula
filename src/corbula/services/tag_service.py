"""Local item tags and saved smart filter views (SQLite-only, syncable)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import SmartView
from ..db.repositories import ItemTagRepo, SettingRepo, SmartViewRepo
from ..db.session import Database, get_database
from . import revision, sync_log

_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_MAX_SMART_VIEW_NAME_LEN = 128
_MAX_SMART_VIEW_QUERY_LEN = 256
_MAX_SMART_VIEW_TAGS = 32
_UNSET = object()


@dataclass(slots=True, frozen=True)
class TagCountDTO:
    tag: str
    count: int


@dataclass(slots=True, frozen=True)
class TagOverviewDTO:
    tags: list[TagCountDTO]
    by_item: dict[str, list[str]]


@dataclass(slots=True, frozen=True)
class SmartViewDTO:
    id: int
    name: str
    query: str
    kind: str | None
    min_size: int | None
    max_size: int | None
    tags: list[str]
    sort_order: int
    color: str | None


def _parse_tags_json(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data:
        if isinstance(item, str):
            try:
                out.append(sync_log.normalize_tag(item))
            except ValueError:
                continue
    return list(dict.fromkeys(out))


def _to_smart_view_dto(row: SmartView) -> SmartViewDTO:
    return SmartViewDTO(
        id=row.id,
        name=row.name,
        query=row.query or "",
        kind=row.kind,
        min_size=row.min_size,
        max_size=row.max_size,
        tags=_parse_tags_json(row.tags_json),
        sort_order=row.sort_order,
        color=row.color,
    )


def _normalize_smart_view_fields(
    *,
    name: str,
    query: str = "",
    kind: str | None = None,
    min_size: int | None = None,
    max_size: int | None = None,
    tags: Sequence[str] = (),
    color: str | None = None,
) -> tuple[str, str, str | None, int | None, int | None, list[str], str | None]:
    clean_name = name.strip()
    if not clean_name or len(clean_name) > _MAX_SMART_VIEW_NAME_LEN:
        raise ValueError(f"Smart view name must be 1-{_MAX_SMART_VIEW_NAME_LEN} characters")
    clean_query = query.strip()[:_MAX_SMART_VIEW_QUERY_LEN]
    clean_kind = kind.strip().lower() if kind else None
    if clean_kind is not None and clean_kind not in sync_log.SMART_VIEW_KINDS:
        raise ValueError(f"Unsupported kind: {kind!r}")
    if min_size is not None and (isinstance(min_size, bool) or min_size < 0):
        raise ValueError("min_size must be non-negative")
    if max_size is not None and (isinstance(max_size, bool) or max_size < 0):
        raise ValueError("max_size must be non-negative")
    if min_size is not None and max_size is not None and min_size > max_size:
        raise ValueError("min_size must not exceed max_size")
    norm_tags = list(dict.fromkeys(sync_log.normalize_tag(t) for t in tags))
    if len(norm_tags) > _MAX_SMART_VIEW_TAGS:
        raise ValueError(f"Smart view supports at most {_MAX_SMART_VIEW_TAGS} tags")
    clean_color: str | None = None
    if color is not None:
        if not _COLOR_RE.fullmatch(color):
            raise ValueError("color must be a #RRGGBB hex value")
        clean_color = color.lower()
    return clean_name, clean_query, clean_kind, min_size, max_size, norm_tags, clean_color


class TagService:
    """Manage local message tags and saved smart filter views."""

    def __init__(
        self,
        db: Database | None = None,
        on_sync_op: Callable[[], None] | None = None,
    ) -> None:
        self._db = db or get_database()
        self._on_sync_op = on_sync_op

    def _notify_sync_op(self) -> None:
        if self._on_sync_op is not None:
            self._on_sync_op()

    async def _sync_on(self, session: AsyncSession) -> bool:
        return (await SettingRepo(session).get(sync_log.ENABLED_KEY)) == "1"

    async def list_tags(self) -> list[TagCountDTO]:
        async with self._db.session() as session:
            counts = await ItemTagRepo(session).list_counts()
        return [TagCountDTO(tag=tag, count=count) for tag, count in counts]

    async def tags_map(self) -> dict[tuple[int, int], list[str]]:
        async with self._db.session() as session:
            rows = await ItemTagRepo(session).list_all()
        by_ref: dict[tuple[int, int], list[str]] = {}
        for row in rows:
            by_ref.setdefault((int(row.chat_id), int(row.message_id)), []).append(row.tag)
        return by_ref

    async def list_overview(self) -> TagOverviewDTO:
        async with self._db.session() as session:
            rows = await ItemTagRepo(session).list_all()
        counts: dict[str, int] = {}
        by_item: dict[str, list[str]] = {}
        for row in rows:
            counts[row.tag] = counts.get(row.tag, 0) + 1
            by_item.setdefault(f"{row.chat_id}:{row.message_id}", []).append(row.tag)
        tags = [TagCountDTO(tag=tag, count=counts[tag]) for tag in sorted(counts)]
        return TagOverviewDTO(tags=tags, by_item=by_item)

    async def add_tags(
        self, refs: Sequence[tuple[int, int]], tags: Sequence[str]
    ) -> list[tuple[int, int, str]]:
        unique_refs = list(dict.fromkeys((int(c), int(m)) for c, m in refs))
        norm_tags = list(dict.fromkeys(sync_log.normalize_tag(t) for t in tags))
        if not unique_refs or not norm_tags:
            return []
        triples = [(cid, mid, tag) for cid, mid in unique_refs for tag in norm_tags]
        recorded = False
        async with self._db.write_session() as session:
            repo = ItemTagRepo(session)
            existing = await repo.get_existing_triples(triples)
            to_add = [t for t in triples if t not in existing]
            if not to_add:
                return []
            record = await self._sync_on(session)
            hlcs = await sync_log.advance_hlc_batch(session, len(to_add)) if record else None
            rows: list[tuple[int, int, str, str | None]] = []
            sync_entries: list[tuple[int, int, str, str]] = []
            for idx, (cid, mid, tag) in enumerate(to_add):
                hlc = hlcs[idx] if hlcs is not None else None
                rows.append((cid, mid, tag, hlc))
                if hlc is not None:
                    sync_entries.append((cid, mid, tag, hlc))
            await repo.add_many(rows)
            if sync_entries:
                await sync_log.record_add_tags_with_hlcs(session, sync_entries)
                recorded = True
        revision.bump()
        if recorded:
            self._notify_sync_op()
        return to_add

    async def remove_tags(
        self, refs: Sequence[tuple[int, int]], tags: Sequence[str]
    ) -> list[tuple[int, int, str]]:
        unique_refs = list(dict.fromkeys((int(c), int(m)) for c, m in refs))
        norm_tags = list(dict.fromkeys(sync_log.normalize_tag(t) for t in tags))
        if not unique_refs or not norm_tags:
            return []
        triples = [(cid, mid, tag) for cid, mid in unique_refs for tag in norm_tags]
        recorded = False
        async with self._db.write_session() as session:
            removed = await ItemTagRepo(session).remove_triples(triples)
            if removed and await self._sync_on(session):
                await sync_log.record_remove_tags(session, removed)
                recorded = True
        if removed:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return removed

    async def list_smart_views(self) -> list[SmartViewDTO]:
        async with self._db.session() as session:
            rows = await SmartViewRepo(session).list_all()
        return [_to_smart_view_dto(r) for r in rows]

    async def get_smart_view(self, view_id: int) -> SmartViewDTO | None:
        async with self._db.session() as session:
            row = await SmartViewRepo(session).get(view_id)
        return _to_smart_view_dto(row) if row is not None else None

    async def create_smart_view(
        self,
        *,
        name: str,
        query: str = "",
        kind: str | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
        tags: Sequence[str] = (),
        color: str | None = None,
    ) -> SmartViewDTO:
        c_name, c_query, c_kind, c_min, c_max, c_tags, c_color = _normalize_smart_view_fields(
            name=name,
            query=query,
            kind=kind,
            min_size=min_size,
            max_size=max_size,
            tags=tags,
            color=color,
        )
        recorded = False
        async with self._db.write_session() as session:
            repo = SmartViewRepo(session)
            existing = await repo.list_all()
            next_order = (max((r.sort_order for r in existing), default=-1) + 1) if existing else 0
            record = await self._sync_on(session)
            hlc = await sync_log.advance_hlc(session) if record else None
            row = await repo.create(
                name=c_name,
                query=c_query,
                kind=c_kind,
                min_size=c_min,
                max_size=c_max,
                tags_json=json.dumps(c_tags),
                sort_order=next_order,
                color=c_color,
                last_hlc=hlc,
            )
            dto = _to_smart_view_dto(row)
            if record:
                await sync_log.record_smart_view_upsert(
                    session,
                    uid=row.uid,
                    name=c_name,
                    query=c_query,
                    kind=c_kind,
                    min_size=c_min,
                    max_size=c_max,
                    tags=c_tags,
                    sort_order=row.sort_order,
                    color=c_color,
                    hlc=hlc,
                )
                recorded = True
        revision.bump()
        if recorded:
            self._notify_sync_op()
        return dto

    async def update_smart_view(
        self,
        view_id: int,
        *,
        name: object = _UNSET,
        query: object = _UNSET,
        kind: object = _UNSET,
        min_size: object = _UNSET,
        max_size: object = _UNSET,
        tags: object = _UNSET,
        color: object = _UNSET,
    ) -> SmartViewDTO | None:
        recorded = False
        async with self._db.write_session() as session:
            repo = SmartViewRepo(session)
            row = await repo.get(view_id)
            if row is None:
                return None
            if name is None:
                raise ValueError("Smart view name cannot be null")
            if tags is None:
                raise ValueError("Smart view tags cannot be null")
            c_name, c_query, c_kind, c_min, c_max, c_tags, c_color = _normalize_smart_view_fields(
                name=row.name if name is _UNSET else str(name),
                query=row.query if query is _UNSET else ("" if query is None else str(query)),
                kind=row.kind if kind is _UNSET else (None if kind is None else str(kind)),
                min_size=(
                    row.min_size
                    if min_size is _UNSET
                    else (None if min_size is None else int(min_size))  # type: ignore[call-overload]
                ),
                max_size=(
                    row.max_size
                    if max_size is _UNSET
                    else (None if max_size is None else int(max_size))  # type: ignore[call-overload]
                ),
                tags=(
                    _parse_tags_json(row.tags_json)
                    if tags is _UNSET
                    else list(tags)  # type: ignore[call-overload]
                ),
                color=row.color if color is _UNSET else (None if color is None else str(color)),
            )
            record = await self._sync_on(session)
            hlc = await sync_log.advance_hlc(session) if record else row.last_hlc
            row.name = c_name
            row.query = c_query
            row.kind = c_kind
            row.min_size = c_min
            row.max_size = c_max
            row.tags_json = json.dumps(c_tags)
            row.color = c_color
            row.last_hlc = hlc
            await session.flush()
            dto = _to_smart_view_dto(row)
            if record:
                await sync_log.record_smart_view_upsert(
                    session,
                    uid=row.uid,
                    name=c_name,
                    query=c_query,
                    kind=c_kind,
                    min_size=c_min,
                    max_size=c_max,
                    tags=c_tags,
                    sort_order=row.sort_order,
                    color=c_color,
                    hlc=hlc,
                )
                recorded = True
        revision.bump()
        if recorded:
            self._notify_sync_op()
        return dto

    async def delete_smart_view(self, view_id: int) -> bool:
        recorded = False
        async with self._db.write_session() as session:
            repo = SmartViewRepo(session)
            row = await repo.get(view_id)
            if row is None:
                return False
            uid = row.uid
            ok = await repo.delete(view_id)
            if ok and await self._sync_on(session):
                await sync_log.record_smart_view_delete(session, uid)
                recorded = True
        if ok:
            revision.bump()
        if recorded:
            self._notify_sync_op()
        return ok
