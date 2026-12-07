"""The connection of the request's transaction, for a Starlette endpoint.

`grelmicro.integrations.starlette` loads this module on first access to
`transaction_connection`, so importing the integration never imports
`asyncpg`. Without `asyncpg`, the module still loads, so a star import of
the integration works without the postgres extra.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from starlette.requests import HTTPConnection
from typing_extensions import Doc

from grelmicro.http._transaction import connection_of, declare_accessor

if TYPE_CHECKING:
    from asyncpg import Connection

__all__ = ["transaction_connection"]


@declare_accessor
async def transaction_connection(
    request: Annotated[
        HTTPConnection,
        Doc("The request the endpoint was handed."),
    ],
) -> Connection:
    """Return the connection of the request's transaction.

    ```python
    from grelmicro.integrations.starlette import transaction_connection


    async def create_order(request: Request) -> JSONResponse:
        amount = (await request.json())["amount"]
        conn = await transaction_connection(request)
        order_id = await conn.fetchval(
            "INSERT INTO orders (amount) VALUES ($1) RETURNING id", amount
        )
        return JSONResponse({"id": order_id}, status_code=201)
    ```

    It is the connection of the transaction the component covering the
    route opened, `IdempotentRequests` with a Postgres source. Work on it
    commits with the request: a returned response below `500` commits,
    and a raise or a returned `5xx` rolls back. Never commit or roll back
    on it yourself. Read the request body before you take it.

    Read more in the [Idempotency Middleware](../http/idempotency.md) docs.

    Raises:
        OutOfContextError: If no component runs the request in a
            transaction, logged at error level naming the route.
        TransactionUnavailableError: If no connection came free in time.
    """
    return await connection_of(request.scope)


transaction_connection.__module__ = "grelmicro.integrations.starlette"
