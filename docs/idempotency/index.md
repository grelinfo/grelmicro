# Idempotency

Check its [maturity level](../capabilities.md#patterns-on-a-backend).

The `idempotency` module makes a retried operation safe to run more than once. It stores the response under a caller-supplied key. A repeated key within the configured lifetime replays the stored response instead of running the operation again.

This pairs with retries. Wrap a call in `Retry`, mark the operation idempotent, and a retry that lands after the first attempt already succeeded returns the stored response rather than charging the card twice.

- **[Idempotency](#the-block-form)**: an explicit block that runs the work once and replays it on repeat.
- **[@idempotent](#decorator)**: a decorator that derives the key from the call arguments.
- **[IdempotentRequests](../http/idempotency.md)**: replays a whole HTTP response when a request repeats its `Idempotency-Key` header.
- **[In your transaction](#in-your-transaction)**: on Postgres, the record commits with your own work.

## Quick start

A FastAPI handler reads the key from the `Idempotency-Key` header and wraps the work in a block. Responses ride the cache layer, so one provider line covers the storage.

--8<-- "needs_redis.md"

```python
from typing import Annotated

from fastapi import FastAPI, Header
from pydantic import BaseModel

from grelmicro import Grelmicro
from grelmicro.idempotency import Idempotency
from grelmicro.providers.redis import RedisProvider

redis = RedisProvider("redis://localhost:6379/0")
micro = Grelmicro(uses=[redis])

app = FastAPI()
micro.install(app)


class ChargeResponse(BaseModel):
    id: str
    amount: int


idem = Idempotency[ChargeResponse]("charge", ttl=3600)


@app.post("/charge")
async def charge(
    amount: int,
    key: Annotated[str, Header(alias="Idempotency-Key")],
) -> ChargeResponse:
    async with idem(key) as op:
        if op.replayed:
            return op.result()
        response = await do_charge(amount)
        op.store(response)
        return response
```

The first request with a given key runs `do_charge` and stores the response. Any later request with the same key replays that response without charging again.

Redis needs the `redis` extra: `pip install "grelmicro[redis]"`. Tests swap the provider for the memory backend, see [Testing](../testing.md).

A replay has to find the stored response wherever the retry lands, so the `Cache` behind an `Idempotency` has to be shared by every replica. In `production` the [backend check](../deployment.md#the-backend-check) refuses to start on a memory `Cache`. Pass `requires="process"` to declare a single-process deployment.

To cover a whole app at once instead of one handler at a time, use
[IdempotentRequestsMiddleware](../http/idempotency.md).

## The block form

`idem(key)` opens an async context manager. The yielded operation carries `replayed`, `result()`, and `store(...)`.

```python title="fragment"
async with idem(key) as op:
    if op.replayed:
        return op.result()
    response = await do_work()
    op.store(response)
    return response
```

On a first execution, `replayed` is `False`. Call `op.store(response)` to persist the response. On a replay, `replayed` is `True` and `op.result()` returns the stored value, typed as the stored type so the replay branch returns it without a cast. Calling `op.result()` on a first execution raises `IdempotencyStateError`, so guard it with `if op.replayed:`.

Exiting the block without calling `op.store(...)` on a first execution stores nothing. The operation opted out and a later call with the same key executes fresh.

## One-call form

`idem.run(key, factory)` owns the block. It runs the factory once, stores the response, and replays it on a repeated key. The factory can be sync or async. It mirrors `TTLCache.get_or_set`.

```python title="run.py"
--8<-- "idempotency/run.py"
```

The first call for a key runs the factory and stores its return value. A later call with the same key replays the stored value without running the factory. Pass `fingerprint=` to guard against a key reused with a different payload.

## Decorator

`@idempotent` renders the key from the call's arguments and stores the return value:

```python title="fragment"
from grelmicro.idempotency import idempotent


@idempotent(idem, key_template="charge:{idempotency_key}")
async def charge(*, amount: int, idempotency_key: str) -> ChargeResponse:
    return await do_charge(amount)
```

The first call for a key runs the function and stores its return value. A later call with the same key replays the stored value without running the function.

`key_template=` follows the same rules as on [`@cached`](../cache/cached.md#custom-keys). Each placeholder names a parameter, and a parameter the call leaves out fills in with its default. A template that reads a positional field like `{0}`, or names a parameter the function does not take, raises `ValueError` at decoration time.

For a key no template can express, pass a `key=` function instead. It receives the call's own arguments and returns the key. This differs from `@cached`, whose `key=` function receives `(func, args, kwargs)`. Pass one of `key=` and `key_template=`. Passing both, or neither, raises `TypeError`.

```python title="fragment"
@idempotent(idem, key=lambda **kw: kw["idempotency_key"].lower())
async def charge(*, amount: int, idempotency_key: str) -> ChargeResponse:
    return await do_charge(amount)
```

The instance itself is not a decorator. Writing `@idem` on a function raises `TypeError` and points at `@idempotent(idem, key_template=...)`.

## Storage

Responses ride the cache layer. Pass an explicit `cache=` to bind a `TTLCache`, or leave it unset to resolve the active app's `Cache` component backend. Without either, the first call raises an out-of-context error.

```python
from grelmicro.cache import TTLCache
from grelmicro.idempotency import Idempotency

idem = Idempotency("charge", ttl=3600, cache=TTLCache(ttl=3600))
```

Responses serialize through the cache serializers. Name the response type and the store roundtrips it, so a replay returns the model itself:

```python title="fragment"
idem = Idempotency[ChargeResponse]("charge", ttl=3600)
```

Without a type parameter, responses store as JSON. Pass `serializer=ChargeResponse` where there is no parameter to read, or `serializer=PickleSerializer()` for a type Pydantic cannot adapt.

## Single-flight duplicates

A duplicate that arrives while the first execution is still in flight waits and receives the stored response. It folds across replicas through the app's Coordination lock backend.

```python
from grelmicro import Grelmicro
from grelmicro.cache import Cache
from grelmicro.coordination import Coordination
from grelmicro.providers.redis import RedisProvider

redis = RedisProvider("redis://localhost:6379/0")
micro = Grelmicro(uses=[Cache(redis), Coordination(redis)])
```

With a lock backend, two replicas that receive the same key at the same time run the work once and both return the same response. Without one, the lock holds in the process only, so a duplicate on another replica runs the work again. The [backend check](../deployment.md#the-backend-check) reports it: a warning when no environment is declared, `BackendScopeError` in `staging` and `production`. Pass `requires="process"` when one replica is all you run.

### Bounding the wait

The wait is unbounded by default. Pass `max_wait=` to bound it, on the block or on `run()`. Past it the wait raises `IdempotencyWaitTimeoutError`, which subclasses `TimeoutError`.

```python title="fragment"
from grelmicro.idempotency import IdempotencyWaitTimeoutError

try:
    async with idem(key, max_wait=5) as op:
        ...
except IdempotencyWaitTimeoutError:
    ...  # an execution for this key is still in flight
```

[IdempotentRequestsMiddleware](../http/idempotency.md) bounds it at ten seconds and answers `409`.

## Payload fingerprint

Pass `fingerprint=` to guard against a key reused with a different payload. The fingerprint is a string the caller derives from the request body. It is stored on the first execution. A replay with a different fingerprint raises `IdempotencyConflictError`, because the same key with a different payload is a client bug.

```python title="fragment"
import hashlib

fingerprint = hashlib.sha256(raw_body).hexdigest()

async with idem(key, fingerprint=fingerprint) as op:
    ...
```

When no fingerprint is given, no check runs.

## What is and is not guaranteed

Guaranteed:

- A repeated key within `ttl` replays the stored response without running the operation again.
- An exception in the block or the decorated function stores nothing. A later retry with the same key executes fresh.
- A duplicate arriving mid-flight waits and replays the stored response.

Not guaranteed:

- A key replays only within `ttl`. After it elapses, the same key executes fresh.
- The work itself is not made atomic. Idempotency replays the response. Commit the transaction inside the block, before it ends. A commit that runs after the block, such as one in a FastAPI dependency, can fail after the response was stored, and every retry would replay a success for a write that never landed. On Postgres, the record can [join your transaction](#in-your-transaction) instead.

```python title="fragment"
async with idem(key) as op:
    if op.replayed:
        return op.result()
    async with session.begin():
        response = await do_charge(session, amount)
    op.store(response)
    return response
```

## In your transaction

The forms above store the response after your work commits. A crash between the two stores nothing, so the retry runs the work again. On Postgres, the record can join your own transaction instead. Your work and its record then commit together or not at all.

--8<-- "needs_postgres.md"

```python
import asyncpg
from pydantic import BaseModel

from grelmicro import Grelmicro
from grelmicro.idempotency import Idempotency
from grelmicro.providers.postgres import PostgresProvider

postgres = PostgresProvider("postgresql://localhost:5432/app")
store = postgres.idempotency_backend()
micro = Grelmicro(uses=[store])


class Order(BaseModel):
    id: int
    amount: int


orders = Idempotency[Order]("orders", backend=store)


async def insert_order(conn: asyncpg.Connection, amount: int) -> Order:
    order_id = await conn.fetchval(
        "INSERT INTO orders (amount) VALUES ($1) RETURNING id", amount
    )
    return Order(id=order_id, amount=amount)


async def place_order(key: str, amount: int) -> Order:
    async with postgres.client.acquire() as conn, conn.transaction():
        return await orders.run_within(
            conn,
            key,
            lambda: insert_order(conn, amount),
            fingerprint=str(amount),
        )
```

For an HTTP route, `IdempotentRequests(postgres, key=...)` does all of this for you: it opens the transaction, claims the key, stores the response and commits before the first byte. See [In the request's transaction](../http/idempotency.md#in-the-requests-transaction).

You open the transaction and you commit it. `run_within` takes your connection first, like [`outbox.publish`](../outbox/producer.md). The first call for a key runs the factory and stores its return value. A later call replays that value without running the factory.

Pass the store in `uses=` and the app opens it, with the provider it was built from. Opening it creates two tables, `grelmicro_idempotency` for the records and `grelmicro_idempotency_guard`, which stays empty and refuses a commit that claimed a key without storing its response. It also starts a cleanup of expired records every minute. Pass `cleanup_interval=` to change the period in seconds, or `None` to turn the cleanup off. Pass `table_name=` to `idempotency_backend()` for other names. The guard table takes that name with `_guard` added. Outside an app, open it yourself with `async with postgres, store:`. A store that is not open raises `OutOfContextError`, and the work does not run.

### The explicit form

`within` opens the block that `run_within` runs. Use it to do more than one thing in the block:

```python title="fragment"
async with postgres.client.acquire() as conn, conn.transaction():
    async with orders.within(conn, key, fingerprint=str(amount)) as op:
        if op.replayed:
            return op.result()
        order = await insert_order(conn, amount)
        await outbox.publish(conn, OrderPlaced(order_id=order.id))
        op.store(order)
    return order
```

The order, the message and the record commit together or not at all.

On a first execution, call `op.store(...)` before the block ends. A block that ends without it raises `IdempotencyStateError`, so the transaction rolls back. This differs from the block form above, which stores nothing and goes on. If your code catches that error and commits anyway, Postgres refuses the commit.

### What it guarantees

At most one execution per key commits within `ttl`.

- An exception in the block goes through, and it must roll back your transaction. The rollback undoes the work and the claim on the key together. The retry runs the work. If your code catches the exception and commits anyway, Postgres refuses the commit, because the claim on the key is still pending.
- A crash before the commit loses both. The retry runs the work. A crash after it keeps both. The retry replays.
- A duplicate of a stored key replays at once, without waiting on other duplicates.
- A duplicate that arrives while the first transaction is open waits for it, on any replica. It needs no lock backend. If the first transaction commits, the duplicate replays. If it rolls back, the duplicate runs the work.
- `max_wait=` bounds that wait, in seconds. Past it, `IdempotencyWaitTimeoutError` is raised. `max_wait=0` answers at once. Your transaction stays usable in both cases. The wait is unbounded by default.
- With the default unbounded wait, duplicates that waited for the first transaction replay one after another. Each one holds the key until its own transaction ends, so keep the transaction short after a replay. With a `max_wait=`, they replay together.
- A key reused with another `fingerprint` raises `IdempotencyConflictError`. The check runs when both the stored and the given fingerprint are set.

The `ttl` counts from the store. After it, the same key runs the work again.

Only the database work is undone by a rollback. An email or a payment call made in the block is not. Publish it to the [outbox](../outbox/index.md) in the same transaction, or pass the key on to the service you call.

### Isolation levels

Under `READ COMMITTED`, the Postgres default, a waiting duplicate replays the response of the first transaction.

Under `REPEATABLE READ` or `SERIALIZABLE`, a duplicate cannot see a record committed after its transaction began. Postgres then raises its own serialization error (`40001`), which asyncpg raises as `SerializationError`. Retry the whole transaction. The retry replays.

### One key per transaction

Claim one key per transaction, and make the claim the first write. A waiting duplicate holds its connection while it waits.

Two transactions that claim keys in another order, or that hold rows the other needs, can deadlock. With the default unbounded wait, Postgres detects it and cancels one of the two transactions with a deadlock error (`40P01`), which asyncpg raises as `DeadlockDetectedError`. Retry that transaction. With a `max_wait=`, the wait ends with `IdempotencyWaitTimeoutError` instead, and the transaction stays usable.

A request `IdempotentRequests` with a Postgres source already claimed a key for holds that one key. `within` and `run_within` on its connection raise `IdempotencyStateError`.

### What it does not support

- **No transaction.** A connection outside a transaction raises `IdempotencyTransactionError`. So does a transaction that ended inside the block.
- **Other handles.** A pool or an engine raises `IdempotencyHandleError`. Pass an asyncpg connection.
- **Work on another connection.** Only work on `conn` joins the transaction.
- **`SET CONSTRAINTS ALL IMMEDIATE`.** The guard table checks the claim at commit. Under this setting it checks at once, so the claim itself fails with `ForeignKeyViolationError` on the constraint `grelmicro_idempotency_response_not_stored`. Leave the constraints deferred, or set them back with `SET CONSTRAINTS ALL DEFERRED` before the block.
- **Undoing the claim inside the block.** Rolling back a savepoint opened before the block undoes the claim. The block then raises `IdempotencyStateError` when it stores the response.
- **The same key twice before its store.** A second `within` on a key the same transaction claimed and did not store yet raises `IdempotencyStateError`. After the store, it replays.
- **Mixing stores.** An `Idempotency` with a `backend=` refuses `cache=` and `requires=`. It also refuses `idem(key)`, `run`, `@idempotent` and `IdempotentRequestsMiddleware`, because the cache holds none of its keys. An `Idempotency` without `backend=` refuses `within` and `run_within`.

### Supported backends

| Backend | `within` and `run_within` |
| --- | --- |
| Postgres | Yes, with an asyncpg connection |
| Memory, SQLite, Redis, Valkey, Kubernetes | No |

To manage the tables in your own migrations, pass `auto_migrate=False` to `idempotency_backend()`. `PostgresIdempotencyAdapter.create_table_sql()` returns the statements that create both tables, `grelmicro_idempotency` and `grelmicro_idempotency_guard`. `drop_table_sql()` returns the ones that drop them:

```python
from grelmicro.idempotency.postgres import PostgresIdempotencyAdapter

sql = PostgresIdempotencyAdapter.create_table_sql()
```

## Configuration

`ttl` takes whole seconds or a `timedelta`. A float is refused. From an
environment variable it reads whole seconds (`"3600"`) or an ISO 8601
duration (`"PT1H"`).

Build with keyword arguments and tune `ttl` in deployment. Set
`GREL_IDEMPOTENCY_{NAME}_TTL` to change it without code changes (the default
instance drops the name segment and reads `GREL_IDEMPOTENCY_TTL`). The instance
reconfigures live from a mounted ConfigMap. See
[Live reconfiguration](../architecture/reconfigure.md).

--8<-- "env_gate.md"

!!! tip "Advanced"
    For the `from_config` declarative path and `pydantic-settings` composition,
    see [Declarative configuration](../advanced/config.md).
