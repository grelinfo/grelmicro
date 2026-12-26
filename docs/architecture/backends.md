# Backends and Adapters

grelmicro splits infrastructure code into a small set of object kinds so each one stays swappable.

## Why async

Every backend uses **async** methods because it performs network or disk I/O (Redis, PostgreSQL, SQLite, Kubernetes API). Async keeps the event loop free during round-trips, which matters in microservice applications that handle many concurrent requests. Even backends with low-latency I/O (like SQLite) use async so the interface stays uniform and the loop can schedule other work during I/O waits.

## The kinds

| Kind | Examples | Role |
|---|---|---|
| **Provider** | `RedisProvider`, `PostgresProvider` | Owns the connection pool and the vendor config. Components attach to it. |
| **Component** | `Coordination`, `Cache`, `RateLimiterComponent`, `CircuitBreakerComponent` | Registration on a `Grelmicro` app: `(kind, name)` pair plus lifecycle. Accepts a Provider or a Backend. |
| **Backend** | `LockBackend`, `CacheBackend` (Protocol) | Pure interface. Memory backends (`MemoryLockAdapter`) implement it directly. |
| **Adapter** | `RedisLockAdapter`, `RedisCacheAdapter` | Internal. Built by `Provider.{kind}()` factory. Public escape hatch for custom Providers. |
| **Pattern** | `Lock`, `TaskLock`, `LeaderElection`, `TTLCache` | The user-facing primitive. Declared at module load, resolves its backend at use time. |

Users construct **Providers**, attach **Components** that share each Provider, and import **Patterns** at module level. Adapter classes rarely appear in user code.

## Distribution model

Not every Pattern needs a backend, and the ones that do behave differently when one is missing. What a Pattern does without a registered backend sorts it into three tiers.

**Backend required.** `Lock`, `TaskLock`, and `LeaderElection` only mean something against a shared store: a lock local to one process is not a lock. They have no safe local fallback, so using one with no backend at all, neither `backend=` nor a registered `Coordination`, raises. A scheduled task gated with `gate="claim"` or a `LeaderElection` belongs here too: without a backend it reports a coordination error on every fire rather than run on every worker.

**Backend optional, degrades safely.** `CircuitBreaker` and `RateLimiter` run without a backend, they just stop coordinating across replicas. A circuit breaker trips per replica and a rate limiter counts per replica. Sharing is a deliberate opt-in, and the safe default differs per Pattern: a circuit breaker is best left local (each replica reacts to what it sees), and a rate limiter is often global. Resilience keeps `CircuitBreakerComponent` and `RateLimiterComponent` as separate Components so opting rate limiting into a shared store does not also distribute your circuit breakers.

**Purely local.** `Retry`, `Timeout`, `Bulkhead`, `Shield`, and `Fallback` hold no shared state and never take a backend. Construct and use them directly.

## Backend scope and requirement

The tiers above say what a Pattern does with no backend at all. A backend that is present but too small is the harder case, because the Pattern works: a `Lock` on `MemoryLockAdapter` acquires, releases, and excludes nothing beyond the process.

So an Adapter declares the **backend scope** it provides and a Component declares the scope it **requires**.

```python
class MemoryLockAdapter:
    scope: ClassVar[BackendScope] = "process"
```

Three values, ordered: `process` (Memory) is held inside one process, `host` (SQLite) across the processes sharing one file, `cluster` (Redis, Valkey, Postgres, Kubernetes) across every process that connects to the backend. A Component is satisfied when the backend's scope is at least what it requires. `Coordination` and `Outbox` require `cluster`, the resilience Components and `Cache` require `process`, and `requires=` overrides either way.

`IdempotentRequests` and `Idempotency` require `cluster` and hold no backend. They are checked against the backend of the `Cache` they store through: the one their `TTLCache` holds, or else the registered `Cache('default')`.

A Pattern that holds a backend of its own is not registered, so the app cannot walk to it. It records itself when it is built, and only when its backend falls short, so a Pattern on Redis costs one comparison. The next app to open checks every live record, and a Pattern built inside an open app is checked at once. A registered `Coordination` holding the same backend decides for the Pattern, which is how a per-process lock is declared.

The environment decides the severity, not the verdict: `production` and `staging` make an unmet requirement a `BackendScopeError` at startup, an undeclared environment makes it a warning, and `development` and `test` silence it. [Deployment](../deployment.md#the-backend-check) has the user-facing rules.

An Adapter that declares no `scope` is not reported. A third-party Adapter is the author's promise to keep, and grelmicro has no way to size a store it has never seen.

## Grouping

`Coordination` groups the coordination backends (lock, leader election, schedule) under one Component because they belong to one domain, though you can still wire each to a different backend (`Coordination(lock=..., leaderelection=..., schedule=...)`). Resilience instead exposes one Component per shared Pattern, because each carries an independent sharing decision.

## Construction vs registration

Construction and registration are two distinct steps. `__init__` validates configuration and binds locals. It performs no registry writes and no I/O. Registration happens when the Component is attached to a `Grelmicro` app.

--8<-- "needs_redis.md"

```python title="fragment"
from grelmicro import Grelmicro
from grelmicro.cache import Cache
from grelmicro.coordination import Coordination
from grelmicro.providers.redis import RedisProvider

redis = RedisProvider("redis://localhost")

micro = Grelmicro(uses=[
    Coordination(redis),
    Cache(redis),
])

async with micro:
    # the provider is open, every component is open
    ...
# every item is closed on exit (LIFO)
```

`Coordination(provider)` calls `provider.lock_backend()` to obtain the matching `LockBackend` and `provider.leaderelection_backend()` for the `LeaderElectionBackend`. `Cache(provider)` calls `provider.cache_backend()`. Memory backends bypass the Provider step: pass the adapter directly (`Coordination(lock=MemoryLockAdapter())`).

## Forgiving uses lists

`Grelmicro(uses=[...])` and `micro.use(...)` accept three shorthands so you write less ceremony. Each one expands to a precise explicit form. The explicit form is always legal and always wins.

**Bare Component class.** A Component class that constructs with no arguments is instantiated with its defaults. A class with a required argument (`Cache` needs its source) must be passed as an instance.

```python
Grelmicro(uses=[Tasks, HealthChecks])  # same as Grelmicro(uses=[Tasks(), HealthChecks()])
```

**Bare Adapter, class or instance.** An adapter is wrapped in its matching Component. A class is constructed first.

```python
Grelmicro(uses=[MemoryCacheAdapter])    # same as Cache(MemoryCacheAdapter())
Grelmicro(uses=[MemoryCacheAdapter()])  # same as Cache(MemoryCacheAdapter())
Grelmicro(uses=[MemoryLockAdapter()])   # wrapped in Coordination
```

The adapter kind decides the Component: a cache adapter becomes `Cache`, a lock adapter becomes `Coordination`, a rate limiter adapter becomes `RateLimiterComponent`, a circuit breaker adapter becomes `CircuitBreakerComponent`.

**Bare Provider.** A Provider listed with no Components registers one default Component for every kind it serves.

```python
redis = RedisProvider("redis://localhost")
Grelmicro(uses=[redis])
# registers Coordination, Cache, RateLimiterComponent, CircuitBreakerComponent, all on redis
```

A Provider serves a kind when its factory for that kind is implemented. `RedisProvider`, `PostgresProvider`, and `SQLiteProvider` serve all four kinds. An unserved kind (the factory raises `NotImplementedError`) is skipped. Any other factory error propagates, a misconfigured Provider fails loudly instead of registering a partial app.

Back-off is per kind: **explicit wins, the Provider fills the rest.** A Component you list keeps its own kind, and every other kind the Provider serves still gets a default.

```python
# one default Component per served kind
Grelmicro(uses=[redis])

# Cache is yours, coordination / ratelimiter / circuitbreaker come from redis
Grelmicro(uses=[redis, Cache(other)])

# only Cache is registered, redis is never listed to fill anything else
Grelmicro(uses=[Cache(redis)])
```

A Component of a kind no Provider serves (`HealthChecks`, `Log`, `Trace`) claims nothing, so it never suppresses a default. Adding health checks to an app does not remove its cache.

The defaults are registered when the app opens or first reads its components, so `micro.use(...)` follows the same rule as `uses=[...]`, in any order. After that, a Component of a kind a default holds raises `ComponentAlreadyRegisteredError`.

Two bare Providers with no Components raise `AmbiguousProviderError` when the app opens or first reads its components. The default Component for a shared kind could come from either Provider. Neither fills defaults, so listing any Component alongside them makes both lifecycle-only, which is how `HealthChecks(provider_checks="require")` probes several Providers at once. Wrap each Provider in the Components it should serve to resolve the ambiguity. `Bulkhead(uses=[...])` resolves its Provider defaults at construction, because it has no `use()`.

```python
# raises AmbiguousProviderError when the app opens
Grelmicro(uses=[redis, postgres])

# explicit and unambiguous
Grelmicro(uses=[Cache(redis), Coordination(postgres)])
```

## Named backends and per-call selection

--8<-- "needs_postgres.md"

Register multiple Components under different names and pick one at the call site:

```python title="fragment"
from grelmicro import Grelmicro
from grelmicro.coordination import Coordination, Lock
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.redis import RedisProvider

redis = RedisProvider()
postgres = PostgresProvider()

micro = Grelmicro(uses=[
    Coordination(redis),
    Coordination(postgres, name="analytics"),
])

Lock("cart")                       # → "default" (Redis)
Lock("audit", backend="analytics") # → "analytics" (Postgres)
Lock("cart", backend=my_adapter)   # → explicit instance, bypasses names
```

Resolution order, in priority:

1. Explicit instance (`backend=instance`).
2. The Component registered under `("coordination", requested_name)`.
3. When the requested name is `"default"` and exactly one Component of that kind is registered: that sole entry.
4. Otherwise raise `ComponentNotRegisteredError`.

Inside open `Bulkhead` scopes, step 2 looks in the innermost scope first, then the outer scopes, then the app. An exact name wins wherever it is found. Step 3 then looks in the innermost scope that holds any Component of the kind, and in the app only when no scope does. That scope must hold exactly one, or the lookup raises.

## Request handlers and the ambient scope

Ambient resolution reads `Grelmicro.current()`, which is per asyncio task. A FastAPI request handler runs in its own task, outside the `async with micro:` block, so a bare `Lock("cart")` cannot see the app there and raises `OutOfContextError`. Call `install` to extend the app scope to every request:

```python
micro.install(app)
```

`install` binds the app to each request, or to each consumed message on FastStream, and wires everything else the app registered. On Starlette, FastAPI, Litestar and FastStream, always call it and never add the middleware by hand, as [Wiring an App](../wiring.md) explains. Any other ASGI framework wraps its app in `GrelmicroMiddleware` itself, as [Frameworks](../frameworks.md#any-other-asgi-framework) shows. Background `Tasks` already run inside the app scope and need nothing.

## Test-time overrides

`micro.override(...)` installs scoped Component swaps for the duration of a block:

```python title="fragment"
from grelmicro import Grelmicro
from grelmicro.coordination import Coordination, Lock
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.providers.redis import RedisProvider

redis = RedisProvider()
micro = Grelmicro(uses=[Coordination(redis)])
lock = Lock("cart")

async with micro:
    async with micro.override(Coordination(lock=MemoryLockAdapter())):
        async with lock:  # routed to MemoryLockAdapter
            ...
```

The override propagates downward through `await`, `asyncio.create_task`, and `asyncio.to_thread` because asyncio copies the calling context at every concurrency boundary.

## Pure construction with explicit pass-through

Skip the app entirely for one-off usage:

```python title="fragment"
async with RedisProvider() as redis:
    lock = Lock(name="my-lock", backend=redis.lock_backend())
    async with lock:
        ...
```

`async with` opens the connection only. The adapter is not registered with any app.

## Protocol-based polymorphism

Backends are defined by protocols (structural typing), not base classes. Any object implementing the required methods works. This enables:

- Swapping adapters without changing application code.
- Writing test adapters (e.g. `MemoryLockAdapter`) with no external dependencies.
- Adding new adapters without modifying existing code.

## Connection pool isolation

Components share a connection pool through a `Provider`: pass the same `RedisProvider` to two Components (`Coordination(redis)`, `Cache(redis)`) and they share one pool. To isolate pools, build distinct Providers with different `env_prefix=` values (`CACHE_REDIS_`, `SESSION_REDIS_`) and pass each to the matching Component.

The default behavior is **share when possible, isolate when asked**. Distinct Providers opt into per-domain isolation.

A Provider is shared by identity: every Component that uses the same Provider attaches to the same connection pool. To break that sharing, build a distinct Provider with its own `env_prefix=`, pass a separate Provider instance, or wrap an externally owned client with `from_client`. There is no `shared=False` flag.

## Error handling

Accessing a Component that has not been registered raises `ComponentNotRegisteredError`. The message lists every registered `(kind, name)` pair and names registering the missing one.

A Pattern that resolves no backend raises `OutOfContextError`. A `Bulkhead` holding its own components in `uses=` raises `NoActiveAppError` when entered outside the app, and so does `Grelmicro.current()` with no app bound in the current scope. With no app bound, the message says that `micro.install(app)` covers request and message handlers, and not a lifespan you wrote yourself. A call made at startup needs the `async with micro:` block, even in an app that calls `install`.
