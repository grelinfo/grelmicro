from litestar import Litestar, get, patch, put
from litestar.testing import TestClient

from grelmicro import Grelmicro
from grelmicro.cache import Cache
from grelmicro.http import (
    CachedResponses,
    ConditionalRequests,
    ErrorResponses,
    IdempotentRequests,
)
from grelmicro.integrations.litestar import (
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


@get("/products", opt=CachedResponse(ttl=60))
async def products() -> list[str]:
    return ["anvil"]


@get("/search", middleware=[RateLimited(search, key=lambda _scope: "demo")])
async def find() -> list[str]:
    return []


@patch("/orders/1", opt=Idempotent(required=True))
async def update() -> dict[str, str]:
    return {"status": "updated"}


@put("/carts/1", guards=[ConditionalRequired()])
async def replace() -> dict[str, str]:
    return {"status": "saved"}


app = Litestar([products, find, update, replace])
micro.install(app)

if __name__ == "__main__":
    with TestClient(app) as client:
        client.get("/products")
        print("cached read:", client.get("/products").headers["age"])
        client.get("/search")
        print("second search:", client.get("/search").status_code)
        print("patch without a key:", client.patch("/orders/1").status_code)
        print("put without If-Match:", client.put("/carts/1").status_code)
