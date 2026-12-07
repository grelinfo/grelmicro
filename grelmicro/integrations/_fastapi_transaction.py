"""The connection of the request's transaction, as a FastAPI dependency.

`grelmicro.integrations.fastapi` loads this module on first access to
`TransactionConnection`, so importing the integration never imports
`asyncpg`. Without `asyncpg`, the module still loads, so a star import of
the integration works without the postgres extra.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any

if TYPE_CHECKING:
    from asyncpg import Connection
else:
    try:
        from asyncpg import Connection
    except ImportError:
        Connection = Any

try:
    # Read at runtime by FastAPI, so imported here. The module has to import
    # without FastAPI, where the alias carries no dependency.
    from fastapi import Depends as _Depends
    from fastapi import Request

    HAS_FASTAPI = True
except ImportError:  # pragma: no cover - the reimport test walks this
    HAS_FASTAPI = False

from grelmicro.http._transaction import connection_of, declare_accessor

__all__ = ["TransactionConnection"]


@declare_accessor
async def _transaction_connection(request: Request) -> Connection:
    """Return the connection of the request's transaction.

    Raises:
        OutOfContextError: If no component runs the request in a
            transaction.
        TransactionUnavailableError: If no connection came free in time.
    """
    return await connection_of(request.scope)


TransactionConnection = Annotated[
    Connection,
    _Depends(_transaction_connection) if HAS_FASTAPI else None,
]
"""The connection of the request's transaction.

```python
from grelmicro.integrations.fastapi import TransactionConnection


@app.post("/orders", status_code=201)
async def create_order(order: NewOrder, conn: TransactionConnection) -> Order:
    order_id = await conn.fetchval(
        "INSERT INTO orders (amount) VALUES ($1) RETURNING id", order.amount
    )
    return Order(id=order_id, amount=order.amount)
```

It is the connection of the transaction the component covering the route
opened, `IdempotentRequests` with a Postgres source. Work on it commits
with the request: a returned response below `500` commits, and a raise or
a returned `5xx` rolls back. Never commit or roll back on it yourself.

A route no such component covers, by path and method, is refused when the
app starts. A yield dependency that takes it, itself or through a
dependency of its own, declares `Depends(..., scope="function")`, so its
code after `yield` runs before the commit.

Read more in the [Idempotency Middleware](../http/idempotency.md) docs.
"""
