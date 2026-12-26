from fastapi import FastAPI
from fastapi.testclient import TestClient

from grelmicro import Grelmicro
from grelmicro.cache import Cache
from grelmicro.http import (
    CachedResponses,
    ConditionalRequests,
    ErrorResponses,
    IdempotentRequests,
)
from grelmicro.integrations.fastapi import (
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
app = FastAPI()


@app.get("/products", dependencies=[CachedResponse(ttl=60)])
async def products() -> list[str]:
    return ["anvil"]


@app.get(
    "/search", dependencies=[RateLimited(search, key=lambda _scope: "demo")]
)
async def find() -> list[str]:
    return []


@app.patch("/orders/1", dependencies=[Idempotent(required=True)])
async def update() -> dict[str, str]:
    return {"status": "updated"}


@app.put("/carts/1")
async def replace(conditional: ConditionalRequired) -> dict[str, str]:
    return {"status": "saved"}


micro.install(app)

if __name__ == "__main__":
    with TestClient(app) as client:
        client.get("/products")
        print("cached read:", client.get("/products").headers["age"])
        client.get("/search")
        print("second search:", client.get("/search").status_code)
        print("patch without a key:", client.patch("/orders/1").status_code)
        print("put without If-Match:", client.put("/carts/1").status_code)
