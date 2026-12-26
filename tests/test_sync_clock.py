"""Unit tests for the hybrid logical clock."""

from __future__ import annotations

import pytest

from corbula.services import sync_clock


def test_tick_advances_with_wall_clock() -> None:
    a = sync_clock.tick(None, 1000, "devA")
    b = sync_clock.tick(a, 2000, "devA")
    assert b > a
    assert sync_clock.parse_hlc(b).wall_ms == 2000
    assert sync_clock.parse_hlc(b).counter == 0


def test_tick_uses_counter_within_same_millisecond() -> None:
    a = sync_clock.tick(None, 1000, "devA")
    b = sync_clock.tick(a, 1000, "devA")
    c = sync_clock.tick(b, 1000, "devA")
    assert a < b < c
    assert sync_clock.parse_hlc(c).counter == 2


def test_tick_never_goes_backwards_on_a_laggy_clock() -> None:
    a = sync_clock.tick(None, 5000, "devA")
    b = sync_clock.tick(a, 3000, "devA")  # wall clock jumped backwards
    assert b > a
    assert sync_clock.parse_hlc(b).wall_ms == 5000


def test_merge_folds_remote_so_local_sorts_after() -> None:
    remote = sync_clock.tick(None, 9000, "devB")
    local = sync_clock.tick(None, 1000, "devA")
    merged = sync_clock.merge(local, remote, 1000, "devA")
    assert merged > remote
    # A subsequent local tick still sorts after the merged value.
    nxt = sync_clock.tick(merged, 1000, "devA")
    assert nxt > merged


def test_stamps_are_lexicographically_comparable() -> None:
    earlier = sync_clock.format_hlc(1000, 0, "zzz")
    later = sync_clock.format_hlc(2000, 0, "aaa")
    assert earlier < later  # wall clock dominates the device-id tiebreak


def test_device_id_breaks_ties() -> None:
    a = sync_clock.format_hlc(1000, 0, "aaa")
    b = sync_clock.format_hlc(1000, 0, "bbb")
    assert a < b


def test_tick_counter_overflow_rolls_over_wall_ms() -> None:
    maxed = sync_clock.format_hlc(1000, 999_999, "devA")
    nxt = sync_clock.tick(maxed, 1000, "devA")
    assert sync_clock.is_valid_hlc(nxt)
    assert nxt > maxed
    parts = sync_clock.parse_hlc(nxt)
    assert parts.wall_ms == 1001
    assert parts.counter == 0


def test_merge_clamps_excessive_future_drift() -> None:
    now_ms = 1_700_000_000_000
    far_future = sync_clock.format_hlc(now_ms + 365 * 86_400_000, 42, "devB")
    local = sync_clock.tick(None, now_ms, "devA")
    merged = sync_clock.merge(local, far_future, now_ms, "devA")
    parts = sync_clock.parse_hlc(merged)
    assert parts.wall_ms == now_ms + 300_000
    assert merged > local
    # Repeated merges against the same future clock stay strictly monotonic.
    merged_again = sync_clock.merge(merged, far_future, now_ms, "devA")
    assert merged_again > merged


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not-an-hlc",
        "1000.0.devA",
        "0000000001000.1000000.devA",
        "0000000001000.000000." + "a" * 20,
        "0000000001000.000000.bad space",
    ],
)
def test_parse_hlc_rejects_malformed_stamps(bad: str) -> None:
    assert not sync_clock.is_valid_hlc(bad)
    with pytest.raises(ValueError):
        sync_clock.parse_hlc(bad)
