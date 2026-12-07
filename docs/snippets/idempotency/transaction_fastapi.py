from fastapi import FastAPI
from pydantic import BaseModel

from grelmicro import Grelmicro
from grelmicro.http import IdempotentRequests, route_scoped
from grelmicro.integrations.fastapi import TransactionConnection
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


app = FastAPI()
micro.install(app)


@app.post("/orders", status_code=201)
async def create_order(order: NewOrder, conn: TransactionConnection) -> Order:
    order_id = await conn.fetchval(
        "INSERT INTO orders (amount) VALUES ($1) RETURNING id", order.amount
    )
    return Order(id=order_id, amount=order.amount)
