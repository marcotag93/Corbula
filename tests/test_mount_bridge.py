"""Tests for the synchronous-to-async loop bridge."""

from __future__ import annotations

import asyncio
import threading

import pytest

from corbula.mount.bridge import LoopThread


def test_bridge_runs_coroutine_from_another_thread() -> None:
    loop_thread = LoopThread()
    try:
        bridge = loop_thread.bridge()

        async def add(a: int, b: int) -> int:
            return a + b

        assert bridge.run(add(2, 3)) == 5
        assert bridge.loop is loop_thread.loop
    finally:
        loop_thread.stop()


def test_bridge_loop_runs_off_the_caller_thread() -> None:
    loop_thread = LoopThread()
    try:

        async def which_thread() -> int:
            return threading.get_ident()

        assert loop_thread.bridge().run(which_thread()) != threading.get_ident()
    finally:
        loop_thread.stop()


def test_bridge_propagates_exceptions() -> None:
    loop_thread = LoopThread()
    try:

        async def boom() -> None:
            raise ValueError("nope")

        try:
            loop_thread.bridge().run(boom())
        except ValueError as exc:
            assert str(exc) == "nope"
        else:  # pragma: no cover
            raise AssertionError("exception was not propagated")
    finally:
        loop_thread.stop()


def test_run_accepts_a_per_call_timeout() -> None:
    loop_thread = LoopThread()
    try:

        async def quick() -> int:
            return 7

        assert loop_thread.bridge().run(quick(), timeout=0.05) == 7
    finally:
        loop_thread.stop()


def test_cancel_on_timeout_cancels_the_coroutine() -> None:
    # The 2026-06-01 deadlock left a coroutine orphaned on a blocked loop. Write
    # callbacks pass cancel_on_timeout so a timed-out call is torn down, not left
    # running — this guards that escape hatch.
    loop_thread = LoopThread()
    cancelled = threading.Event()
    try:

        async def hang() -> None:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with pytest.raises(TimeoutError):
            loop_thread.bridge().run(hang(), timeout=0.05, cancel_on_timeout=True)
        assert cancelled.wait(1.0) is True
    finally:
        loop_thread.stop()


def test_stop_is_idempotent_and_closes_loop() -> None:
    loop_thread = LoopThread()
    loop_thread.stop()
    assert loop_thread.loop.is_closed()
    loop_thread.stop()  # second call must be a no-op, not raise
