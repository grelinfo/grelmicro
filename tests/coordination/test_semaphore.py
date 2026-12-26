"""Test Semaphore."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
from types import TracebackType
from typing import Self

import pytest

from grelmicro import Grelmicro
from grelmicro._config import reconfigure_all
from grelmicro.coordination import (
    Coordination,
    LockAcquireError,
    LockExtendError,
    LockLockedCheckError,
    LockNotOwnedError,
    LockOwnedCheckError,
    LockReentrantError,
    LockReleaseError,
    Semaphore,
    SemaphoreConfig,
    SemaphorePermit,
)
from grelmicro.coordination.errors import CoordinationBackendError
from grelmicro.coordination.kubernetes import KubernetesLockAdapter
from grelmicro.coordination.memory import (
    MemoryLockAdapter,
    MemorySemaphoreAdapter,
)
from grelmicro.errors import (
    LockTimeoutError,
    OutOfContextError,
    SettingsValidationError,
    WouldBlockError,
)
from grelmicro.providers.memory import MemoryProvider

pytestmark = [pytest.mark.timeout(10, func_only=True)]

LIMIT = 3
"""The limit the shared fixture runs with."""

SHORT = timedelta(milliseconds=150)
"""A lease short enough to watch run out."""

WORKERS = 12
"""Tasks that contend for the permits."""


@pytest.fixture
async def backend() -> AsyncGenerator[MemorySemaphoreAdapter]:
    """In-process backend for the primitive under test."""
    async with MemorySemaphoreAdapter() as backend:
        yield backend


@pytest.fixture
def semaphore(backend: MemorySemaphoreAdapter) -> Semaphore:
    """Semaphore bound to the in-process backend."""
    return Semaphore(
        "exports",
        limit=LIMIT,
        backend=backend,
        lease_duration=5,
        retry_interval=0.001,
    )


def _short(backend: MemorySemaphoreAdapter, limit: int = 1) -> Semaphore:
    """Return a semaphore whose permits run out after `SHORT`."""
    return Semaphore(
        "exports",
        limit=limit,
        backend=backend,
        lease_duration=SHORT,
        retry_interval=0.001,
    )


class _FailingBackend(MemorySemaphoreAdapter):
    """A backend whose calls raise once `failing` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.failing = False
        self.released: list[str] = []

    def _fail(self) -> None:
        if self.failing:
            raise RuntimeError("store down")  # noqa: EM101, TRY003

    async def acquire_permit(
        self, *, name: str, token: str, limit: int, duration: timedelta
    ) -> bool:
        self._fail()
        return await super().acquire_permit(
            name=name, token=token, limit=limit, duration=duration
        )

    async def renew_permit(
        self, *, name: str, token: str, duration: timedelta
    ) -> bool:
        self._fail()
        return await super().renew_permit(
            name=name, token=token, duration=duration
        )

    async def release_permit(self, *, name: str, token: str) -> bool:
        self.released.append(token)
        self._fail()
        return await super().release_permit(name=name, token=token)

    async def permits_held(self, *, name: str) -> int:
        self._fail()
        return await super().permits_held(name=name)

    async def owns_permit(self, *, name: str, token: str) -> bool:
        self._fail()
        return await super().owns_permit(name=name, token=token)


class _NotABackend:
    """An object with none of the semaphore backend methods."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None


async def test_never_more_than_limit_holders(semaphore: Semaphore) -> None:
    """Contending tasks never hold more than `limit` permits at once."""
    # Arrange
    inside = 0
    peak = 0

    async def work() -> None:
        nonlocal inside, peak
        async with semaphore:
            inside += 1
            peak = max(peak, inside)
            await asyncio.sleep(0.005)
            inside -= 1

    # Act
    await asyncio.gather(*(work() for _ in range(WORKERS)))

    # Assert
    assert peak == LIMIT
    assert await semaphore.holders() == 0


async def test_acquire_returns_the_permit(semaphore: Semaphore) -> None:
    """A permit names the semaphore and the limit it was granted under."""
    # Act
    async with semaphore as permit:
        # Assert
        assert isinstance(permit, SemaphorePermit)
        assert permit.name == "exports"
        assert permit.limit == LIMIT
        assert await semaphore.owned()
        assert await semaphore.holders() == 1
    assert not await semaphore.owned()


async def test_each_acquisition_has_its_own_token(
    backend: MemorySemaphoreAdapter,
) -> None:
    """Two semaphores of one name in one task take two permits."""
    # Arrange
    first = Semaphore("exports", limit=2, backend=backend, worker="web-1")
    second = Semaphore("exports", limit=2, backend=backend, worker="web-1")

    # Act
    async with first as one, second as two:
        # Assert
        assert one.token != two.token
        assert await first.holders() == 2  # noqa: PLR2004


async def test_nested_acquire_is_refused(semaphore: Semaphore) -> None:
    """A task holds at most one permit of a semaphore."""
    async with semaphore:
        with pytest.raises(LockReentrantError):
            await semaphore.acquire()
        with pytest.raises(LockReentrantError):
            await semaphore.acquire_nowait()


async def test_acquire_nowait_refuses_when_full(
    backend: MemorySemaphoreAdapter,
) -> None:
    """`acquire_nowait` raises `WouldBlockError` when every permit is held."""
    # Arrange
    semaphore = Semaphore("exports", limit=1, backend=backend)
    holding = asyncio.Event()
    done = asyncio.Event()

    async def hold() -> None:
        async with semaphore:
            holding.set()
            await done.wait()

    task = asyncio.create_task(hold())
    await holding.wait()

    # Act / Assert
    with pytest.raises(WouldBlockError, match="limit=1"):
        await semaphore.acquire_nowait()
    done.set()
    await task
    permit = await semaphore.acquire_nowait()
    assert permit.limit == 1
    await semaphore.release()


async def test_acquire_times_out(backend: MemorySemaphoreAdapter) -> None:
    """A wait bounded by `timeout` raises `LockTimeoutError`."""
    # Arrange
    semaphore = Semaphore(
        "exports", limit=1, backend=backend, retry_interval=0.01
    )
    holding = asyncio.Event()
    done = asyncio.Event()

    async def hold() -> None:
        async with semaphore:
            holding.set()
            await done.wait()

    task = asyncio.create_task(hold())
    await holding.wait()

    # Act / Assert
    with pytest.raises(LockTimeoutError):
        await semaphore.acquire(timeout=0.05)
    with pytest.raises(LockTimeoutError):
        async with semaphore.hold(timeout=0.05):
            pytest.fail("the body must not run")  # pragma: no cover
    done.set()
    await task


async def test_hold_waits_and_releases(semaphore: Semaphore) -> None:
    """`hold(timeout=...)` takes a permit for the body and gives it back."""
    async with semaphore.hold(timeout=1) as permit:
        assert permit.limit == LIMIT
        assert await semaphore.holders() == 1
    assert await semaphore.holders() == 0


async def test_a_dead_holder_frees_its_permit(
    backend: MemorySemaphoreAdapter,
) -> None:
    """A permit nobody releases comes back once its lease ends."""
    # Arrange
    semaphore = _short(backend)
    await asyncio.create_task(semaphore.acquire())

    # Act
    permit = await semaphore.acquire(timeout=1)

    # Assert
    assert permit.limit == 1
    await semaphore.release()


async def test_extend_renews_the_permit(
    backend: MemorySemaphoreAdapter,
) -> None:
    """An extended permit outlives its first lease."""
    # Arrange
    semaphore = _short(backend)
    held = await semaphore.acquire()

    # Act
    await asyncio.sleep(SHORT.total_seconds() / 2)
    extended = await semaphore.extend()
    await asyncio.sleep(SHORT.total_seconds() / 2 + 0.05)

    # Assert
    assert extended == held
    assert await semaphore.owned()
    await semaphore.release()


async def test_extend_without_holding(semaphore: Semaphore) -> None:
    """Extending with no permit raises `LockNotOwnedError`."""
    with pytest.raises(LockNotOwnedError):
        await semaphore.extend()


async def test_a_holder_learns_it_lost_its_permit(
    backend: MemorySemaphoreAdapter,
) -> None:
    """Extending or releasing an expired permit raises, even with room."""
    # Arrange
    semaphore = _short(backend, limit=LIMIT)
    await semaphore.acquire()
    await asyncio.sleep(SHORT.total_seconds() + 0.05)

    # Act / Assert
    with pytest.raises(LockNotOwnedError):
        await semaphore.extend()
    assert not await semaphore.owned()
    with pytest.raises(LockNotOwnedError):
        await semaphore.release()
    with pytest.raises(LockNotOwnedError):
        await semaphore.release()


async def test_a_late_release_keeps_the_new_holder(
    backend: MemorySemaphoreAdapter,
) -> None:
    """A release after the lease ran out never frees another holder."""
    # Arrange
    semaphore = _short(backend)
    other = Semaphore("exports", limit=1, backend=backend)
    await semaphore.acquire()
    await asyncio.sleep(SHORT.total_seconds() + 0.05)
    newcomer = asyncio.Event()
    done = asyncio.Event()

    async def take() -> None:
        async with other:
            newcomer.set()
            await done.wait()

    task = asyncio.create_task(take())
    await newcomer.wait()

    # Act
    with pytest.raises(LockNotOwnedError):
        await semaphore.release()

    # Assert
    assert await other.holders() == 1
    done.set()
    await task


async def test_release_without_holding(semaphore: Semaphore) -> None:
    """Releasing with no permit raises `LockNotOwnedError`."""
    with pytest.raises(LockNotOwnedError):
        await semaphore.release()


async def test_auto_extend_keeps_the_permit(
    backend: MemorySemaphoreAdapter,
) -> None:
    """`hold(auto_extend=True)` keeps a permit through a body past the lease."""
    # Arrange
    semaphore = _short(backend)

    # Act
    async with semaphore.hold(timeout=1, auto_extend=True):
        await asyncio.sleep(SHORT.total_seconds() * 3)
        owned = await semaphore.owned()

    # Assert
    assert owned
    assert await semaphore.holders() == 0


async def test_auto_extend_cancels_a_body_that_lost_its_permit(
    backend: MemorySemaphoreAdapter, caplog: pytest.LogCaptureFixture
) -> None:
    """A permit lost under `auto_extend` cancels the body and raises on exit."""
    # Arrange
    semaphore = _short(backend)

    # Act / Assert
    with pytest.raises(LockNotOwnedError):  # noqa: PT012
        async with semaphore.hold(timeout=1, auto_extend=True) as permit:
            await backend.release_permit(
                name="semaphore:exports", token=permit.token
            )
            await asyncio.sleep(SHORT.total_seconds() * 3)
            pytest.fail("the body must be cancelled")  # pragma: no cover
    assert "lost its permit" in caplog.text
    assert await semaphore.holders() == 0
    assert not await semaphore.owned()


async def test_auto_extend_retries_then_gives_up(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Renewals the backend fails are retried, then the permit counts as lost."""
    # Arrange
    backend = _FailingBackend()
    semaphore = Semaphore(
        "exports",
        limit=1,
        backend=backend,
        lease_duration=timedelta(seconds=0.3),
    )

    # Act / Assert
    with pytest.raises(LockNotOwnedError):  # noqa: PT012
        async with semaphore.hold(timeout=1, auto_extend=True):
            backend.failing = True
            await asyncio.sleep(1)
            pytest.fail("the body must be cancelled")  # pragma: no cover
    assert "could not renew its permit in time" in caplog.text
    backend.failing = False
    assert not await semaphore.owned()


async def test_auto_extend_recovers_from_one_failed_renewal() -> None:
    """A renewal that fails once is retried and the permit is kept."""
    # Arrange
    backend = _FailingBackend()
    semaphore = Semaphore(
        "exports",
        limit=1,
        backend=backend,
        lease_duration=timedelta(seconds=0.6),
    )

    # Act
    async with semaphore.hold(timeout=1, auto_extend=True):
        backend.failing = True
        await asyncio.sleep(0.25)
        backend.failing = False
        await asyncio.sleep(0.6)
        owned = await semaphore.owned()

    # Assert
    assert owned


async def test_backend_errors_are_wrapped() -> None:
    """A backend that raises surfaces as the matching lock error."""
    # Arrange
    backend = _FailingBackend()
    semaphore = Semaphore("exports", limit=1, backend=backend)
    await semaphore.acquire()
    backend.failing = True

    # Act / Assert
    with pytest.raises(LockExtendError):
        await semaphore.extend()
    with pytest.raises(LockOwnedCheckError):
        await semaphore.owned()
    with pytest.raises(LockLockedCheckError):
        await semaphore.holders()
    with pytest.raises(LockReleaseError):
        await semaphore.release()
    backend.failing = False
    await semaphore.release()


async def test_a_failed_acquire_gives_back_what_it_may_have_taken() -> None:
    """An acquire the backend fails releases its token before it raises."""
    # Arrange
    backend = _FailingBackend()
    backend.failing = True
    semaphore = Semaphore("exports", limit=1, backend=backend)

    # Act
    with pytest.raises(LockAcquireError, match="exports"):
        await semaphore.acquire()

    # Assert
    assert len(backend.released) == 1
    backend.failing = False
    assert await semaphore.holders() == 0


async def test_a_cancelled_acquire_gives_back_what_it_may_have_taken() -> None:
    """An acquire cancelled mid-call releases the permit it may hold."""
    # Arrange
    gate = asyncio.Event()

    class _Slow(MemorySemaphoreAdapter):
        async def acquire_permit(
            self, *, name: str, token: str, limit: int, duration: timedelta
        ) -> bool:
            granted = await super().acquire_permit(
                name=name, token=token, limit=limit, duration=duration
            )
            gate.set()
            await asyncio.sleep(10)
            return granted  # pragma: no cover

    slow = _Slow()
    semaphore = Semaphore("exports", limit=1, backend=slow)
    task = asyncio.create_task(semaphore.acquire())
    await gate.wait()

    # Act
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Assert
    assert await slow.permits_held(name="semaphore:exports") == 0


async def test_a_release_that_outran_the_lease_forgets_the_permit() -> None:
    """A release given up on after one lease stops counting the holder."""

    # Arrange
    class _Hung(MemorySemaphoreAdapter):
        async def release_permit(self, *, name: str, token: str) -> bool:
            del name, token
            await asyncio.sleep(10)
            return True  # pragma: no cover

    semaphore = Semaphore(
        "exports", limit=1, backend=_Hung(), lease_duration=SHORT
    )
    await semaphore.acquire()

    # Act
    with pytest.raises(LockReleaseError):
        await semaphore.release()

    # Assert
    with pytest.raises(LockNotOwnedError):
        await semaphore.release()


async def test_a_kubernetes_backend_is_refused() -> None:
    """A Kubernetes Lease holds one holder, so it is refused with the fix."""
    adapter = KubernetesLockAdapter.__new__(KubernetesLockAdapter)

    with pytest.raises(CoordinationBackendError, match="a Lease holds one"):
        Semaphore("exports", limit=2, backend=adapter)  # ty: ignore[invalid-argument-type]
    with pytest.raises(CoordinationBackendError, match="a Lease holds one"):
        _ = Coordination(lock=adapter).semaphore_backend


async def test_another_backend_kind_is_refused() -> None:
    """A backend of another kind is refused before anything runs."""
    with pytest.raises(CoordinationBackendError, match="MemoryLockAdapter"):
        Semaphore("exports", limit=2, backend=MemoryLockAdapter())  # ty: ignore[invalid-argument-type]
    with pytest.raises(CoordinationBackendError, match="_NotABackend"):
        Semaphore("exports", limit=2, backend=_NotABackend())  # ty: ignore[invalid-argument-type]


async def test_component_without_a_backend() -> None:
    """A component with no semaphore backend says how to wire one."""
    with pytest.raises(CoordinationBackendError, match="semaphore="):
        _ = Coordination().semaphore_backend


async def test_backend_resolves_from_the_app(
    backend: MemorySemaphoreAdapter,
) -> None:
    """A semaphore with no backend resolves through the active app."""
    micro = Grelmicro(uses=[Coordination(semaphore=backend)])
    semaphore = Semaphore("exports", limit=2)

    async with micro, semaphore as permit:
        assert permit.limit == 2  # noqa: PLR2004


async def test_backend_resolves_by_name(
    backend: MemorySemaphoreAdapter,
) -> None:
    """A registered backend name resolves through the active app."""
    micro = Grelmicro(uses=[Coordination(semaphore=backend, name="jobs")])
    semaphore = Semaphore("exports", limit=2, backend="jobs")

    async with micro, semaphore:
        assert await backend.permits_held(name="semaphore:exports") == 1


async def test_backend_without_an_app() -> None:
    """A semaphore with nothing wired says what to do about it."""
    semaphore = Semaphore("exports", limit=2)

    with pytest.raises(OutOfContextError, match="Register a Coordination"):
        await semaphore.acquire_nowait()


async def test_a_provider_wires_the_semaphore() -> None:
    """`Coordination(provider)` builds and opens the semaphore backend."""
    provider = MemoryProvider()
    micro = Grelmicro(uses=[provider, Coordination(provider)])

    async with micro:
        semaphore = micro.coordination.semaphore("exports", limit=2)
        async with semaphore:
            assert await semaphore.holders() == 1
    assert semaphore.backend is provider.semaphore_backend()


async def test_component_builds_the_semaphore(
    backend: MemorySemaphoreAdapter,
) -> None:
    """The component hands back a semaphore bound to its backend."""
    component = Coordination(semaphore=backend)

    semaphore = component.semaphore("exports", limit=2)

    assert semaphore.backend is backend
    assert semaphore.limit == 2  # noqa: PLR2004


async def test_from_config(backend: MemorySemaphoreAdapter) -> None:
    """The declarative path skips the environment."""
    semaphore = Semaphore.from_config(
        "exports", SemaphoreConfig(limit=2, worker="web-1"), backend=backend
    )

    async with semaphore as permit:
        assert permit.token.startswith("web-1:")


def test_the_limit_is_required() -> None:
    """A semaphore without a limit, here or in the environment, is refused."""
    with pytest.raises(SettingsValidationError, match="limit"):
        Semaphore("exports", env_load=False)


@pytest.mark.parametrize("limit", [0, -1])
def test_the_limit_must_be_positive(limit: int) -> None:
    """A limit below one is refused."""
    with pytest.raises(SettingsValidationError, match="limit"):
        Semaphore("exports", limit=limit, env_load=False)


def test_the_limit_resolves_from_the_environment(
    backend: MemorySemaphoreAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`GREL_SEMAPHORE_{NAME}_LIMIT` sets the limit."""
    monkeypatch.setenv("GREL_ENV_LOAD", "1")
    monkeypatch.setenv("GREL_SEMAPHORE_EXPORTS_LIMIT", "7")

    semaphore = Semaphore("exports", backend=backend)

    assert semaphore.limit == 7  # noqa: PLR2004


def test_an_invalid_name_is_refused(backend: MemorySemaphoreAdapter) -> None:
    """A name that would make an ugly key is refused, as for a lock."""
    with pytest.raises(SettingsValidationError, match="Invalid lock name"):
        Semaphore("two words", limit=1, backend=backend)


# A source key still replaces a keyword argument until 0.47.0, and warns.
@pytest.mark.filterwarnings("ignore::grelmicro.errors.Grelmicro047Warning")
async def test_a_reload_changes_the_limit(
    backend: MemorySemaphoreAdapter,
) -> None:
    """A reload keyed on the semaphore's prefix sets the next limit."""
    # Arrange
    semaphore = Semaphore("exports", limit=1, backend=backend)
    async with semaphore:
        # Act
        await reconfigure_all({"GREL_SEMAPHORE_EXPORTS_LIMIT": "2"})
        second = await asyncio.create_task(_take_and_give_back(semaphore))

    # Assert
    assert semaphore.limit == 2  # noqa: PLR2004
    assert second.limit == 2  # noqa: PLR2004


async def _take_and_give_back(semaphore: Semaphore) -> SemaphorePermit:
    """Take a permit without waiting, release it, and return it."""
    permit = await semaphore.acquire_nowait()
    await semaphore.release()
    return permit


async def test_reconfigure_keeps_the_worker(
    backend: MemorySemaphoreAdapter,
) -> None:
    """The worker identity cannot change under a held permit."""
    semaphore = Semaphore("exports", limit=1, backend=backend, worker="w-1")

    await semaphore.reconfigure(
        semaphore.config.model_copy(update={"limit": 4})
    )
    assert semaphore.limit == 4  # noqa: PLR2004

    with pytest.raises(SettingsValidationError, match="worker is immutable"):
        await semaphore.reconfigure(
            semaphore.config.model_copy(update={"worker": "w-2"})
        )
