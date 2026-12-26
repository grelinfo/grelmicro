from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from grelmicro import Grelmicro
from grelmicro.cache import Cache
from grelmicro.http import (
    CachedResponses,
    ConditionalRequests,
    ErrorResponses,
    IdempotentRequests,
)
from grelmicro.integrations.starlette import (
    CachedResponse,
    ConditionalRequired,
    Idempotent,
    RateLimited,
)
from grelmicro.providers.memory import MemoryProvider
from grelmicro.resilience import RateLimiter, RateLimiterComponent

memory = MemoryProvider()
search = RateLimiter.sliding_window("search", limit=1, window=60)
micro = Grelmicro(
    uses=[
        memory,
        RateLimiterComponent(memory),
        Cache(memory),
        ErrorResponses(),
        CachedResponses(),
        IdempotentRequests(),
        ConditionalRequests(),
    ]
)


@CachedResponse(ttl=60)
async def products(request: Request) -> JSONResponse:
    return JSONResponse(["anvil"])


@RateLimited(search, key=lambda _scope: "demo")
async def find(request: Request) -> JSONResponse:
    return JSONResponse([])


@Idempotent(required=True)
async def update(request: Request) -> JSONResponse:
    return JSONResponse({"status": "updated"})


@ConditionalRequired()
async def replace(request: Request) -> JSONResponse:
    return JSONResponse({"status": "saved"})


app = Starlette(
    routes=[
        Route("/products", products),
        Route("/search", find),
        Route("/orders/1", update, methods=["PATCH"]),
        Route("/carts/1", replace, methods=["PUT"]),
    ]
)
micro.install(app)

if __name__ == "__main__":
    with TestClient(app) as client:
        client.get("/products")
        print("cached read:", client.get("/products").headers["age"])
        client.get("/search")
        print("second search:", client.get("/search").status_code)
        print("patch without a key:", client.patch("/orders/1").status_code)
        print("put without If-Match:", client.put("/carts/1").status_code)
