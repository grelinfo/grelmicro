from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from grelmicro import Grelmicro
from grelmicro.http import IdempotentRequests, route_scoped
from grelmicro.integrations.starlette import transaction_connection
from grelmicro.providers.postgres import PostgresProvider

postgres = PostgresProvider("postgresql://localhost:5432/app")
micro = Grelmicro(
    uses=[
        IdempotentRequests(
            postgres, include=("/orders",), key=route_scoped, require_key=True
        )
    ]
)


async def create_order(request: Request) -> JSONResponse:
    amount = (await request.json())["amount"]
    conn = await transaction_connection(request)
    order_id = await conn.fetchval(
        "INSERT INTO orders (amount) VALUES ($1) RETURNING id", amount
    )
    return JSONResponse({"id": order_id, "amount": amount}, status_code=201)


app = Starlette(routes=[Route("/orders", create_order, methods=["POST"])])
micro.install(app)
