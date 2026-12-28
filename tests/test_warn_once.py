"""A warning that warns once is marked only once it was emitted.

With warnings turned into errors, the first use raises. Marking the key
first would let every later use pass silently, so a second `clear()` on a
shared cache would really clear everything.
"""

from __future__ import annotations

import warnings
from typing import TYPE_CHECKING

import pytest

from grelmicro._warn_once import warn_once
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.cache.ttl import TTLCache
from grelmicro.errors import Grelmicro047Warning
from tests._warnings import without_resource_warnings

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable


class _Example(Grelmicro047Warning):
    """A warning for these tests."""


def _warn() -> None:
    warnings.warn("example", _Example, stacklevel=2)


def test_two_uses_in_a_row_both_raise_under_warnings_as_errors() -> None:
    """A warning turned into an error leaves its key unmarked."""
    seen: set[Hashable] = set()

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for _ in range(2):
            with pytest.raises(_Example):
                warn_once(seen, "key", _warn)

    assert seen == set()


def test_a_warning_shown_once_is_not_shown_again() -> None:
    """Once emitted, the key is marked and the warning stays quiet."""
    seen: set[Hashable] = set()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        warn_once(seen, "key", _warn)
        warn_once(seen, "key", _warn)
        warn_once(seen, "other", _warn)

    assert seen == {"key", "other"}
    assert len(without_resource_warnings(caught)) == len(seen)


def test_arguments_reach_the_emitter() -> None:
    """`emit` gets the positional and keyword arguments as given."""
    calls: list[tuple[object, ...]] = []

    warn_once(set(), "key", lambda *a, **k: calls.append((a, k)), 1, b=2)

    assert calls == [((1,), {"b": 2})]


async def test_a_second_clear_of_a_shared_cache_still_raises() -> None:
    """Under warnings-as-errors, no `clear()` of a shared cache ever runs."""
    backend = MemoryCacheAdapter()
    users = TTLCache(name="users", ttl=60, backend=backend)
    orders = TTLCache(name="orders", ttl=60, backend=backend)
    await orders.set("1", b"order")
    await users.set("2", b"user")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        for _ in range(2):
            with pytest.raises(Grelmicro047Warning):
                await users.clear()

    assert await orders.get("1") == b"order"


def _twice_raises(use: Callable[[], object], category: type[Warning]) -> None:
    """Assert that `use` raises `category` on two uses in a row."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", category)
        for _ in range(2):
            with pytest.raises(category):
                use()


def test_metrics_warns_again_after_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change `Metrics` warns once per process stays unmarked on an error."""
    from grelmicro._deprecation import CACHE_CLEAR_SCOPED  # noqa: PLC0415
    from grelmicro._unset import CallSite  # noqa: PLC0415
    from grelmicro.metrics import _component  # noqa: PLC0415

    monkeypatch.setattr(_component._process, "warned", set())
    site = CallSite(__file__, 1, __name__, {})

    _twice_raises(
        lambda: _component._warn_once(CACHE_CLEAR_SCOPED, site),
        Grelmicro047Warning,
    )


def test_a_mounted_json_key_warns_again_after_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mounted key 0.47.0 reads as JSON stays unmarked on an error."""
    from grelmicro import _config  # noqa: PLC0415

    monkeypatch.setattr(_config, "_warned_mounted_json", set())

    _twice_raises(
        lambda: _config._warn_json_switched("GREL_X_ITEMS"),
        Grelmicro047Warning,
    )

    assert "GREL_X_ITEMS" not in _config._warned_mounted_json


def test_an_unknown_environment_warns_again_after_an_error() -> None:
    """A value that names no tier stays unmarked on an error."""
    from grelmicro import _environment  # noqa: PLC0415
    from grelmicro.errors import UnknownEnvironmentWarning  # noqa: PLC0415

    _twice_raises(
        lambda: _environment._report_unknown_environment("staiging"),
        UnknownEnvironmentWarning,
    )


def test_an_unread_variable_warns_again_after_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A variable `GREL_ENV_LOAD=0` leaves unread stays unmarked on an error."""
    from grelmicro.coordination.lock import Lock  # noqa: PLC0415
    from grelmicro.coordination.memory import MemoryLockAdapter  # noqa: PLC0415
    from grelmicro.errors import EnvLoadOffWarning  # noqa: PLC0415

    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    monkeypatch.setenv("GREL_LOCK_CART_LEASE_DURATION", "42")
    backend = MemoryLockAdapter()

    _twice_raises(lambda: Lock("cart", backend=backend), EnvLoadOffWarning)


async def test_a_job_on_a_shared_store_warns_again_after_an_error() -> None:
    """A job named after its function stays unmarked on an error."""
    from grelmicro.task import Tasks  # noqa: PLC0415
    from tests.task.test_derived_task_name import (  # noqa: PLC0415
        _SharedJobs,
        export,
    )

    job = Tasks().job(backend=_SharedJobs())(export)
    job._backend = _SharedJobs()

    _twice_raises(job._warn_derived_name, Grelmicro047Warning)
