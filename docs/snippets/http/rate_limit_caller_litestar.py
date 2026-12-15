from litestar import Litestar, get

from grelmicro import Grelmicro
from grelmicro.http import (
    AuthenticatedRequests,
    ErrorResponses,
    RateLimitedRequests,
    by_claim,
)
from grelmicro.providers.redis import RedisProvider
from grelmicro.resilience import RateLimiter, RateLimiterComponent
from grelmicro.security import JWTVerifier, TrustedProxies

redis = RedisProvider("redis://localhost:6379/0")
trusted = TrustedProxies(["10.0.0.0/8"])

per_tenant = RateLimiter.sliding_window("tenant", limit=1000, window=60)
search = RateLimiter.sliding_window("search", limit=10, window=60)

micro = Grelmicro(
    uses=[
        RateLimiterComponent(redis),
        ErrorResponses(),
        AuthenticatedRequests(
            JWTVerifier.discover(
                "https://auth.example.com/", audience="orders-api"
            ),
        ),
        RateLimitedRequests(
            per_tenant, key=by_claim("tenant_id"), trusted=trusted
        ),
        RateLimitedRequests(
            search,
            key=by_claim("tenant_id"),
            trusted=trusted,
            include=("/search",),
            name="search",
        ),
    ]
)


@get("/search")
async def do_search() -> list[str]:
    return []


app = Litestar([do_search])
micro.install(app)
