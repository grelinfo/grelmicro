from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from grelmicro import Grelmicro
from grelmicro.http import (
    ConditionalRequests,
    ErrorResponses,
    check_freshness,
    check_precondition,
)

micro = Grelmicro(uses=[ErrorResponses(), ConditionalRequests()])
app = FastAPI()

micro.install(app)


class Cart(BaseModel):
    id: int
    items: list[str]
    version: int
    updated_at: datetime


@app.get("/carts/{cart_id}")
async def read(cart_id: int) -> Cart:
    cart = await load(cart_id)
    # ETag from the version, Last-Modified from the date: one call.
    if check_freshness(cart.version, last_modified=cart.updated_at):
        raise HTTPException(status_code=304)
    return cart


@app.delete("/carts/{cart_id}", status_code=204)
async def delete(cart_id: int) -> None:
    cart = await load(cart_id)
    # If-Match decides when sent, If-Unmodified-Since otherwise.
    check_precondition(cart.version, last_modified=cart.updated_at)


async def load(cart_id: int) -> Cart:
    return Cart(
        id=cart_id,
        items=["apple"],
        version=3,
        updated_at=datetime(2026, 8, 20, 10, 0, tzinfo=UTC),
    )


if __name__ == "__main__":
    with TestClient(app) as client:
        first = client.get("/carts/1")
        stamp = first.headers["last-modified"]
        print("last-modified:", stamp)
        again = client.get("/carts/1", headers={"If-Modified-Since": stamp})
        print("unchanged since:", again.status_code)
        older = "Thu, 20 Aug 2026 09:00:00 GMT"
        stale = client.delete(
            "/carts/1", headers={"If-Unmodified-Since": older}
        )
        print("delete, changed since:", stale.status_code)
        fresh = client.delete(
            "/carts/1", headers={"If-Unmodified-Since": stamp}
        )
        print("delete, unchanged since:", fresh.status_code)
