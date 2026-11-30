"""Hybrid logical clocks: a total order over writes from more than one device.

The core engine's provenance is a per-atom content hash
(``sha256(fact + source_log_id)``). That proves *what was written* and *which
raw log it came from*. It does not, on its own, say which of two facts written
on two machines happened first — wall clocks disagree, and a laptop that sleeps
for a month writes a stamp in the past.

:class:`HybridClock` is the standard HLC (Kulkarni et al., 2014) reduced to what
this project needs, in the standard library and with no dependencies:

* ``wall_ms`` — physical time in milliseconds, never allowed to go backwards;
* ``counter`` — logical ticks inside one millisecond, so two writes in the same
  millisecond still order;
* ``node`` — the writer's id, which breaks ties between machines that have the
  same physical time.

A stamp renders as ``"000001792000000000-0000000-laptop"`` — fixed width, so
plain string comparison *is* the total order, in SQLite and in Python, with no
collation rules involved.

What this module establishes and what it does not: it gives every write a stamp
that all participants can sort the same way, and it makes a stamp collision
between two different writers impossible (the node id is part of the stamp, and
a caller that reuses a node id is refused by the engine). It does **not** merge
two stores' contents; a merge tool is a separate piece of work and is listed as
open in ``docs/FORMAT.md``.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from typing import Any

#: 15 digits of milliseconds covers the year 33658; 7 digits of counter allows
#: 10M writes inside one millisecond before we borrow the next one.
_WALL_DIGITS = 15
_COUNTER_DIGITS = 7
_MAX_COUNTER = 10**_COUNTER_DIGITS - 1

_NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
_STAMP_RE = re.compile(
    rf"^(\d{{{_WALL_DIGITS}}})-(\d{{{_COUNTER_DIGITS}}})-([A-Za-z0-9][A-Za-z0-9_.-]{{0,31}})$"
)


class StampError(ValueError):
    """A stamp string, clock or node id that cannot be trusted."""


def _check_node(node: str) -> str:
    if not isinstance(node, str) or not _NODE_RE.match(node):
        raise StampError(
            "node id must be 1-32 characters of [A-Za-z0-9_.-], starting "
            f"alphanumeric (got {node!r})"
        )
    return node


def format_stamp(wall_ms: int, counter: int, node: str) -> str:
    """Render the fixed-width, lexicographically ordered stamp string."""
    _check_node(node)
    if wall_ms < 0 or counter < 0:
        raise StampError("wall_ms and counter must be non-negative")
    if counter > _MAX_COUNTER:
        raise StampError(f"counter {counter} exceeds {_MAX_COUNTER}")
    return f"{wall_ms:0{_WALL_DIGITS}d}-{counter:0{_COUNTER_DIGITS}d}-{node}"


def parse_stamp(stamp: str) -> tuple[int, int, str]:
    """Split a stamp into ``(wall_ms, counter, node)``, or raise :class:`StampError`."""
    if not isinstance(stamp, str):
        raise StampError(f"stamp must be a string, got {type(stamp).__name__}")
    match = _STAMP_RE.match(stamp)
    if match is None:
        raise StampError(f"{stamp!r} is not a hybrid logical clock stamp")
    return int(match.group(1)), int(match.group(2)), match.group(3)


def stamp_key(stamp: str) -> tuple[int, int, str]:
    """The sort key, so callers can order stamps without trusting the string form."""
    return parse_stamp(stamp)


def total_order(stamps: Iterable[str]) -> list[str]:
    """Sort stamps into one total order; refuse duplicates and malformed values.

    A duplicate stamp means two writes claim the same instant *and* the same
    node, which can only happen if a node id was reused. Silently ordering them
    would hide exactly the bug this check exists to find.
    """
    seen: dict[str, int] = {}
    ordered = sorted((parse_stamp(s), s) for s in stamps)
    for _, stamp in ordered:
        seen[stamp] = seen.get(stamp, 0) + 1
    duplicates = sorted(stamp for stamp, count in seen.items() if count > 1)
    if duplicates:
        raise StampError(
            f"{len(duplicates)} duplicate stamp(s), e.g. {duplicates[0]!r}: two "
            "writers are using the same node id"
        )
    return [stamp for _, stamp in ordered]


class HybridClock:
    """A monotonic hybrid logical clock owned by one writer.

    ``wall_ms`` is injectable so tests can prove the interesting cases (a clock
    that goes backwards, two writers in the same millisecond) without sleeping.

    Persist :meth:`to_dict` and restore with :meth:`from_dict` across restarts:
    otherwise a node that restarts while its clock is behind can reissue stamps
    it has already used, and the duplicate check above stops being a guarantee.
    """

    __slots__ = ("_counter", "_now_ms", "_wall", "node")

    def __init__(
        self,
        node: str,
        *,
        wall_ms: int | None = None,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self.node = _check_node(node)
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._wall = int(wall_ms) if wall_ms is not None else 0
        self._counter = 0

    # -- reading -----------------------------------------------------------

    @property
    def last(self) -> str | None:
        """The most recent stamp issued, or ``None`` before the first tick."""
        if self._wall == 0 and self._counter == 0:
            return None
        return format_stamp(self._wall, self._counter, self.node)

    def to_dict(self) -> dict[str, Any]:
        return {"node": self.node, "wall_ms": self._wall, "counter": self._counter}

    @classmethod
    def from_dict(cls, state: dict[str, Any], **kwargs: Any) -> HybridClock:
        clock = cls(str(state["node"]), wall_ms=int(state.get("wall_ms") or 0), **kwargs)
        clock._counter = int(state.get("counter") or 0)
        return clock

    # -- issuing -----------------------------------------------------------

    def tick(self) -> str:
        """Issue the next stamp, guaranteed strictly greater than the previous."""
        physical = int(self._now_ms())
        if physical > self._wall:
            self._wall = physical
            self._counter = 0
        elif self._counter >= _MAX_COUNTER:
            # More than 10M writes in one millisecond on one node: borrow the
            # next millisecond rather than emit a duplicate.
            self._wall += 1
            self._counter = 0
        else:
            # Physical time stalled or went backwards (sleep, NTP step, VM
            # restore). Logical time carries the order instead.
            self._counter += 1
        return format_stamp(self._wall, self._counter, self.node)

    def observe(self, remote: str | tuple[int, int, str]) -> str:
        """Merge a remote stamp, then issue the next local one.

        This is the HLC receive rule: take the larger of local and remote
        physical time, keep the counter ahead of whichever side owns that time,
        and return a fresh local stamp. After ``observe``, every future local
        stamp sorts after the remote one — which is what makes an interleaved
        two-writer history orderable.
        """
        r_wall, r_counter, _ = parse_stamp(remote) if isinstance(remote, str) else remote
        physical = int(self._now_ms())
        local_wall, local_counter = self._wall, self._counter
        new_wall = max(physical, local_wall, r_wall)
        if new_wall == local_wall and new_wall == r_wall:
            new_counter = max(local_counter, r_counter) + 1
        elif new_wall == local_wall:
            new_counter = local_counter + 1
        elif new_wall == r_wall:
            new_counter = r_counter + 1
        else:
            new_counter = 0
        if new_counter > _MAX_COUNTER:
            new_wall += 1
            new_counter = 0
        self._wall = new_wall
        self._counter = new_counter
        return format_stamp(self._wall, self._counter, self.node)
