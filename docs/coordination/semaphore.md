# Semaphore

Check its [maturity level](../capabilities.md#patterns-on-a-backend).

A [`Lock`](lock.md) lets one caller in at a time. A `Semaphore` lets up to
`limit` callers in at once, counted across every replica that shares the
backend. Reach for it when a downstream has a hard cap: a partner API that
allows 3 concurrent exports, a license server with 10 seats, a database that
takes 20 connections from all your workers together.

[`Bulkhead`](../resilience/bulkhead.md) caps concurrency inside one process.
Three replicas with four workers each and `Bulkhead(max_concurrent=10)` run up
to 120 calls at once. `Semaphore("exports", limit=10)` runs 10.

```python
--8<-- "coordination/semaphore.py"
```

```text title="output"
5 exports ran, at most 2 at once
```

Every replica that names `"exports"` on the same backend shares the same 2
permits. `semaphore.holders()` counts the permits held right now, by every
replica.

## Waiting for a permit

The API is the one `Lock` has:

| Call | When every permit is held |
|---|---|
| `async with semaphore:` | Waits until one is free. |
| `await semaphore.acquire(timeout=5)` | Raises `LockTimeoutError` after 5 seconds. |
| `async with semaphore.hold(timeout=5):` | Raises `LockTimeoutError` and skips the body. |
| `await semaphore.acquire_nowait()` | Raises `WouldBlockError` at once. |

A task holds at most one permit of a semaphore. Asking for a second one raises
`LockReentrantError`. Two `Semaphore` objects with the same name are separate
holders, so one task can hold a permit of each.

## A permit is a lease

A permit expires `lease_duration` after it was granted, 60 seconds by default.
A replica that crashes, is killed, or loses its network frees its permits when
their leases end. No other replica has to notice.

Work that may outrun the lease keeps its permit alive:

- `await semaphore.extend()` renews it for another `lease_duration`.
- `async with semaphore.hold(timeout=5, auto_extend=True):` renews it every
  third of the lease while the body runs.

A holder always learns that it lost its permit. An expired permit is never
renewed or granted back, even when permits are free:

- `extend()` and `release()` raise `LockNotOwnedError`.
- Under `auto_extend=True`, the body is cancelled at its next `await` and
  leaving the block raises `LockNotOwnedError`.

Each acquisition has its own token. A release drops that token's permit and
nothing else, so a holder that releases after its lease ended never frees the
permit someone else took in the meantime. A release that has started finishes
on the backend even when the task is cancelled, as for a
[lock](lock.md#releasing).

Expiry is read from the store's clock, never from the replica's: Redis
`TIME`, Postgres `clock_timestamp()`, SQLite `'now'`. A replica whose clock is
off neither shortens nor stretches a permit. Memory has no store, so it uses
the process clock.

## Fairness

The semaphore is not fair. Waiters poll the backend every `retry_interval`,
with jitter, and a freed permit goes to whichever waiter asks next, not to the
one that waited longest. Under steady contention one waiter can lose many times
in a row.

Laravel's `Cache::funnel()` works the same way, as does the default semaphore
of the `redis-semaphore` library. A fair queue needs every waiter to register
and renew its place, which costs a write per waiter per poll and leaves stale
places behind when a waiter dies. Bound the wait with `timeout=` when a caller
must not wait forever.

## Replicas with different limits

Nothing about the limit is stored. Each acquire counts the live permits against
its own `limit`:

- A replica with `limit=5` is granted a permit while fewer than 5 are held. A
  replica with `limit=3` is refused once 3 are held, even if the first one took
  them.
- So the total never goes above the largest limit in use.
- Lowering the limit revokes nothing. Holders finish, and the count falls to the
  new limit as they release.

This makes a rolling deploy that changes the limit safe: old and new replicas
run side by side, and the cap is the larger of the two until the old ones are
gone. Set the limit in one place, such as `GREL_SEMAPHORE_EXPORTS_LIMIT`, so
replicas agree outside a deploy. A live `reconfigure` or config reload changes
the limit from the next acquire on.

## Backends

| Backend | How the permits are stored | Scope |
|---|---|---|
| Memory | A dict in the process. | One process |
| SQLite | One row per permit in `grelmicro_semaphores`, written in one `BEGIN IMMEDIATE` transaction. | One host |
| Redis, Valkey | One sorted set per name, scored by expiry, changed by one Lua script. | Cluster |
| Postgres | One row per permit in `grelmicro_semaphores`, granted by one function under an advisory lock. | Cluster |
| Kubernetes | Not supported. | |

On a Redis or Valkey Cluster, every call touches one key, so no call crosses a
slot and the semaphores spread across shards without a hash tag. The key is
`semaphore:<name>` with no suffix, so no semaphore name reaches the key of a
`Lock`, `ReadWriteLock` or `LeaderElection`. The key expires with its last
permit. With no provider `prefix`, a gated cron task named `semaphore:<name>`
would take that key, so it is refused, as is a semaphore whose adapter
`prefix` puts it on another lock's key.

Postgres and SQLite create the `grelmicro_semaphores` table at the first permit
call, not when the app starts. Postgres also creates the function
`grelmicro_semaphores_acquire_v1`. An app that takes no semaphore adds nothing
to its database. Pass `auto_migrate=False` to `PostgresSemaphoreAdapter` when
your own migrations own the schema. Pass `table_name=` to either SQL adapter to
move the table.

A Kubernetes Lease holds one holder, so it cannot share a limit of N.
`Coordination(KubernetesLockAdapter())` raises `CoordinationBackendError`
when a semaphore asks for its backend, and so does passing a Kubernetes adapter
as `backend=`. Run the semaphore on one of the other backends.

Wire the backend as for every coordination primitive. A provider fills it on
its own:

```python
from grelmicro import Grelmicro
from grelmicro.coordination import Coordination, Semaphore
from grelmicro.providers.redis import RedisProvider

redis = RedisProvider("redis://localhost:6379/0")
micro = Grelmicro(uses=[redis, Coordination(redis)])

exports = Semaphore("exports", limit=3)
```

`Coordination(semaphore=...)` sets it on its own, and
`micro.coordination.semaphore("exports", limit=3)` builds one bound to it.

## Configuration

| Field | Default | Environment |
|---|---|---|
| `limit` | Required | `GREL_SEMAPHORE_{NAME}_LIMIT` |
| `lease_duration` | 60 seconds | `GREL_SEMAPHORE_{NAME}_LEASE_DURATION` |
| `retry_interval` | 0.1 seconds | `GREL_SEMAPHORE_{NAME}_RETRY_INTERVAL` |
| `retry_jitter` | 0.1 | `GREL_SEMAPHORE_{NAME}_RETRY_JITTER` |
| `worker` | Random | `GREL_SEMAPHORE_{NAME}_WORKER` |

`{NAME}` is the semaphore name in upper case. Without it,
`GREL_SEMAPHORE_LIMIT` sets every semaphore that does not set its own.
`Semaphore.from_config(name, SemaphoreConfig(...))` skips the environment.

## Metrics

With a `Metrics` component active, a semaphore reports the
[lock metrics](../metrics.md#coordination) with `grelmicro.lock.mode` set to
`semaphore`: `grelmicro.lock.attempts` per poll, with `unavailable` while every
permit is held, `grelmicro.lock.extensions` per renewal, with `lost` for a
permit gone before the work finished, and `grelmicro.lock.holders` for the
permits this process holds.

## Errors

| Error | Raised when |
|---|---|
| `LockTimeoutError` | `timeout=` ran out before a permit was free. |
| `WouldBlockError` | `acquire_nowait()` found every permit held. |
| `LockReentrantError` | The task already holds a permit of this semaphore. |
| `LockNotOwnedError` | The task holds no permit, or its permit expired. |
| `LockAcquireError`, `LockExtendError`, `LockReleaseError` | The backend call failed. |
| `LockLockedCheckError`, `LockOwnedCheckError` | `holders()` or `owned()` failed on the backend. |
| `CoordinationBackendError` | No semaphore backend is wired, or the backend cannot hold permits. |

## Not there yet

The semaphore is 🧪 Experimental. It has no `from_thread` adapter and no fencing
token. Tell us in an issue if you need either.
