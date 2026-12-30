from fastapi import FastAPI

from grelmicro import Grelmicro
from grelmicro.http import (
    AuthenticatedRequests,
    ErrorResponses,
    RateLimitedRequests,
    by_caller,
)
from grelmicro.integrations.fastapi import RateLimited
from grelmicro.providers.redis import RedisProvider
from grelmicro.resilience import RateLimiter, RateLimiterComponent
from grelmicro.security import JWTVerifier, TrustedProxies

redis = RedisProvider("redis://localhost:6379/0")

burst = RateLimiter.sliding_window("burst", limit=100, window=60)
search = RateLimiter.sliding_window("search", limit=10, window=60)
proxies = TrustedProxies(["10.0.0.0/8"])

micro = Grelmicro(
    uses=[
        RateLimiterComponent(redis),
        ErrorResponses(),
        AuthenticatedRequests(
            JWTVerifier.discover(
                "https://auth.example.com/", audience="orders-api"
            ),
            exclude=("/livez", "/readyz"),
        ),
        RateLimitedRequests(
            burst,
            key=by_caller,
            trusted=proxies,
            exclude=("/livez", "/readyz"),
        ),
    ]
)
app = FastAPI()


@app.get(
    "/search",
    dependencies=[RateLimited(search, key=by_caller, trusted=proxies)],
)
async def do_search(query: str) -> list[str]:
    return [query]


micro.install(app)
