"""The sliding window of call outcomes a failure-rate circuit keeps.

The window is cut into at most `MAX_BUCKETS` buckets of equal width. A
bucket holds the calls and the failures that ended in it, so a circuit
stores at most `MAX_BUCKETS` triples, whatever its traffic. The Redis and
Postgres adapters run the same steps in Lua and PL/pgSQL, on the store's
own clock.

A window is stored as a flat list of integers: the bucket width in
microseconds, then one `(bucket, calls, failures)` triple per bucket,
oldest first. `bucket` is the clock in microseconds divided by the width.
A stored window of another width, such as one written before a
reconfigure, is dropped and counting starts again.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from grelmicro._duration import SECOND, microseconds

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import timedelta

MAX_BUCKETS = 60
"""Most buckets a window is cut into, so a stored window stays small."""

_SHORTEST = 4
"""Length of the shortest stored window: the width and one triple."""

MAX_WINDOW_SECONDS = 86_400
"""Longest window, one day, the idle lifetime of a stored circuit."""


def plan(window: timedelta) -> tuple[int, int]:
    """Return the bucket count and the bucket width in microseconds.

    A window of N whole seconds gets one bucket a second, up to
    `MAX_BUCKETS`. A longer window gets `MAX_BUCKETS` wider buckets. The
    width is rounded up, so the buckets always cover the whole window.
    """
    window_us = microseconds(window)
    buckets = min(MAX_BUCKETS, max(1, window // SECOND))
    return buckets, -(-window_us // buckets)


def record(
    stored: Sequence[int] | None,
    *,
    now_us: int,
    width_us: int,
    buckets: int,
    failed: bool,
) -> tuple[list[int], int, int]:
    """Add one outcome to a window and return it with its totals.

    Buckets older than the window are dropped. A clock that steps back
    adds the outcome to the newest bucket, so the window never runs
    backwards.

    Returns:
        The window to store, then the calls and the failures it holds.
    """
    bucket = now_us // width_us
    triples: list[list[int]] = []
    if (
        stored
        and len(stored) >= _SHORTEST
        and len(stored) % 3 == 1
        and stored[0] == width_us
    ):
        triples = [list(stored[at : at + 3]) for at in range(1, len(stored), 3)]
        bucket = max(bucket, triples[-1][0])
        triples = [kept for kept in triples if kept[0] > bucket - buckets]
    if triples and triples[-1][0] == bucket:
        triples[-1][1] += 1
        triples[-1][2] += int(failed)
    else:
        triples.append([bucket, 1, int(failed)])
    window = [width_us]
    calls = failures = 0
    for kept in triples:
        window.extend(kept)
        calls += kept[1]
        failures += kept[2]
    return window, calls, failures


def trips(
    calls: int, failures: int, *, failure_rate: float, minimum_calls: int
) -> bool:
    """Tell whether a window with these totals opens the circuit.

    The rate is compared as a division, so a window holding exactly the
    configured share of failures opens it, as Redis and Postgres compute it.
    """
    return calls >= minimum_calls and failures / calls >= failure_rate
