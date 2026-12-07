from typing import Annotated

import asyncpg
from litestar import Litestar, post
from litestar.di import NamedDependency, Provide
from litestar.params import Body
from pydantic import BaseModel

from grelmicro import Grelmicro
from grelmicro.http import IdempotentRequests, route_scoped
from grelmicro.integrations.litestar import transaction_connection
from grelmicro.providers.postgres import PostgresProvider

postgres = PostgresProvider("postgresql://localhost:5432/app")
micro = Grelmicro(
    uses=[
        IdempotentRequests(
            postgres, include=("/orders",), key=route_scoped, require_key=True
        )
    ]
)


class NewOrder(BaseModel):
    amount: int


class Order(BaseModel):
    id: int
    amount: int


@post("/orders", dependencies={"conn": Provide(transaction_connection)})
async def create_order(
    data: Annotated[NewOrder, Body()], conn: NamedDependency[asyncpg.Connection]
) -> Order:
    order_id = await conn.fetchval(
        "INSERT INTO orders (amount) VALUES ($1) RETURNING id", data.amount
    )
    return Order(id=order_id, amount=data.amount)


app = Litestar([create_order])
micro.install(app)
