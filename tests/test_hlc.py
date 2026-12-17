"""Hybrid logical clock tests: the cases a wall clock gets wrong."""

from __future__ import annotations

import pytest

from infinitydb.hlc import (
    HybridClock,
    StampError,
    format_stamp,
    parse_stamp,
    total_order,
)


class Manual:
    """A clock source a test can move, including backwards."""

    def __init__(self, *values: int) -> None:
        self._values = list(values)
        self._last = self._values[-1]

    def __call__(self) -> int:
        if self._values:
            self._last = self._values.pop(0)
        return self._last


def test_a_stamp_round_trips_and_sorts_as_a_string() -> None:
    stamp = format_stamp(1_795_996_800_000, 3, "laptop")
    assert parse_stamp(stamp) == (1_795_996_800_000, 3, "laptop")
    # Fixed width is the whole point: string order is time order.
    assert format_stamp(999, 0, "a") < format_stamp(1000, 0, "a")
    assert format_stamp(1000, 2, "a") < format_stamp(1000, 10, "a")


def test_a_wall_clock_that_goes_backwards_does_not_move_time_back() -> None:
    clock = HybridClock("laptop", now_ms=Manual(1000, 900, 800, 1001))
    stamps = [clock.tick() for _ in range(4)]
    assert stamps == sorted(stamps)
    assert len(set(stamps)) == 4
    # Stalled time is carried by the counter, not by a repeated stamp.
    assert parse_stamp(stamps[1])[:2] == (1000, 1)
    assert parse_stamp(stamps[2])[:2] == (1000, 2)
    assert parse_stamp(stamps[3])[0] == 1001


def test_two_writers_in_the_same_millisecond_still_order() -> None:
    left = HybridClock("a-laptop", now_ms=Manual(5000))
    right = HybridClock("b-server", now_ms=Manual(5000))
    stamps = [left.tick(), right.tick(), left.tick(), right.tick()]
    assert len(set(stamps)) == 4
    ordered = total_order(stamps)
    # Same physical millisecond: the counter orders within it and the node id
    # breaks the tie between writers, deterministically — no wall clock involved.
    assert [parse_stamp(s)[:2] for s in ordered] == [(5000, 0), (5000, 0), (5000, 1), (5000, 1)]
    assert [parse_stamp(s)[2] for s in ordered] == [
        "a-laptop",
        "b-server",
        "a-laptop",
        "b-server",
    ]
    # Python's sort of the stamp strings agrees with the parsed key order.
    assert ordered == sorted(stamps)


def test_observe_makes_every_later_local_stamp_later_than_the_remote() -> None:
    local = HybridClock("laptop", now_ms=Manual(1000, 1000, 1000))
    remote = format_stamp(9_000, 4, "server")
    merged = local.observe(remote)
    assert merged > remote
    assert local.tick() > merged


def test_observe_keeps_the_counter_ahead_when_times_are_equal() -> None:
    local = HybridClock("laptop", now_ms=Manual(2000))
    remote = format_stamp(2000, 7, "server")
    merged = local.observe(remote)
    assert parse_stamp(merged)[:2] == (2000, 8)


def test_duplicate_stamps_are_refused_rather_than_silently_ordered() -> None:
    stamp = format_stamp(10, 0, "laptop")
    with pytest.raises(StampError) as raised:
        total_order([stamp, stamp])
    assert "same node id" in str(raised.value)


def test_a_reused_node_id_across_restarts_would_be_caught() -> None:
    clock = HybridClock("laptop", now_ms=Manual(1000))
    first = clock.tick()
    # Restart with no persisted state and a clock behind: the same stamp comes
    # back, which is exactly what the duplicate check above refuses to hide.
    restarted = HybridClock("laptop", now_ms=Manual(1000))
    assert restarted.tick() == first


def test_state_survives_a_restart_so_stamps_do_not_repeat() -> None:
    clock = HybridClock("laptop", now_ms=Manual(1000, 1000))
    first = clock.tick()
    second = clock.tick()
    restored = HybridClock.from_dict(clock.to_dict(), now_ms=Manual(1000))
    third = restored.tick()
    assert third > second > first
    assert len({first, second, third}) == 3


def test_malformed_values_are_refused_with_a_useful_message() -> None:
    with pytest.raises(StampError):
        format_stamp(1, 1, "has space")
    with pytest.raises(StampError):
        format_stamp(1, 1, "-leads-with-dash")
    with pytest.raises(StampError):
        parse_stamp("not-a-stamp")
    with pytest.raises(StampError):
        parse_stamp("000000000000001-0000000-")
