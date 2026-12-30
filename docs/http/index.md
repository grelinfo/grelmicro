# HTTP

grelmicro is not a web framework. These are the pieces that decide what your
service puts on the wire, whichever framework you picked.

| Page | What it covers |
|---|---|
| [Where a rule applies](where.md) | `include`, `exclude`, what wins, and how to read it back. Learn it once for all of them. |
| [Error Responses](errors.md) | Every rejection answered in one standard format, RFC 9457 or TM Forum. |
| [Authentication](authentication.md) | Every request authenticated with a bearer token, and the verified caller handed to the route. |
| [Conditional Requests](conditional.md) | `ETag` on reads, `If-Match` on writes, so a write cannot erase a change it never saw. |
| [Idempotency Middleware](idempotency.md) | A repeated `Idempotency-Key` replays the stored response instead of running the operation again. |
| [Response Cache](cache.md) | A repeated read is answered from the store instead of the handler, once per key across replicas. |
| [Rate Limit](rate-limit.md) | A caller over its budget is turned away at the edge, and told what it has left. |
| [Ops Server](server.md) | The health and metrics endpoints on a port of their own, for a process that serves no HTTP. |

The [Idempotency](../idempotency/index.md) page covers the same pattern away
from HTTP, as a block or a decorator around any operation.

One more HTTP piece lives with the concern it belongs to:
[Client IP](../security/clientip.md) resolves the real caller behind a reverse
proxy, which is a trust decision before it is an HTTP one.

Each of them is a component you register:

```python
micro = Grelmicro(
    uses=[
        ErrorResponses(),
        ConditionalRequests(),
        IdempotentRequests(),
    ]
)
micro.install(app)
```

Nothing happens without the component. grelmicro installs into a framework you
chose, so it changes nothing about how that framework answers until you ask.

Every one of them takes `exclude` to say which paths it leaves alone, and all
but authentication take `include` too. The response cache, the rate limiter
and the access log are tuned from a mounted ConfigMap while the service runs.
Authentication, conditional requests and idempotent requests are configured at
startup, because what they protect is not a thing to change without a deploy. [Where a rule applies](where.md) covers both, once, for all
of them.

## Declared on a route

The component holds the rules every route shares. A route that needs its own
declares it where it is, in the spelling its framework uses:

| Concern | FastAPI | Litestar | Starlette |
|---|---|---|---|
| public route | `dependencies=[Anonymous()]` | `opt=Anonymous()` | `@Anonymous()` |
| response cache | `dependencies=[CachedResponse(ttl=60)]` | `opt=CachedResponse(ttl=60)` | `@CachedResponse(ttl=60)` |
| rate limit | `dependencies=[RateLimited(search, trusted=proxies)]` | `middleware=[RateLimited(search, trusted=proxies)]` | `@RateLimited(search, trusted=proxies)` |
| idempotency key | `dependencies=[Idempotent(required=True)]` | `opt=Idempotent(required=True)` | `@Idempotent(required=True)` |
| precondition | `conditional: ConditionalRequired` | `guards=[ConditionalRequired()]` | `@ConditionalRequired()` |

A declaration never weakens what the app asks for. It runs once the route
admitted the caller, so it never serves a request authentication refuses, and
it never makes a response for one caller the answer for another. The answers
are the same on all three, byte for byte, and so is what the OpenAPI schema
says about each route.

=== "FastAPI"

    ```python
    --8<-- "http/route_fastapi.py"
    ```

    ```text title="output"
    cached read: 0
    second search: 429
    patch without a key: 400
    put without If-Match: 428
    ```

=== "Litestar"

    ```python
    --8<-- "http/route_litestar.py"
    ```

    ```text title="output"
    cached read: 0
    second search: 429
    patch without a key: 400
    put without If-Match: 428
    ```

=== "Starlette"

    ```python
    --8<-- "http/route_starlette.py"
    ```

    ```text title="output"
    cached read: 0
    second search: 429
    patch without a key: 400
    put without If-Match: 428
    ```

Every one of them is pure ASGI underneath, so it runs on FastAPI, Starlette,
and Litestar alike, and a framework that serves no HTTP simply skips it. Read
[Frameworks](../frameworks.md) for what that means.
