from decimal import Decimal

import httpx

from grelmicro.cache import TTLCache
from grelmicro.resilience import shield


@shield.api(
    "prices",
    when=httpx.TimeoutException,
    cache=TTLCache(ttl=300),
    key_template="price:{symbol}",
)
async def fetch_price(symbol: str, currency: str = "USD") -> Decimal:
    return Decimal(0)
