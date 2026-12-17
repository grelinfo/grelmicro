"""Bulkhead."""

from __future__ import annotations

import asyncio
import functools
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Lock as ThreadLock
from typing import TYPE_CHECKING, Annotated, Any, Self

from pydantic import BaseModel, NonNegativeFloat, PositiveInt
from typing_extensions import Doc

from grelmicro._app import (
    _SINGLETON_REASON,
    AmbiguousProviderError,
    ComponentAlreadyRegisteredError,
    Grelmicro,
    NoActiveAppError,
    _active_bulkhead,
    _default_components_for_provider,
    _iter_provider_backends,
    _maybe_wrap_first_party_backend,
    _opened_key,
    _opening_lock,
    _order_providers_first,
    bulkhead_layer,
    enter_bulkhead_scope,
)
from grelmicro._async import is_async_callable, run_in_thread
from grelmicro._component import Component, Usable, instantiate_if_class
from grelmicro._config import (
    Reconfigurable,
    env_prefixes,
    new_from_config,
    resolve_config,
)
from grelmicro._current_app import _current_micro
from grelmicro._environment import (
    report_unmet_requirements,
    unmet_requirements,
)
from grelmicro._wrapping import refuse_generator, refuse_registered
from grelmicro.errors import OutOfContextError
from grelmicro.metrics import _emit
from grelmicro.providers._base import Provider
from grelmicro.resilience.errors import BulkheadFullError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable
    from contextlib import AbstractAsyncContextManager, AsyncExitStack
    from contextvars import Token
    from types import TracebackType

__all__ = [
    "Bulkhead",
    "BulkheadConfig",
]


def _current_task() -> asyncio.Task[Any]:
    """Return the current asyncio task or raise if none is running."""
    task = asyncio.current_task()
    if task is None:  # pragma: no cover
        msg = "Bulkhead requires a running asyncio task"
        raise RuntimeError(msg)
    return task


class BulkheadConfig(BaseModel, frozen=True, extra="forbid"):
    """Bulkhead policy configuration.

    Frozen Pydantic data class. Three-paths configuration: kwargs,
    instance, or env vars.

    Read more in the [Bulkhead](../resilience/bulkhead.md) docs.
    """

    max_concurrent: Annotated[
        PositiveInt | None,
        Doc(
            "Maximum concurrent calls admitted to the bulkhead, per "
            "worker process. Four workers each admit this many, so the "
            "dependency sees four times it. `None` (the default) leaves "
            "concurrency unbounded."
        ),
    ] = None

    max_wait: Annotated[
        NonNegativeFloat,
        Doc(
            "Seconds a caller waits for a free permit before the "
            "bulkhead rejects it with `BulkheadFullError`. `0` (the "
            "default) rejects immediately (fail fast). Ignored when "
            "`max_concurrent` is `None`."
        ),
    ] = 0.0

    max_workers: Annotated[
        PositiveInt | None,
        Doc(
            "Size of the private thread pool backing `to_thread`. `None` "
            "(the default) uses the event loop's shared executor."
        ),
    ] = None


@dataclass(frozen=True, slots=True)
class _State:
    """Read-side snapshot bundling the config with its bound semaphore."""

    config: BulkheadConfig
    semaphore: asyncio.Semaphore | None


@dataclass(slots=True, eq=False)
class _Scope:
    """One app run's record of the `uses=` items this bulkhead has opened.

    The rules the whole scope machinery answers to, in one place, because
    every one of them exists to keep an item from being opened twice or
    closed while something still holds it:

    1. A scope belongs to one app run, identified by that run's exit
       stack. A `Grelmicro` object reused across runs is several runs.
    2. One run owns the scope. It claims ownership before the first item
       and gets it back only once its stack has unwound past the items
       *and* no entry is still in flight, because the stack does not know
       about an item part way through opening.
    3. A run that overlaps the owner borrows what is open rather than
       opening a second set. Only the owner ever enters the items, so the
       first to exit cannot close them under the other. An owner that
       exits first waits for the borrowed calls still in flight before it
       closes the items.
    4. The scope stops reporting itself open the moment the unwind reaches
       its items, which is earlier than when ownership is given back.
    5. An item this run already opened, or that the app opened, is never
       opened again. Opened means opened, not listed.
    """

    lock: asyncio.Lock
    entered: int = 0
    opened: bool = False
    checked: bool = False
    release_armed: bool = False
    drop_armed: bool = False
    borrowed_from: _Scope | None = None
    borrowers: set[_Scope] = field(default_factory=set)
    borrowed_calls: int = 0


_DRAIN_POLL = 0.01
"""Seconds between two looks at the borrowed calls an owner waits for."""


async def _drain_borrowed_calls(scope: _Scope) -> None:
    """Wait until no call borrowed from `scope` is in flight.

    The borrowing run may run on another event loop, so the count is
    polled.
    """
    while scope.borrowed_calls:  # noqa: ASYNC110
        await asyncio.sleep(_DRAIN_POLL)


class Bulkhead(Reconfigurable[BulkheadConfig]):
    """Bulkhead policy.

    A named, reusable concurrency limiter with three-paths
    configuration and live reconfiguration. Use it as an async context
    manager or as a decorator on async functions to bound the number of
    in-flight calls, and `to_thread` to run blocking work on a bounded
    private thread pool.

    When the bulkhead is full, a caller waits up to `max_wait` seconds
    for a permit, then is rejected with
    [`BulkheadFullError`][grelmicro.resilience.BulkheadFullError]. The
    default fails fast (no wait).

    Read more in the [Bulkhead](../resilience/bulkhead.md) docs.
    """

    def __init__(
        self,
        name: Annotated[
            str,
            Doc(
                "The name of the bulkhead. Used as the env namespace, "
                "the rejection error label, and the thread-name prefix."
            ),
        ],
        *,
        max_concurrent: Annotated[
            PositiveInt | None,
            Doc(
                "Maximum concurrent calls, per worker process. `None` "
                "leaves it unbounded."
            ),
        ] = None,
        max_wait: Annotated[
            NonNegativeFloat | None,
            Doc(
                "Seconds to wait for a permit before rejecting. `0` (the "
                "default) fails fast."
            ),
        ] = None,
        max_workers: Annotated[
            PositiveInt | None,
            Doc("Private thread-pool size for `to_thread`."),
        ] = None,
        uses: Annotated[
            Iterable[Usable | None],
            Doc(
                """
                Providers and Components, in the same shape as
                `Grelmicro(uses=[...])`, scoped to this bulkhead. One thing
                listed twice is one item here, where the app refuses the
                list. A bare
                backend becomes its Component, and a bare Provider fills a
                default Component for every kind it serves. Two bare
                Providers fill none, and raise `AmbiguousProviderError`
                when no Component is listed beside them. Inside
                the scope, a Pattern that resolves its default backend
                (a bare `Lock("k")`, `cache.get(...)`, ...) picks up the
                matching Component here instead of the app's. A Pattern
                with an explicit `backend=` is unaffected. The bulkhead
                opens these on first entry and closes them when the app
                shuts down, so an active `Grelmicro` app is required. The
                scope belongs to that app run, so a later run opens it
                again from the start. A run overlapping the one that owns
                the scope borrows it, and closes with it. An entry that
                finds no open scope, and cannot open one, raises
                `OutOfContextError`.
                A `None` entry is skipped, as in `Grelmicro(uses=[...])`.
                """
            ),
        ] = (),
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read environment variables. Defaults to the "
                "process-wide `GREL_ENV_LOAD` flag. "
                "Pass False when the values here are the whole "
                "truth, because env reads fill every field not passed."
            ),
        ] = None,
    ) -> None:
        """Initialize the bulkhead.

        Raises:
            TypeError: A `uses=` entry is not an async context manager.
            AmbiguousProviderError: `uses=` lists two or more bare Providers
                with no Component, so the default for each kind is ambiguous.
            AmbiguousBackendError: A bare backend in `uses=` matches two
                unrelated protocols, so its Component is ambiguous.
            ComponentAlreadyRegisteredError: Two Components in `uses=` claim
                one `(kind, name)`, or one kind only one of them may hold.
        """
        env_prefix, kind_prefix = env_prefixes("BULKHEAD", name)
        self._setup(
            name,
            resolve_config(
                BulkheadConfig,
                explicit=None,
                kwargs={
                    "max_concurrent": max_concurrent,
                    "max_wait": max_wait,
                    "max_workers": max_workers,
                },
                env_prefix=env_prefix,
                kind_env_prefix=kind_prefix,
                env_load=env_load,
            ),
            uses,
        )
        self._track_reconfigure(env_prefix)

    def _setup(
        self,
        name: str,
        config: BulkheadConfig,
        uses: Iterable[Usable | None],
    ) -> None:
        """Wire the validated config and runtime state onto the instance."""
        self._name = name
        self._metric_attrs: dict[str, Any] = {"grelmicro.bulkhead.name": name}
        # One mapping per outcome, bound once, so an admitted or refused
        # call emits without building a dict.
        self._call_attrs: dict[str, dict[str, Any]] = {
            outcome: {
                "grelmicro.bulkhead.name": name,
                "grelmicro.outcome": outcome,
            }
            for outcome in ("admitted", "rejected")
        }
        self._config = config
        self._state = _State(config=config, semaphore=_build_semaphore(config))
        self._reconfigure_lock = asyncio.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._uses = _expand_uses(name, uses)
        self._owned = _owned_providers(self._uses)
        self._overrides = _index_overrides(name, self._uses)
        self._layer = bulkhead_layer(self._overrides)
        self._scoped_to: Grelmicro | None = None
        self._scope_stack: AsyncExitStack | None = None
        self._opening = 0
        self._unwound = False
        self._owner_lock = ThreadLock()
        self._scopes: dict[
            asyncio.Task[Any],
            list[
                tuple[
                    asyncio.Semaphore | None, Token[Any] | None, _Scope | None
                ]
            ],
        ] = {}

    @property
    def name(self) -> str:
        """Return the bulkhead identity."""
        return self._name

    @classmethod
    def from_config(
        cls,
        name: Annotated[str, Doc("The name of the bulkhead.")],
        config: Annotated[
            BulkheadConfig,
            Doc("The pre-built bulkhead configuration."),
        ],
        *,
        uses: Annotated[
            Iterable[Usable | None],
            Doc(
                "Providers and Components scoped to this bulkhead, in "
                "the same shape as on the constructor."
            ),
        ] = (),
    ) -> Self:
        """Construct a `Bulkhead` from a name and a pre-built `BulkheadConfig`.

        The config is taken as-is: no environment variable is read, and
        the instance is not registered for live reconfiguration.

        Raises:
            TypeError: A `uses=` entry is not an async context manager.
            AmbiguousProviderError: `uses=` lists two or more bare Providers
                with no Component, so the default for each kind is ambiguous.
            AmbiguousBackendError: A bare backend in `uses=` matches two
                unrelated protocols, so its Component is ambiguous.
            ComponentAlreadyRegisteredError: Two Components in `uses=` claim
                one `(kind, name)`, or one kind only one of them may hold.
        """
        instance = new_from_config(cls, config)
        instance._setup(name, config, uses)  # noqa: SLF001
        return instance

    async def __aenter__(self) -> Self:
        """Admit the current task, waiting up to `max_wait` for a permit."""
        state = self._state
        semaphore = state.semaphore
        if semaphore is not None:
            wait = state.config.max_wait
            try:
                async with asyncio.timeout(wait):
                    await semaphore.acquire()
            except TimeoutError:
                _emit.incr(
                    "grelmicro.bulkhead.calls",
                    self._call_attrs["rejected"],
                    unit="{call}",
                )
                # A semaphore exists only when `max_concurrent` is set,
                # so the value is never `None` on this branch.
                raise BulkheadFullError(
                    name=self._name,
                    max_concurrent=state.config.max_concurrent,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
                ) from None
        token: Token[Any] | None = None
        held: _Scope | None = None
        try:
            if self._uses:
                # Falls back to the run holding the scope when this context
                # carries no binding. Ownership is exclusive, so that run is
                # the only one it can be.
                held = await self._open_and_count_call()
            if self._overrides:
                token = _active_bulkhead.set(
                    enter_bulkhead_scope(
                        _active_bulkhead.get(None), self._layer
                    )
                )
            task = _current_task()
        except BaseException:
            if token is not None:
                _active_bulkhead.reset(token)
            self._end_borrowed_call(held)
            if semaphore is not None:
                semaphore.release()
            raise
        scope = (semaphore, token, held)
        stack = self._scopes.get(task)
        if stack is None:
            self._scopes[task] = [scope]
        else:
            stack.append(scope)
        _emit.incr(
            "grelmicro.bulkhead.calls",
            self._call_attrs["admitted"],
            unit="{call}",
        )
        _emit.add_up_down(
            "grelmicro.bulkhead.active", 1, self._metric_attrs, unit="{call}"
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Release the permit and override scope from the matching `__aenter__`."""
        task = _current_task()
        stack = self._scopes[task]
        semaphore, token, held = stack.pop()
        if not stack:
            del self._scopes[task]
        if token is not None:
            _active_bulkhead.reset(token)
        self._end_borrowed_call(held)
        if semaphore is not None:
            semaphore.release()
        _emit.add_up_down(
            "grelmicro.bulkhead.active", -1, self._metric_attrs, unit="{call}"
        )
        return None

    async def _open_uses(self) -> None:
        """Open the `uses=` providers and components once per app.

        Entered in order so a Component borrows a provider opened just
        before it, and registered on the active app's exit stack, so they
        close when that app shuts down rather than per scope.

        The record of what is open lives on the app, so two apps that
        overlap each keep their own, and an app that shuts down takes its
        record with it. Within one app, an entry that failed part way
        resumes where it stopped rather than entering the same item twice.

        These components are not registered on the app, so the app cannot
        check their backend scope at startup. They are checked here instead,
        the first time the scope opens.
        """
        micro = _current_micro.get(self._scoped_to)
        if micro is None:
            raise NoActiveAppError(self._no_app_message())
        exit_stack = micro._exit_stack  # noqa: SLF001
        if exit_stack is None:
            raise OutOfContextError(self._no_scope_message(micro, None))
        scope = self._scope_for(micro)
        async with scope.lock:
            if scope.opened:
                return
            # Asked first, because the stack was captured before the wait.
            # A run that shut down and started again while this waited
            # would otherwise borrow onto the stack it has left.
            if self._lost_scope(micro, exit_stack):
                raise OutOfContextError(
                    self._no_scope_message(micro, exit_stack)
                )
            # Asked under the lock, because a run queued behind a failed
            # open can wake to find another run holding the scope open and
            # lendable, where a check taken before the wait would refuse.
            if self._borrows_open_scope(micro, exit_stack, scope):
                return
            if self._claim_scope(micro, exit_stack) and not scope.release_armed:
                # Sits below every item, so it runs once they have all
                # closed and the next run is free to take the scope. Armed
                # once per run, because a claim given back and taken again
                # would otherwise stack one of these per attempt.
                exit_stack.callback(self._release_scope, exit_stack)
                scope.release_armed = True
            try:
                await self._enter_uses(micro, exit_stack, scope)
            except BaseException:
                self._drop_empty_claim(scope, exit_stack)
                raise

    async def _enter_uses(
        self, micro: Grelmicro, exit_stack: AsyncExitStack, scope: _Scope
    ) -> None:
        """Enter what the scope has left to enter, in order."""
        if not scope.checked:
            # Once per run, as the borrow path does. A scope that keeps
            # failing part way would otherwise repeat the same report on
            # every attempt.
            report_unmet_requirements(
                unmet_requirements(self._uses), micro.environment
            )
            scope.checked = True
        for item in self._uses[scope.entered :]:
            # Held across the entry, not just the test: another scope, or
            # the app itself, could otherwise pass the test while this one
            # is inside `__aenter__`, and open the same item twice.
            async with _opening_lock(micro, item):
                await self._enter_item(micro, exit_stack, scope, item)
        # Sits above every item, so the borrowed calls still in flight end
        # before anything the scope holds closes.
        exit_stack.push_async_callback(_drain_borrowed_calls, scope)
        # Sits above that, so the scope stops reporting itself open, and
        # takes no new borrow, before the drain. Pushed once the last item
        # is on the stack, because anything pushed after it would close
        # first.
        exit_stack.callback(self._forget_scope, scope)
        scope.opened = True

    async def _enter_item(
        self,
        micro: Grelmicro,
        exit_stack: AsyncExitStack,
        scope: _Scope,
        item: AbstractAsyncContextManager[object],
    ) -> None:
        """Open one `uses=` item, unless this run already has it open."""
        if _opened_elsewhere(micro, item):
            # Already open under this run, so opening it again would close
            # it twice, the first close landing while the other holder is
            # still using it.
            scope.entered += 1
            return
        # Counted for as long as the entry is in flight. The exit stack
        # does not know about an item still being entered, so this is what
        # keeps the scope from changing hands under it.
        with self._owner_lock:
            self._opening += 1
        try:
            try:
                await item.__aenter__()
            except OutOfContextError as exc:
                named = self._unopened_borrow(micro, item, exc)
                if named is exc:
                    raise
                raise named from exc
            if self._lost_scope(micro, exit_stack):
                # The app moved on while this item was entering, so its
                # stack will never close it. Close it here and leave the
                # scope for the next app to open.
                msg = self._no_scope_message(micro, exit_stack)
                try:
                    await item.__aexit__(None, None, None)
                except Exception as exc:
                    raise OutOfContextError(msg) from exc
                raise OutOfContextError(msg)
            exit_stack.push_async_exit(item)
            # Every item, not only a Provider: a Component two scopes both
            # list would otherwise open, and close, twice.
            micro._scoped_opened.add(_opened_key(item))  # noqa: SLF001
            scope.entered += 1
        finally:
            self._finish_open()

    def _unopened_borrow(
        self,
        micro: Grelmicro,
        item: AbstractAsyncContextManager[object],
        exc: OutOfContextError,
    ) -> OutOfContextError:
        """Name the ordering when an item outran the Provider it borrows.

        Only some adapters read the client as they open, so this cannot be
        refused up front without failing the ones that never do. It is
        caught here instead, where the failure can say what to reorder.

        Returns `exc` unchanged when the item borrows nothing unopened, so
        an error of the item's own keeps its own message.
        """
        for target in _iter_provider_backends(item):
            provider = getattr(target, "_provider", None)
            if provider is None or getattr(target, "_owns_provider", True):
                continue
            if id(provider) in self._owned or _opened_elsewhere(
                micro, provider
            ):
                continue
            msg = (
                f"Bulkhead {self._name!r} opened a component from uses= "
                f"before the {type(provider).__name__} it borrows. List "
                f"that provider in the bulkhead's uses=, or earlier on the "
                f"app than whatever enters this bulkhead."
            )
            return OutOfContextError(msg)
        return exc

    def _lost_scope(self, micro: Grelmicro, exit_stack: AsyncExitStack) -> bool:
        """Report whether the app moved on from the stack this open captured.

        A shutdown and a restart both land here, so an entry parked in an
        item never pushes onto a stack the app has finished with.
        """
        return micro._closing or micro._exit_stack is not exit_stack  # noqa: SLF001

    def _scope_for(self, micro: Grelmicro) -> _Scope:
        """Return this run's record of the scope, starting one if it is new.

        Nothing awaits between the lookup and the store, so two tasks racing
        the first entry cannot both start a record.
        """
        scopes = micro._scoped_uses  # noqa: SLF001
        scope = scopes.get(self)
        if scope is None:
            scope = _Scope(lock=asyncio.Lock())
            scopes[self] = scope
        return scope

    def _borrows_open_scope(
        self, micro: Grelmicro, exit_stack: AsyncExitStack, scope: _Scope
    ) -> bool:
        """Report whether another run holds this scope open for `micro`.

        Only the run that owns a scope enters its items, so a run that
        overlaps it borrows what is open rather than opening a second set
        that the first to exit would close under the other.

        Raises:
            OutOfContextError: If that run holds the scope but not open,
                because it is still opening it or already closing it.
        """
        with self._owner_lock:
            holder = self._scoped_to
            if holder is None or holder is micro:
                return False
            held = holder._scoped_uses.get(self)  # noqa: SLF001
            if held is None or _cannot_lend(holder, held):
                raise OutOfContextError(self._shared_scope_message(micro))
        if not scope.checked:
            # Checked against this run's environment, not the owner's, and
            # before the borrow is recorded, so a check that fails leaves
            # nothing to skip. Once per run, across owner turnover too.
            report_unmet_requirements(
                unmet_requirements(self._uses), micro.environment
            )
        # The same record is reused each time this run borrows, so borrowing
        # again after the owner changed leaves nothing of the last one.
        borrowed = scope
        with self._owner_lock:
            if _cannot_lend(holder, held):
                raise OutOfContextError(self._shared_scope_message(micro))
            # Whichever scope this run last borrowed from already let go:
            # the owner clears the link as it forgets, and this run's own
            # drop clears it too, so there is never a second one to unpick.
            borrowed.opened = True
            # The check just ran for this run, so a later claim of its own
            # does not repeat it.
            borrowed.checked = True
            borrowed.borrowed_from = held
            held.borrowers.add(borrowed)
            armed = borrowed.drop_armed
            borrowed.drop_armed = True
        if not armed:
            # Dropped when this run ends, so a long-lived owner does not
            # collect a record per run that ever borrowed from it.
            exit_stack.callback(self._drop_borrow, borrowed)
        return True

    async def _open_and_count_call(self) -> _Scope | None:
        """Open the `uses=` scope if needed, and count this call on it.

        Returns the borrowed scope the call is counted on, or `None` when
        this run owns the scope.
        """
        while True:
            micro = _current_micro.get(self._scoped_to)
            if (
                micro is None
                or (record := micro._scoped_uses.get(self)) is None  # noqa: SLF001
                or not record.opened
            ):
                await self._open_uses()
            counted, held = self._count_borrowed_call()
            if counted:
                return held

    def _count_borrowed_call(self) -> tuple[bool, _Scope | None]:
        """Count a call on the scope this run borrows, and return that scope.

        Returns `(True, None)` when this run owns the scope or borrows
        nothing, and `(False, None)` when the scope this run used was closed
        since it was checked, so it must be opened again. The check and the
        count share the owner's lock, so a scope never closes under a call
        it did not count.
        """
        micro = _current_micro.get(self._scoped_to)
        if micro is None:
            return True, None
        record = micro._scoped_uses.get(self)  # noqa: SLF001
        with self._owner_lock:
            if record is not None and not record.opened:
                return False, None
            held = None if record is None else record.borrowed_from
            if held is None:
                return True, None
            held.borrowed_calls += 1
        return True, held

    def _end_borrowed_call(self, held: _Scope | None) -> None:
        """End a call counted on the borrowed scope `held`, if there is one."""
        if held is None:
            return
        with self._owner_lock:
            held.borrowed_calls -= 1

    def _drop_borrow(self, borrowed: _Scope) -> None:
        """Take this run's borrow off whatever scope it borrowed from.

        Stops reporting the scope open as well, because the owner can no
        longer reach this record to forget it, and clears the arming so a
        borrow taken after this still registers its own drop.
        """
        with self._owner_lock:
            held = borrowed.borrowed_from
            if held is not None:
                held.borrowers.discard(borrowed)
                borrowed.borrowed_from = None
            borrowed.opened = False
            borrowed.drop_armed = False

    def _forget_scope(self, scope: _Scope) -> None:
        """Stop reporting the scope open, before anything it holds closes."""
        with self._owner_lock:
            scope.opened = False
            for borrower in scope.borrowers:
                borrower.opened = False
                borrower.borrowed_from = None
            scope.borrowers.clear()

    def _claim_scope(
        self, micro: Grelmicro, exit_stack: AsyncExitStack
    ) -> bool:
        """Take the `uses=` scope for one app run, and report if it was free.

        Held against the exit stack rather than the app, because one app
        reused across runs is one app object and several scopes.

        Synchronous on purpose. Nothing awaits between reading the holder
        and writing it, so two runs opening at once cannot both pass.

        Raises:
            OutOfContextError: If another app run still holds the scope.
        """
        with self._owner_lock:
            held = self._scope_stack
            if held is None:
                self._scope_stack = exit_stack
                self._scoped_to = micro
                self._unwound = False
                return True
            if held is not exit_stack:
                raise OutOfContextError(self._shared_scope_message(micro))
        return False

    def _release_scope(self, exit_stack: AsyncExitStack) -> None:
        """Give the scope up once every item its run opened has closed.

        Does nothing once the run has already given the scope back, so a
        claim dropped early cannot free the run that took it next.
        """
        with self._owner_lock:
            if self._scope_stack is not exit_stack:
                return
            self._unwound = True
            self._free_scope()

    def _drop_empty_claim(
        self, scope: _Scope, exit_stack: AsyncExitStack
    ) -> None:
        """Give the scope back when an open left nothing entered behind it.

        An open that fails before its first item holds nothing, so keeping
        the claim would refuse every other run until this one shuts down.
        """
        if scope.entered:
            return
        with self._owner_lock:
            if self._scope_stack is exit_stack:
                self._scope_stack = None
                self._scoped_to = None
                self._unwound = False

    def _finish_open(self) -> None:
        """Drop one in-flight entry, and the scope with the last of them."""
        with self._owner_lock:
            self._opening -= 1
            self._free_scope()

    def _free_scope(self) -> None:
        """Hand the scope back once nothing holds it. Call under the lock."""
        if self._unwound and not self._opening:
            self._scope_stack = None
            self._scoped_to = None
            self._unwound = False

    def _no_app_message(self) -> str:
        """Describe a `uses=` bulkhead entered with no app to open it under."""
        return (
            f"Bulkhead {self._name!r} was entered with no active Grelmicro "
            "app. Its uses= scope needs one, so enter it inside "
            "`async with micro:`."
        )

    def _shared_scope_message(self, micro: Grelmicro) -> str:
        """Describe a `uses=` scope another app run already holds."""
        holder = self._scoped_to
        if holder is micro:
            return (
                f"Bulkhead {self._name!r} still has its uses= scope open "
                "from an earlier run of this app, which has not finished "
                "closing it. Enter it again once that run has drained."
            )
        if self._unwound:
            return (
                f"Bulkhead {self._name!r} still has its uses= scope held by "
                "a run that has shut down, because one of its uses= items is "
                "still being entered. That entry has to finish first."
            )
        if holder is not None and holder._closing:  # noqa: SLF001
            return (
                f"Bulkhead {self._name!r} is closing its uses= scope with "
                "the app run that owns it. Enter it again once that run has "
                "finished, and this one opens the scope for itself."
            )
        if self._opening:
            return (
                f"Bulkhead {self._name!r} is still opening its uses= scope "
                "on the app run that owns it. Enter it again once that has "
                "finished."
            )
        return (
            f"Bulkhead {self._name!r} has an unfinished uses= scope on the "
            "app run that owns it, because opening it stopped part way. "
            "That run has to finish opening it."
        )

    def _no_scope_message(
        self, micro: Grelmicro, exit_stack: AsyncExitStack | None
    ) -> str:
        """Describe a `uses=` scope the app cannot open right now."""
        current = micro._exit_stack  # noqa: SLF001
        if (
            exit_stack is not None
            and current is not None
            and current is not exit_stack
        ):
            return (
                f"Bulkhead {self._name!r} lost its uses= scope while opening "
                "it, because the app that owned it shut down. Enter it again "
                "under the running app."
            )
        if micro._closing and current is not None:  # noqa: SLF001
            return (
                f"Bulkhead {self._name!r} was entered while its uses= scope "
                "was closing with the app run that owns it. Enter it before "
                "that run shuts down, or list the provider in "
                "Grelmicro(uses=[...]) so it outlives the item that needs it."
            )
        if micro._closing:  # noqa: SLF001
            return (
                f"Bulkhead {self._name!r} was entered after the app run that "
                "opened its uses= scope had shut down. Enter it under a "
                "running app."
            )
        return (
            f"Bulkhead {self._name!r} was entered before its app started. "
            "Enter it inside `async with micro:`, after startup has run."
        )

    def __call__[**P, R](
        self, fn: Callable[P, Awaitable[R]], /
    ) -> Callable[P, Awaitable[R]]:
        """Decorate ``fn`` so each call runs under this bulkhead.

        Raises:
            TypeError: If `fn` is a generator function or is not async,
                or a registrar already holds it, so this would wrap
                direct calls alone.
        """
        refuse_registered(fn, f"Bulkhead {self._name!r}")
        return self._wrap(fn)

    def _wrap[**P, R](
        self, fn: Callable[P, Awaitable[R]], /
    ) -> Callable[P, Awaitable[R]]:
        """Wrap `fn` without the guard, for composing inside a `Stack`."""
        if not is_async_callable(fn):
            refuse_generator(fn, f"Bulkhead {self._name!r}")
            msg = (
                "Bulkhead only decorates async functions. Use "
                f"`bulkhead.to_thread(...)` for blocking work, got {fn!r}."
            )
            raise TypeError(msg)

        @functools.wraps(fn)
        async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            async with self:
                return await fn(*args, **kwargs)

        return async_wrapper

    async def to_thread(
        self,
        func: Annotated[
            Callable[..., Any],
            Doc("Blocking callable to run off the event loop."),
        ],
        /,
        *args: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        """Run ``func`` in a worker thread, bounded by `max_workers`.

        Routes through the bulkhead's private `ThreadPoolExecutor` when
        `max_workers` is set, otherwise the event loop's default executor.
        Either way ``func`` runs in a copy of the caller's context, so it
        reads the caller's context variables and its own writes stay in
        the copy.
        """
        max_workers = self._state.config.max_workers
        if max_workers is None:
            return await run_in_thread(None, func, *args, **kwargs)
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix=f"bulkhead-{self._name}",
            )
        return await run_in_thread(self._executor, func, *args, **kwargs)

    async def _apply_reconfigure(self, new_config: BulkheadConfig) -> None:
        """Publish a fresh snapshot. In-flight calls keep their permit.

        A changed `max_concurrent` builds a new semaphore for calls that
        enter after the swap. A changed `max_workers` discards the
        private executor so the next `to_thread` rebuilds it.
        """
        if (
            self._executor is not None
            and new_config.max_workers != self._state.config.max_workers
        ):
            self._executor.shutdown(wait=False)
            self._executor = None
        semaphore = (
            self._state.semaphore
            if new_config.max_concurrent == self._state.config.max_concurrent
            else _build_semaphore(new_config)
        )
        self._state = _State(config=new_config, semaphore=semaphore)


def _expand_uses(
    name: str, uses: Iterable[Usable | None]
) -> tuple[AbstractAsyncContextManager[object], ...]:
    """Resolve `uses=` the way `Grelmicro(uses=[...])` resolves it.

    A bare backend becomes its Component. One bare Provider keeps its own
    lifecycle and gains a default Component for every kind it serves that no
    Component in the list already claims, so the shortest form
    (`uses=[redis]`) scopes what it can serve instead of overriding nothing.

    Two or more bare Providers fill no defaults, because neither can be the
    default for a kind they both serve.

    Raises:
        AmbiguousProviderError: Two or more bare Providers are listed with no
            Component, so the default for each kind is ambiguous.
    """
    items: list[AbstractAsyncContextManager[object]] = []
    seen: set[int] = set()
    for entry in uses:
        if entry is None:
            continue
        # Checked before anything reads the entry, so junk in the list is
        # named as junk rather than surfacing as whatever the next rule
        # makes of it.
        item = _resolve_usable(
            _checked_usable(name, instantiate_if_class(entry))
        )
        # One thing listed twice is one item. Kept in place it would open
        # and close a second time, the second close running after the first
        # already tore it down. Keyed by what the item stands for, because
        # a bare backend is wrapped fresh each time and two wrappers around
        # one backend are not two backends.
        key = _opened_key(item)
        if key not in seen:
            seen.add(key)
            items.append(item)
    providers = [item for item in items if isinstance(item, Provider)]
    claimed = {item.kind for item in items if isinstance(item, Component)}
    if len(providers) > 1:
        if not claimed:
            raise AmbiguousProviderError(_ambiguous_message(name, providers))
        return _lifecycle_order(items)
    resolved: list[AbstractAsyncContextManager[object]] = []
    for item in items:
        resolved.append(item)
        if not isinstance(item, Provider):
            continue
        resolved.extend(
            component
            for component in _default_components_for_provider(item)
            if component.kind not in claimed
        )
    return _lifecycle_order(resolved)


def _lifecycle_order(
    items: list[AbstractAsyncContextManager[object]],
) -> tuple[AbstractAsyncContextManager[object], ...]:
    """Put the scope in the order it has to open in.

    Moves a Provider listed after its Component ahead of it. That reorders
    the list and nothing else, which is as far as a scope may go: every
    other thing `Grelmicro(uses=[...])` does here changes the items.

    A Provider a Component borrows but `uses=` does not list is left alone,
    where the app adopts it. The scope opens on the app's exit stack, above
    the app's own items, so adopting a Provider the app already holds would
    open it twice and close it while the app is still using it. List it
    here, or on the app.

    Nor does a scope rebind one Provider across the adapters that each
    built their own, as the app does for its items. A Component in `uses=`
    can be the app's too, and rebinding it there would hand the app's
    lifecycle to an item only the scope holds.
    """
    ordered = list(items)
    _order_providers_first(ordered, strict=False)
    return tuple(ordered)


def _ambiguous_message(name: str, providers: list[Provider]) -> str:
    """Describe a `uses=` list no single Provider can fill the defaults of."""
    listed = ", ".join(type(provider).__name__ for provider in providers)
    return (
        f"Bulkhead {name!r} lists multiple providers ({listed}) in uses= with "
        f"no components, so the default component for each kind is ambiguous. "
        f"Wrap each provider in the components it should serve, for example "
        f"Cache(provider) or RateLimiterComponent(provider)."
    )


def _resolve_usable[T](item: T) -> T | Component:
    """Wrap a bare first-party backend in its Component, as the app does.

    `uses=` takes the same shape as `Grelmicro(uses=[...])`, so a bare
    `MemoryLockAdapter()` has to become the `Coordination` that a Pattern
    can resolve against, rather than opening as an item that overrides
    nothing.
    """
    if isinstance(item, Component | Provider):
        return item
    wrapped = _maybe_wrap_first_party_backend(item)
    return item if wrapped is None else wrapped


def _cannot_lend(holder: Grelmicro, held: _Scope) -> bool:
    """Report whether the run holding the scope cannot lend it out.

    A scope opened during the owner's startup sits below the items it
    entered after, so those unwind first and the scope still reads open
    well into the owner's shutdown. Reading the run itself closes that
    window: what it holds is on its way out either way.
    """
    return not held.opened or holder._closing  # noqa: SLF001


def _opened_elsewhere(
    micro: Grelmicro, item: AbstractAsyncContextManager[object]
) -> bool:
    """Report whether this run has already opened `item`.

    Opened, not listed. The app fills its list at construction, so a scope
    entered during startup would otherwise read an item the app has not
    reached yet as open, and skip it while nothing had opened it.
    """
    key = _opened_key(item)
    return (
        key in micro._app_opened  # noqa: SLF001
        or key in micro._scoped_opened  # noqa: SLF001
    )


def _owned_providers(
    items: tuple[AbstractAsyncContextManager[object], ...],
) -> frozenset[int]:
    """Return the ids of the Providers some target in `items` owns.

    An owner opens its Provider from its own `__aenter__`, so nothing else
    records it as opened. The ordering diagnosis would read it as missing
    without this.
    """
    return frozenset(
        id(provider)
        for item in items
        for target in _iter_provider_backends(item)
        if (provider := getattr(target, "_provider", None)) is not None
        and getattr(target, "_owns_provider", True)
    )


def _index_overrides(
    name: str, items: tuple[AbstractAsyncContextManager[object], ...]
) -> dict[tuple[str, str], Component]:
    """Index the Components in `items` by `(kind, name)`, refusing a clash.

    Refused rather than last-wins, as `Grelmicro(uses=[...])` refuses it. A
    Component the scope shadows would still open, holding a connection pool
    nothing in the scope could ever resolve to.

    Raises:
        ComponentAlreadyRegisteredError: Two Components claim one key, or one
            kind is a singleton and two Components claim it.
    """
    overrides: dict[tuple[str, str], Component] = {}
    for item in items:
        if not isinstance(item, Component):
            continue
        key = (item.kind, item.name)
        # Never one thing twice: `_expand_uses` drops a repeat before this
        # sees it, so a clash here is always two separate Components.
        if overrides.get(key) is not None:
            msg = (
                f"two components claim {key!r} in Bulkhead {name!r} uses=. "
                f"Pick a different name for one of them."
            )
            raise ComponentAlreadyRegisteredError(msg)
        _check_singleton(name, item, overrides)
        overrides[key] = item
    return overrides


def _check_singleton(
    name: str,
    item: Component,
    overrides: dict[tuple[str, str], Component],
) -> None:
    """Refuse a second Component of a kind only one of which may exist.

    Read with `getattr` for the same reason the app reads it that way: a
    declared attribute would fail `isinstance` for third-party Components.

    Raises:
        ComponentAlreadyRegisteredError: The kind is a singleton and another
            Component already claims it.
    """
    for other in overrides.values():
        if other.kind == item.kind and (
            getattr(item, "singleton", False)
            or getattr(other, "singleton", False)
        ):
            reason = getattr(item, "singleton_reason", None) or getattr(
                other, "singleton_reason", _SINGLETON_REASON
            )
            msg = (
                f"component kind {item.kind!r} is a singleton and is already "
                f"listed as {other.name!r} in Bulkhead {name!r} uses=. "
                f"{reason}."
            )
            raise ComponentAlreadyRegisteredError(msg)


def _checked_usable[T](name: str, item: T) -> T:
    """Return `item` if it carries the async context protocol, else refuse.

    Checks the same names on the type that `async with` resolves. An entry
    that carries them and still cannot be awaited is left to fail on open,
    because only calling it would tell them apart.

    Raises:
        TypeError: The entry is not an async context manager.
    """
    kind = type(item)
    if hasattr(kind, "__aenter__") and hasattr(kind, "__aexit__"):
        return item
    msg = (
        f"Bulkhead {name!r} got a {kind.__name__} in uses=, which is not "
        "an async context manager. Pass a Provider, a Component, or an "
        "object with __aenter__ and __aexit__."
    )
    raise TypeError(msg)


def _build_semaphore(config: BulkheadConfig) -> asyncio.Semaphore | None:
    """Build a semaphore for the configured concurrency, or `None`."""
    if config.max_concurrent is None:
        return None
    return asyncio.Semaphore(config.max_concurrent)
