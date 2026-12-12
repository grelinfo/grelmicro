from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from grelmicro import Grelmicro
from grelmicro.http import (
    AuthenticatedRequests,
    ErrorResponses,
    RateLimitedRequests,
    by_caller,
)
from grelmicro.providers.redis import RedisProvider
from grelmicro.resilience import RateLimiter, RateLimiterComponent
from grelmicro.security import JWTVerifier, TrustedProxies

redis = RedisProvider("redis://localhost:6379/0")
burst = RateLimiter.sliding_window("burst", limit=100, window=60)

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
            burst, key=by_caller, trusted=TrustedProxies(["10.0.0.0/8"])
        ),
    ]
)


async def orders(request: Request) -> JSONResponse:
    return JSONResponse([])


app = Starlette(routes=[Route("/orders", orders)])
micro.install(app)
