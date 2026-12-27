# Idempotency Middleware

Check its [maturity level](../capabilities.md#features-with-no-backend).

The [quick start](../idempotency/index.md#quick-start) reads the key and opens a block in every handler that needs one. `IdempotentRequests()` does it once, for the whole app.

--8<-- "needs_redis.md"

```python title="middleware.py"
--8<-- "idempotency/middleware.py"
```

Handlers stay as they are. There is no key parameter to thread through and no block to open.

A key reused with a different body is refused by default. See [Conflicting payloads](#conflicting-payloads).

Register `IdempotentRequests()` and `micro.install(app)` adds the middleware and describes it in the OpenAPI schema. The bare form keeps a response for a day. `ttl=` says how long, and `namespace=` and `cache=` say where.

The middleware itself is pure ASGI and runs in front of any ASGI app. Add it by hand beside `micro.install(app)`:

```python title="fragment"
from grelmicro.http import IdempotentRequestsMiddleware
from grelmicro.idempotency import Idempotency

app.add_middleware(
    IdempotentRequestsMiddleware,
    idempotency=Idempotency("http", ttl=3600),
)
```

Either way it resolves its `Cache` through the grelmicro request scope, and `install` keeps that scope outside every other middleware. An app that never goes through `install` passes `cache=` to `Idempotency`, a `TTLCache` with a `backend=` and a `serializer=` of its own.

Registered, it runs at the route the request reaches, with `AuthenticatedRequests` or without it. A URL no route answers is never stored or replayed, and is not refused for a missing key. Added by hand, it answers before routing, and decides from `include=`, `exclude=` and the request headers alone.

!!! warning "Added by hand, it does not see a route's own checks"
    A replay is answered before an authentication dependency, or before middleware on a mount that reads a header such as a tenant. Keep such a route out with `include=` or `exclude=`, or register `IdempotentRequests()` and call `micro.install(app)`, which reads them.

## Which endpoints it applies to

Endpoints are grouped by the router they sit on, so selection follows the
router:

```python
payments = APIRouter(prefix="/payments")
app.include_router(payments)

IdempotentRequests(include=("/payments/*",))
```

Three filters on the component, and a fourth door that skips it entirely.

```python
IdempotentRequests(
    methods=("POST", "PATCH"),  # which verbs take a key
    include=("/payments/*",),  # which paths to act on, empty means all
    exclude=("/payments/webhook",),  # which to leave alone, and it wins
)
```

`methods` is the first cut: every other verb passes straight through. A path
matches exactly, unless the pattern ends with `*`, which matches as a prefix.
It is the same word and the same matching on every grelmicro middleware.

A pattern names the route of the app the middleware runs on. An app mounted
under `/sub`, or served behind a `root_path`, still names `/charge`, because
that prefix is taken off before the patterns are read. A middleware registered
on the app that does the mounting sees the whole path instead, so a pattern
there names `/sub/charge`.

The OpenAPI schema is annotated by the same patterns, matched against the same
route, so what the schema publishes is what the middleware covers. Keep a
pattern above any path parameter, `/tenants/*` rather than `/tenants/acme/*` on
a `/tenants/{tenant}/orders` route, because the schema holds the template and
the wire holds the value.

A request without the header passes through anyway, so a route that never
sends one is already unaffected.

**For one route rather than the app**, skip the middleware and use the pattern
directly. The [block form](../idempotency/index.md#quick-start) and the
`@idempotent` decorator make one operation idempotent, with no middleware
registered at all. The difference is what is replayed: the middleware replays
the whole HTTP response, the block replays the value your function returned.

## What each refusal answers

The middleware writes these itself, before the handler runs, so they are the
same on FastAPI, Starlette and Litestar, byte for byte:

| The client did | Status | Why that one |
|---|---|---|
| Sent no key on a route with `require_key` | `400` | The request is malformed for this endpoint. |
| Sent a key over 255 characters | `400` | Longer than the schema publishes. |
| Sent a key holding a byte outside printable ASCII | `400` | A control byte or a high byte reaches the cache as a key and travels through proxies that may rewrite it. |
| Reused a key with a different body, under `fingerprint_body` | `422` | See [Conflicting payloads](#conflicting-payloads). |
| Sent a body over `max_body_size`, under `fingerprint_body` | `413` | Larger than the service reads. |
| Retried while the first request is still running | `409` | See [Duplicates in flight](#duplicates-in-flight). |

Every one is a `4xx`, because every one is something the client can fix. A
backend that is down is the service's fault and stays a `5xx`.

## It runs behind your authentication

`micro.install(app)` puts grelmicro's middleware **innermost**, behind every
middleware the app added itself, whichever order the two were wired in.

That placement is not a preference. A middleware that answers a request on its
own, such as an idempotent replay, must never be the reason a request skipped
the authentication in front of your handlers. Innermost means a replay is
served only after your own middleware has run and let the request through, so a
caller who learns another caller's key is turned away exactly as they would be
on a first request.

`GrelmicroMiddleware` stays outermost, because it only binds a context variable
and changes nothing a client can see.

!!! warning "Litestar builds its stack at construction"
    There, `install` can only wrap the whole app, which puts the middleware
    outside the app's own. grelmicro warns with
    [`middleware-placement`](../diagnostics.md#middleware-placement) and names
    the fix: pass it to `Litestar(middleware=[...])`, after your authentication,
    and `install` then leaves it alone.

## What a client sees

The first request runs the handler and gets the ordinary response:

```http
POST /charge?amount=100 HTTP/1.1
Idempotency-Key: 5f9d2c1e

HTTP/1.1 200 OK
content-type: application/json

{"amount":100}
```

The retry never reaches the handler:

```http
POST /charge?amount=100 HTTP/1.1
Idempotency-Key: 5f9d2c1e

HTTP/1.1 200 OK
content-type: application/json
idempotent-replayed: true

{"amount":100}
```

Same status, same body, and the same headers the handler set. The `idempotent-replayed` header is the one addition, so a client can tell a replay from a fresh run.

A request without the `Idempotency-Key` header passes straight through. Adding the middleware changes nothing until a client opts in.

### The two header names

`Idempotency-Key` is the request header the [Idempotency-Key header draft](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/) registers.

`Idempotent-Replayed` is not standard. The draft names no response header for a replay, so every API picked its own. `Idempotent-Replayed: true` is the one most of them answer with, including Stripe and Increase, which is why it is the default here. Others read `Idempotency-Replayed`, and a few carry a vendor prefix.

Rename either one when your clients already read another:

```python
IdempotentRequests(
    key_header="X-Idempotency-Key",
    replay_header="X-Idempotent-Replayed",
)
```

Both take an HTTP field name. A name holding a space, a colon, a newline, or a non-ASCII character is refused when the component is built, rather than reaching the wire as a broken header. `replay_header` also refuses a name that directs the client, such as `Content-Type`, `Location`, or `Content-Length`, because the marker would take its place. `key_header` refuses a name every request already carries, such as `Content-Type` or `Authorization`, because callers sharing that value would share one stored response.

Give the marker a name of its own. The marker means a replay, so a handler that sets that header itself loses it on every response, and the loss is logged once at warning level.

Both names reach the OpenAPI schema, so a client generated from it reads the name your service picked rather than the default.

## Errors replay too

Every response the app returns is stored, `4xx` and `5xx` included. A handler that writes to the database and then fails on the way out leaves a stored failure, so the retry gets that instead of running the write again.

Store only what you want replayed. A transient `503` stored for the whole `ttl` keeps answering `503` long after the dependency recovers, so exclude the statuses that mean "try again later":

```python
IdempotentRequests(
    skip=lambda response: response["status"] in (429, 502, 503, 504),
)
```

A handler that raises an unhandled exception is different. It stores nothing, so a retry runs fresh rather than replaying a `500` for the whole window. A raised `HTTPException` is not an unhandled exception, and neither is one the app maps to a response with an exception handler of its own. The framework turns it into a response the handler chose, so it is stored and replayed like any other, on every framework.

With a Postgres source it is the other way: a raise and a returned `5xx` roll back and are forgotten. See [The rule](#the-rule).

## What is never stored

Five kinds of response, and each one lets a retry run the handler again:

| Response | Reason |
|---|---|
| Carries `Set-Cookie` | Replaying it hands one caller another caller's session. |
| Carries `Content-Encoding` | The stored bytes would reach a client that never negotiated that encoding. Add the middleware before any compression middleware. |
| Declares trailers | Trailers cannot be replayed faithfully. |
| Body over `max_response_size` (`max_body_size` by default, 1 MiB) | A large response passes through instead of being held in memory. |
| Answered once authentication behind the middleware set its caller | The default key is shared, so replaying it hands one caller another caller's response. |

All five are logged at warning level. Watch for those warnings: a response that was not stored means the next retry runs the handler again.

A request the client left before its body arrived whole, while the response was still unfinished, stores nothing either and is logged the same way. The retry runs the handler on the whole body.

Everything else is stored whatever its content type, so a `201 Created` with an empty body and a `Location` header replays like any other response.

The response streams to the client as the handler produces it. The copy is buffered alongside and written to the cache after the last chunk is sent.

## Stored responses sit at rest

A stored response is the whole response, headers and body, held in the cache
backend for `ttl`. A body carrying a token, a signed URL, or personal data is at
rest there for that long, on whatever backend the `Cache` component points at.

`ttl` is therefore a retention decision, not only a replay window. Set it to the
shortest window that still catches the retries you care about, rather than the
longest one the cache will tolerate. Use `skip` to keep a response out of the
cache entirely when its body should never be written down.

Responses carrying `Set-Cookie` are already never stored, because replaying one
hands a caller another caller's session.

## Custom rules with `skip`

`skip` receives the finished response and returns `True` to leave it unstored. It mirrors [`skip` on `@cached`](../cache/cached.md#decorator-parameters).

```python
IdempotentRequests(skip=lambda response: response["status"] == 202)
```

Use it for a response that is technically replayable but should not be. The four rules above run first, so `skip` never has to re-check them.

## Keys are scoped per route

The stored key combines the normalized authority, scheme, root path, method,
route path, query string, and header value. The same client key on
`POST /charge` and `POST /refund`, on two host-routed tenants, or on two mounts
stores separate entries. Equivalent authority spellings, such as host-name
case or an explicit default port, still identify the same public resource.
The fields use a typed, length-delimited encoding, so a decoded path or raw
query containing control characters cannot move a value across field
boundaries. The default then stores a SHA-256 digest of that serialization as
`v4:` followed by 64 hexadecimal characters. Its 67-byte size is fixed even
for a large path or query, so it remains suitable for an indexed PostgreSQL
text key. A custom `key=` function is not hashed or rewritten: its output remains
the exact stored key.

Without a custom `key=` function, a request carrying `Authorization` or `Cookie`
bypasses idempotency and runs the handler every time. So does a request whose
ASGI scope carries a caller: an authenticated user, a user without
`is_authenticated` such as a Litestar user model, authentication scopes, or a
credential such as a Litestar API key. A response is not stored either when
the app's authentication set its caller only after this middleware, as on a
Litestar app `install` wraps. This safe default keeps private responses out of
a shared entry and ensures authentication inside the application still runs.
Registered, a route that runs checks before its handler bypasses the default
too, on every framework:

| Framework | Checks before the handler |
|---|---|
| FastAPI | A dependency, such as `Depends` authentication that reads an API key from a custom header |
| Starlette | Middleware on the route, on a router or on a mount around it, middleware of a mounted Starlette or FastAPI app, `AuthenticationMiddleware` on the app, and a mounted app of another framework |
| Litestar | A guard, a dependency the handler asks for, a `before_request` hook, middleware on the handler, its controller or a router, and a mounted ASGI app |

`Anonymous()`, `Authenticated`, `CachedResponse()`, a body limit and
grelmicro's own middleware are not checks. Middleware on the app is not
either, on Starlette or on Litestar, except Starlette's
`AuthenticationMiddleware`. Middleware of a mounted Starlette or FastAPI app
is a check for every route under it, because it runs before them, also when
the app is mounted under another one. A route running no check keeps the
route-scoped default key. Required keys are validated before this bypass.
The built-in key format is versioned, so an upgraded process cannot replay an
unscoped entry written by an older release. Custom `key=` values remain
unchanged.

An authenticated Starlette scope bypasses the default too, including when
`AuthenticationMiddleware` reads a custom header. Added by hand, put
authentication outside idempotency so it establishes `scope["user"]` first.
Registered, `AuthenticationMiddleware` on the app or inside a mounted
application bypasses it as well. A mount covers only the routes under it, so
authentication on one sub-application leaves public idempotency on its
siblings. Middleware of your own on the app is not read as a check. Keep it
outside this middleware, or configure an identity-aware `key=` function.

!!! warning "Set `key=` for authenticated replay"
    To make authenticated requests idempotent, fold the caller identity into
    the key. Without that identity, any client that learns another client's
    key could replay their response, body included.

    Fold in an **authenticated** identity. Anything the client sends is chosen by the client, so a key built from a raw header lets a caller name the tenant whose entry they read.

    ```python
    import json

    from grelmicro.http import IdempotentRequests


    def tenant_key(scope, key):
        user = scope.get("user")
        if user is None or not user.is_authenticated:
            raise PermissionError("idempotency needs an authenticated caller")
        return json.dumps(
            ["tenant-v1", str(user.tenant_id), scope["path"], key],
            ensure_ascii=True,
            separators=(",", ":"),
        )


    IdempotentRequests(key=tenant_key)
    ```

    Three things carry the isolation here. The identity comes from
    authentication rather than from the request. The structured encoding
    preserves every field boundary even when a value contains punctuation.
    And a missing identity raises instead of returning a partial key.

    That last one is the general rule: **a key that is partly missing does not fail, it merges.** Callers whose key lost the same component land in one entry and replay each other, while the request still answers normally.

    `scope["user"]` is set by an authentication middleware. A registered `IdempotentRequests()` runs innermost, behind every middleware the app added, so the key reads it whichever order the two were wired in. A hand-added `IdempotentRequestsMiddleware` needs that middleware to run **outside** it, which means adding it **after**. That ordering also ensures authentication runs before a replay is served. The same applies to anything else the key reads from the scope, including `ClientAddressMiddleware`:

    ```python title="fragment"
    app.add_middleware(
        IdempotentRequestsMiddleware, idempotency=Idempotency("http"), key=tenant_key
    )
    app.add_middleware(AuthenticationMiddleware, backend=...)
    ```

    Get that backwards on the hand-added one and the value is not set yet. `IdempotentRequestsMiddleware` refuses a key carrying an unresolved `None` rather than storing under it, so the mistake surfaces on the first request instead of quietly merging callers.

!!! warning "A client address is not a tenant identity"
    `ClientAddressMiddleware` resolves who connected, not who they are. Carrier-grade NAT puts many subscribers behind one address, so they would share an idempotency entry, and a caller moving between networks changes address mid-retry and loses the replay. Use it to rate limit, not to separate tenants.

The `key=` function receives the ASGI scope and the client's key, and returns the whole stored key. It mirrors [`key` on `@cached`](../cache/cached.md#custom-keys).

## Duplicates in flight

A duplicate that arrives while the first execution is still running waits for it, then replays its response.

The wait folds duplicates across replicas through the app's `Coordination` lock backend. Without one, it folds in the process only, so the [backend check](../deployment.md#the-backend-check) refuses to start in `staging` and `production` until you register one or pass `requires="process"`. See [Single-flight duplicates](../idempotency/index.md#single-flight-duplicates).

The wait is bounded by `max_wait`, ten seconds by default:

```http
HTTP/1.1 409 Conflict
content-type: application/problem+json
retry-after: 1

{
  "type": "https://grelmicro.grel.info/http/errors/#idempotency-in-flight",
  "title": "Idempotent request in flight",
  "status": 409,
  "detail": "A request with this Idempotency-Key is still running. Retry after the delay in the Retry-After header to read its response.",
  "instance": "/charge",
  "retry_after": 1.0
}
```

Past the timeout the duplicate receives that instead of holding the connection open.

Every response the middleware writes itself follows the [error format](errors.md) the app registered, the `400`, `409`, `413`, and `422` alike, so a client reads the same shape here as from a rejection raised in a handler. The body below is RFC 9457, the default.

## Conflicting payloads

`IdempotentRequests` hashes the request body and stores the hash with the response. A key reused with a different body gets `422 Unprocessable Content` instead of a wrong replay, matching the [Idempotency-Key header draft](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/).

Fingerprinting buffers the request body before the handler runs. A request body over `max_body_size` is answered with `413`. Raise `max_body_size` for routes that take larger bodies, or leave them out with `exclude=`.

Pass `fingerprint_body=False` to replay the first response whatever the body, as before 0.46.0. The component also reads `GREL_IDEMPOTENT_REQUESTS_FINGERPRINT_BODY`. See the [migration note](../migration.md#0-46-fingerprint-body).

```python
IdempotentRequests(fingerprint_body=False)
```

The draft says `422` here and Stripe answers `400`, so this is the one status the middleware lets you pick:

```python
IdempotentRequests(reused_status=400)
```

The body does not change, so a client branching on the `type` identifier reads the same thing either way, and the OpenAPI schema publishes whichever status you chose. The other two statuses are not configurable, because the draft, Stripe, and every implementation in between already agree on them: `400` for a missing or malformed key, `409` for a duplicate arriving while the first request is still running.

The block form raises `IdempotencyConflictError` to your handler instead, which [Error Responses](errors.md) renders with the draft's `422`.

## Declare it on a route

`methods`, `include` and `exclude` decide for the app. A route that takes a
key the component does not name, or one that must require it, declares
`Idempotent()`:

=== "FastAPI"

    ```python
    from fastapi import FastAPI

    from grelmicro.integrations.fastapi import Idempotent

    app = FastAPI()


    @app.patch("/orders/{order_id}", dependencies=[Idempotent(required=True)])
    async def update(order_id: int) -> dict[str, int]:
        return {"order_id": order_id}
    ```

=== "Litestar"

    ```python
    from litestar import Litestar, patch

    from grelmicro.integrations.litestar import Idempotent


    @patch("/orders", opt=Idempotent(required=True))
    async def update() -> dict[str, bool]:
        return {"updated": True}


    app = Litestar(route_handlers=[update])
    ```

    It is an `opt` mapping, so it merges with `Anonymous()` and options of
    your own. On a router or a controller, it covers each write under it.

=== "Starlette"

    ```python
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from grelmicro.integrations.starlette import Idempotent


    @Idempotent(required=True)
    async def update(request: Request) -> JSONResponse:
        return JSONResponse({"order_id": request.path_params["order_id"]})


    app = Starlette(
        routes=[Route("/orders/{order_id:int}", update, methods=["PATCH"])]
    )
    ```

    On an `HTTPEndpoint`, decorate the method that takes the key.

The route is covered on each of its methods except `GET`, `HEAD` and
`OPTIONS`, whatever `methods`, `include` and `exclude` say. `required=True`
answers `400` to a request without the key. A route never relaxes the
component: with `IdempotentRequests(require_key=True)`, `required=False` still
requires the key. A declaration on a route answering only reads fails install,
naming it. The same rules keep holding at the route: a request carrying a
credential is replayed only to the same caller, as
[Keys are scoped per route](#keys-are-scoped-per-route) says.

It needs a registered `IdempotentRequests()`, which holds the store and the
window. A middleware added by hand reads no route, so the declaration does
nothing there.

## OpenAPI

Nothing the middleware answers reaches the schema FastAPI or Litestar generates on its own. A client built from that schema never learns the header exists, and Swagger offers no field for it. `micro.install(app)` writes it there on FastAPI and Litestar, so a registered component needs nothing else. Pass `openapi=False` to leave the schema alone:

```python
from grelmicro.http import IdempotentRequests

IdempotentRequests(openapi=False)
```

Every operation the middleware covers, a route declaring `Idempotent()` included, gains the `Idempotency-Key` header parameter, marked required where the key is, and the responses the middleware itself returns. The schema is described when it is built, so routes added after `install` are covered too.

An operation that already declares the header keeps its own declaration. The `422` that FastAPI generates for request validation keeps its schema and gains the idempotency case in its description and the problem media type alongside it, so neither is lost.

Each response the middleware adds points at a `ProblemDetail` component, so a generated client knows the body it will get.

!!! note "Mounted sub-applications"
    A mounted sub-application builds its own schema. Install `micro` on it as well.

## Background tasks

A background task runs after the response is sent. The response is stored only once the task ends, so a duplicate waits for the task, and past `max_wait` it gets `409`. A task that raises stores nothing, so a retry runs the handler again. Keep background tasks short, and put anything a retry must not repeat in the handler.

A FastAPI dependency that commits a transaction needs `Depends(get_session, scope="function")`. With the default scope it commits after the response is sent, so the client can read a success for a write that then fails to commit.

## In the request's transaction { #in-the-requests-transaction }

The cache stores the response beside your database, so a crash between the
two can keep the work and lose the record. Pass a Postgres source instead, and
every covered request runs in one transaction that holds the endpoint's writes
and the stored response. It commits before the first byte of the response is
sent.

--8<-- "needs_postgres.md"

The endpoint takes the connection and writes. It reads no key, opens no
transaction and stores nothing:

=== "FastAPI"

    ```python
    --8<-- "idempotency/transaction_fastapi.py"
    ```

=== "Litestar"

    ```python
    --8<-- "idempotency/transaction_litestar.py"
    ```

    `dependencies={"conn": Provide(transaction_connection)}` can sit on a
    router or the app instead, once for every handler.

=== "Starlette"

    ```python
    --8<-- "idempotency/transaction_starlette.py"
    ```

    Read the body before you take the connection. FastAPI and Litestar do
    that on their own for a declared body.

The source is a `PostgresProvider`, its class, or a
`PostgresIdempotencyAdapter` you already built, for example one an
`Idempotency("orders", backend=store)` shares. The app opens it. The table
name is set on the store, `postgres.idempotency_backend(table_name="...")`.

### The rule

**Return means commit and remember. Raise means roll back and forget.**

- A response the route returns with a status below `500` commits with the
  work, and a retry replays it byte for byte.
- A raise rolls back and is forgotten, whatever the exception handler
  answers, a `2xx` included. The handler's response is sent as it is. A raise
  in the endpoint, a dependency, a guard, a hook or the body validation all
  count.
- A returned `5xx` rolls back and is forgotten too, so a transient `503` is
  never replayed for a day.

An endpoint that must remember a refusal returns it, such as
`JSONResponse({"detail": "out of stock"}, status_code=409)`.

A database error the endpoint catches aborts the transaction, and Postgres
refuses every later statement on it. The request is then rolled back and not
stored: a status of `400` or more is sent as is, and a lower one becomes
`500`, since the work it reports was undone. To catch an error and go on,
run the statement in a savepoint:

```python title="fragment"
try:
    async with conn.transaction():
        await conn.execute("INSERT INTO reservations (seat) VALUES ($1)", seat)
except asyncpg.UniqueViolationError:
    return JSONResponse({"detail": "seat taken"}, status_code=409)
```

The savepoint undoes the failed statement alone, so the rest of the work
commits, and the `409` is stored and replayed.

### Who shares a record

`key=` is required with a source. It decides who shares a stored response:

| Key | Stored under | Use it on |
|---|---|---|
| `route_scoped` | The authority, scheme, root path, method, route, query and client key. | Routes that take no credential. |
| `caller_scoped` | `route_scoped` plus the issuer and subject `AuthenticatedRequests` verified. A request with no caller, on a route that takes no credential, is keyed as `route_scoped`. | Routes behind `AuthenticatedRequests`. |
| A function of your own | Whatever it returns, holding the client key. | A tenant, or a caller your own code verifies. |

```python title="fragment"
micro = Grelmicro(
    uses=[
        AuthenticatedRequests(...),
        IdempotentRequests(postgres, include=("/orders",), key=caller_scoped),
    ]
)
```

Two callers who send the same key never see each other's response. A replay
is answered before the route's own dependencies, so the key function is what
keeps callers apart.

`route_scoped` and `caller_scoped` take a source. Without one they are
refused, since the cache form's default key already folds in the route and
lets a request carrying `Authorization` or `Cookie` pass through.

### What the client gets

| Case | The client gets | What commits |
|---|---|---|
| First request with a key | The endpoint's response. | The work and the stored response, together. |
| Same key and body, a stored record | The stored response, plus `Idempotent-Replayed: true`. The endpoint does not run. | Nothing. |
| Same key, another body | `422` (or `reused_status`). | Nothing. |
| Duplicate while the first is in flight, on any replica | `409` with `Retry-After: 1`, at once. | Nothing. |
| A raise, handled or not | The handler's response, or the framework's `500`. | Nothing. A retry runs again. |
| A returned `5xx` | That response. | Nothing. A retry runs again. |
| A database error caught without a savepoint | A status of `400` or more as it is. A lower one becomes `500`, problem type [`transaction-failed`](errors.md#transaction-failed). | Nothing. A retry runs again. |
| A response that cannot be stored: `Set-Cookie`, `Content-Encoding`, trailers, or over `max_response_size` | A status of `400` or more as it is. A lower one becomes `500`, problem type [`transaction-failed`](errors.md#transaction-failed), logged at error level. | Nothing. |
| No pool connection within `pool_timeout` | `503` with `Retry-After: 1`, problem type [`transaction-unavailable`](errors.md#transaction-unavailable). | Nothing. |
| The commit fails | `500`, problem type [`transaction-failed`](errors.md#transaction-failed). For a serialization failure or a deadlock, `503` with `Retry-After: 1`, problem type [`transaction-conflict`](errors.md#transaction-conflict). | Nothing. |
| No key, `require_key=False` | The endpoint's response, in a transaction that stores nothing. A retry runs again. | The work only. |
| No key, `require_key=True` | `400`. | Nothing. |

A request without a key takes its connection on the first accessor call. A
route that never asks for the connection takes none.

### When the commit happens

The response is held whole, and the transaction commits on its last body
chunk, before anything is sent. The connection goes back to the pool right
there. Then:

- Background tasks, and Litestar's `after_response`, run after the commit,
  outside the transaction. They see the committed rows. They cannot use the
  request's connection, which raises `InterfaceError` once it is back in the
  pool.
- A FastAPI yield dependency that uses the connection, itself or through a
  dependency of its own, declares `Depends(..., scope="function")`, so its
  code after `yield` runs before the commit. One with the default scope is
  refused when the app starts.
- A streaming response is held whole too, up to `max_response_size`. A client
  that leaves stops it, and its work rolls back. A route that declares a
  stream is refused when the app starts.

### Guaranteed

- **Atomic.** The endpoint's writes on the provided connection and the stored
  response commit together, or not at all.
- **Commit before the first byte.** The client never receives a returned
  response for work that can still roll back.
- **One execution per key.** A duplicate in flight gets `409` and never runs,
  on any replica. A crash before the commit runs the work once more on retry,
  and a crash after it replays.
- **Raise means roll back**, on all three frameworks, whatever the dependency
  order.
- **Bounded resources.** A request with a key holds no connection while its
  body arrives. A request waits at most `pool_timeout` for a connection, and a
  response is held up to `max_response_size`.
- **No leaked connection.** Commit, rollback and release run to their end
  whatever cancels the request, a server's shutdown timeout included.

### Not guaranteed

- **Work on another connection.** Only the provided connection joins the
  transaction.
- **External side effects.** A rollback cannot undo an HTTP call or an email.
  Publish to the [outbox](../outbox/index.md) on the same connection, so the
  message commits with the work:

    ```python title="fragment"
    await outbox.publish(conn, OrderPlaced(order_id=order_id))
    ```

- **Code after the commit.** Background tasks, Litestar `after_response` and a
  FastAPI default-scope dependency teardown run after it. An error there does
  not undo it.
- **The outcome of a disconnect.** A client that leaves mid-request gets a
  commit or a rollback, depending on the server. Both are safe.
- **Switching stores keeps stored keys.** See [Switching from the
  cache](#switching-from-the-cache).
- **Waiting duplicates.** A wait would hold a pooled connection per duplicate,
  so a duplicate gets `409`.
- **Checks on replay.** A replay is answered before the route's own
  dependencies. The key function decides who shares a record.
- **Callers your own code verifies.** `caller_scoped` reads only the caller
  `AuthenticatedRequests` verified, so on a route that checks a credential
  itself, such as a FastAPI dependency or a Litestar guard, callers share a
  record. Pass a `key=` function that folds in that caller.
- **Another isolation level.** `BEGIN` runs at the server's default, and
  `READ COMMITTED` is the one to use. Under `REPEATABLE READ` or
  `SERIALIZABLE`, some duplicates get a retryable `409` instead of a replay.
- **Response bodies at rest.** Stored responses sit in the application
  database and its backups for `ttl`. Leave a route that returns a one-time
  secret out with `exclude=`, and run its own transaction with
  [`within`](../idempotency/index.md#in-your-transaction).
- **Not supported:** a commit or a rollback inside the endpoint, more than one
  key per request (`within` refuses the request's connection), WebSockets,
  SQLAlchemy sessions, and a hand-added `IdempotentRequestsMiddleware`, which stays
  on the cache.

### How it differs from the cache

| | Cache | Postgres source |
|---|---|---|
| Where the record lives | The registered `Cache`. | The `grelmicro_idempotency` table, in the request's transaction. |
| A raise a handler answers | Stored and replayed. | Rolled back and forgotten. |
| A returned `5xx` | Stored and replayed, unless `skip=` leaves it out. | Rolled back and forgotten. |
| A response that cannot be stored | Sent, and the work is kept. | Rolled back. |
| A duplicate in flight | Waits up to `max_wait`, then `409`. | `409` at once. |
| `key=` | Optional. | Required. |
| `fingerprint_body` | Optional. | Always on. |
| `cache=`, `skip=`, `max_wait=` | Taken. | Refused. |
| When the response is sent | As the handler produces it. | Whole, after the commit. |

### Switching from the cache { #switching-from-the-cache }

The table does not read keys stored in the cache. Switching a route forgets
them, as if they expired.

- **The default:** switch every replica at once, with Kubernetes
  `strategy: Recreate` or a blue-green cut-over, so two replicas with
  different stores never serve one key. A retry of a request finished before
  the switch runs again, so switch at a quiet time.
- **For a route whose retries must replay across the switch:** add the table form on a new
  route, such as `/v2/orders`, and keep the cache form on the old one until
  clients moved and `ttl` passed. A request and its retries stay on one store.

### Size the pool

Each covered request holds one pooled connection from the claim to the
commit, external calls included.

- Size the pool for the concurrent covered requests. A provider built from a
  URL opens asyncpg's default pool of 10 connections. For another size, build
  the pool with `asyncpg.create_pool(url, max_size=...)` and pass it to
  `PostgresProvider.from_client(pool)`.
- Never take a second connection from the same pool inside a covered request.
  Under load, every request waits for a connection none of them gives back,
  and `pool_timeout` turns that into `503` answers.
- Set `idle_in_transaction_session_timeout` above the slowest handler.
  Managed databases often set it low, and it ends a transaction that waits on
  an external call.

### Refused at setup

Construction refuses a source that is not Postgres, a provider built with
`from_engine`, a missing `key=`, `cache=` or `skip=`, and an explicit
`fingerprint_body=False` or `max_wait`, in code or in the environment.
`pool_timeout`, `route_scoped` and `caller_scoped` without a source are
refused too.

`micro.install(app)`, and the app's startup for a route added later, refuse
with a message naming the fix:

- A covered path that reaches a mount grelmicro cannot walk into.
- Two `IdempotentRequests` covering one route, one of them with a source.
- `caller_scoped` without `AuthenticatedRequests`, and `route_scoped` on a
  route that requires a credential.
- `AuthenticatedRequests` passed to `Litestar(middleware=[...])`, where it
  runs after the transaction.
- Litestar's `compression_config` reaching a covered route.
- A covered route that declares a streaming response, on FastAPI and Litestar.
- On FastAPI, `TransactionConnection` on a route no source covers, by path or
  method, in a sync endpoint or dependency, or in or under a yield dependency
  with the default scope.

On Litestar and Starlette, `transaction_connection(request)` on a route no
source covers answers `500`, logged at error level naming the route.

## Parameters

`IdempotentRequests` and `IdempotentRequestsMiddleware` take the same options. Only the registered one reads the routes.

| Parameter | Default | Behaviour |
|---|---|---|
| `source` | `None` | A Postgres provider or store, which runs each covered request in a transaction. See [In the request's transaction](#in-the-requests-transaction). Component only. |
| `ttl` | one day | How long a stored response replays for, in whole seconds or as a `timedelta`. Component only. |
| `namespace` | `"http"` | Namespace the stored keys sit under. Component only. |
| `cache` | the registered `Cache` | The `TTLCache` responses are stored in. Component only. |
| `idempotency` | required on the middleware | The `Idempotency` it stores through. The component builds one from `ttl`, `namespace` and `cache`. |
| `key_header` | `"Idempotency-Key"` | Request header carrying the key. Up to 255 printable ASCII characters, such as a UUID. |
| `replay_header` | `"Idempotent-Replayed"` | Response header marking a replay. No standard names one, so pick what your clients read. |
| `methods` | `("POST",)` | Methods that take a key. Every other method passes through. |
| `key` | `None` | Build the stored key from the scope and the client key. Required for authenticated replay and multi-tenant isolation. |
| `skip` | `None` | Predicate over the finished response. Return `True` to not store it. |
| `require_key` | `False` | Answer `400` when a matched method arrives without the header. |
| `fingerprint_body` | `True` | Hash the request body and answer `422` on a reused key with a different body. |
| `max_body_size` | `1048576` | Largest request body held in memory, in bytes. Caps the fingerprinted request. |
| `max_response_size` | `None` | Largest response held in memory, in bytes. `None` is the same as `max_body_size`. |
| `pool_timeout` | `5.0` | Seconds a request waits for a pool connection before `503`. Only with a source. Component only. |
| `max_wait` | `10.0` | Seconds a duplicate waits for an execution in flight before `409`. |
| `include` | `()` | Paths the middleware acts on. Empty means every path. Exact match unless the pattern ends with `*`. |
| `exclude` | `()` | Paths the middleware leaves alone, whatever `include` says. |
| `reused_status` | `422` | Status for a key reused with a different payload. `400` matches Stripe. |
| `openapi` | `True` | Describe both headers and the middleware responses in the OpenAPI schema. Only this component's rules, so a second set can stay unpublished. Component only. |
| `name` | `"default"` | Registration name, for a second set of rules on one app. Component only. |
