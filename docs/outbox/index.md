# Outbox

Check its [maturity level](../capabilities.md#patterns-on-a-backend).

The `outbox` module runs an async handler exactly after your database transaction commits, at least once. Use it to turn a side effect into a durable part of your write: send an email, call an external API, or publish an event without ever losing it and without ever running it for a transaction that rolled back.

This is the transactional outbox pattern. It removes the dual-write problem: the moment you write to the database and "also send an email" as two separate steps, a crash between them either loses the email or sends it for a change that never committed. Staging the message in the same transaction makes that impossible.

- **[publish](producer.md)**: stage a message inside your own transaction, so the business row and the message commit together or not at all.
- **[@handler](consumer.md)**: register an async function that the relay runs for each staged message. Declare it on the outbox or on an `OutboxRouter` in a feature module.
- **[relay](relay.md)**: a background worker, started with the app, that delivers staged messages with retries and dead-lettering.

## Quick start

Define a payload, stage it inside your transaction, and register a handler. The relay does the rest:

```python title="quickstart.py"
--8<-- "outbox/quickstart.py"
```

Start a Postgres and run it:

```bash
docker run -d --name outbox-pg -p 5432:5432 -e POSTGRES_PASSWORD=secret postgres
until docker exec outbox-pg pg_isready -h localhost -U postgres; do sleep 1; done
POSTGRES_URL=postgresql://postgres:secret@localhost:5432/postgres python quickstart.py
```

Output:
```text title="output"
welcome email to alice@example.com
```

One `COMMIT` makes the user row and the message durable together. `async with micro:` starts the relay, which picks up the message and calls `send_welcome`. If the email API is down, the relay retries with backoff. If it stays down, the message lands in the dead-letter state where you can inspect and redrive it.

## Backend

The outbox is technology-agnostic and delegates storage to a backend. Wire the backend into a `Grelmicro` app via the `Outbox` component. Pass a provider directly to `Outbox(...)`.

!!! tip "Install"
    The Postgres backend needs the `postgres` extra: `pip install "grelmicro[postgres]"`. See the [installation guide](../installation.md) for `uv` and `poetry`.

=== "Postgres"
    ```python
    from grelmicro import Grelmicro
    from grelmicro.outbox import Outbox
    from grelmicro.providers.postgres import PostgresProvider

    postgres = PostgresProvider("postgresql://localhost:5432/app")
    micro = Grelmicro(uses=[Outbox(postgres)])
    ```

`async with micro:` opens the provider, creates the table, and starts the relay together.

| | Postgres | SQLite (planned) | MySQL (planned) |
|---|---|---|---|
| **Use case** | Production | Single-host with restart durability | Production (when MySQL is already deployed) |
| **Multi-node relay** | Yes | No (single file) | Yes |
| **Claim** | `FOR UPDATE SKIP LOCKED` | single-writer | `FOR UPDATE SKIP LOCKED` |

The outbox is built backend-first. Adding SQLite or MySQL later is one adapter file plus a `provider.outbox_backend()` factory, the same shape the [cache](../cache/index.md) and [coordination](../coordination/index.md) components already use for their backends. The producer and consumer API never changes when you switch backends.

The Postgres adapter stores messages in a single `grelmicro_outbox` table. The relay claims a batch with `UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED)`, so every replica claims a disjoint set with no leader and no coordination. The table is created on first connect: pass `auto_migrate=False` when your own migration tool owns the schema, and run the DDL yourself (see [Schema](schema.md)).

## Delivery semantics

Delivery is **at least once**. The relay runs the handler, then marks the message done. A crash in between runs the handler again. Handlers must therefore be idempotent, and every message carries a stable `id` to use as the idempotency key.

Keying the handler on `message.id` does not make it exactly-once. What it guarantees depends on where the side effect lands:

- **An external API that accepts an idempotency key.** Pass `message.id` as that key. A repeated call then has no second effect, for as long as the API keeps the key. This is the only option for a side effect outside your database, such as a payment or an email.
- **The [`@idempotent`](../idempotency/index.md) decorator keyed on `message.id`.** It stores the handler's result after the handler returns. A redelivery after that replays the result and skips the work. A crash between the work and the store stores nothing, so the redelivery runs the work again. It cuts most duplicates, and the handler can still run twice. A key replays only within `ttl`.
- **[`Idempotency.run_within`](../idempotency/index.md#in-your-transaction) in your own transaction, on Postgres.** The database work and its record commit together or not at all, so at most one delivery's database work commits per key within `ttl`. A crash before the commit undoes both, and the redelivery runs the work again. An email or a payment call made in the block is not undone, so it still needs the external key.

The `@idempotent` store uses the [cache](../cache/index.md) backend, so add a `Cache` component alongside the outbox:

```python title="fragment"
from grelmicro.idempotency import Idempotency, idempotent
from grelmicro.outbox import Message

charges = Idempotency("charges")


@outbox.handler(ChargeCard)
@idempotent(charges, key_template="{message.id}")
async def charge(message: Message[ChargeCard]) -> None:
    await payments.charge(message.data, idempotency_key=message.id)
```

The payment API gets `message.id` too, so a payment repeated after a crash is not taken twice, as long as the API keeps the key. For database work, claim the key in the transaction that does the work:

```python title="fragment"
from grelmicro.idempotency import Idempotency
from grelmicro.outbox import Message

store = postgres.idempotency_backend()  # pass it in uses= so the app opens it
credits = Idempotency("credits", backend=store)


@outbox.handler(CreditAdded)
async def add_credit(message: Message[CreditAdded]) -> None:
    async with postgres.client.acquire() as conn, conn.transaction():
        await credits.run_within(
            conn,
            str(message.id),
            lambda: conn.execute(
                "UPDATE accounts SET credit = credit + $1 WHERE id = $2",
                message.data.amount,
                message.data.account_id,
            ),
        )
```

A failed delivery is retried with backoff and eventually dead-lettered. See
[Retries and dead-letter](consumer.md#retries-and-dead-letter).

## Testing

The `MemoryOutboxAdapter` runs the whole outbox in the process with no database. It needs no transaction, so `publish` takes `None` as the handle. Use it in tests and single-process apps:

```python title="testing.py"
--8<-- "outbox/testing.py"
```

Output:
```text title="output"
welcome alice@example.com
```

Messages live in the process and are lost on restart, and each process keeps its own, so the memory backend does not share an outbox across nodes.
