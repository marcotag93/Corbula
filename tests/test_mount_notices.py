"""Tests for the mount notice sink drained by the GUI."""

from __future__ import annotations

from corbula.mount import notices


def setup_function() -> None:
    notices.drain_notices()  # start each test with an empty sink


def test_record_then_drain_returns_and_clears() -> None:
    notices.record_notice("a")
    notices.record_notice("b")

    assert notices.drain_notices() == ["a", "b"]
    assert notices.drain_notices() == []  # drained


def test_duplicate_messages_are_collapsed() -> None:
    notices.record_notice("same")
    notices.record_notice("same")

    assert notices.drain_notices() == ["same"]


def test_sink_is_bounded() -> None:
    for i in range(notices._MAX + 10):
        notices.record_notice(f"msg-{i}")

    drained = notices.drain_notices()
    assert len(drained) == notices._MAX
    assert drained[-1] == f"msg-{notices._MAX + 9}"  # newest kept
