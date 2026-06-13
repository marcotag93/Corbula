"""Unit tests for the hybrid logical clock."""

from __future__ import annotations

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
