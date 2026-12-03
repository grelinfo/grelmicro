"""Tests for the process-global metrics hub."""

from __future__ import annotations

import pytest

from grelmicro.metrics import _emit, _hub
from grelmicro.metrics._component import Metrics


def test_deactivate_ignores_other_component() -> None:
    """Deactivating a non-active component leaves the active one in place."""
    active = Metrics()
    other = Metrics()
    _hub.activate(active)
    try:
        _hub.deactivate(other)
        assert _hub.active() is active
    finally:
        _hub.deactivate(active)
    assert _hub.active() is None


def test_get_instrument_caches() -> None:
    """`get_instrument` invokes the factory once and caches the result."""
    active = Metrics()
    _hub.activate(active)
    calls = []

    def factory() -> object:
        sentinel = object()
        calls.append(sentinel)
        return sentinel

    try:
        first = _hub.get_instrument("x", factory)
        second = _hub.get_instrument("x", factory)
        assert first is second
        assert len(calls) == 1
    finally:
        _hub.deactivate(active)


async def test_an_emit_racing_the_shutdown_does_not_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An emit that read the component just before it exited is dropped."""
    component = Metrics(exporter="none")
    async with component:
        pass
    monkeypatch.setattr(_hub, "active", lambda: component)

    _emit.record_duration("late.duration", 0.1)
    _emit.incr("late.calls")
    _emit.add_up_down("late.active", 1)
    _emit.observe("late.gauge", 1.0)

    assert _hub._instruments == {}


def test_a_factory_error_under_an_active_component_is_raised() -> None:
    """A factory that fails while a component is active still raises."""
    active = Metrics()
    _hub.activate(active)

    def factory() -> object:
        msg = "broken factory"
        raise RuntimeError(msg)

    try:
        with pytest.raises(RuntimeError, match="broken factory"):
            _hub.get_instrument("x", factory)
    finally:
        _hub.deactivate(active)
