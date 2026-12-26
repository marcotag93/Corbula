"""Background debounced push worker for cross-machine sync.

Coalesces rapid local mutations (GUI, uploads, mounted drive) into a single
segment upload, suspends automatically while sync is disabled or the app is
locked, defers across active ``FloodGate`` windows, retries transient failures
with exponential backoff, and flushes deterministically on shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..telegram.readers import ChatNotAllowedError
from .sync_crypto import SyncEncryptionKeyMissingError

logger = logging.getLogger(__name__)

_FLOOD_BUFFER_SECONDS = 0.5


class SyncWorker:
    """Single-flight debounced sync scheduler with lock, FloodGate, and backoff guards."""

    def __init__(
        self,
        *,
        push: Callable[[], Awaitable[Any]],
        is_enabled: Callable[[], Awaitable[bool]],
        is_locked: Callable[[], Awaitable[bool]] | None = None,
        flood_wait_remaining: Callable[[], float] | None = None,
        gc_sweep: Callable[[], Awaitable[float | None]] | None = None,
        debounce_seconds: float = 2.5,
        base_retry_seconds: float = 5.0,
        max_retry_seconds: float = 120.0,
        max_retries: int = 5,
    ) -> None:
        self._push = push
        self._is_enabled = is_enabled
        self._is_locked = is_locked
        self._flood_wait_remaining = flood_wait_remaining
        self._gc_sweep = gc_sweep
        self._debounce = max(0.0, debounce_seconds)
        self._base_retry = max(0.0, base_retry_seconds)
        self._max_retry = max(self._base_retry, max_retry_seconds)
        self._max_retries = max(0, max_retries)
        self._timer: asyncio.TimerHandle | None = None
        self._task: asyncio.Task[None] | None = None
        self._dirty_during_run = False
        self._deferred_while_locked = False
        self._flushing = False
        self._retry_count = 0
        self._last_error: str | None = None
        self._gc_timer: asyncio.TimerHandle | None = None
        self._gc_deadline: float | None = None
        self._gc_task: asyncio.Task[None] | None = None
        self._gc_pending_delay: float | None = None
        self._gc_deferred_while_locked = False
        self._gc_retry_count = 0

    @property
    def pending_timer(self) -> asyncio.TimerHandle | None:
        return self._timer

    @property
    def pending_gc_timer(self) -> asyncio.TimerHandle | None:
        return self._gc_timer

    @property
    def is_flushing(self) -> bool:
        return self._flushing

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def clear_error(self) -> None:
        self._last_error = None

    def _flood_remaining(self) -> float:
        if self._flood_wait_remaining is None:
            return 0.0
        return max(0.0, float(self._flood_wait_remaining()))

    def _arm(self, delay: float) -> None:
        if self._flushing:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer = loop.call_later(max(0.0, delay), self._spawn)

    def _arm_respecting_flood(self, delay: float) -> None:
        flood_s = self._flood_remaining()
        effective = max(delay, flood_s + _FLOOD_BUFFER_SECONDS) if flood_s > 0.0 else delay
        self._arm(effective)

    def schedule(self, delay: float | None = None) -> None:
        """Schedule (or coalesce) a debounced background push."""
        self._retry_count = 0
        if self._task is not None and not self._task.done():
            self._dirty_during_run = True
            return
        self._arm_respecting_flood(self._debounce if delay is None else delay)

    def _arm_gc(self, delay: float, *, keep_earlier: bool = False) -> None:
        if self._flushing or self._gc_sweep is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        clamped = max(0.0, delay)
        new_deadline = loop.time() + clamped
        if (
            keep_earlier
            and self._gc_timer is not None
            and self._gc_deadline is not None
            and new_deadline >= self._gc_deadline
        ):
            return
        if self._gc_timer is not None:
            self._gc_timer.cancel()
        self._gc_deadline = new_deadline
        self._gc_timer = loop.call_later(clamped, self._spawn_gc)

    def _arm_gc_respecting_flood(self, delay: float, *, keep_earlier: bool = False) -> None:
        flood_s = self._flood_remaining()
        effective = max(delay, flood_s + _FLOOD_BUFFER_SECONDS) if flood_s > 0.0 else delay
        self._arm_gc(effective, keep_earlier=keep_earlier)

    def schedule_gc(self, delay: float) -> None:
        """Schedule a deferred background compaction/GC sweep."""
        if self._flushing or self._gc_sweep is None:
            return
        clamped = max(0.0, delay)
        self._gc_retry_count = 0
        if self._gc_task is not None and not self._gc_task.done():
            self._gc_pending_delay = (
                clamped if self._gc_pending_delay is None else min(self._gc_pending_delay, clamped)
            )
            return
        self._arm_gc_respecting_flood(clamped, keep_earlier=True)

    def notify_unlocked(self, delay: float = 0.5) -> None:
        """Resume a background push or GC sweep deferred while the app was locked."""
        if self._deferred_while_locked:
            self._deferred_while_locked = False
            self.schedule(delay=delay)
        if self._gc_deferred_while_locked:
            self._gc_deferred_while_locked = False
            self.schedule_gc(delay=delay)

    def _spawn(self) -> None:
        self._timer = None
        if self._task is not None and not self._task.done():
            self._dirty_during_run = True
            return
        task = asyncio.create_task(self._run())
        self._task = task

        def _clear(done_task: asyncio.Task[None]) -> None:
            if self._task is done_task:
                self._task = None

        task.add_done_callback(_clear)

    async def _run(self) -> None:
        reschedule_dirty = False
        try:
            if not await self._is_enabled():
                self._retry_count = 0
                self._deferred_while_locked = False
                self._dirty_during_run = False
                self._last_error = None
                return
            if self._is_locked is not None and await self._is_locked():
                self._deferred_while_locked = True
                return
            flood_s = self._flood_remaining()
            if flood_s > 0.0:
                self._arm(flood_s + _FLOOD_BUFFER_SECONDS)
                return
            await self._push()
            self._retry_count = 0
            self._deferred_while_locked = False
            self._last_error = None
            reschedule_dirty = self._dirty_during_run
            self._dirty_during_run = False
        except asyncio.CancelledError:
            raise
        except (ChatNotAllowedError, SyncEncryptionKeyMissingError) as exc:
            logger.warning("sync: background push halted (%s)", exc)
            self._retry_count = 0
            self._dirty_during_run = False
            self._last_error = str(exc)
        except Exception as exc:
            logger.debug("sync: scheduled push failed", exc_info=True)
            self._last_error = str(exc)
            self._schedule_retry()
        finally:
            if self._task is asyncio.current_task():
                self._task = None
            if reschedule_dirty and self._timer is None:
                self._arm_respecting_flood(self._debounce)

    def _schedule_retry(self) -> None:
        if self._retry_count >= self._max_retries:
            logger.warning(
                "sync: background push paused after %d failed retries", self._retry_count
            )
            return
        self._retry_count += 1
        flood_s = self._flood_remaining()
        if flood_s > 0.0:
            delay = flood_s + _FLOOD_BUFFER_SECONDS
        else:
            delay = min(self._base_retry * (2 ** (self._retry_count - 1)), self._max_retry)
        self._arm(delay)

    def _spawn_gc(self) -> None:
        self._gc_timer = None
        self._gc_deadline = None
        if self._flushing or self._gc_sweep is None:
            return
        if self._gc_task is not None and not self._gc_task.done():
            self._gc_pending_delay = (
                0.0 if self._gc_pending_delay is None else min(self._gc_pending_delay, 0.0)
            )
            return
        task = asyncio.create_task(self._run_gc())
        self._gc_task = task

        def _clear(done_task: asyncio.Task[None]) -> None:
            if self._gc_task is done_task:
                self._gc_task = None

        task.add_done_callback(_clear)

    async def _run_gc(self) -> None:
        if self._flushing or self._gc_sweep is None:
            return
        next_delay: float | None = None
        pending_delay: float | None = None
        try:
            if not await self._is_enabled():
                self._gc_retry_count = 0
                self._gc_deferred_while_locked = False
                self._gc_pending_delay = None
                return
            if self._is_locked is not None and await self._is_locked():
                self._gc_deferred_while_locked = True
                self._gc_pending_delay = None
                return
            flood_s = self._flood_remaining()
            if flood_s > 0.0:
                self._arm_gc(flood_s + _FLOOD_BUFFER_SECONDS)
                return
            next_delay = await self._gc_sweep()
            self._gc_retry_count = 0
            self._gc_deferred_while_locked = False
            pending_delay = self._gc_pending_delay
            self._gc_pending_delay = None
        except asyncio.CancelledError:
            raise
        except (ChatNotAllowedError, SyncEncryptionKeyMissingError) as exc:
            logger.warning("sync: background GC halted (%s)", exc)
            self._gc_retry_count = 0
            self._gc_pending_delay = None
        except Exception:
            logger.debug("sync: scheduled GC sweep failed", exc_info=True)
            self._gc_pending_delay = None
            self._schedule_gc_retry()
        finally:
            if self._gc_task is asyncio.current_task():
                self._gc_task = None
            follow_up: float | None = None
            if next_delay is not None and next_delay >= 0.0:
                follow_up = next_delay
            if pending_delay is not None:
                follow_up = pending_delay if follow_up is None else min(follow_up, pending_delay)
            if follow_up is not None and not self._flushing and self._gc_timer is None:
                self._arm_gc_respecting_flood(follow_up)

    def _schedule_gc_retry(self) -> None:
        if self._gc_retry_count >= self._max_retries:
            logger.warning(
                "sync: background GC paused after %d failed retries", self._gc_retry_count
            )
            return
        self._gc_retry_count += 1
        flood_s = self._flood_remaining()
        if flood_s > 0.0:
            delay = flood_s + _FLOOD_BUFFER_SECONDS
        else:
            delay = min(self._base_retry * (2 ** (self._gc_retry_count - 1)), self._max_retry)
        self._arm_gc(delay)

    def _cancel_gc_timer(self) -> None:
        if self._gc_timer is not None:
            self._gc_timer.cancel()
            self._gc_timer = None
        self._gc_deadline = None

    async def cancel_gc(self, *, timeout: float | None = None) -> None:
        """Cancel any pending GC timer or active GC sweep task."""
        self._cancel_gc_timer()
        self._gc_pending_delay = None
        self._gc_deferred_while_locked = False
        self._gc_retry_count = 0
        gc_task = self._gc_task
        if gc_task is not None and not gc_task.done():
            gc_task.cancel()
            try:
                if timeout is None:
                    await gc_task
                else:
                    await asyncio.wait_for(asyncio.shield(gc_task), timeout=max(0.0, timeout))
            except TimeoutError:
                logger.debug("sync: cancelled GC task exceeded shutdown timeout")
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    raise
            except Exception:
                logger.debug("sync: cancelled GC task raised", exc_info=True)

    async def cancel(self, *, clear_error: bool = True) -> None:
        """Cancel any pending timer or active push/GC task (used on logout)."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._cancel_gc_timer()
        self._dirty_during_run = False
        self._deferred_while_locked = False
        self._flushing = False
        self._retry_count = 0
        if clear_error:
            self._last_error = None
        try:
            task = self._task
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling() > 0:
                        raise
                except Exception:
                    logger.debug("sync: cancelled push task raised", exc_info=True)
            await self.cancel_gc()
        finally:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._cancel_gc_timer()

    async def flush(self, timeout: float = 5.0) -> None:
        """Cancel debounce/GC timers and flush queued ops best-effort on shutdown."""
        deadline = time.monotonic() + max(0.0, timeout)
        self._flushing = True
        try:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._dirty_during_run = False
            self._retry_count = 0
            # Never run GC during shutdown; cancel any active sweep to free SyncService._lock.
            await self.cancel_gc(timeout=max(0.0, deadline - time.monotonic()))
            task = self._task
            if task is not None and not task.done():
                rem = max(0.0, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=rem)
                except asyncio.CancelledError:
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
                    raise
                except Exception:
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
            try:
                if not await self._is_enabled():
                    return
                if self._is_locked is not None and await self._is_locked():
                    return
                if self._flood_remaining() > 0.0:
                    return
                rem = max(0.0, deadline - time.monotonic())
                if rem <= 0.0:
                    return
                await asyncio.wait_for(self._push(), timeout=rem)
            except Exception:
                logger.debug("sync: shutdown flush skipped/failed", exc_info=True)
        finally:
            self._flushing = False
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._cancel_gc_timer()
