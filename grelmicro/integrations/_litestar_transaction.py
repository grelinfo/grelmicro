"""The connection of the request's transaction, for a Litestar handler.

`grelmicro.integrations.litestar` loads this module on first access to
`transaction_connection`, so importing the integration never imports
`asyncpg`. Without `asyncpg`, the module still loads, so a star import of
the integration works without the postgres extra.

Its annotations are read at runtime, where Litestar resolves what to
inject, so they are not postponed.
"""

from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Annotated, Any, cast

from litestar import Request
from typing_extensions import Doc

from grelmicro.http._transaction import connection_of, declare_accessor

if TYPE_CHECKING:
    from asyncpg import Connection
else:
    try:
        from asyncpg import Connection
    except ImportError:
        Connection = Any

__all__ = ["transaction_connection"]


@declare_accessor
async def transaction_connection(
    request: Annotated[
        Request[Any, Any, Any],
        Doc("The request the handler was handed."),
    ],
) -> Connection:
    """Return the connection of the request's transaction.

    Call it in a handler, or provide it as a dependency:

    ```python
    from litestar import post
    from litestar.di import NamedDependency, Provide
    from litestar.params import Body

    from grelmicro.integrations.litestar import transaction_connection


    @post("/orders", dependencies={"conn": Provide(transaction_connection)})
    async def create_order(
        data: Annotated[NewOrder, Body()],
        conn: NamedDependency[asyncpg.Connection],
    ) -> Order:
        order_id = await conn.fetchval(
            "INSERT INTO orders (amount) VALUES ($1) RETURNING id", data.amount
        )
        return Order(id=order_id, amount=data.amount)
    ```

    It is the connection of the transaction the component covering the
    route opened, `IdempotentRequests` with a Postgres source. Work on it
    commits with the request: a returned response below `500` commits,
    and a raise or a returned `5xx` rolls back. Never commit or roll back
    on it yourself.

    Read more in the [Idempotency Middleware](../http/idempotency.md) docs.

    Raises:
        OutOfContextError: If no component runs the request in a
            transaction, logged at error level naming the route.
        TransactionUnavailableError: If no connection came free in time.
    """
    return await connection_of(cast("MutableMapping[str, Any]", request.scope))


transaction_connection.__module__ = "grelmicro.integrations.litestar"
