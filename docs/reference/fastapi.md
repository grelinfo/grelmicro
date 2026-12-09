# FastAPI

- **Start here**: [Request handlers and the ambient scope](../architecture/backends.md#request-handlers-and-the-ambient-scope)
- **Install**: the `fastapi` extra is required. Combine it with your other extras, for example `"grelmicro[redis,fastapi]"`. See [Installation](../installation.md#optional-extras).
- **Common recipes**: `micro.install(app)` wires the lifespan and binds the active app inside request handlers, so patterns resolve their backends ambiently without explicit `backend=` wiring. `uses=[OpsServer()]` serves `/livez`, `/readyz`, `/healthz`, and `/metrics` on a port of their own, which is the recommended way. `health_router()` and `metrics_router()` serve them on the app port instead, where every caller reaches them, so gate `/healthz` and `/metrics` there. `uses=[IdempotentRequests()]` replays a stored response when a request repeats its `Idempotency-Key`, `uses=[ConditionalRequests()]` documents `If-Match` and `If-None-Match` in the schema so Swagger offers them, and `dependencies=[CachedResponse(ttl=60)]` answers a repeated read of one route from the cache. `principal: CurrentPrincipal` reads the caller `AuthenticatedRequests` verified, and `dependencies=[Authenticated(scopes=[...])]` requires scopes.

Everything pure ASGI lives in [Starlette](starlette.md), [App](app.md), and
[HTTP](http.md). This module adds what only FastAPI has: the route
dependencies and the health router.

::: grelmicro.integrations.fastapi
    options:
      members:
        - install
        - install_error_responses
        - install_middleware
        - is_bound
        - error_response
        - CachedResponse
        - RateLimited
        - CurrentPrincipal
        - CurrentToken
        - OptionalPrincipal
        - Claims
        - Authenticated
        - Anonymous
        - Conditional
        - ConditionalRequest
        - ConditionalRequired
        - health_router
        - metrics_router
        - CheckResultResponse
        - HealthzResponse
