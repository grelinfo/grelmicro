"""Tests for the Grelmicro app container and Component protocol."""

from __future__ import annotations

import asyncio
import inspect
import warnings
from datetime import timedelta
from typing import TYPE_CHECKING, ClassVar, Self

import pytest

from tests._warnings import recorded_warnings

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import TracebackType

    from grelmicro.coordination._protocol import (
        LeaderRecord,
        ReadWriteLockState,
        WriteGrant,
    )

from grelmicro import (
    Component,
    ComponentAlreadyRegisteredError,
    ComponentNotRegisteredError,
    Grelmicro,
    LifecycleOrderError,
    MultipleActiveAppsError,
    NoActiveAppError,
)
from grelmicro._app import resolve_ambient
from grelmicro._component import _needs_constructor_arguments
from grelmicro.cache import Cache
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.coordination import Coordination, Lock
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.errors import OutOfContextError
from grelmicro.health import HealthChecks
from grelmicro.metrics import Metrics
from grelmicro.outbox import Outbox
from grelmicro.outbox.memory import MemoryOutboxAdapter
from grelmicro.providers import Provider
from grelmicro.providers.redis import RedisProvider
from grelmicro.resilience import Bulkhead
from grelmicro.resilience._components import (
    CircuitBreakerComponent,
    RateLimiterComponent,
)
from grelmicro.resilience.circuitbreaker.memory import (
    MemoryCircuitBreakerAdapter,
)
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter

_TWO_COMPONENTS = 2
"""Both non-singleton components of one kind stay registered."""

_BOOM = "boom"
_RAISED = "raised"


class _RecordingComponent:
    """A Component implementation that records its enter/exit lifecycle."""

    kind: ClassVar[str] = "rec"

    def __init__(
        self, *, name: str = "default", log: list[str] | None = None
    ) -> None:
        self.name = name
        self.log: list[str] = log if log is not None else []
        self.entered = 0
        self.exited = 0

    async def __aenter__(self) -> Self:
        self.entered += 1
        self.log.append(f"enter:{self.name}")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        self.exited += 1
        self.log.append(f"exit:{self.name}")
        return None


class _OtherComponent(_RecordingComponent):
    """Different `kind` so it can coexist with `_RecordingComponent` on `micro`."""

    kind: ClassVar[str] = "oth"


class _RaisingComponent(_RecordingComponent):
    """Raises on `__aenter__` so we can test partial-startup cleanup."""

    async def __aenter__(self) -> Self:
        self.log.append(f"enter:{self.name}")
        raise RuntimeError(_BOOM)


class _RecordingLockAdapter:
    """A `LockBackend` that borrows a provider it does not own.

    Only the lifecycle hooks run in these tests. The lock methods are
    stubs present to satisfy the `LockBackend` protocol.
    """

    def __init__(self, provider: _RecordingProvider) -> None:
        self._provider = provider
        self._owns_provider = False
        self._loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> Self:
        self._loop = asyncio.get_running_loop()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def acquire(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        raise NotImplementedError

    async def release(self, *, name: str, token: str) -> bool:
        raise NotImplementedError

    async def locked(self, *, name: str) -> bool:
        raise NotImplementedError

    async def owned(self, *, name: str, token: str) -> bool:
        raise NotImplementedError


class _RecordingElectionAdapter:
    """A `LeaderElectionBackend` that borrows a provider it does not own.

    Only the lifecycle hooks run in these tests. The election methods are
    stubs present to satisfy the `LeaderElectionBackend` protocol.
    """

    def __init__(self, provider: _RecordingProvider) -> None:
        self._provider = provider
        self._owns_provider = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def acquire_or_renew(
        self,
        *,
        name: str,
        token: str,
        duration: timedelta,
        metadata: Mapping[str, str] | None = None,
    ) -> LeaderRecord:
        raise NotImplementedError

    async def release(self, *, name: str, token: str) -> bool:
        raise NotImplementedError

    async def get(self, *, name: str) -> LeaderRecord | None:
        raise NotImplementedError


class _RecordingScheduleAdapter:
    """A `ScheduleBackend` that borrows a provider it does not own.

    Only the lifecycle hooks run in these tests. The schedule methods are
    stubs present to satisfy the `ScheduleBackend` protocol.
    """

    def __init__(self, provider: _RecordingProvider) -> None:
        self._provider = provider
        self._owns_provider = False
        self._loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> Self:
        self._loop = asyncio.get_running_loop()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def claim(self, name: str, due: float) -> bool:
        raise NotImplementedError

    async def last_fired(self, name: str) -> float | None:
        raise NotImplementedError


class _RecordingReadWriteLockAdapter:
    """A `ReadWriteLockBackend` that borrows a provider it does not own.

    Only the lifecycle hooks run in these tests. The read-write lock methods
    are stubs present to satisfy the `ReadWriteLockBackend` protocol.
    """

    def __init__(self, provider: _RecordingProvider) -> None:
        self._provider = provider
        self._owns_provider = False
        self._loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> Self:
        self._loop = asyncio.get_running_loop()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def acquire_read(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        raise NotImplementedError

    async def release_read(self, *, name: str, token: str) -> bool:
        raise NotImplementedError

    async def acquire_write(
        self,
        *,
        name: str,
        token: str,
        duration: timedelta,
        intent: bool = True,
    ) -> WriteGrant | None:
        raise NotImplementedError

    async def release_write(self, *, name: str, token: str) -> bool:
        raise NotImplementedError

    async def cancel_intent(self, *, name: str, token: str) -> bool:
        raise NotImplementedError

    async def downgrade(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        raise NotImplementedError

    async def state(self, *, name: str) -> ReadWriteLockState:
        raise NotImplementedError

    async def owned_read(self, *, name: str, token: str) -> bool:
        raise NotImplementedError

    async def owned_write(self, *, name: str, token: str) -> bool:
        raise NotImplementedError


class _RecordingProvider(Provider):
    """A Provider that records its enter/exit lifecycle for discovery tests.

    `Coordination(provider)` asks for a lock backend, a read-write lock
    backend, an election backend, and a schedule backend, so this Provider
    ships all four. The adapters borrow the same Provider instance, so
    discovery walks every backend and still adopts the Provider exactly once.
    """

    short_name: ClassVar[str] = "rec"

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0

    def lock_backend(self, **kwargs: object) -> _RecordingLockAdapter:  # noqa: ARG002
        return _RecordingLockAdapter(self)

    def readwritelock_backend(
        self,
        **kwargs: object,  # noqa: ARG002
    ) -> _RecordingReadWriteLockAdapter:
        return _RecordingReadWriteLockAdapter(self)

    def leaderelection_backend(
        self,
        **kwargs: object,  # noqa: ARG002
    ) -> _RecordingElectionAdapter:
        return _RecordingElectionAdapter(self)

    def schedule_backend(self, **kwargs: object) -> _RecordingScheduleAdapter:  # noqa: ARG002
        return _RecordingScheduleAdapter(self)

    async def __aenter__(self) -> Self:
        self.entered += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.exited += 1


# --- Component protocol ---


def test_component_protocol_is_runtime_checkable() -> None:
    """A class with kind/name/__aenter__/__aexit__ satisfies the Component protocol."""
    assert isinstance(_RecordingComponent(), Component)


# --- .components introspection ---


def test_components_returns_registered_in_order() -> None:
    """`.components` yields Component instances in registration order."""
    micro = Grelmicro()
    rec = _RecordingComponent(name="default")
    oth = _OtherComponent(name="default")
    micro.use(rec)
    micro.use(oth)
    assert micro.components == (rec, oth)


def test_components_excludes_plain_context_managers() -> None:
    """Plain async context managers are not exposed via `.components`."""

    class _PlainCM:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> bool | None:
            return None

    micro = Grelmicro()
    rec = _RecordingComponent()
    micro.use(rec)
    micro.use(_PlainCM())
    assert micro.components == (rec,)


# --- .use() registration ---


def test_use_attaches_component_on_kind_attr() -> None:
    """`.use()` exposes the component as `micro.<kind>`."""
    micro = Grelmicro()
    pattern = _RecordingComponent()
    micro.use(pattern)
    assert micro.rec is pattern


def test_use_returns_none() -> None:
    """`.use()` returns None (side-effect registration, mirrors FastAPI's include_router)."""
    micro = Grelmicro()
    pattern = _RecordingComponent()
    assert micro.use(pattern) is None


def test_use_same_instance_is_noop() -> None:
    """Re-registering the exact same instance under the same name is a no-op."""
    micro = Grelmicro()
    pattern = _RecordingComponent()
    micro.use(pattern)
    micro.use(pattern)


def test_use_different_instance_same_key_raises() -> None:
    """Two different instances under the same `(kind, name)` raises."""
    micro = Grelmicro()
    micro.use(_RecordingComponent())
    with pytest.raises(ComponentAlreadyRegisteredError):
        micro.use(_RecordingComponent())


def test_use_same_kind_different_name_coexists() -> None:
    """Multiple components of the same kind under different names coexist."""
    micro = Grelmicro()
    primary = _RecordingComponent(name="primary")
    analytics = _RecordingComponent(name="analytics")
    micro.use(primary)
    micro.use(analytics)
    assert micro.get("rec", "primary") is primary
    assert micro.get("rec", "analytics") is analytics


# --- uses= constructor ---


def test_uses_kwarg_registers_components_in_order() -> None:
    """`Grelmicro(uses=[...])` is equivalent to repeated `.use(...)` calls."""
    a = _RecordingComponent(name="a")
    b = _OtherComponent(name="b")
    micro = Grelmicro(uses=[a, b])
    assert micro.get("rec", "a") is a
    assert micro.get("oth", "b") is b


def test_uses_kwarg_accepts_none() -> None:
    """`uses=None` (the default) constructs an empty container."""
    micro = Grelmicro()
    with pytest.raises(
        ComponentNotRegisteredError, match="No components are registered"
    ):
        micro.get("rec")


def test_get_missing_component_error_lists_registered_keys() -> None:
    """The error names every `(kind, name)` pair that is registered."""
    a = _RecordingComponent(name="a")
    b = _OtherComponent(name="b")
    micro = Grelmicro(uses=[a, b])
    with pytest.raises(ComponentNotRegisteredError) as exc:
        micro.get("rec", "missing")
    msg = str(exc.value)
    assert "('rec', 'a')" in msg
    assert "('oth', 'b')" in msg


def test_get_missing_component_error_names_the_fix() -> None:
    """The miss names registering the component, not just what is missing."""
    # Arrange
    micro = Grelmicro(uses=[_RecordingComponent(name="a")])

    # Act / Assert
    with pytest.raises(ComponentNotRegisteredError) as exc:
        micro.get("rec", "missing")

    assert "Register one in Grelmicro(uses=[...])" in str(exc.value)


# --- Lifespan: enter, LIFO teardown ---


async def test_lifespan_enters_and_exits_in_lifo_order() -> None:
    """Components enter in registration order, exit in reverse."""
    log: list[str] = []
    a = _RecordingComponent(name="a", log=log)
    b = _RecordingComponent(name="b", log=log)
    c = _RecordingComponent(name="c", log=log)
    micro = Grelmicro(uses=[a, b, c])
    async with micro:
        assert log == ["enter:a", "enter:b", "enter:c"]
    assert log == [
        "enter:a",
        "enter:b",
        "enter:c",
        "exit:c",
        "exit:b",
        "exit:a",
    ]


async def test_lifespan_partial_startup_failure_unwinds_already_entered() -> (
    None
):
    """A failure in component N rolls back components 0..N-1 in LIFO order."""
    log: list[str] = []
    good = _RecordingComponent(name="good", log=log)
    bad = _RaisingComponent(name="bad", log=log)
    micro = Grelmicro(uses=[good, bad])
    with pytest.raises(RuntimeError, match=_BOOM):
        async with micro:
            pass
    assert log == ["enter:good", "enter:bad", "exit:good"]


async def test_lifespan_can_be_reentered_after_clean_exit() -> None:
    """A `Grelmicro` instance can be opened again after closing cleanly."""
    micro = Grelmicro(uses=[_RecordingComponent()])
    async with micro:
        pass
    async with micro:
        pass


# --- ContextVar ambient lookup ---


async def test_current_micro_returns_active_app_inside_block() -> None:
    """`Grelmicro.current()` returns the active `Grelmicro` inside `async with`."""
    micro = Grelmicro()
    async with micro:
        assert Grelmicro.current() is micro


async def test_current_micro_raises_outside_block() -> None:
    """`Grelmicro.current()` raises `NoActiveAppError` outside any active app."""
    with pytest.raises(NoActiveAppError):
        Grelmicro.current()


async def test_current_micro_error_names_the_fix() -> None:
    """The miss names both ways to bind an app, not just the class."""
    # Act / Assert
    with pytest.raises(NoActiveAppError) as exc:
        Grelmicro.current()

    msg = str(exc.value)
    assert "micro.install(app)" in msg
    assert "async with micro:" in msg


async def test_current_micro_error_names_the_request_scope() -> None:
    """A handler reaching the miss is told it runs in its own task."""
    # Act / Assert
    with pytest.raises(NoActiveAppError) as exc:
        Grelmicro.current()

    assert "handler runs in its own task" in str(exc.value)


async def test_current_micro_is_per_task() -> None:
    """Two concurrent tasks each see their own Grelmicro."""
    # Neither app configures process-global state, so they overlap freely.
    micro_a = Grelmicro()
    micro_b = Grelmicro()
    seen: dict[str, Grelmicro] = {}

    async def run(label: str, micro: Grelmicro) -> None:
        async with micro:
            await asyncio.sleep(0)  # let the other task interleave
            seen[label] = Grelmicro.current()

    await asyncio.gather(run("a", micro_a), run("b", micro_b))
    assert seen["a"] is micro_a
    assert seen["b"] is micro_b


# --- override() ---


async def test_override_swaps_component_for_block() -> None:
    """`micro.override(...)` replaces a component for the duration of the block."""
    log: list[str] = []
    real = _RecordingComponent(name="default", log=log)
    mock = _RecordingComponent(name="default", log=[])
    mock.log = log  # share log
    micro = Grelmicro(uses=[real])
    async with micro:
        async with micro.override(mock):
            assert micro.rec is mock
        assert micro.rec is real
    # mock entered and exited inside the override block
    assert "enter:default" in log


async def test_double_aenter_raises() -> None:
    """Re-entering an already-open `Grelmicro` raises `OutOfContextError`."""
    micro = Grelmicro()
    async with micro:
        with pytest.raises(OutOfContextError):
            await micro.__aenter__()


async def test_aexit_without_aenter_raises() -> None:
    """Calling `__aexit__` on a never-entered `Grelmicro` raises `OutOfContextError`."""
    micro = Grelmicro()
    with pytest.raises(OutOfContextError):
        await micro.__aexit__(None, None, None)


async def test_aexit_without_aenter_error_names_the_fix() -> None:
    """Closing an app that was never opened names how to open it."""
    # Arrange
    micro = Grelmicro()

    # Act / Assert
    with pytest.raises(OutOfContextError) as exc:
        await micro.__aexit__(None, None, None)

    msg = str(exc.value)
    assert "is not open" in msg
    assert "async with micro:" in msg


class _RecordingContext:
    """Bare async context manager (no kind/name) for plain-CM `use()` tests."""

    def __init__(self, *, log: list[str], label: str) -> None:
        self.log = log
        self.label = label
        self.entered = 0
        self.exited = 0

    async def __aenter__(self) -> Self:
        self.entered += 1
        self.log.append(f"enter:{self.label}")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        self.exited += 1
        self.log.append(f"exit:{self.label}")
        return None


def test_use_plain_context_manager_returns_none() -> None:
    """`.use()` on a plain async context manager returns None. Caller keeps the reference."""
    micro = Grelmicro()
    item = _RecordingContext(log=[], label="x")
    assert micro.use(item) is None


async def test_use_lifecycles_plain_context_manager_with_app() -> None:
    """`async with micro:` enters and exits plain async context managers."""
    log: list[str] = []
    item = _RecordingContext(log=log, label="tasks")
    micro = Grelmicro(uses=[item])
    async with micro:
        assert item.entered == 1
        assert item.exited == 0
    assert item.exited == 1


async def test_uses_kwarg_accepts_components_and_plain_managers_in_one_list() -> (
    None
):
    """`uses=[Component(), plain_manager]` mixes both kinds in registration order."""
    log: list[str] = []
    mod = _RecordingComponent(name="default", log=log)
    inc = _RecordingContext(log=log, label="entry_point")
    micro = Grelmicro(uses=[mod, inc])
    async with micro:
        pass
    assert log == [
        "enter:default",
        "enter:entry_point",
        "exit:entry_point",
        "exit:default",
    ]


async def test_use_partial_startup_failure_unwinds() -> None:
    """A failure in one item rolls back already-entered items in LIFO order."""
    log: list[str] = []
    good = _RecordingContext(log=log, label="good")

    class _BadContext:
        async def __aenter__(self) -> Self:
            log.append("enter:bad")
            raise RuntimeError(_BOOM)

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> bool | None:
            return None

    micro = Grelmicro(uses=[good, _BadContext()])
    with pytest.raises(RuntimeError, match=_BOOM):
        async with micro:
            pass
    assert log == ["enter:good", "enter:bad", "exit:good"]


def test_runtime_type_hints_resolve_without_loading_submodules() -> None:
    """`typing.get_type_hints(Grelmicro)` does not raise even with TYPE_CHECKING imports.

    The runtime fallback `Cache = Any` / `Coordination = Any` keeps `coordination` / `cache`
    property annotations resolvable for docs tooling and frameworks that
    introspect annotations.
    """
    from typing import get_type_hints  # noqa: PLC0415

    hints = get_type_hints(Grelmicro)
    # Property names show up via class-level resolution under
    # `from __future__ import annotations` is active. The call must not raise.
    assert isinstance(hints, dict)


async def test_component_aenter_can_resolve_current_micro() -> None:
    """Components consulting `Grelmicro.current()` from `__aenter__` see the active app."""
    seen: list[Grelmicro] = []

    class _CurrentLookupOnEnter:
        kind: ClassVar[str] = "rec"

        def __init__(self) -> None:
            self.name = "default"

        async def __aenter__(self) -> Self:
            seen.append(Grelmicro.current())
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> bool | None:
            return None

    micro = Grelmicro(uses=[_CurrentLookupOnEnter()])
    async with micro:
        pass
    assert seen == [micro]


async def test_plain_manager_aenter_can_resolve_current_micro() -> None:
    """Plain async context managers see the active app from `__aenter__`."""
    seen: list[Grelmicro] = []

    class _CurrentLookupInclude:
        async def __aenter__(self) -> Self:
            seen.append(Grelmicro.current())
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> bool | None:
            return None

    item = _CurrentLookupInclude()
    micro = Grelmicro(uses=[item])
    async with micro:
        pass
    assert seen == [micro]


async def test_component_aexit_can_resolve_current_micro() -> None:
    """Components consulting `Grelmicro.current()` from `__aexit__` see the active app."""
    seen: list[Grelmicro] = []

    class _CurrentLookupComponent:
        kind: ClassVar[str] = "rec"

        def __init__(self) -> None:
            self.name = "default"

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> bool | None:
            seen.append(Grelmicro.current())
            return None

    micro = Grelmicro(uses=[_CurrentLookupComponent()])
    async with micro:
        pass
    assert seen == [micro]


async def test_override_outside_active_context_raises() -> None:
    """`override(...)` outside an active `async with micro:` raises `OutOfContextError`."""
    micro = Grelmicro()
    mock = _RecordingComponent(name="default")
    with pytest.raises(OutOfContextError):
        async with micro.override(mock):
            pass


async def test_override_outside_active_context_error_names_the_fix() -> None:
    """The message names the block `override` scopes to."""
    # Arrange
    micro = Grelmicro()
    mock = _RecordingComponent(name="default")

    # Act / Assert
    with pytest.raises(OutOfContextError) as exc:
        async with micro.override(mock):
            pass  # pragma: no cover

    msg = str(exc.value)
    assert "micro.override()" in msg
    assert "async with micro:" in msg


async def test_unknown_kind_attribute_raises_attribute_error() -> None:
    """`micro.<unknown_kind>` raises a regular `AttributeError`."""
    micro = Grelmicro()
    with pytest.raises(AttributeError, match="no component of kind 'nope'"):
        _ = micro.nope


async def test_override_restores_on_exception() -> None:
    """`override(...)` restores prior registrations even when the block raises."""
    real = _RecordingComponent(name="default")
    mock = _RecordingComponent(name="default")
    micro = Grelmicro(uses=[real])
    async with micro:
        with pytest.raises(RuntimeError, match=_RAISED):
            async with micro.override(mock):
                raise RuntimeError(_RAISED)
        assert micro.rec is real


async def test_override_restores_when_a_component_fails_to_open() -> None:
    """A component that raises on open leaves no override behind."""

    class _FailingComponent(_RecordingComponent):
        async def __aenter__(self) -> Self:
            raise RuntimeError(_RAISED)

    real = _RecordingComponent(name="default")
    micro = Grelmicro(uses=[real])
    async with micro:
        with pytest.raises(RuntimeError, match=_RAISED):
            async with micro.override(_FailingComponent(name="default")):
                pass  # pragma: no cover

        assert micro.rec is real


async def test_override_restores_when_a_later_component_fails_to_open() -> None:
    """A partial override unwinds the components installed before the failure."""

    class _FailingOther(_OtherComponent):
        async def __aenter__(self) -> Self:
            raise RuntimeError(_RAISED)

    real = _RecordingComponent(name="default")
    other = _OtherComponent(name="default")
    installed = _RecordingComponent(name="default")
    micro = Grelmicro(uses=[real, other])
    async with micro:
        with pytest.raises(RuntimeError, match=_RAISED):
            async with micro.override(installed, _FailingOther(name="default")):
                pass  # pragma: no cover

        # The component that opened before the failure is closed again.
        assert installed.entered == 1
        assert installed.exited == 1
        assert micro.rec is real
        assert micro.oth is other


async def test_overlapping_overrides_restore_the_original_component() -> None:
    """Overrides that close out of order still end on the original component."""
    real = _RecordingComponent(name="default")
    first = _RecordingComponent(name="default")
    second = _RecordingComponent(name="default")
    micro = Grelmicro(uses=[real])
    async with micro:
        outer = micro.override(first)
        inner = micro.override(second)
        await outer.__aenter__()
        await inner.__aenter__()

        await outer.__aexit__(None, None, None)
        assert micro.rec is second

        await inner.__aexit__(None, None, None)
        assert micro.rec is real
        assert real in micro.components
        assert first not in micro.components
        assert second not in micro.components


async def test_override_closed_under_a_later_one_is_never_restored() -> None:
    """The first override to close leaves the later one in place."""
    real = _RecordingComponent(name="default")
    first = _RecordingComponent(name="default")
    second = _RecordingComponent(name="default")
    micro = Grelmicro(uses=[real])
    async with micro:
        outer = micro.override(first)
        inner = micro.override(second)
        await outer.__aenter__()
        await inner.__aenter__()

        await inner.__aexit__(None, None, None)
        assert micro.rec is first

        await outer.__aexit__(None, None, None)
        assert micro.rec is real


async def test_a_component_overridden_twice_stays_while_one_override_holds_it() -> (
    None
):
    """The first override to close keeps a component a later one still serves."""
    # Arrange
    real = _RecordingComponent(name="default")
    shared = _RecordingComponent(name="default")
    micro = Grelmicro(uses=[real])
    async with micro:
        outer = micro.override(shared)
        inner = micro.override(shared)
        await outer.__aenter__()
        await inner.__aenter__()

        # Act
        await outer.__aexit__(None, None, None)

        # Assert
        assert micro.rec is shared
        assert shared in micro.components

        await inner.__aexit__(None, None, None)
        assert micro.rec is real
        assert shared not in micro.components


async def test_provider_public_export() -> None:
    """`grelmicro.providers.Provider` is importable as the base class."""
    from grelmicro.providers import Provider  # noqa: PLC0415
    from grelmicro.providers.redis import RedisProvider  # noqa: PLC0415

    assert issubclass(RedisProvider, Provider)


async def test_provider_base_lock_raises_not_implemented() -> None:
    """`Provider.lock_backend()` raises when a subclass does not override it."""
    from grelmicro.providers import Provider  # noqa: PLC0415

    class _BareProvider(Provider):
        short_name = "bare"

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            return None

    bare = _BareProvider()
    with pytest.raises(NotImplementedError, match="no lock adapter"):
        bare.lock_backend()


async def test_provider_base_leader_election_raises_not_implemented() -> None:
    """`Provider.leaderelection_backend()` raises when a subclass does not override it."""
    from grelmicro.providers import Provider  # noqa: PLC0415

    class _BareProvider(Provider):
        short_name = "bare"

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            return None

    bare = _BareProvider()
    with pytest.raises(NotImplementedError, match="no leader election adapter"):
        bare.leaderelection_backend()


async def test_discovers_provider_not_in_uses() -> None:
    """`Coordination(provider)` without the provider in `uses=` adopts and lifecycles it."""
    with recorded_warnings() as caught:
        warnings.simplefilter("always")
        provider = _RecordingProvider()
        micro = Grelmicro(uses=[Coordination(provider)])
        async with micro:
            pass

    assert provider.entered == 1
    assert provider.exited == 1
    assert not any(
        issubclass(w.category, UserWarning) and "listed" in str(w.message)
        for w in caught
    )


async def test_providers_lists_a_borrowed_provider_before_open() -> None:
    """`micro.providers` lists a provider absent from `uses=` before open.

    The list matches the one read after open, in the order the providers open.
    """
    listed = _RecordingProvider()
    borrowed = _RecordingProvider()
    micro = Grelmicro(uses=[listed, Coordination(borrowed)])

    before = micro.providers
    async with micro:
        during = micro.providers

    assert before == (listed, borrowed)
    assert during == before
    assert borrowed.entered == 1


async def test_providers_lists_a_provider_both_listed_and_borrowed_once() -> (
    None
):
    """A provider in `uses=` and borrowed by a component is listed once."""
    provider = _RecordingProvider()
    micro = Grelmicro(
        uses=[
            provider,
            Coordination(provider),
            Coordination(provider, name="b"),
        ]
    )

    assert micro.providers == (provider,)
    async with micro:
        assert micro.providers == (provider,)


async def test_discovers_shared_provider_only_once() -> None:
    """A provider held by several components is lifecycled exactly once."""
    provider = _RecordingProvider()
    micro = Grelmicro(
        uses=[
            Coordination(provider, name="a"),
            Coordination(provider, name="b"),
        ]
    )
    async with micro:
        pass

    assert provider.entered == 1
    assert provider.exited == 1


async def test_discovers_both_providers_of_a_coordination() -> None:
    """A `Coordination` holding two providers adopts both, each lifecycled once."""
    lock_provider = _RecordingProvider()
    election_provider = _RecordingProvider()
    micro = Grelmicro(
        uses=[
            Coordination(lock=lock_provider, leaderelection=election_provider)
        ]
    )
    async with micro:
        pass

    assert lock_provider.entered == 1
    assert lock_provider.exited == 1
    assert election_provider.entered == 1
    assert election_provider.exited == 1


async def test_discovers_the_provider_of_a_schedule_backend() -> None:
    """A `Coordination` holding only a schedule backend adopts its provider."""
    provider = _RecordingProvider()
    micro = Grelmicro(uses=[Coordination(schedule=provider)])
    async with micro:
        pass

    assert provider.entered == 1
    assert provider.exited == 1


async def test_discovers_the_provider_of_a_read_write_lock_backend() -> None:
    """A `Coordination` holding only a read-write lock adopts its provider.

    The read-write lock is the fourth coordination backend, and it borrows a
    Provider the same way the other three do.
    """
    provider = _RecordingProvider()
    micro = Grelmicro(uses=[Coordination(readwritelock=provider)])
    async with micro:
        pass

    assert provider.entered == 1
    assert provider.exited == 1


async def test_a_bare_provider_wires_every_coordination_backend() -> None:
    """`uses=[provider]` reaches the read-write lock like every other backend.

    The shortest wiring registers a default Component per kind, so a pattern
    that works with `Coordination(provider)` works with the provider alone.
    """
    micro = Grelmicro(uses=[_RecordingProvider()])

    coordination = micro.coordination
    assert coordination.lock_backend is not None
    assert coordination.readwritelock_backend is not None
    assert coordination.leaderelection_backend is not None
    assert coordination.schedule_backend is not None


async def test_explicit_provider_takes_precedence_over_discovery() -> None:
    """A provider listed in `uses=` is lifecycled once, not adopted again."""
    provider = _RecordingProvider()
    micro = Grelmicro(uses=[provider, Coordination(provider)])
    async with micro:
        pass

    assert provider.entered == 1
    assert provider.exited == 1


async def test_provider_listed_after_component_is_reordered() -> None:
    """A provider listed after its Component is moved ahead of it, quietly.

    Omitting the provider already worked, so listing it must not be worse.
    """
    from grelmicro.coordination import Coordination  # noqa: PLC0415
    from grelmicro.providers.redis import RedisProvider  # noqa: PLC0415

    with recorded_warnings() as caught:
        warnings.simplefilter("always")
        redis = RedisProvider("redis://localhost:6379/0")
        micro = Grelmicro(uses=[Coordination(redis), redis])
        async with micro:
            pass

    order = [type(item).__name__ for item in micro._items]
    assert order.index("RedisProvider") < order.index("Coordination")
    assert not [w for w in caught if "listed after" in str(w.message)]


async def test_strict_still_reports_a_provider_listed_late() -> None:
    """`strict=True` means the list you wrote is the list that runs."""
    from grelmicro.coordination import Coordination  # noqa: PLC0415
    from grelmicro.providers.redis import RedisProvider  # noqa: PLC0415

    redis = RedisProvider("redis://localhost:6379/0")
    micro = Grelmicro(uses=[Coordination(redis), redis], strict=True)

    with pytest.raises(LifecycleOrderError, match="listed after"):
        async with micro:
            pass


async def test_strict_adopts_provider_missing_from_uses() -> None:
    """`strict=True` adopts a provider absent from `uses=` without erroring."""
    provider = _RecordingProvider()
    micro = Grelmicro(uses=[Coordination(provider)], strict=True)
    async with micro:
        pass

    assert provider.entered == 1
    assert provider.exited == 1


async def test_strict_raises_when_provider_listed_after_component() -> None:
    """`strict=True` turns the ordering warning into an error."""
    from grelmicro.coordination import Coordination  # noqa: PLC0415
    from grelmicro.providers.redis import RedisProvider  # noqa: PLC0415

    redis = RedisProvider("redis://localhost:6379/0")
    micro = Grelmicro(uses=[Coordination(redis), redis], strict=True)
    with pytest.raises(LifecycleOrderError, match="listed after"):
        async with micro:
            pass


async def test_strict_accepts_well_ordered_app() -> None:
    """`strict=True` is a no-op when provider/component order is correct."""
    from grelmicro.coordination import Coordination  # noqa: PLC0415
    from grelmicro.providers.redis import RedisProvider  # noqa: PLC0415

    redis = RedisProvider("redis://localhost:6379/0")
    micro = Grelmicro(uses=[redis, Coordination(redis)], strict=True)
    async with micro:
        pass


# --- single-active-app guard (#266) ---


class _GlobalComponent(_RecordingComponent):
    """Stands in for a process-global component such as Log or Trace."""

    kind: ClassVar[str] = "log"


class _BlockingGlobalComponent(_GlobalComponent):
    """Global component that pauses startup after the app slot is reserved."""

    def __init__(
        self, *, entered: asyncio.Event, release: asyncio.Event
    ) -> None:
        super().__init__()
        self._entered = entered
        self._release = release

    async def __aenter__(self) -> Self:
        self._entered.set()
        await self._release.wait()
        return await super().__aenter__()


async def test_second_global_app_is_blocked() -> None:
    """A second app owning global state, while one is active, is blocked."""
    async with Grelmicro(uses=[_GlobalComponent()]):
        with pytest.raises(MultipleActiveAppsError):
            async with Grelmicro(uses=[_GlobalComponent()]):
                pass


async def test_concurrent_global_app_startup_is_blocked() -> None:
    """A global-state app is reserved before startup reaches its first await."""
    entered = asyncio.Event()
    release = asyncio.Event()
    started = asyncio.Event()
    stop = asyncio.Event()
    micro = Grelmicro(
        uses=[_BlockingGlobalComponent(entered=entered, release=release)]
    )

    async def run_micro() -> None:
        async with micro:
            started.set()
            await stop.wait()

    task = asyncio.create_task(run_micro())
    await entered.wait()
    with pytest.raises(MultipleActiveAppsError):
        await Grelmicro(uses=[_GlobalComponent()]).__aenter__()
    release.set()
    await started.wait()
    stop.set()
    await task


class _SlowClosingGlobalComponent(_GlobalComponent):
    """Global component whose teardown waits for `release`."""

    def __init__(
        self, *, closing: asyncio.Event, release: asyncio.Event
    ) -> None:
        super().__init__()
        self._closing = closing
        self._release = release

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        self._closing.set()
        await self._release.wait()
        return await super().__aexit__(exc_type, exc, tb)


async def test_failed_global_app_startup_holds_the_slot_until_unwound() -> None:
    """A second global app is blocked while a failed startup still tears down."""

    class _FailingOther(_OtherComponent):
        async def __aenter__(self) -> Self:
            raise RuntimeError(_RAISED)

    closing = asyncio.Event()
    release = asyncio.Event()
    failing = Grelmicro(
        uses=[
            _SlowClosingGlobalComponent(closing=closing, release=release),
            _FailingOther(),
        ]
    )
    task = asyncio.create_task(failing.__aenter__())
    await closing.wait()

    with pytest.raises(MultipleActiveAppsError):
        await Grelmicro(uses=[_GlobalComponent()]).__aenter__()

    release.set()
    with pytest.raises(RuntimeError, match=_RAISED):
        await task


async def test_apps_without_global_state_overlap_freely() -> None:
    """Apps that do not configure global state can overlap."""
    async with (
        Grelmicro(uses=[_RecordingComponent()]),
        Grelmicro(uses=[_OtherComponent()]),
    ):
        pass  # no error: neither owns process-global state


async def test_global_app_overlaps_plain_app() -> None:
    """A global-state app overlaps a plain app (only one owns global state)."""
    async with (
        Grelmicro(uses=[_GlobalComponent()]),
        Grelmicro(uses=[_RecordingComponent()]),
    ):
        pass


class _MetricsComponent(_RecordingComponent):
    """Stands in for `Metrics`, which installs the process-global meter."""

    kind: ClassVar[str] = "metrics"


async def test_second_metrics_app_is_blocked() -> None:
    """`Metrics` owns the process-global meter, so a second app is blocked."""
    async with Grelmicro(uses=[_MetricsComponent()]):
        with pytest.raises(MultipleActiveAppsError):
            async with Grelmicro(uses=[_MetricsComponent()]):
                pass


async def test_sequential_global_apps_are_allowed() -> None:
    """Two global-state apps opened one after another are fine."""
    async with Grelmicro(uses=[_GlobalComponent()]):
        pass
    async with Grelmicro(uses=[_GlobalComponent()]):  # first already exited
        pass


async def test_allow_multiple_opts_out_of_guard() -> None:
    """allow_multiple=True lets a second global-state app overlap the first."""
    async with (
        Grelmicro(uses=[_GlobalComponent()]),
        Grelmicro(uses=[_GlobalComponent()], allow_multiple=True),
    ):
        pass


async def test_guard_clears_after_failed_startup() -> None:
    """A partial-startup failure removes the app from the active set."""
    log: list[str] = []
    with pytest.raises(RuntimeError, match=_BOOM):
        async with Grelmicro(uses=[_RaisingComponent(log=log)]):
            pass
    # The failed app released its slot, so a fresh global-state app can open.
    async with (
        Grelmicro(uses=[_GlobalComponent()]),
        Grelmicro(uses=[_RecordingComponent()]),
    ):
        pass


# --- bare-class ergonomics (#263) ---


async def test_uses_accepts_bare_component_class() -> None:
    """A zero-arg Component class in uses= is instantiated for you."""

    class _BareComponent(_RecordingComponent):
        kind: ClassVar[str] = "bare"

    async with Grelmicro(uses=[_BareComponent]) as micro:
        assert isinstance(micro.get("bare", "default"), _BareComponent)


async def test_use_bare_class_needing_args_raises_clear_error() -> None:
    """A class needing constructor arguments gives an actionable error."""

    class _NeedsArgs:
        def __init__(self, required: int) -> None:
            self.required = required

    with pytest.raises(TypeError, match="needs constructor arguments"):
        Grelmicro(uses=[_NeedsArgs])  # ty: ignore[invalid-argument-type]


async def test_use_bare_class_propagates_constructor_type_error() -> None:
    """A `TypeError` from inside a zero-arg `__init__` keeps its own message.

    The arity check reads the signature before calling, so a constructor that
    raises `TypeError` for its own reasons is not misreported as a class that
    needs arguments. The suggested fix for that error does not work here.
    """

    class _Boom:
        def __init__(self) -> None:
            msg = "bad config value"
            raise TypeError(msg)

    with pytest.raises(TypeError, match=r"^bad config value$"):
        Grelmicro(uses=[_Boom])  # ty: ignore[invalid-argument-type]


async def test_use_bare_plain_context_manager_class() -> None:
    """A zero-arg plain async context manager class is instantiated and lifecycled."""
    entered: list[str] = []

    class _PlainCM:
        async def __aenter__(self) -> Self:
            entered.append("in")
            return self

        async def __aexit__(self, *exc: object) -> None:
            entered.append("out")

    async with Grelmicro(uses=[_PlainCM]):
        assert entered == ["in"]
    assert entered == ["in", "out"]


async def test_get_by_component_class() -> None:
    """`micro.get(Cls)` resolves the same component the kind string does."""
    cache = Cache(MemoryCacheAdapter())
    micro = Grelmicro(uses=[cache])

    assert micro.get(Cache) is cache
    assert micro.get(Cache, "default") is cache
    assert micro.get("cache") is cache


async def test_instantiate_if_class_handles_unreadable_signature() -> None:
    """A type whose signature cannot be read falls back to calling it.

    Some C-implemented types raise from `inspect.signature`. Those are
    constructed and left to fail on their own terms rather than being
    reported as needing arguments.
    """

    class Unreadable:
        __signature__ = object()

    with pytest.raises(TypeError):
        inspect.signature(Unreadable)
    assert _needs_constructor_arguments(Unreadable) is False


async def test_fake_swaps_backed_components_onto_memory() -> None:
    """`micro.fake()` replaces every backed component with an in-process one."""
    micro = Grelmicro(uses=[RedisProvider("redis://localhost:6379/0")])

    async with micro:
        assert type(micro.get(Cache).backend).__name__ == "RedisCacheAdapter"
        async with micro.fake():
            assert (
                type(micro.get(Cache).backend).__name__ == "MemoryCacheAdapter"
            )
        assert type(micro.get(Cache).backend).__name__ == "RedisCacheAdapter"


async def test_fake_keeps_component_names() -> None:
    """A named component is faked in its own slot, not the default one."""
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter(), name="sessions")])

    async with micro, micro.fake():
        assert micro.get(Cache, "sessions").name == "sessions"


async def test_fake_leaves_unbacked_components_alone() -> None:
    """`Log`, `Trace`, `Metrics`, and `HealthChecks` have no backend to fake."""
    health = HealthChecks()
    micro = Grelmicro(uses=[health, Cache(MemoryCacheAdapter())])

    async with micro, micro.fake():
        assert micro.get(HealthChecks) is health


async def test_fake_supports_a_real_lock() -> None:
    """The faked components are real primitives, not stubs."""
    micro = Grelmicro(uses=[RedisProvider("redis://localhost:6379/0")])

    async with micro, micro.fake():
        lock = Lock("cart")
        async with lock:
            assert await lock.locked()


async def test_typed_properties_resolve_every_first_party_kind() -> None:
    """Each first-party kind has a property, so lookup keeps its type."""
    health = HealthChecks()
    metrics = Metrics()
    outbox = Outbox(MemoryOutboxAdapter())
    limiter = RateLimiterComponent(MemoryRateLimiterAdapter())
    breaker = CircuitBreakerComponent(MemoryCircuitBreakerAdapter())
    micro = Grelmicro(uses=[health, metrics, outbox, limiter, breaker])

    assert micro.health is health
    assert micro.metrics is metrics
    assert micro.outbox is outbox
    assert micro.ratelimiter is limiter
    assert micro.circuitbreaker is breaker


async def test_singleton_blocks_a_later_non_singleton_of_the_same_kind() -> (
    None
):
    """Either side declaring the kind a singleton is enough to refuse.

    Checking only the incoming component let a plain component register
    after a singleton, which is the case the guard exists for.
    """

    class _Singleton(_RecordingComponent):
        kind: ClassVar[str] = "global-state"
        singleton: ClassVar[bool] = True

    class _Plain(_RecordingComponent):
        kind: ClassVar[str] = "global-state"

    with pytest.raises(ComponentAlreadyRegisteredError, match="singleton"):
        Grelmicro(uses=[_Singleton(name="a"), _Plain(name="b")])

    with pytest.raises(ComponentAlreadyRegisteredError, match="singleton"):
        Grelmicro(uses=[_Plain(name="a"), _Singleton(name="b")])


async def test_two_non_singletons_of_one_kind_still_coexist() -> None:
    """The guard must not catch ordinary multi-instance components."""

    class _Plain(_RecordingComponent):
        kind: ClassVar[str] = "multi"

    micro = Grelmicro(uses=[_Plain(name="a"), _Plain(name="b")])

    assert len(micro.components) == _TWO_COMPONENTS


async def test_resolve_ambient_matches_get() -> None:
    """The pattern hot path resolves exactly what `micro.get` resolves.

    `resolve_ambient` is a faster copy of the lookup in `Grelmicro.get`, so
    the two must agree: on the registered component, on a bulkhead override,
    and on a miss.
    """
    default = MemoryLockAdapter()
    dedicated = MemoryLockAdapter()
    micro = Grelmicro(
        uses=[
            Coordination(lock=default),
            Cache(MemoryCacheAdapter()),
        ]
    )
    bulkhead = Bulkhead("checkout", uses=[Coordination(lock=dedicated)])
    key = ("coordination", "default")
    other = ("cache", "default")

    async with micro:
        assert resolve_ambient(key) is micro.get(*key)

        async with bulkhead:
            assert resolve_ambient(key) is micro.get(*key)
            assert resolve_ambient(key).lock_backend is dedicated
            # A key the scope leaves alone falls through to the app.
            assert resolve_ambient(other) is micro.get(*other)

        assert resolve_ambient(key) is micro.get(*key)

        with pytest.raises(LookupError):
            resolve_ambient(("coordination", "analytics"))
        with pytest.raises(ComponentNotRegisteredError):
            micro.get("coordination", "analytics")

    with pytest.raises(LookupError):
        resolve_ambient(key)
    with pytest.raises(NoActiveAppError):
        Grelmicro.current()


# --- named components resolve ambiently (#752) ---


async def test_ambient_falls_back_to_the_sole_named_component() -> None:
    """A pattern resolves the only component of its kind, whatever its name.

    `micro.<kind>` already prefers `"default"` then falls back to the sole
    entry. A pattern asking ambiently must resolve the same way, otherwise
    naming a component breaks every pattern in the app.
    """
    backend = MemoryLockAdapter()
    micro = Grelmicro(uses=[Coordination(lock=backend, name="jobs")])

    async with micro:
        assert Lock("cart").backend is backend
        assert micro.get("coordination").lock_backend is backend


async def test_ambient_explicit_name_still_raises() -> None:
    """Naming a backend that is not registered stays a loud failure."""
    micro = Grelmicro(
        uses=[Coordination(lock=MemoryLockAdapter(), name="jobs")]
    )

    async with micro:
        with pytest.raises(OutOfContextError, match="resolved no backend"):
            _ = Lock("cart", backend="analytics").backend


async def test_ambient_two_components_without_default_raises() -> None:
    """Two components of one kind and no default keeps the miss loud."""
    micro = Grelmicro(
        uses=[
            Coordination(lock=MemoryLockAdapter(), name="jobs"),
            Coordination(lock=MemoryLockAdapter(), name="analytics"),
        ]
    )

    async with micro:
        with pytest.raises(OutOfContextError, match="resolved no backend"):
            _ = Lock("cart").backend


async def test_ambient_fallback_honours_a_bulkhead() -> None:
    """A bulkhead over the sole component answers the fallback too.

    A kind the bulkhead leaves alone still falls back to the app's entry.
    """
    dedicated = MemoryLockAdapter()
    cache = Cache(MemoryCacheAdapter(), name="sessions")
    micro = Grelmicro(
        uses=[Coordination(lock=MemoryLockAdapter(), name="jobs"), cache]
    )
    bulkhead = Bulkhead(
        "checkout", uses=[Coordination(lock=dedicated, name="jobs")]
    )

    async with micro, bulkhead:
        assert Lock("cart").backend is dedicated
        assert micro.get("coordination").lock_backend is dedicated
        assert micro.get(Cache) is cache
        assert resolve_ambient(("cache", "default")) is cache


async def test_ambient_fallback_prefers_the_bulkhead_sole_component() -> None:
    """A bulkhead holding the kind under another name decides the fallback."""
    scoped = MemoryLockAdapter()
    micro = Grelmicro(
        uses=[Coordination(lock=MemoryLockAdapter(), name="jobs")]
    )
    bulkhead = Bulkhead(
        "checkout", uses=[Coordination(lock=scoped, name="isolated")]
    )

    async with micro, bulkhead:
        assert Lock("cart").backend is scoped
        assert micro.get("coordination").lock_backend is scoped


async def test_ambient_fallback_takes_the_bulkhead_when_the_app_has_none() -> (
    None
):
    """With no component of the kind in the app, the bulkhead's sole one serves."""
    scoped = MemoryLockAdapter()
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    bulkhead = Bulkhead(
        "checkout", uses=[Coordination(lock=scoped, name="isolated")]
    )

    async with micro, bulkhead:
        assert Lock("cart").backend is scoped


async def test_ambient_fallback_misses_on_two_bulkhead_components() -> None:
    """Two components of the kind in the bulkhead and no default stay a miss."""
    micro = Grelmicro(
        uses=[Coordination(lock=MemoryLockAdapter(), name="jobs")]
    )
    bulkhead = Bulkhead(
        "checkout",
        uses=[
            Coordination(lock=MemoryLockAdapter(), name="left"),
            Coordination(lock=MemoryLockAdapter(), name="right"),
        ],
    )

    async with micro, bulkhead:
        with pytest.raises(OutOfContextError, match="resolved no backend"):
            _ = Lock("cart").backend
        with pytest.raises(ComponentNotRegisteredError):
            micro.get("coordination")


async def test_ambient_fallback_follows_registration_changes() -> None:
    """The fallback goes when a second component or a default arrives."""
    jobs = MemoryLockAdapter()
    default = MemoryLockAdapter()
    micro = Grelmicro(uses=[Coordination(lock=jobs, name="jobs")])

    async with micro:
        assert Lock("cart").backend is jobs
        async with micro.override(Coordination(lock=default)):
            assert Lock("cart").backend is default
            assert micro.coordination.lock_backend is default
        assert Lock("cart").backend is jobs

    micro.use(Coordination(lock=MemoryLockAdapter(), name="analytics"))
    async with micro:
        with pytest.raises(OutOfContextError, match="resolved no backend"):
            _ = Lock("cart").backend
        with pytest.raises(AttributeError, match="none named 'default'"):
            _ = micro.coordination


async def test_ambient_fallback_lets_the_innermost_bulkhead_decide() -> None:
    """Nested bulkheads: the innermost one holding the kind serves."""
    outer_lock = MemoryLockAdapter()
    inner_lock = MemoryLockAdapter()
    micro = Grelmicro(
        uses=[Coordination(lock=MemoryLockAdapter(), name="jobs")]
    )
    outer = Bulkhead("outer", uses=[Coordination(lock=outer_lock, name="a")])
    inner = Bulkhead("inner", uses=[Coordination(lock=inner_lock, name="b")])

    async with micro, outer:
        async with inner:
            assert Lock("cart").backend is inner_lock
            assert micro.get("coordination").lock_backend is inner_lock
            assert micro.get("coordination", "a").lock_backend is outer_lock
        assert Lock("cart").backend is outer_lock


async def test_exact_default_in_the_app_wins_over_a_bulkhead_fallback() -> None:
    """An app `default` is an exact match, so it beats a bulkhead's sole one."""
    default = MemoryLockAdapter()
    micro = Grelmicro(uses=[Coordination(lock=default)])
    bulkhead = Bulkhead(
        "checkout",
        uses=[Coordination(lock=MemoryLockAdapter(), name="isolated")],
    )

    async with micro, bulkhead:
        assert Lock("cart").backend is default
        assert micro.get("coordination").lock_backend is default


async def test_exact_default_in_an_outer_bulkhead_wins_over_the_inner() -> None:
    """An exact name wins wherever it is, before any fallback."""
    default = MemoryLockAdapter()
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    outer = Bulkhead("outer", uses=[Coordination(lock=default)])
    inner = Bulkhead(
        "inner", uses=[Coordination(lock=MemoryLockAdapter(), name="b")]
    )

    async with micro, outer, inner:
        assert Lock("cart").backend is default
        with pytest.raises(ComponentNotRegisteredError):
            micro.get("coordination", "missing")


async def test_ambient_fallback_resolves_the_faked_sole_component() -> None:
    """An app faked before open serves the fake of its sole named component."""
    backend = MemoryLockAdapter()
    micro = Grelmicro(uses=[Coordination(lock=backend, name="jobs")])

    with micro.fake():
        async with micro:
            faked = micro.get("coordination")
            assert faked.name == "jobs"
            assert faked.lock_backend is not backend
            assert Lock("cart").backend is faked.lock_backend

    async with micro:
        assert Lock("cart").backend is backend
