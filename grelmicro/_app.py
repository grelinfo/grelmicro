"""The Grelmicro app object."""

from __future__ import annotations

import asyncio
import functools
import itertools
import logging
import warnings
import weakref
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
)
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from threading import Lock as ThreadLock
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    Protocol,
    Self,
    cast,
    overload,
)
from weakref import WeakKeyDictionary, WeakSet

from typing_extensions import Doc

from grelmicro._backend_kinds import (
    backend_kinds_of,
    load,
    most_specific_backend,
)
from grelmicro._component import (
    Component,
    Usable,
    answering_middleware,
    instantiate_if_class,
)
from grelmicro._config import defer_report
from grelmicro._current_app import _current_micro
from grelmicro._diagnostics import (
    AMBIENT_BINDING,
    HEALTH_NOT_SERVED,
    MIDDLEWARE_PLACEMENT,
    PROVIDER_ORDER,
    ROUTES_NOT_DECLARED,
    diagnostic,
)
from grelmicro._discovery import (
    Integration,
    framework_of,
    integration_names,
    load_integration,
    serves_http,
)
from grelmicro._environment import (
    _PACKAGE_DIR,
    QUIET_ENVIRONMENTS,
    answer_for,
    label,
    raise_or_warn,
    recorded_bindings,
    report_diagnostic,
    report_undeclared_environment,
    report_unmet_requirements,
    resolve_environment,
    unmet_requirements,
    with_sole_defaults,
)
from grelmicro.errors import (
    _AMBIENT_SCOPE_NOTE,
    AmbientBindingWarning,
    GrelmicroError,
    HealthNotServedWarning,
    MiddlewarePlacementError,
    MultipleActiveAppsError,
    OutOfContextError,
    RoutesNotDeclaredWarning,
    _AmbientMissError,
)
from grelmicro.health._served import unserved
from grelmicro.providers._base import Provider

_logger = logging.getLogger("grelmicro")

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Iterable,
        Mapping,
        Sequence,
    )
    from types import TracebackType

    from grelmicro._config_report import ConfigReport
    from grelmicro._describe import AppReport, CheckReport
    from grelmicro._environment import Binding, Unmet
    from grelmicro.cache._component import Cache
    from grelmicro.coordination._component import Coordination
    from grelmicro.health._checks import HealthChecks
    from grelmicro.health._served import HealthEndpoint
    from grelmicro.log._component import Log
    from grelmicro.metrics._component import Metrics
    from grelmicro.outbox._component import Outbox
    from grelmicro.resilience._components import (
        CircuitBreakerComponent,
        RateLimiterComponent,
    )
    from grelmicro.trace._component import Trace
    from grelmicro.types import Environment
else:
    # Runtime fallback so `typing.get_type_hints(Grelmicro)` resolves the
    # `coordination` / `cache` property annotations without forcing first-party
    # submodules to load at `import grelmicro`. Real types are visible to
    # static type checkers via the `TYPE_CHECKING` branch above.
    AppReport = Any
    Cache = Any
    CheckReport = Any
    CircuitBreakerComponent = Any
    ConfigReport = Any
    Coordination = Any
    Environment = Any
    HealthChecks = Any
    Log = Any
    Metrics = Any
    Outbox = Any
    RateLimiterComponent = Any
    Trace = Any

_active_apps: list[Grelmicro] = []
"""Apps currently inside their `async with` block, process-wide.

Unlike `_current_micro` (per asyncio task), this is a single process-global
list so `Grelmicro.__aenter__` can refuse to open a second overlapping app
whose `Log`/`Trace` would clobber the active app's global-state snapshots.
"""

_active_apps_lock = ThreadLock()
"""Serializes the process-global active app guard and reservation."""


_GLOBAL_STATE_KINDS = frozenset({"log", "trace", "metrics"})
"""Component kinds that own process-global state (root logger, tracer, meter).

Two overlapping apps that each register one of these would restore the
shared global out of order, so the second is blocked. Apps without them
overlap freely, matching how web frameworks treat multiple app objects.
"""


def resolve_ambient(
    key: tuple[str, str],
    refusal: tuple[str, str] | None = None,
    name: str | None = None,
) -> Any:  # noqa: ANN401
    """Return the component `key` names in the active app.

    Backs every pattern that resolves without `backend=`, so it runs on each
    operation. An open `Bulkhead` scope wins, and the app answers whatever
    the scope leaves alone. `"default"` resolves as `Grelmicro.get` resolves
    it, to the sole entry of that kind when none is named `"default"`.

    Without `refusal`, every miss raises `LookupError`. With it, a miss
    raises `OutOfContextError`. `refusal` is a lead naming the miss, with
    `{name}` standing for the pattern's name, and the fix to give when no
    app is bound. With no app bound, the message is the lead, the fix, and
    what `micro.install(app)` covers. With an app bound, it is the lead and
    the `ComponentNotRegisteredError` message, which names registering the
    component. Only a miss formats it.

    Raises:
        LookupError: No app is bound in this scope, or it registers no such
            component, and no `refusal` was passed.
        OutOfContextError: The same miss, when `refusal` was passed.
    """
    try:
        # The app is read first, so a scope that outlives the app it was
        # opened under raises rather than answering from a closed component.
        micro = _current_micro.get()
    except LookupError:
        if refusal is None:
            raise
        lead, fix = refusal
        msg = f"{lead.format(name=name)} {fix} {_AMBIENT_SCOPE_NOTE}"
        raise _AmbientMissError(msg, key=key, bound=False) from None
    try:
        # Past the app read, this resolves the same way `Grelmicro.get`
        # does, so change one and change the other.
        scope = _active_bulkhead.get(None)
        # A miss goes through `Grelmicro.get`, which raises its error, hint
        # and all, so a caller that lets it through reports the same miss.
        # Only a miss pays for building the message.
        if scope is None:
            try:
                return micro._resolved[key]  # noqa: SLF001
            except KeyError:
                return micro.get(*key)
        component = scope.overrides.get(key)
        if component is None:
            component = micro._by_key.get(key)  # noqa: SLF001
            if component is None and key[1] == "default":
                sole = scope.sole
                kind = key[0]
                component = (
                    sole[kind] if kind in sole else micro._resolved.get(key)  # noqa: SLF001
                )
        if component is not None:
            return component
        return micro.get(*key)
    except LookupError as error:
        if refusal is None:
            raise
        msg = f"{refusal[0].format(name=name)} {error}"
        raise _AmbientMissError(msg, key=key, bound=True) from None


def _item_owns_global_state(item: object) -> bool:
    """Return True if a registered item configures process-global state.

    A kind in `_GLOBAL_STATE_KINDS` owns global state by default. An item may
    refine this with an `owns_global_state()` method: an auto-disabled `Trace`
    (default exporter, no endpoint) installs nothing, so it opts out and lets
    overlapping apps carry it.
    """
    if getattr(item, "kind", None) not in _GLOBAL_STATE_KINDS:
        return False
    refine = getattr(item, "owns_global_state", None)
    return bool(refine()) if callable(refine) else True


_AMBIENT_KINDS = frozenset(
    {"coordination", "cache", "ratelimiter", "circuitbreaker"}
)
"""Component kinds whose patterns resolve their backend through `current()`.

A `Lock`, `@cached`, `RateLimiter`, or `CircuitBreaker` that omits `backend=`
looks up the active app per call. Inside a request handler that only works
when `GrelmicroMiddleware` binds the app per request (see
`Grelmicro.check_ambient_binding`).
"""


@dataclass(frozen=True, slots=True)
class _BulkheadScope:
    """What the open `Bulkhead` scopes install, innermost first."""

    overrides: Mapping[tuple[str, str], Component]
    """Every scoped component by `(kind, name)`, an inner scope over an outer
    one."""

    sole: Mapping[str, Component | None]
    """Per kind, the sole component of the innermost scope holding that kind,
    or None when that scope holds several."""


def bulkhead_layer(
    overrides: Mapping[tuple[str, str], Component],
) -> _BulkheadScope:
    """Return the scope one `Bulkhead` opens on its own."""
    counts = Counter(kind for kind, _ in overrides)
    sole = {
        kind: component if counts[kind] == 1 else None
        for (kind, _), component in overrides.items()
    }
    return _BulkheadScope(dict(overrides), sole)


def enter_bulkhead_scope(
    current: _BulkheadScope | None, layer: _BulkheadScope
) -> _BulkheadScope:
    """Return the scope that `layer` opens inside `current`."""
    if current is None:
        return layer
    return _BulkheadScope(
        {**current.overrides, **layer.overrides},
        {**current.sole, **layer.sole},
    )


_active_bulkhead: ContextVar[_BulkheadScope] = ContextVar(
    "grelmicro_active_bulkhead"
)
"""Component overrides installed by the open `Bulkhead` scopes.

`Grelmicro.get` consults this before its own registrations so a Pattern
resolving its default backend inside the scope picks up the bulkhead's
`uses=` component. A name matched exactly wins wherever it is registered,
innermost scope first, then the app. Only then does `"default"` fall back to
the sole component of the innermost scope holding that kind, then of the
app. A Pattern with an explicit `backend=` never calls `get`, so explicit
choices always win.
"""


class Grelmicro:
    """The grelmicro application container.

    A `Grelmicro` is the user-owned root that holds every item attached to the
    app (components, task managers, custom async context
    managers, ...) and opens them as a single async context manager. Two
    `Grelmicro` instances in the same process are fully independent.

    The conventional variable name is `micro`:

    ```python
    from grelmicro import Grelmicro
    from grelmicro.coordination import Coordination
    from grelmicro.task import Tasks

    tasks = Tasks()

    micro = Grelmicro(uses=[
        Coordination(lock=RedisLockAdapter()),
        tasks,
    ])

    @tasks.every(interval=5)
    async def cleanup(): ...

    async with micro:
        await asyncio.sleep(60)
    ```

    Inside the `async with micro:` block, primitives that omit an explicit
    `micro=` argument resolve through `Grelmicro.current()` (per asyncio task).

    Read more in the [Wiring an App](../wiring.md) docs.
    """

    def __init__(
        self,
        *,
        uses: Annotated[
            Iterable[Usable | None] | None,
            Doc(
                """
                Items registered at construction time, in the given order.
                Accepts `Component` instances (registered with `(kind, name)`
                lookup, exposed on `micro.<kind>`), bare adapter or component
                classes (instantiated for you), `Provider` instances (a lone
                Provider registers a default Component per kind no Component
                claims, `outbox` aside), and plain async context managers
                (lifecycled only, caller holds the reference). The same rules
                apply to every later `micro.use(item)`. Two bare Providers
                with no Components raise `AmbiguousProviderError` when the app
                first opens or reads its components.

                A `None` entry is skipped, so a component registered only for
                one backend stays a plain expression:
                `uses=[Log(), redis if backend == "redis" else None]`.

                Annotate a list you build beforehand with `Usable`.
                """,
            ),
        ] = None,
        environment: Annotated[
            Environment | None,
            Doc(
                """
                The deployment tier this app runs in: `"development"`,
                `"test"`, `"staging"` or `"production"`, matched in any
                case. A value outside those four raises
                `SettingsValidationError`. Falls back to
                `GREL_ENVIRONMENT`, which is read whatever `GREL_ENV_LOAD`
                says and which reports an unknown value instead of raising,
                and stays `None` when neither declares one.

                `"staging"` and `"production"` make an unmet backend scope a
                `BackendScopeError` at startup, `"development"` and `"test"`
                silence it, and an undeclared tier reports it once as a
                warning. The declared value also becomes the OpenTelemetry
                `deployment.environment.name` resource attribute. See
                [the backend check](../deployment.md#the-backend-check).
                """,
            ),
        ] = None,
        strict: Annotated[
            bool,
            Doc(
                """
                Raise `LifecycleOrderError` instead of warning when a
                Component holds a Provider that is missing from `uses=`
                or listed after the dependent Component. Default `False`
                preserves the lenient warn-only behavior so existing
                apps keep starting.
                """,
            ),
        ] = False,
        allow_multiple: Annotated[
            bool,
            Doc(
                """
                Allow this app to run while another `Grelmicro` app is
                active in the same process. Off by default: components like
                `Log` and `Trace` own process-global state that two
                overlapping app lifecycles would restore out of order.
                Setting `True` opts out of the guard when you are sure no
                two active apps configure the same global state.
                """,
            ),
        ] = False,
    ) -> None:
        """Initialize the app and register any items passed at construction."""
        self._items: list[AbstractAsyncContextManager[object]] = []
        self._installed_on: WeakSet[object] = WeakSet()
        """Apps with no `state` this app already wired, see `_install_marks`."""
        self._frameworks: set[str] = set()
        """The frameworks of the apps `install` wired, whose requests it records."""
        self._health_readers: list[_HealthReader] = []
        """How to list the health endpoints of each app `install` wired."""
        self._by_key: dict[tuple[str, str], Component] = {}
        self._resolved: dict[tuple[str, str], Component] = {}
        """`_by_key` plus `(kind, "default")` for the sole entry of a kind
        that has no default, kept in step by `_reindex`."""
        self._override_layers: dict[
            tuple[str, str], list[tuple[object, Component]]
        ] = {}
        """The open overrides of each key, innermost last, by override token."""
        self._override_bases: dict[tuple[str, str], Component | None] = {}
        """What each overridden key held before its first open override."""
        self._exit_stack: AsyncExitStack | None = None
        self._scoped_uses: dict[object, Any] = {}
        self._scoped_opened: set[int] = set()
        self._app_opened: set[int] = set()
        self._opening_items: dict[int, asyncio.Lock] = {}
        self._closing = False
        self._opened = False
        self._fakes: list[_Fake] = []
        """Fakes entered before open, applied by the next open."""
        self._unfaked: _Unfaked | None = None
        """What a faked open replaced, put back when the app closes."""
        self._token: Any = None
        self._strict = strict
        self._environment = resolve_environment(environment)
        self._allow_multiple = allow_multiple
        self._bare_providers: list[Provider] = []
        """Every Provider passed bare, each one once."""
        self._pending_providers: list[tuple[Provider, list[Component]]] = []
        """Bare Providers and their default Components, not registered yet."""
        self._pending_kinds: set[str] = set()
        """The kinds the pending default Components hold."""
        self._default_kinds: dict[str, str] = {}
        """The kinds a Provider default holds, with what registered it."""
        self._provider_defaults: dict[int, tuple[Component, str]] = {}
        """Each registered Provider default, keyed by `id`, with its Provider's class name."""
        self._defaults_registered = False
        """Whether the pending Provider defaults have been registered once."""
        if uses is not None:
            for item in uses:
                # A `None` entry is a conditional registration that did
                # not apply.
                if item is not None:
                    self.use(item)

    @property
    def opened(self) -> bool:
        """Whether every registered item is open.

        `False` until `async with micro:` has entered the last one, and
        `False` again once the block is left. Read it from something that
        answers before the app has finished starting, a probe endpoint
        above all: a component registered before another one runs while
        that other one is still connecting.
        """
        return self._opened

    @property
    def environment(self) -> Environment | None:
        """The declared deployment tier, or `None` when nothing declares one.

        Resolved once at construction from `Grelmicro(environment=...)`, then
        `GREL_ENVIRONMENT`. A value naming no tier reads as `None`.
        """
        return self._environment

    def check_backends(
        self,
        environment: Annotated[
            Environment,
            Doc(
                """
                The tier to answer for. Defaults to `"production"`, so the
                answer holds for the deployment rather than for the process
                running the check.
                """,
            ),
        ] = "production",
    ) -> None:
        """Check every bound backend against what its component requires.

        Asks the question the deployed app will ask, from a process that
        declares something else, so a test catches the wiring before a pod
        does:

        ```python
        def test_backends_hold_across_replicas() -> None:
            micro.check_backends()
        ```

        A `@cached(lock=...)` fold that falls short warns with
        `BackendScopeWarning` instead, and its first miss raises.

        Raises:
            BackendScopeError: If any bound backend reaches less far than its
                component requires, naming every one of them.
        """
        if self._pending_providers:
            self._register_provider_defaults(
                "micro.check_backends() was called"
            )
        raise_or_warn(
            unmet_requirements(
                self._items, recorded_bindings(), components=self._resolved
            ),
            environment,
        )

    def _unmet_bindings(self, bindings: Iterable[Binding]) -> list[Unmet]:
        """Check `bindings` alone against the components this app holds."""
        return unmet_requirements(
            self._items,
            bindings,
            check_items=False,
            components=self._resolved,
        )

    @classmethod
    def current(cls) -> Grelmicro:
        """Return the active `Grelmicro` app for the current asyncio task.

        Use inside an `async with micro:` block to look up the active app:

        ```python
        from grelmicro import Grelmicro

        micro = Grelmicro.current()
        ```

        The lookup is per asyncio task, so concurrent tasks each see their
        own active `Grelmicro`.

        Raises:
            NoActiveAppError: If no app is bound in the current task scope,
                either because no `async with micro:` block is open or
                because the call runs outside the scope `micro.install(app)`
                binds.
        """
        try:
            return _current_micro.get()
        except LookupError as exc:
            raise NoActiveAppError from exc

    def use(
        self,
        item: Annotated[
            Usable,
            Doc(
                """
                The item to register and lifecycle with the app. A `Component`
                instance is indexed under `(kind, name)` and exposed on
                `micro.<kind>`. A first-party backend is auto-wrapped into its
                matching `Component`. A `Provider` registers one default
                Component per kind it serves that no Component claims,
                `outbox` aside. A zero-arg class is instantiated first. Any
                other async context manager is just lifecycled, and the
                caller keeps the reference.
                """,
            ),
        ],
    ) -> None:
        """Register an item to be lifecycled with the app.

        Four shapes are accepted:

        1. A `Component` instance: registered with `(kind, name)` lookup and
           exposed on `micro.<kind>`.
        2. A first-party backend (e.g. `RedisLockAdapter`): auto-wrapped
           into the matching `Component` (`Coordination` for lock backends,
           `Cache` for cache backends) before registration.
        3. A `Provider` (e.g. `RedisProvider`): always lifecycled. It also
           registers one default Component per kind it serves that no
           Component claims, `outbox` aside. The defaults are registered when
           the app first opens or reads its components, so a Component
           registered before then claims its kind wherever it comes in the
           calls, as in `Grelmicro(uses=[...])`.
        4. Any other async context manager: just lifecycled with the app,
           the caller keeps the reference.

        A bare class (no parens) is instantiated first, in the spirit of
        FastAPI's `Depends(dep)`, so `use(MemoryLockAdapter)` matches
        `use(MemoryLockAdapter())`.

        ```python
        # Auto-wrapped first-party backend
        micro.use(RedisLockAdapter())          # registered as (coordination, default)
        micro.use(RedisCacheAdapter())         # registered as (cache, default)

        # Provider on an empty app: default Component per served kind
        micro.use(RedisProvider("redis://localhost"))

        # Explicit Component when a non-default name is needed
        micro.use(Coordination(lock=RedisLockAdapter(), name="analytics"))

        # Plain async context manager: lifecycled only, caller holds reference
        tasks = Tasks()
        micro.use(tasks)
        ```

        Returns `None`. Mirrors FastAPI's `app.include_router(router)`
        pattern: pure side-effect registration. To access registered
        components, use the typed `micro.coordination` / `micro.cache`
        properties or `micro.get(kind, name)`. For plain async context
        managers, the caller already holds the reference.

        Raises:
            ComponentAlreadyRegisteredError: A different component is already
                registered under the same `(kind, name)` key, or a Provider
                default already holds the component's kind. Plain async
                context managers do not raise. They are appended.
            TypeError: If `item` is `None`. `Grelmicro(uses=[...])` skips a
                `None` entry, a single call does not.
        """
        if item is None:
            msg = (
                "use(None) registers nothing. Guard the call with `if`, or "
                "move the conditional into Grelmicro(uses=[...]), which "
                "skips None entries."
            )
            raise TypeError(msg)
        # A bare class (no parens) is instantiated with no arguments, in the
        # spirit of FastAPI's `Depends(dep)`: pass the reference, the framework
        # calls it. Useful for zero-arg adapters like `MemoryLockAdapter`.
        item = instantiate_if_class(item)
        if isinstance(item, Provider):
            self._use_provider(item)
            return
        # Resolve the item to a Component if possible: pass-through for Component
        # instances, auto-wrap for first-party backends, None for plain CMs.
        component: Component | None = (
            item
            if isinstance(item, Component)
            else _maybe_wrap_first_party_backend(item)
        )
        if component is None:
            # Plain async context manager: lifecycle only, no kind/name lookup.
            self._items.append(item)
            return
        registered_when = self._default_kinds.get(component.kind)
        if registered_when is not None:
            msg = (
                f"component kind {component.kind!r} already holds the default "
                f"of a Provider, registered when {registered_when}. Register "
                f"{type(component).__name__} before that."
            )
            raise ComponentAlreadyRegisteredError(msg)
        self._register_component(component)

    def _use_provider(self, provider: Provider) -> None:
        """Lifecycle a bare Provider and queue its default-Component registration.

        The Provider is always lifecycled here. Its default Components are
        built once, the first time the Provider is passed, and wait for
        `_register_provider_defaults`, so a Component registered before then
        wins its kind, whatever the order.

        Once the defaults have been registered, a new Provider registers its
        own right away, for the kinds nothing claims.

        Raises:
            ComponentAlreadyRegisteredError: The defaults have been registered,
                and a kind the new Provider would fill already holds one.
        """
        if any(bare is provider for bare in self._bare_providers):
            self._items.append(provider)
            return
        defaults = _default_components_for_provider(provider)
        name = type(provider).__name__
        if self._defaults_registered:
            for component in defaults:
                registered_when = self._default_kinds.get(component.kind)
                if registered_when is not None:
                    msg = (
                        f"{name} would fill component kind "
                        f"{component.kind!r}, which already holds the default "
                        f"of a Provider, registered when {registered_when}. "
                        f"Register {name} before that, or wrap it in the "
                        f"components it should serve."
                    )
                    raise ComponentAlreadyRegisteredError(msg)
        self._items.append(provider)
        self._bare_providers.append(provider)
        if self._defaults_registered:
            self._register_one_provider(
                provider, defaults, f"micro.use({name}) was called"
            )
            return
        self._pending_providers.append((provider, defaults))
        self._pending_kinds.update(component.kind for component in defaults)

    def _register_component(self, component: Component) -> None:
        """Index a Component under `(kind, name)` and append it for lifecycle.

        Raises:
            ComponentAlreadyRegisteredError: A different component already holds
                the same `(kind, name)` key, or a same-kind singleton is already
                registered.
        """
        key = (component.kind, component.name)
        existing = self._by_key.get(key)
        if existing is component:
            return
        if existing is not None:
            msg = (
                f"component {key!r} is already registered. "
                f"Construct a new Grelmicro or pick a different name."
            )
            raise ComponentAlreadyRegisteredError(msg)
        # Either side declaring the kind a singleton is enough. Checking only
        # the incoming component let a plain component of the same kind
        # register after a singleton, which is the case the guard exists for.
        # Read with `getattr` rather than as a protocol member: `Component` is
        # runtime-checkable, so a declared attribute would make every
        # third-party component that omits it fail `isinstance` and silently
        # fall through to the plain context-manager path.
        for other in self._by_key.values():
            if other.kind == component.kind and (
                getattr(component, "singleton", False)
                or getattr(other, "singleton", False)
            ):
                reason = getattr(
                    component, "singleton_reason", None
                ) or getattr(other, "singleton_reason", _SINGLETON_REASON)
                msg = (
                    f"component kind {component.kind!r} is a singleton "
                    f"and is already registered as {other.name!r}. "
                    f"{reason}."
                )
                raise ComponentAlreadyRegisteredError(msg)
        self._by_key[key] = component
        self._reindex()
        self._items.append(component)
        answer_for(component)

    def _register_provider_defaults(
        self,
        registered_when: Annotated[
            str,
            Doc(
                """
                What triggered the registration, such as `"the app opened"`.
                A later Component of a kind a default holds names it.
                """,
            ),
        ],
    ) -> None:
        """Auto-register default Components from the pending bare Providers.

        Runs when the app first opens or reads its components. Callers
        check `_pending_providers` first. Each kind a pending Provider serves gets one default-named
        Component wired to that Provider, unless an explicit Component already
        claims that kind. Explicit wins, the Provider fills the rest.

        Back-off is per kind, so a Component of an unrelated kind
        (`HealthChecks`, `Log`, `Trace`) leaves the provider defaults alone.

        Two or more pending Providers never fill defaults, because neither can
        be the default for a kind they both serve. The Providers stay pending
        while that raises, so every later read raises too.

        Raises:
            AmbiguousProviderError: Two or more bare Providers are pending with
                no explicit Component, so the default for each kind is
                ambiguous.
        """
        pending = self._pending_providers
        if len(pending) > 1:
            # Two Providers cannot both be the default for a shared kind, so
            # neither fills anything. With Components present the app is
            # wiring explicitly and they are lifecycle-only, without them
            # there is no way to guess and it is worth saying so.
            if not self._by_key:
                names = ", ".join(type(p).__name__ for p, _ in pending)
                msg = (
                    f"Grelmicro has multiple providers ({names}) with no "
                    f"components, so the default component for each kind is "
                    f"ambiguous. Wrap each provider in the components it "
                    f"should serve, for example Cache(provider) or "
                    f"RateLimiterComponent(provider)."
                )
                raise AmbiguousProviderError(msg)
            self._pending_providers = []
            self._pending_kinds = set()
            self._defaults_registered = True
            return
        provider, defaults = pending[0]
        self._pending_providers = []
        self._pending_kinds = set()
        self._defaults_registered = True
        self._register_one_provider(provider, defaults, registered_when)

    def _register_one_provider(
        self,
        provider: Provider,
        defaults: list[Component],
        registered_when: str,
    ) -> None:
        """Register every default Component whose kind nothing claims.

        A kind an explicit Component already holds is skipped, so an explicit
        choice is never overwritten. The provider stays lifecycled where it was
        listed, the Components borrow its client and are not lifecycled again.
        """
        claimed = {component.kind for component in self._by_key.values()}
        for component in defaults:
            if component.kind in claimed:
                continue
            self._register_component(component)
            self._default_kinds[component.kind] = registered_when
            self._provider_defaults[id(component)] = (
                component,
                provider.short_name,
            )

    def _default_of(self, component: Component) -> str | None:
        """Return the short name of the Provider `component` is the default of.

        Returns `None` for a Component that was registered explicitly.
        """
        entry = self._provider_defaults.get(id(component))
        if entry is None or entry[0] is not component:
            return None
        return entry[1]

    @overload
    def get[ComponentT: Component](
        self,
        kind: type[ComponentT],
        name: str = "default",
    ) -> ComponentT: ...

    @overload
    def get(self, kind: str, name: str = "default") -> Any: ...  # noqa: ANN401

    def get(
        self,
        kind: Annotated[
            str | type[Component],
            Doc(
                """
                The component class to resolve, such as `Cache` or
                `RateLimiterComponent`, which keeps the return type. Or the
                `kind` string on the registered component (`"coordination"`,
                `"cache"`, `"ratelimiter"`, `"circuitbreaker"`, `"log"`,
                `"trace"`, `"metrics"`, `"health"`), which returns `Any` and
                also resolves third-party kinds.
                """,
            ),
        ],
        name: Annotated[
            str,
            Doc(
                """
                Component instance name. `"default"` resolves the entry
                that also backs `micro.<kind>`: the one named `"default"`,
                or the sole entry of that kind when none is. Inside open
                `Bulkhead` scopes, an entry with the exact name wins first,
                innermost scope first, then the app. Only then does
                `"default"` take the sole entry of the innermost scope
                holding that kind, then of the app. Pass another name to
                resolve that registration, such as
                `Coordination(lock=backend, name="analytics")`. A name that
                matches no component raises.
                """,
            ),
        ] = "default",
    ) -> Any:
        """Resolve a registered component by `(kind, name)`.

        Pass the class to keep the type through resolution:

        ```python
        cache = micro.get(Cache)                          # -> Cache
        limiter = micro.get(RateLimiterComponent, "api")  # -> RateLimiterComponent
        ```

        Pass the kind string for a component grelmicro does not define, such
        as one a third-party package registers. That form returns `Any`,
        because the registration is dynamic and cannot be typed without a
        global registry:

        ```python
        mailer = micro.get("mailer")                      # -> Any
        ```

        Raises:
            ComponentNotRegisteredError: If no component matches.
        """
        if isinstance(kind, type):
            kind = kind.kind
        if kind in self._pending_kinds:
            self._register_provider_defaults(f"micro.get({kind!r}) was called")
        # `resolve_ambient` resolves the same way for the pattern hot path.
        # Change one and change the other.
        key = (kind, name)
        scope = _active_bulkhead.get(None)
        if scope is not None:
            component = scope.overrides.get(key)
            if component is None:
                component = self._by_key.get(key)
            if component is not None:
                return component
            if name == "default" and kind in scope.sole:
                # The innermost scope holding this kind decides the fallback.
                component = scope.sole[kind]
                if component is None:
                    raise self._not_registered(key)
                return component
        component = self._resolved.get(key)
        if component is not None:
            return component
        raise self._not_registered(key)

    def _not_registered(
        self, key: tuple[str, str]
    ) -> ComponentNotRegisteredError:
        """Build the error for a `get` that matches no component."""
        registered = sorted(self._by_key)
        if registered:
            hint = "Registered: " + ", ".join(repr(k) for k in registered)
        else:
            hint = "No components are registered"
        msg = (
            f"No component registered for {key!r}. {hint}. "
            f"Register one in Grelmicro(uses=[...])."
        )
        return ComponentNotRegisteredError(msg)

    def _reindex(self) -> None:
        """Rebuild `_resolved` after the registrations change."""
        self._resolved = with_sole_defaults(self._by_key)

    def fake(
        self,
        *,
        keep: Annotated[
            Sequence[Provider],
            Doc(
                """
                Providers to open for real although every component using
                them is faked, for a test that reaches one directly. Read
                when the fake opens the app.
                """,
            ),
        ] = (),
    ) -> _Fake:
        """Run the app on in-process stores, for a test.

        Enter it before the app opens and the next open, whoever does it,
        opens the app faked. That is the shape for an app wired with
        `install`, whose lifespan opens it:

        ```python
        with micro.fake(), TestClient(app) as client:
            ...
        ```

        Each registered `Coordination`, `Cache`, `RateLimiterComponent`, and
        `CircuitBreakerComponent` opens on a fresh `MemoryProvider`, under the
        same name. A Provider only those components use is left closed, so
        the test does not connect to it and no readiness check probes it. A
        listed `MemoryProvider` is left closed too, as the fresh one takes its
        place. One that a component left as is still borrows, such as the
        Postgres an `Outbox` stores in, opens as usual. The real components
        come back when the app closes, and the backend scope check does not
        run on the faked ones.

        A `JWTVerifier.discover` or an `OAuthClient` still calls its identity
        provider.

        `Log`, `Trace`, `Metrics`, and `HealthChecks` have no backend to fake,
        and `Outbox` carries handlers and a relay that a swap would drop.
        Override those by hand with `micro.override(...)`.

        Entered with `async with` on an app that is already open, it swaps
        the same components for the block instead. Its Providers are already
        open by then, so they stay open. Running jobs keep the store they
        took as their tasks started, so enter it before the app opens to
        fake their store.

        Raises:
            OutOfContextError: If entered with `with` on an app that is
                already open, which only `async with` can swap.
        """
        return _Fake(self, tuple(keep))

    @asynccontextmanager
    async def _fake_open_app(self) -> AsyncGenerator[None]:
        """Swap every fakeable component of the open app for the block."""
        from grelmicro.providers.memory import MemoryProvider  # noqa: PLC0415

        provider = MemoryProvider()
        replacements = _fake_components(self.components, provider)
        async with provider, self.override(*replacements):
            yield

    def _swap_in_fakes(self) -> None:
        """Replace fakeable components and skip the Providers left unused."""
        from grelmicro.providers.memory import MemoryProvider  # noqa: PLC0415

        memory = MemoryProvider()
        originals = [
            component
            for component in self._by_key.values()
            if component.kind in _FAKEABLE_KINDS
        ]
        replacements = {
            id(original): fake
            for original, fake in zip(
                originals, _fake_components(originals, memory), strict=True
            )
        }
        keep = {id(p): p for fake in self._fakes for p in fake.keep}
        items = [replacements.get(id(item), item) for item in self._items]
        in_use = {id(p) for item in items for p in _borrowed_providers(item)}
        # Only a Provider a faked component used is the fake's to close. One
        # the app's own code reaches directly stays open. A listed
        # `MemoryProvider` is the fake's too, as its store takes the place.
        candidates = [
            *(
                p
                for original in originals
                for p in _borrowed_providers(original)
            ),
            *(item for item in items if isinstance(item, MemoryProvider)),
        ]
        skipped = list(
            {
                id(p): p
                for p in candidates
                if id(p) not in in_use and id(p) not in keep
            }.values()
        )
        skipped_ids = {id(p) for p in skipped}
        listed = {id(item) for item in items}
        self._unfaked = _Unfaked(
            items=self._items,
            by_key=self._by_key,
            skipped=skipped,
        )
        self._items = [
            memory,
            *(p for p in keep.values() if id(p) not in listed),
            *(item for item in items if id(item) not in skipped_ids),
        ]
        self._by_key = {
            key: replacements.get(id(c), c) for key, c in self._by_key.items()
        }
        self._reindex()
        for provider in skipped:
            provider._skips += 1  # noqa: SLF001

    def _swap_out_fakes(self) -> None:
        """Put back what a faked open replaced, once the app is closed."""
        unfaked, self._unfaked = self._unfaked, None
        if unfaked is None:
            return
        for provider in unfaked.skipped:
            provider._skips -= 1  # noqa: SLF001
        if not unfaked.settled:
            # The open failed during setup, before anything could register.
            self._items = unfaked.items
            self._by_key = unfaked.by_key
            self._reindex()
            return
        # A registration made while the faked app was open is kept, as it
        # would be on a real run.
        added = {
            key: component
            for key, component in self._by_key.items()
            if unfaked.faked_by_key.get(key) is not component
        }
        self._items = [
            *unfaked.items,
            *(
                item
                for item in self._items
                if id(item) not in unfaked.faked_items
            ),
        ]
        self._by_key = {**unfaked.by_key, **added}
        self._reindex()

    @asynccontextmanager
    async def override(
        self,
        *components: Annotated[
            Component,
            Doc(
                """
                Components to install for the duration of the block. Each one
                shadows any component already registered under the same
                `(kind, name)` key. Original registrations are restored on
                exit, even if the block raises and even if one of these
                components fails to open.
                """,
            ),
        ],
    ) -> AsyncGenerator[None]:
        """Swap component registrations for a block, restore them on exit.

        Used in tests to substitute mock components:

        ```python
        async with micro:
            async with micro.override(Coordination(lock=MockLock())):
                await test_thing()
        ```

        The override is scoped to the surrounding `async with micro:` block.
        The new components are entered when the override block opens and exited
        in reverse order when it closes.

        Plain async context managers (registered via `use(item)` without a
        `kind`) cannot be overridden through this method. The caller already
        holds the reference and can substitute a mock at construction time.

        Raises:
            OutOfContextError: If called outside an open `async with micro:`
                block. The override needs an active app to scope to.
        """
        if self._exit_stack is None:
            msg = (
                "micro.override() found no open app to scope to. Call it "
                "inside `async with micro:`, so the swapped components close "
                "with the block."
            )
            raise OutOfContextError(msg)
        token = object()
        installed: list[tuple[str, str]] = []
        appended: list[Component] = []
        async with AsyncExitStack() as stack:
            # The index is mutated one component at a time, so the restore
            # has to cover the loop as well as the block. A component that
            # fails to open leaves the ones before it already installed.
            try:
                for component in components:
                    key = (component.kind, component.name)
                    if key not in self._override_layers:
                        self._override_bases[key] = self._by_key.get(key)
                    self._override_layers.setdefault(key, []).append(
                        (token, component)
                    )
                    installed.append(key)
                    self._by_key[key] = component
                    self._reindex()
                    if component not in self._items:  # pragma: no branch
                        self._items.append(component)
                        appended.append(component)
                    await stack.enter_async_context(component)
                yield
            finally:
                self._restore_overridden(token, installed, appended)

    def _restore_overridden(
        self,
        token: object,
        installed: list[tuple[str, str]],
        appended: list[Component],
    ) -> None:
        """Take one override's components back out of the index.

        Each key returns to the innermost override still open on it, or to
        what it held before the first one. Overrides may close in any order.
        """
        for key in dict.fromkeys(installed):
            layers = [
                layer
                for layer in self._override_layers.get(key, ())
                if layer[0] is not token
            ]
            if layers:
                self._override_layers[key] = layers
                self._by_key[key] = layers[-1][1]
                continue
            self._override_layers.pop(key, None)
            base = self._override_bases.pop(key, None)
            if base is None:
                self._by_key.pop(key, None)
            else:
                self._by_key[key] = base
        for component in appended:
            if component in self._items and all(
                component is not layer[1]
                for layers in self._override_layers.values()
                for layer in layers
            ):
                self._items.remove(component)
        self._reindex()

    def describe(
        self,
        app: Annotated[  # noqa: ANN401
            Any,
            Doc(
                """
                The Starlette, FastAPI, or FastStream application this app is
                installed on. Pass it to include the ambient binding check,
                which catches a forgotten `micro.install(app)`. Omit it for a
                service with no web framework.
                """,
            ),
        ] = None,
    ) -> AppReport:
        """Return a structured report of what this app is wired with.

        Answers what got wired, from what, reachable how far, and configured
        with what. Credential-like values are masked.

        ```python
        report = micro.describe()

        assert report.ok
        assert [c.kind for c in report.components] == ["cache", "coordination"]
        ```

        Passing the app adds `endpoints`, one row per route saying what
        each registered component does to it, which answers "what happens
        to `GET /products`" without reading five registrations:

        ```python
        report = micro.describe(app)

        for endpoint in report.endpoints:
            print(endpoint.method, endpoint.path, endpoint.applies)
        ```

        `python -m grelmicro check` renders the same report and turns its
        checks into an exit code. Read more in the [Wiring an App](../wiring.md) docs.
        """
        from grelmicro._describe import build_report  # noqa: PLC0415

        if self._pending_providers:
            self._register_provider_defaults("micro.describe() was called")
        report = build_report(self, app)
        health = self._health_check()
        extra = () if health is None else (health,)
        if app is None:
            return replace(report, checks=(*report.checks, *extra))
        return replace(
            report,
            checks=(*report.checks, self._ambient_check(app), *extra),
        )

    def describe_config(self) -> ConfigReport:
        """Return every configuration value in effect, and where it came from.

        One report per configured object, each with one row per field: the
        value, the source that supplied it, and each value that was set for
        it and lost. Look an object up with `of()`:

        ```python
        report = micro.describe_config()

        lease = report.of(lock)["lease_duration"]
        assert lease.source == "env"
        assert lease.variable == "GREL_LOCK_CART_LEASE_DURATION"

        print(report.render())
        ```

        It covers the providers, the registered components and every live
        pattern, such as `Lock("cart")`. A pattern is process-wide, so the
        report also lists patterns this app did not build. A pattern built
        with `from_config` is not listed, as `ExternalConfig` does not
        reconfigure it.

        A credential is never shown: a value of a secret type, the
        password in a URL and every value from the `secrets=` source of
        `ExternalConfig` are masked. Each config keeps what it was
        resolved from when it is built, which costs a construction a few
        microseconds and a request nothing. The report is worked out when
        this is called, and reads no environment. Read more in the
        [Configuration](../config.md#see-where-a-value-came-from) docs.
        """
        from grelmicro._config_report import build_config_report  # noqa: PLC0415

        if self._pending_providers:
            self._register_provider_defaults(
                "micro.describe_config() was called"
            )
        return build_config_report(self)

    def _unserved_health(self) -> _UnservedHealth | None:
        """Return the registered `HealthChecks` nothing serves.

        Returns `None` when no installed app serves HTTP, since a probe
        then has no route to miss.
        """
        listings = [
            listing
            for read in self._health_readers
            if (listing := read()) is not None
        ]
        if not listings:
            return None
        try:
            default = self.get("health", "default")
        except ComponentNotRegisteredError:
            default = None
        ops_servers: list[Any] = [
            component
            for component in self.components
            if getattr(component, "kind", None) == "ops"
        ]
        ops_server = any(server.config.enabled for server in ops_servers)
        missing = unserved(
            (
                component
                for component in self.components
                if getattr(component, "kind", None) == "health"
            ),
            default,
            itertools.chain.from_iterable(listings),
            ops_server=(
                self._by_key.get(("health", "default")) if ops_server else None
            ),
        )
        return _UnservedHealth(
            missing, default, ops_off=bool(ops_servers) and not ops_server
        )

    def _report_unserved_health(self) -> None:
        """Warn and log about each registered `HealthChecks` nothing serves.

        Quiet in `development` and `test`.
        """
        if self._environment in QUIET_ENVIRONMENTS:
            return
        found = self._unserved_health()
        if found is None or not found.missing:
            return
        message = diagnostic(HEALTH_NOT_SERVED, found.message())
        warnings.warn(
            message, HealthNotServedWarning, skip_file_prefixes=(_PACKAGE_DIR,)
        )
        defer_report(
            functools.partial(
                _logger.warning,
                message,
                extra={"diagnostic": HEALTH_NOT_SERVED},
            )
        )

    def _health_check(self) -> CheckReport | None:
        """Return the served-health check, or `None` with no HTTP app installed."""
        from grelmicro._describe import CheckReport  # noqa: PLC0415

        found = self._unserved_health()
        if found is None:
            return None
        if found.missing:
            return CheckReport(
                name=HEALTH_NOT_SERVED, status="warn", detail=found.message()
            )
        return CheckReport(
            name=HEALTH_NOT_SERVED,
            status="ok",
            detail="every registered HealthChecks has its endpoints served",
        )

    def _ambient_check(self, app: object) -> CheckReport:
        """Return the ambient binding check for `app`.

        A framework this app does not recognize is reported rather than
        raised, because `describe` answers questions and never blocks.
        """
        from grelmicro._describe import CheckReport  # noqa: PLC0415

        try:
            bound = self.check_ambient_binding(app)
        except TypeError as exc:
            return CheckReport(
                name="ambient-binding", status="warn", detail=str(exc)
            )
        if bound:
            return CheckReport(
                name="ambient-binding",
                status="ok",
                detail="patterns resolve their backend inside request handlers",
            )
        return CheckReport(
            name="ambient-binding",
            status="fail",
            detail=(
                "ambient components are registered but the binding middleware "
                "is missing, so a pattern that omits backend= raises "
                "OutOfContextError on every request. Call micro.install(app)"
            ),
        )

    @property
    def components(self) -> tuple[Component, ...]:
        """Registered `Component` instances in registration order.

        Plain async context managers passed to `use(...)` are not included.
        Useful for `/healthz`-style introspection that prints what is wired
        up on the running app.
        """
        if self._pending_providers:
            self._register_provider_defaults("micro.components was read")
        return tuple(self._by_key.values())

    @property
    def providers(self) -> tuple[Provider, ...]:
        """Active `Provider` instances, in registration order, deduped by identity.

        Includes Providers listed in `uses=` and those borrowed by a
        Component without being listed, such as the one in
        `Outbox(PostgresProvider(...))`. A borrowed Provider is listed before
        the app opens too, just before the first Component that holds it. One
        Provider feeding several Components appears once. Useful for
        introspection and for `HealthChecks(provider_checks=...)`, which
        registers a `provider:{short_name}` check per entry.
        """
        if self._pending_providers:
            self._register_provider_defaults("micro.providers was read")
        seen: dict[int, Provider] = {}
        for item in _with_shared_providers(self._items):
            if isinstance(item, Provider) and id(item) not in seen:
                seen[id(item)] = item
        return tuple(seen.values())

    @property
    def coordination(self) -> Coordination:
        """The registered `Coordination` component.

        Resolves the default-named entry, or the sole entry of kind
        `coordination`.
        """
        return self._kind("coordination")

    @property
    def cache(self) -> Cache:
        """The registered `Cache` component (default-named, or sole entry of kind `cache`)."""
        return self._kind("cache")

    @property
    def log(self) -> Log:
        """The registered `Log` component (default-named, or sole entry of kind `log`)."""
        return self._kind("log")

    @property
    def trace(self) -> Trace:
        """The registered `Trace` component (default-named, or sole entry of kind `trace`)."""
        return self._kind("trace")

    @property
    def metrics(self) -> Metrics:
        """The registered `Metrics` component (default-named, or sole entry of kind `metrics`)."""
        return self._kind("metrics")

    @property
    def health(self) -> HealthChecks:
        """The registered `HealthChecks` component.

        Resolves the default-named entry, or the sole entry of kind `health`.
        """
        return self._kind("health")

    @property
    def outbox(self) -> Outbox:
        """The registered `Outbox` component (default-named, or sole entry of kind `outbox`)."""
        return self._kind("outbox")

    @property
    def ratelimiter(self) -> RateLimiterComponent:
        """The registered `RateLimiterComponent`.

        Resolves the default-named entry, or the sole entry of kind
        `ratelimiter`.
        """
        return self._kind("ratelimiter")

    @property
    def circuitbreaker(self) -> CircuitBreakerComponent:
        """The registered `CircuitBreakerComponent`.

        Resolves the default-named entry, or the sole entry of kind
        `circuitbreaker`.
        """
        return self._kind("circuitbreaker")

    def _kind(self, name: str) -> Any:  # noqa: ANN401
        """Resolve a typed `micro.<kind>` property.

        Registers the pending Provider defaults first when one of them holds
        `name`.
        """
        if name in self._pending_kinds:
            self._register_provider_defaults(f"micro.{name} was read")
        component = self._resolved.get((name, "default"))
        if component is not None:
            return component
        return self._resolve_kind(name)

    def _resolve_kind(self, name: str) -> Any:  # noqa: ANN401
        """Shared resolution logic for typed properties and `__getattr__`."""
        component = self.__dict__.get("_resolved", {}).get((name, "default"))
        if component is not None:
            return component
        by_key = self.__dict__.get("_by_key", {})
        cls = type(self).__name__
        names = sorted(n for (k, n) in by_key if k == name)
        if names:
            msg = (
                f"{cls!r} has multiple {name!r} components ({names}), "
                f"none named 'default'. Use micro.get({name!r}, <name>)."
            )
            raise AttributeError(msg)
        msg = f"{cls!r} object has no component of kind {name!r}"
        raise AttributeError(msg)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        """Resolve `micro.<kind>` to the registered component of that kind.

        Falls through to `_resolve_kind` (used by typed properties for
        first-party components and by ad-hoc lookup for third-party components).

        Resolution order:

        1. The component registered as `(kind, "default")` if present.
        2. The sole entry of that kind if exactly one is registered.
        3. Otherwise raises `AttributeError`.

        Returns `Any` so callers can invoke component-specific methods on
        third-party components without per-call casts. First-party components
        (`sync`, `cache`) are typed via dedicated properties.

        Use `micro.get(kind, name)` for explicit name-based resolution.
        """
        return self._resolve_kind(name)

    def install(
        self,
        app: Annotated[  # noqa: ANN401
            Any,
            Doc(
                """
                A Starlette, FastAPI, or FastStream application. The framework
                is detected from the object's shape, so the same call wires any
                of them.
                """,
            ),
        ],
        *,
        ambient: Annotated[
            bool,
            Doc(
                """
                Wire per-handler ambient binding so `Lock(...)`, `@cached`,
                `RateLimiter...`, and the other patterns resolve through
                `Grelmicro.current()` inside request handlers and message
                subscribers. Default `True`. Pass `False` when handlers always
                pass an explicit `backend=` and the binding is not needed.
                """,
            ),
        ] = True,
    ) -> None:
        """Wire the app lifecycle and ambient binding in one call.

        Opens `async with micro:` alongside the framework's own lifecycle, so
        components are registered before any request or message is handled and
        closed on shutdown. A custom lifespan already passed to the framework
        keeps running, chained around this one.

        When `ambient` is `True` (the default), each request handler or message
        subscriber runs with this app bound as `Grelmicro.current()`, so
        patterns that omit `backend=` resolve ambiently. It adds one
        middleware that sets a context variable and changes nothing a client
        can see.

        Nothing else about how the framework answers a request changes.
        Register `ErrorResponses()` to have grelmicro's rejections rendered
        as RFC 9457 responses, `IdempotentRequests()` to have repeated
        requests replayed, and `Trace()` to have requests auto-instrumented.
        All three are wired here, and only because they were registered.

        ```python
        from fastapi import FastAPI

        from grelmicro import Grelmicro

        micro = Grelmicro(uses=[...])
        app = FastAPI()
        micro.install(app)
        ```

        Raises:
            TypeError: If `app` is not a recognized Starlette, FastAPI, or
                FastStream application.
            MiddlewarePlacementError: If `AuthenticatedRequests` is
                registered and the app's integration cannot add its
                middleware, before anything is wired.
        """
        integration = load_integration(app)
        if integration is None:
            raise TypeError(
                _unsupported_framework_message("micro.install", app)
            )
        if self._pending_providers:
            self._register_provider_defaults("micro.install(app) was called")
        if self._installed(app):
            return
        self._refuse_unauthenticated(app, integration)
        integration.install(app, self, ambient=ambient)
        framework = framework_of(app)
        if framework is not None:  # pragma: no branch
            self._frameworks.add(framework)
        errors = next(
            (
                component
                for component in self.components
                if getattr(component, "kind", None) == "error_responses"
            ),
            None,
        )
        if errors is not None:
            # Registering `ErrorResponses()` is the opt-in. grelmicro changes
            # how your framework answers an error only because you asked, and
            # the component carries which format it answers in.
            #
            # Feature-detected rather than passed to `install`, whose
            # signature is frozen so an integration written for an older
            # release keeps working. A framework that serves no HTTP simply
            # does not carry the attribute.
            wire = getattr(integration, "install_error_responses", None)
            if wire is not None:
                wire(app, errors)
        middleware = [
            component
            for component in self.components
            if hasattr(component, "asgi_middleware")
        ]
        if middleware:
            # A component that carries `asgi_middleware()` asks for one, and
            # the integration adds it the way its framework takes one. Also
            # feature-detected, so a framework serving no HTTP, which carries
            # no `install_middleware`, is skipped rather than named.
            wire_middleware = getattr(integration, "install_middleware", None)
            if wire_middleware is not None:
                wire_middleware(app, middleware)
        self._report_undeclared_routes(app, integration)
        self._install_route_gate(app, integration, errors)
        self._check_request_transactions(app, integration)
        endpoints = getattr(integration, "health_endpoints", None)
        if endpoints is not None:
            self._health_readers.append(_HealthReader.of(app, endpoints))
        # Marked once the wiring holds, so a retry after a failure wires.
        marks, key = self._install_marks(app)
        marks.add(key)

    def _check_request_transactions(
        self, app: object, integration: Integration
    ) -> None:
        """Refuse the routes a request transaction cannot hold.

        A component that runs requests in a transaction refuses what it
        cannot hold. The integration checks again when the app starts, for
        a route added after `install`. Feature-detected, like the other
        hooks.

        Raises:
            RuntimeError: Naming the route and the fix.
        """
        check = getattr(integration, "_check_request_transactions", None)
        if check is not None:
            check(app, self.components)

    def _install_route_gate(
        self,
        app: object,
        integration: Integration,
        errors: object,
    ) -> None:
        """Gate every route the integration dispatches to, when one can.

        A component that carries `route_gate()` hands out the gate, and the
        integration's `install_route_gate(app, gate)` wraps each route with
        it. `route_declarations(app)` lists the same routes, each of which
        must then carry a gate, now and when the app starts. Both are
        feature-detected, like `install_middleware`. Without
        `install_route_gate` no route is gated, and the listing is not
        checked. A first-party
        integration may carry `_routed_middleware(app)` too, listing the
        middleware the app runs once its router matched a route.

        Without such a gate, a component that carries `_answer_at_route()`
        runs at each route through an open gate, which refuses nothing.

        Raises:
            RuntimeError: If a route the integration lists carries no gate.
        """
        wire = getattr(integration, "install_route_gate", None)
        listed = getattr(integration, "route_declarations", None)
        if wire is None:
            return
        listing = None if listed is None else functools.partial(listed, app)
        gating: Any = next(
            (
                component
                for component in self.components
                if hasattr(component, "route_gate")
            ),
            None,
        )
        reading = getattr(integration, "_routed_middleware", None)
        routed = () if reading is None else tuple(reading(app))
        gate = None
        if gating is not None:
            gate = gating.route_gate(
                app,
                errors,
                answering=answering_middleware(self.components),
                routed=routed,
            )
        if gate is not None:
            wire(app, gate)
            gate.hold(listing=listing)
            return
        self._open_routes(app, wire, listing, routed)

    def _open_routes(
        self,
        app: object,
        wire: Callable[[object, Any], None],
        listing: Callable[[], Iterable[Any]] | None,
        routed: tuple[tuple[Any, Mapping[str, Any]], ...],
    ) -> None:
        """Run each component carrying `_answer_at_route()` at the routes of `app`.

        `wire` wraps each route of `app` with an open gate. The gate refuses
        nothing, and carries the route's declaration to those components.
        A component whose middleware is among the `routed` middleware the
        app runs behind its router is left to answer there.

        Raises:
            RuntimeError: If a route the integration lists carries no gate.
        """
        behind = {middleware for middleware, _ in routed}
        answering = [
            answer
            for component in self.components
            if (answer := getattr(component, "_answer_at_route", None))
            is not None
            and cast("Any", component).asgi_middleware()[0] not in behind
        ]
        if not answering:
            return
        from grelmicro.http._gate import OpenGate  # noqa: PLC0415

        gate = OpenGate()
        wire(app, gate)
        gate.hold(listing=listing)
        for answer in answering:
            answer(app, gate)

    def _refuse_unauthenticated(
        self, app: object, integration: Integration
    ) -> None:
        """Refuse an app whose integration cannot add `AuthenticatedRequests`.

        An integration without `install_middleware` adds no middleware, so
        no request would be authenticated. An app its integration says
        serves no HTTP, where `health_endpoints(app)` returns `None`, is
        not refused.

        Raises:
            MiddlewarePlacementError: Naming the integration and the hooks
                to ship.
        """
        if hasattr(integration, "install_middleware") or not any(
            getattr(component, "asgi_authenticates", False)
            for component in self.components
        ):
            return
        endpoints = getattr(integration, "health_endpoints", None)
        if endpoints is not None and endpoints(app) is None:
            return
        msg = diagnostic(
            MIDDLEWARE_PLACEMENT,
            f"AuthenticatedRequests is registered, and the integration for "
            f"{framework_of(app)} has no install_middleware, so no request to "
            f"the app would be authenticated. Ship install_middleware, "
            f"install_route_gate and route_declarations in the integration.",
        )
        raise MiddlewarePlacementError(msg)

    def _report_undeclared_routes(
        self, app: object, integration: Integration
    ) -> None:
        """Warn when the app authenticates requests and its integration gates no route.

        An integration serving HTTP without `install_route_gate` declares no
        route that serves a caller with no credential, so every route needs
        one, a route declaring `Anonymous()` included.
        """
        if not serves_http(integration) or hasattr(
            integration, "install_route_gate"
        ):
            return
        if not any(
            getattr(component, "asgi_authenticates", False)
            for component in self.components
        ):
            return
        report_diagnostic(
            ROUTES_NOT_DECLARED,
            f"AuthenticatedRequests is installed on a {framework_of(app)} app "
            f"whose integration has no install_route_gate, so every route "
            f"answers 401 to a request without a credential, a route "
            f"declaring Anonymous() included. Ship install_route_gate and "
            f"route_declarations in the integration.",
            RoutesNotDeclaredWarning,
        )

    def _install_marks(self, app: object) -> tuple[WeakSet[object], object]:
        """Return where `app` records what wired it, and the key to record.

        With a `state`, the app holds the `Grelmicro` apps that wired it,
        which also covers a Litestar app that cannot be weakly referenced.
        An app with no `state`, such as FastStream, is held by this
        `Grelmicro` instead, so each such app is tracked on its own.
        """
        state = getattr(app, "state", None)
        if state is None:
            return self._installed_on, app
        marks = getattr(state, _INSTALLED_MARK, None)
        if marks is None:
            marks = WeakSet()
            setattr(state, _INSTALLED_MARK, marks)
        return marks, self

    def _installed(self, app: object) -> bool:
        """Return whether this app already wired `app`."""
        marks, key = self._install_marks(app)
        return key in marks

    def _ambient_component_labels(self, registered_when: str) -> list[str]:
        """Return sorted `kind:name` labels of registered ambient components.

        Pending Provider defaults are registered first, naming
        `registered_when`.
        """
        if self._pending_providers:
            self._register_provider_defaults(registered_when)
        return sorted(
            f"{component.kind}:{component.name}"
            for component in self._by_key.values()
            if component.kind in _AMBIENT_KINDS
        )

    def _on_ambient_disabled(self) -> None:
        """Warn or raise when `install(ambient=False)` leaves patterns unbound.

        Called by an integration's `install` when the per-request binding is
        skipped. With ambient-resolving components registered, patterns that
        omit `backend=` would raise `OutOfContextError` on every request.
        Reported as a `UserWarning`, or as `AmbientBindingError` when the app
        was built with `strict=True`, matching the warn-or-raise policy of the
        provider-lifecycle check.
        """
        labels = self._ambient_component_labels("micro.install(app) was called")
        if not labels:
            return
        import warnings  # noqa: PLC0415

        msg = (
            f"install(app, ambient=False) skips the per-request binding, but "
            f"these components resolve their backend ambiently: "
            f"{', '.join(labels)}. A pattern that omits backend= will raise "
            f"OutOfContextError on every request. Keep ambient=True (the "
            f"default) or pass backend= explicitly at each call site."
        )
        msg = diagnostic(AMBIENT_BINDING, msg)
        if self._strict:
            raise AmbientBindingError(msg)
        warnings.warn(msg, AmbientBindingWarning, stacklevel=3)

    def check_ambient_binding(
        self,
        app: Annotated[  # noqa: ANN401
            Any,
            Doc("A Starlette, FastAPI, or FastStream application."),
        ],
    ) -> bool:
        """Return whether ambient pattern resolution is wired for `app`.

        Returns `True` when this app registers no ambient-resolving components
        (nothing needs binding) or when the binding middleware is installed on
        `app` by `micro.install(app)`. Returns `False` when ambient components
        are registered but the middleware is missing, or when another
        `Grelmicro` app installed it, so a `Lock(...)`,
        `@cached`, `RateLimiter...`, or `CircuitBreaker(...)` that omits
        `backend=` would raise `OutOfContextError` on every request.

        Call it in a test to catch a forgotten `micro.install(app)` before it
        reaches production, where the failure only surfaces on the first
        affected request:

        ```python
        def test_ambient_binding_is_wired() -> None:
            assert micro.check_ambient_binding(app)
        ```

        Raises:
            TypeError: If `app` is not a recognized Starlette, FastAPI, or
                FastStream application and ambient components are registered.
        """
        if not self._ambient_component_labels(
            "micro.check_ambient_binding(app) was called"
        ):
            return True
        integration = load_integration(app)
        if integration is None:
            raise TypeError(
                _unsupported_framework_message("check_ambient_binding", app)
            )
        return bool(integration.is_bound(app)) and not self._installed_by_other(
            app
        )

    def _installed_by_other(self, app: object) -> bool:
        """Return whether only other `Grelmicro` apps ran `install` on `app`.

        Read from the marks an app with a `state` holds. An app with no
        `state` holds none, so it answers `False`.
        """
        state = getattr(app, "state", None)
        if state is None:
            return False
        marks: WeakSet[object] | None = getattr(state, _INSTALLED_MARK, None)
        return marks is not None and bool(marks) and self not in marks

    def _bind_current(self) -> Any:  # noqa: ANN401
        """Set this app as `current()` for the running task, return a reset token.

        Used by an integration (the FastAPI middleware) to propagate the
        active app into a request task that runs outside the
        `async with micro:` block. Pair every call with `_reset_current`.
        """
        return _current_micro.set(self)

    @staticmethod
    def _reset_current(token: Any) -> None:  # noqa: ANN401
        """Reset the `current()` binding from a `_bind_current` token."""
        _current_micro.reset(token)

    def _owns_global_state(self) -> bool:
        """Return True if any registered item configures process-global state."""
        return any(_item_owns_global_state(item) for item in self._items)

    def _instrument_providers(self) -> None:
        """Auto-instrument active providers and used libraries per `Trace(instrument=...)`.

        Runs after every item is open, so provider clients exist and the
        `TracerProvider` is installed. Instruments grelmicro-managed providers
        per client, then sweeps every installed OpenTelemetry library
        instrumentor so a library the app uses through its own client (a
        SQLAlchemy or asyncpg engine, an httpx client) is traced without a
        grelmicro provider. The framework integration instruments itself
        separately in `micro.install(app)`.
        """
        component = next(
            (
                item
                for item in self.components
                if getattr(item, "kind", None) == "trace"
            ),
            None,
        )
        if component is None:
            return
        if not cast("Trace", component).active:
            # Auto-disabled Trace installs no provider, so there is nothing to
            # bind auto-instrumentation to. The directive is still validated:
            # otherwise a bad one opens cleanly in development, where no
            # endpoint is set, and first raises on the deploy that sets one.
            #
            # Only the map values are checked, never the names. The set of
            # valid names includes `installed_instrumentors()`, which reads
            # entry points and so answers differently per image. Checking
            # names here would refuse a directive that is correct in
            # production because a dev or CI image lacks the optional
            # `opentelemetry-instrumentation-*` package, and this branch runs
            # in exactly those images.
            from grelmicro.trace._autoinstrument import (  # noqa: PLC0415
                validate_directive as _validate_directive,
            )

            _validate_directive(
                cast("Trace", component).instrument,
                set(),
                check_names=False,
            )
            return
        from grelmicro.trace._autoinstrument import (  # noqa: PLC0415
            KNOWN_FRAMEWORKS,
            installed_instrumentors,
            instrument_libraries,
            instrument_providers,
            provider_library_name,
            uninstrument_libraries,
            uninstrument_providers,
            validate_directive,
        )

        trace = cast("Trace", component)
        directive = trace.instrument
        providers = self.providers
        known = (
            {provider.short_name for provider in providers}
            | KNOWN_FRAMEWORKS
            | installed_instrumentors()
        )
        validate_directive(directive, known)
        # A managed provider owns its library (Redis per client, Postgres ->
        # asyncpg), and an installed app's integration owns its framework.
        # Exclude both from the sweep so the same calls are not instrumented
        # twice.
        exclude = self._frameworks | {
            provider_library_name(provider.short_name) for provider in providers
        }
        instrumented = instrument_providers(
            providers, trace.provider, directive
        )
        libraries = instrument_libraries(
            trace.provider, directive, exclude=exclude
        )
        if self._exit_stack is not None:  # pragma: no branch
            if instrumented:
                self._exit_stack.callback(uninstrument_providers, instrumented)
            if libraries:
                self._exit_stack.callback(uninstrument_libraries, libraries)

    async def __aenter__(self) -> Self:
        """Open every registered item in dependency order.

        Items open in registration order, except that a Provider opens before
        the Components that borrow it, and `Outbox` then `Tasks` open after
        everything else.

        The active-app `ContextVar` is set before entries so items can call
        `Grelmicro.current()` from their `__aenter__`. On partial-startup
        failure, the token is reset before unwinding.
        """
        if self._exit_stack is not None:
            raise OutOfContextError(_ALREADY_OPEN)
        if self._pending_providers:
            self._register_provider_defaults("the app opened")
        with _active_apps_lock:
            if (
                not self._allow_multiple
                and self._owns_global_state()
                and any(
                    app._owns_global_state()  # noqa: SLF001
                    for app in _active_apps
                )
            ):
                raise MultipleActiveAppsError
            _active_apps.append(self)
        self._scoped_uses.clear()
        self._scoped_opened.clear()
        self._app_opened.clear()
        self._opening_items.clear()
        self._closing = False
        try:
            self._prepare_open()
            self._exit_stack = AsyncExitStack()
            await self._exit_stack.__aenter__()
            self._token = _current_micro.set(self)
            for item in self._items:
                # Held across the entry, not just the test: a `Bulkhead`
                # scope opening the same item from another task would
                # otherwise pass the test while this one is still inside
                # `__aenter__`, and open it a second time.
                async with _opening_lock(self, item):
                    if _opened_key(item) in self._scoped_opened:
                        continue
                    await self._exit_stack.enter_async_context(item)
                    self._app_opened.add(_opened_key(item))
            self._instrument_providers()
            self._opened = True
            self._report_unserved_health()
        except BaseException:
            self._closing = True
            self._opened = False
            if self._token is not None:
                _current_micro.reset(self._token)
            self._token = None
            try:
                if self._exit_stack is not None:
                    await self._exit_stack.__aexit__(*_sys_exc_info_or_none())
            finally:
                # Released only once every item has closed.
                with _active_apps_lock:
                    if self in _active_apps:  # pragma: no branch
                        _active_apps.remove(self)
                # Cleared even when an item fails to close, so a stale resume
                # index cannot survive into the next run.
                self._exit_stack = None
                self._scoped_uses.clear()
                self._scoped_opened.clear()
                self._app_opened.clear()
                self._opening_items.clear()
                self._swap_out_fakes()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Close every item in the reverse of the order it opened in (LIFO)."""
        if self._exit_stack is None:
            msg = (
                "This Grelmicro app is not open, so there is nothing to "
                "close. Open it with `async with micro:`, or let "
                "micro.install(app) open and close it with the app."
            )
            raise OutOfContextError(msg)
        self._closing = True
        self._opened = False
        try:
            # Keep `Grelmicro.current()` resolvable during teardown so items
            # that consult it from `__aexit__` still see the active app.
            return await self._exit_stack.__aexit__(exc_type, exc, tb)
        finally:
            if self._token is not None:  # pragma: no branch
                _current_micro.reset(self._token)
                self._token = None
            with _active_apps_lock:
                if self in _active_apps:  # pragma: no branch
                    _active_apps.remove(self)
            self._exit_stack = None
            self._scoped_uses.clear()
            self._scoped_opened.clear()
            self._app_opened.clear()
            self._opening_items.clear()
            self._swap_out_fakes()

    def _prepare_open(self) -> None:
        """Settle what this open enters, and check its backends.

        With no tier declared, it logs that the production checks are off,
        through `Log` when the app registers one.

        An armed `fake()` swaps its components in first, and the scope check
        is skipped on a faked app, whose memory stores are the point.
        """
        if self._fakes:
            self._swap_in_fakes()
        self._discover_shared_providers()
        self._order_providers_before_dependents()
        self._open_runners_last()
        self._resolve_provider_sharing()
        if self._environment is None:
            report_undeclared_environment(
                deferred=any(
                    getattr(item, "kind", None) == "log" for item in self._items
                )
            )
        if self._unfaked is None:
            report_unmet_requirements(
                unmet_requirements(
                    self._items,
                    recorded_bindings(),
                    components=self._resolved,
                ),
                self._environment,
            )
        else:
            self._unfaked = replace(
                self._unfaked,
                settled=True,
                faked_items=frozenset(id(item) for item in self._items),
                faked_by_key=dict(self._by_key),
            )

    def _discover_shared_providers(self) -> None:
        """Adopt Providers reachable from components but absent from `uses=`.

        A Component built as `Coordination(provider)` borrows the provider's
        client but does not own its lifecycle. When that provider is not listed
        in `uses=`, discover it here and lifecycle it once, inserted just before
        the first Component that holds it. One Provider feeds many Components
        without the user repeating it in `uses=`:

        ```python
        micro = Grelmicro(uses=[Coordination(redis), Cache(redis)])  # adopted
        ```

        A `Coordination` holds four backends (lock, read-write lock, leader
        election and schedule), each able to borrow its own Provider, so all
        are walked and each borrowed Provider is adopted.

        Providers the user already listed are left untouched, so their declared
        order still applies and the ordering check in
        `_order_providers_before_dependents` still repairs a late listing. Adapters
        that own their provider (built from env, no user instance) are handled
        by `_resolve_provider_sharing`.
        """
        self._items = _with_shared_providers(self._items)

    def _resolve_provider_sharing(self) -> None:
        """Dedupe implicitly-owned providers by `(class, env_prefix)`.

        Walks registered items in order. The first adapter that owns a
        provider keeps ownership and lifecycle responsibility. Later
        adapters with the same `(provider_class, env_prefix)` key are
        rebound to the same provider instance via `_rebind_provider`,
        so a single connection pool feeds every consumer.

        Adapters that received an explicit `provider=` instance are
        left alone: their lifecycle is the caller's responsibility.
        """
        _share_owned_providers(self._items)

    def _order_providers_before_dependents(self) -> None:
        """Move a listed Provider ahead of the Component that borrows it.

        A Component built with `Coordination(provider)` borrows the provider's
        client but does not lifecycle it, and `Grelmicro.__aenter__` enters
        items in list order. A Provider listed *after* its Component would open
        too late, and one with lazy resources (`PostgresProvider` builds its
        pool on `__aenter__`) then raises `OutOfContextError`.

        A Provider absent from `uses=` is already adopted and inserted ahead of
        its Component by `_discover_shared_providers`. Leaving the listed case
        broken would mean listing a Provider is worse than omitting it, so it is
        reordered the same way. `uses=` declares what the app is made of, and
        grelmicro opens it in dependency order.

        `Grelmicro(strict=True)` still raises `LifecycleOrderError`, for callers
        who want the list they wrote to be the list that runs.
        """
        _order_providers_first(self._items, strict=self._strict)

    def _open_runners_last(self) -> None:
        """Open the outbox and then the tasks after every other item.

        `Tasks` fires a task and `Outbox` hands out a waiting message as soon
        as they open, and that code resolves its backends through the app.
        They open after everything else, so the first run finds every backend
        open and its tables created, and they close first.
        """
        _order_runners_last(self._items)


class _ProviderBorrower(Protocol):
    """A backend that holds a Provider and can be rebound onto a shared one.

    Every first-party adapter that accepts `provider=` exposes these three
    members. `Grelmicro` reads them to adopt, dedupe, and rebind Providers.
    """

    _provider: Provider
    _owns_provider: bool

    def _rebind_provider(self, provider: Provider) -> None:
        """Swap the underlying provider."""
        ...


def _iter_provider_backends(item: object) -> list[object]:
    """Return the provider-holding backends to inspect for `item`.

    Most components expose one backend via `backend`. A `Coordination`
    component holds one per entry in `COORDINATION_BACKENDS`, any of which may
    own or borrow a Provider, so all present ones are returned. A plain item
    with no backend is inspected directly.
    """
    from grelmicro.coordination._component import (  # noqa: PLC0415
        COORDINATION_BACKENDS,
    )

    backends = [
        getattr(item, f"_{slot.keyword}_backend", None)
        for slot in COORDINATION_BACKENDS
    ]
    if any(backend is not None for backend in backends):
        return [backend for backend in backends if backend is not None]
    return [getattr(item, "backend", item)]


_INSTALLED_MARK: Final = "grelmicro_installed_by"
"""`app.state` attribute holding the `Grelmicro` apps that wired it."""

_ALREADY_OPEN: Final = (
    "Grelmicro is already open. install(app) opens it in the framework's "
    "lifespan, so a fixture must not open it again: enter micro.fake() "
    "before the client starts instead. To run two apps at once, build one "
    "Grelmicro per app in an app factory."
)
"""What opening an open app raises, naming the usual cause."""


def _sys_exc_info_or_none() -> tuple[Any, Any, Any]:
    """Return current exception triple (or three Nones if not in handler)."""
    import sys  # noqa: PLC0415

    return sys.exc_info()


def _maybe_wrap_first_party_backend(item: object) -> Component | None:
    """Wrap a first-party backend in the matching Component, or return None.

    Every protocol is tested, not just the first that matches, so a backend
    satisfying two of them resolves by specificity rather than by the order
    the checks happen to be written in. See `most_specific_backend`.

    Raises:
        AmbiguousBackendError: If the backend matches two unrelated protocols.
    """
    matches = backend_kinds_of(item, wrappable=True)
    if not matches:
        return None
    kind = (
        matches[0]
        if len(matches) == 1
        else most_specific_backend(matches, item)
    )
    factory: Callable[[object], Component] = load(cast("str", kind.factory))
    return _marked(factory(item), item)


_wrapped_backends: WeakKeyDictionary[Component, object] = WeakKeyDictionary()
"""What each auto-wrapped Component stands for.

Kept beside the Components rather than on them, so wrapping adds no
attribute to an object the caller can see, and cannot collide with a name a
Component already uses. Only the Components built here are ever marked, and
those are weak-referenceable. A Component from anywhere else may not be, so
reading this has to survive that.
"""


def _marked(component: Component, backend: object) -> Component:
    """Record what `component` wraps, so one backend has one identity.

    Wrapping happens once per list, so the app and every `Bulkhead` build
    their own Component around one backend. Opening each of them would open
    that backend once per wrapper, which is what this lets the callers see
    through.
    """
    _wrapped_backends[component] = backend
    return component


def _opened_key(item: object) -> int:
    """Return the identity `item` is opened under.

    A Component built around a bare backend answers for the backend, so a
    second wrapper around the same one is not opened again.
    """
    if isinstance(item, Component):
        try:
            return id(_wrapped_backends.get(item, item))
        except TypeError:
            # A Component with `__slots__` cannot be weak-referenced. It
            # was never marked either, so it stands for itself.
            return id(item)
    return id(item)


def _unsupported_framework_message(caller: str, app: object) -> str:
    """Return the error for an app no registered integration claims.

    Names the frameworks that are actually installed, rather than a hard-coded
    list, so a missing extra reads as a missing extra.
    """
    known = integration_names()
    frameworks = ", ".join(known) if known else "none are installed"
    return (
        f"{caller} does not support {type(app).__name__!r}. "
        f"Registered integrations: {frameworks}. For an unsupported "
        f"framework, open the app in a lifespan with `async with micro:` and "
        f"add `GrelmicroMiddleware` yourself."
    )


_FAKEABLE_KINDS = frozenset(
    {"coordination", "cache", "ratelimiter", "circuitbreaker"}
)
"""Kinds `micro.fake()` swaps onto an in-process store.

Every one of these is a thin component over a backend, so replacing the
backend replaces the whole thing. `Outbox` is excluded even though memory
serves it, because it carries registered handlers and a running relay that a
swap would silently drop. `Log`, `Trace`, `Metrics`, and `HealthChecks` have
no backend to fake.
"""


def _fake_components(
    components: Iterable[Component],
    provider: Provider,
) -> list[Component]:
    """Build an in-process replacement for every fakeable component.

    Each replacement keeps the original's name, so a pattern that resolves
    `(kind, name)` finds the fake in the same slot.
    """
    from grelmicro.cache._component import Cache  # noqa: PLC0415
    from grelmicro.coordination._component import Coordination  # noqa: PLC0415
    from grelmicro.resilience._components import (  # noqa: PLC0415
        CircuitBreakerComponent,
        RateLimiterComponent,
    )

    builders: dict[str, Callable[[str], Component]] = {
        "coordination": lambda name: Coordination(provider, name=name),
        "cache": lambda name: Cache(provider, name=name),
        "ratelimiter": lambda name: RateLimiterComponent(provider, name=name),
        "circuitbreaker": lambda name: CircuitBreakerComponent(
            provider, name=name
        ),
    }
    return [
        builders[component.kind](component.name)
        for component in components
        if component.kind in _FAKEABLE_KINDS
    ]


def _borrowed_providers(item: object) -> list[Provider]:
    """Return the Providers `item` borrows and does not own."""
    return [
        provider
        for target in _iter_provider_backends(item)
        if (provider := getattr(target, "_provider", None)) is not None
        and not getattr(target, "_owns_provider", True)
    ]


@dataclass(frozen=True)
class _Unfaked:
    """What a faked open replaced, to put back on close."""

    items: list[AbstractAsyncContextManager[object]]
    by_key: dict[tuple[str, str], Component]
    skipped: list[Provider]
    settled: bool = False
    """Whether the faked open got past its setup, so its lists are final."""
    faked_items: frozenset[int] = frozenset()
    """Identity of every item the faked open settled on, to tell later
    registrations apart."""
    faked_by_key: dict[tuple[str, str], Component] = field(default_factory=dict)
    """The faked registrations as the open settled them."""


class _Fake:
    """What `micro.fake()` returns: arm the next open, or swap an open app."""

    def __init__(self, micro: Grelmicro, keep: tuple[Provider, ...]) -> None:
        self._micro = micro
        self.keep = keep
        self._live: AbstractAsyncContextManager[None] | None = None

    def __enter__(self) -> None:
        """Arm the next open of the app.

        Raises:
            OutOfContextError: If the app is already open.
        """
        if self._micro._exit_stack is not None:  # noqa: SLF001
            raise OutOfContextError(_FAKE_ON_OPEN)
        self._micro._fakes.append(self)  # noqa: SLF001

    def __exit__(self, *_: object) -> None:
        """Disarm, leaving an app opened meanwhile faked until it closes."""
        self._micro._fakes.remove(self)  # noqa: SLF001

    async def __aenter__(self) -> None:
        """Arm the next open, or swap the components of an open app."""
        if self._micro._exit_stack is None:  # noqa: SLF001
            self.__enter__()
            return
        self._live = self._micro._fake_open_app()  # noqa: SLF001
        await self._live.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Disarm, or put back the components swapped on the open app."""
        live, self._live = self._live, None
        if live is None:
            self.__exit__()
            return None
        return await live.__aexit__(exc_type, exc, tb)


_FAKE_ON_OPEN: Final = (
    "The app is already open, so micro.fake() can only swap its components "
    "for a block: use `async with micro.fake():`."
)
"""What arming an app that is already open raises."""


def _opening_lock(micro: Grelmicro, item: object) -> asyncio.Lock:
    """Return the lock that serializes opening `item` on this app run.

    One item can be listed by the app and by any number of `Bulkhead`
    scopes. Whoever opens it first owns it, which only holds if the test
    and the entry happen under the same lock.

    Nothing awaits between the lookup and the store, so two tasks racing
    the first entry cannot both make a lock.
    """
    key = _opened_key(item)
    lock = micro._opening_items.get(key)  # noqa: SLF001
    if lock is None:
        lock = asyncio.Lock()
        micro._opening_items[key] = lock  # noqa: SLF001
    return lock


def _with_shared_providers(
    items: list[AbstractAsyncContextManager[object]],
) -> list[AbstractAsyncContextManager[object]]:
    """Return `items` with every borrowed Provider inserted before its holder."""
    listed = {id(item) for item in items}
    discovered: dict[int, AbstractAsyncContextManager[object]] = {}
    rebuilt: list[AbstractAsyncContextManager[object]] = []
    for item in items:
        for target in _iter_provider_backends(item):
            provider = getattr(target, "_provider", None)
            owns = getattr(target, "_owns_provider", True)
            if (
                provider is not None
                and not owns
                and id(provider) not in listed
                and id(provider) not in discovered
            ):
                discovered[id(provider)] = provider
                rebuilt.append(provider)
        rebuilt.append(item)
    return rebuilt


def _share_owned_providers(
    items: list[AbstractAsyncContextManager[object]],
) -> None:
    """Rebind implicitly-owned providers so one pool feeds every consumer."""
    cache: dict[tuple[type, str], Provider] = {}
    for item in items:
        for target in _iter_provider_backends(item):
            if not getattr(target, "_owns_provider", False):
                continue
            borrower = cast("_ProviderBorrower", target)
            provider = borrower._provider  # noqa: SLF001
            key = (type(provider), getattr(provider, "env_prefix", ""))
            shared = cache.get(key)
            if shared is None:
                cache[key] = provider
            elif shared is not provider:  # pragma: no branch
                borrower._rebind_provider(shared)  # noqa: SLF001


def _order_providers_first(
    items: list[AbstractAsyncContextManager[object]], *, strict: bool
) -> None:
    """Move every listed Provider ahead of the Component that borrows it."""
    for index, item in enumerate(items):
        for target in _iter_provider_backends(item):
            provider = getattr(target, "_provider", None)
            if provider is None or getattr(target, "_owns_provider", True):
                continue
            _move_provider_ahead(items, target, provider, index, strict=strict)


def _move_provider_ahead(
    items: list[AbstractAsyncContextManager[object]],
    target: object,
    provider: Provider,
    index: int,
    *,
    strict: bool,
) -> None:
    """Reorder one misplaced Provider, or raise under `strict=True`.

    A Provider the list does not carry is left alone. The app adopts one
    before it gets here, a `Bulkhead` deliberately does not.
    """
    position = next(
        (index for index, item in enumerate(items) if item is provider), None
    )
    if position is None:
        return
    if position <= index:
        return
    if strict:
        msg = diagnostic(
            PROVIDER_ORDER,
            f"{type(provider).__name__} is listed after "
            f"{type(target).__name__} in Grelmicro(uses=[...]). "
            f"Providers must be listed before the components that "
            f"depend on them so they open first.",
        )
        raise LifecycleOrderError(msg)
    items.insert(index, items.pop(position))


def _open_rank(item: object) -> int:
    """Return where `item` opens: 0 for most, higher ranks open later."""
    return getattr(item, "_open_rank", 0)


def _order_runners_last(
    items: list[AbstractAsyncContextManager[object]],
) -> None:
    """Move the items that run work on open to the end.

    The sort is stable, so items of one rank keep their listed order.
    """
    items.sort(key=_open_rank)


def _default_components_for_provider(provider: Provider) -> list[Component]:
    """Build one default Component per kind `provider` serves.

    Walks the provider factories. A factory that raises `NotImplementedError`
    means the provider does not serve that kind, so the matching Component is
    skipped. `coordination` wires whichever of its backends the provider
    ships. `Outbox` is never registered this way: it carries handlers and a
    relay, so it is built where those are declared. Imports are lazy so a
    provider that serves only one kind never loads the other component
    modules.
    """
    from grelmicro.cache._component import Cache  # noqa: PLC0415
    from grelmicro.coordination._component import (  # noqa: PLC0415
        COORDINATION_BACKENDS,
        Coordination,
    )
    from grelmicro.resilience._components import (  # noqa: PLC0415
        CircuitBreakerComponent,
        RateLimiterComponent,
    )

    components: list[Component] = []

    coordination = {
        slot.keyword: _provider_backend_or_none(getattr(provider, slot.factory))
        for slot in COORDINATION_BACKENDS
    }
    if any(backend is not None for backend in coordination.values()):
        components.append(Coordination(**coordination))

    cache = _provider_backend_or_none(provider.cache_backend)
    if cache is not None:
        components.append(Cache(cache))

    ratelimiter = _provider_backend_or_none(provider.ratelimiter_backend)
    if ratelimiter is not None:
        components.append(RateLimiterComponent(ratelimiter))

    circuitbreaker = _provider_backend_or_none(provider.circuitbreaker_backend)
    if circuitbreaker is not None:
        components.append(CircuitBreakerComponent(circuitbreaker))

    return components


def _provider_backend_or_none(factory: Any) -> Any:  # noqa: ANN401
    """Call a provider factory, returning `None` when the kind is unsupported."""
    try:
        return factory()
    except NotImplementedError:
        return None


_SINGLETON_REASON = "It configures process-global state, so only one may exist per Grelmicro app"
"""Why a singleton kind refuses a second registration, when it does not say.

`Log` and `Trace` own the stdlib root logger and the OpenTelemetry provider,
which is the case the guard was written for. A component with a different
reason sets `singleton_reason`, so the message sends the reader after the
right problem instead of one that is not there.
"""


class ComponentAlreadyRegisteredError(GrelmicroError, RuntimeError):
    """Raised when registering a different component under an existing `(kind, name)` key."""


class ComponentNotRegisteredError(GrelmicroError, LookupError):
    """Raised when resolving a component that has not been registered.

    The message lists every `(kind, name)` pair that is registered, then
    names the fix: registering the missing one in `Grelmicro(uses=[...])`.
    """


_NO_ACTIVE_APP_MESSAGE = (
    "No active Grelmicro app in this scope. A handler runs in its own task, "
    "and a lifespan of your own runs outside the app scope. Call "
    "micro.install(app) so every handler runs inside it, or run the call "
    "inside `async with micro:`."
)
"""Default message for `NoActiveAppError`, naming both ways to bind an app."""


class NoActiveAppError(GrelmicroError, LookupError):
    """Raised when no active `Grelmicro` app is bound in this scope.

    There are two ways to reach it. The first is `Grelmicro.current()`
    called outside any `async with micro:` block.

    The second is a request handler under a lifespan written by hand. The
    block is open, so the app is active in the lifespan task, but
    `micro.install(app)` was never called, so each request runs in its own
    task and resolves nothing. The health and metrics routers reach it that
    way on `GET /readyz` and `GET /metrics`.
    """

    def __init__(self, message: str | None = None) -> None:
        """Initialize the error."""
        super().__init__(message or _NO_ACTIVE_APP_MESSAGE)


class LifecycleOrderError(GrelmicroError, ValueError):
    """Raised when `Grelmicro(strict=True)` detects misordered provider/component lifecycles."""

    code: ClassVar[str] = PROVIDER_ORDER


class AmbientBindingError(GrelmicroError, RuntimeError):
    """Raised when ambient pattern resolution is not wired for an app.

    Covers `strict=True` with `install(ambient=False)`, which leaves ambient
    patterns unbound, and a `GrelmicroMiddleware` that another middleware
    wraps, which leaves it unable to bind before that middleware runs.

    Carries the `ambient-binding` code, the same one `AmbientBindingWarning`
    carries outside strict mode.
    """

    code: ClassVar[str] = AMBIENT_BINDING


class AmbiguousProviderError(GrelmicroError, ValueError):
    """Raised when two bare Providers in `uses=` make the default component ambiguous."""


class AmbiguousBackendError(GrelmicroError, ValueError):
    """Raised when a bare backend matches two unrelated backend protocols.

    `isinstance` against a `runtime_checkable` Protocol compares member names
    and never signatures, so one object can satisfy several. When one protocol
    subsumes the others the most specific one wins silently. When none does,
    only the caller knows which kind was meant, so wrap the backend in the
    component explicitly.
    """


@dataclass(frozen=True, slots=True)
class _HealthReader:
    """Lists the health endpoints of one app `install` wired.

    The app is held weakly when it can be. A Litestar app cannot, so it is
    held for as long as this `Grelmicro` is.
    """

    app: Callable[[], object | None]
    list_endpoints: Callable[[Any], Iterable[HealthEndpoint] | None]

    @classmethod
    def of(
        cls,
        app: object,
        list_endpoints: Callable[[Any], Iterable[HealthEndpoint] | None],
    ) -> _HealthReader:
        """Read `app` through `list_endpoints`."""
        try:
            held: Callable[[], object | None] = weakref.ref(app)
        except TypeError:
            held = functools.partial(_same, app)
        return cls(held, list_endpoints)

    def __call__(self) -> Iterable[HealthEndpoint] | None:
        """Return the app's health endpoints, `None` when it serves no HTTP."""
        app = self.app()
        return None if app is None else self.list_endpoints(app)


def _same(value: object) -> object:
    """Return `value`."""
    return value


@dataclass(frozen=True, slots=True)
class _UnservedHealth:
    """The registered `HealthChecks` nothing serves."""

    missing: list[object]
    default: object | None
    """The checks an endpoint built with no argument serves."""
    ops_off: bool = False
    """Whether every registered `OpsServer` is switched off."""

    def message(self) -> str:
        """Say which checks nothing serves, and how to serve each."""
        sentences = []
        for checks in self.missing:
            served_by_ops = getattr(checks, "name", None) == "default"
            if checks is self.default and served_by_ops and self.ops_off:
                sentences.append(
                    f"{label(checks)} is registered, but OpsServer is "
                    "switched off and nothing else serves its endpoints, so "
                    "a probe to /livez or /readyz gets 404. Switch it on "
                    "with GREL_OPS_ENABLED=true, include health_router() in "
                    "the app, or mount health_asgi()."
                )
            elif checks is self.default:
                ways = "Include health_router() in the app, mount health_asgi()"
                if served_by_ops:
                    ways += ", or register OpsServer"
                sentences.append(
                    f"{label(checks)} is registered, but nothing serves its "
                    "endpoints, so a probe to /livez or /readyz gets 404. "
                    f"{ways}."
                )
            else:
                sentences.append(
                    f"{label(checks)} is registered, but nothing serves its "
                    "endpoints, so a probe to them gets 404. Include "
                    "health_router(health) in the app or mount "
                    "health_asgi(health)."
                )
        return " ".join(sentences)
