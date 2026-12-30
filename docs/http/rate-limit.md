# Rate Limit

Check its [maturity level](../capabilities.md#features-with-no-backend).

A `RateLimiter` hands back a `RateLimitResult` and stops. Every service then
writes the same `429` by hand, and most write it wrong: no `Retry-After`, no
quota, a body that does not match what the rest of the app answers with, and a
bucket keyed on the socket peer, which behind an ingress is the ingress.

--8<-- "needs_redis.md"

Take the decision to the edge instead:

```python
--8<-- "http/rate_limit.py"
```

Every request spends one token of every limiter listed. A burst limit stands
beside a daily one, and a request passes both or is turned away by the first
that says no.

With [`AuthenticatedRequests`](authentication.md), a request spends its
tokens once its route admitted it. A request the route refuses, and one no
route answers, spends none. A [flood limit](#limiting-floods-before-routing)
covers those.

## What the caller is told

Allowed or refused, the response states what is left, in the two fields of the
[RateLimit header specification](https://datatracker.ietf.org/doc/draft-ietf-httpapi-ratelimit-headers/):

```text
RateLimit: "burst";r=97;t=42, "daily";r=9713;t=51840
RateLimit-Policy: "burst";q=100;w=60, "daily";q=10000;w=86400
```

`r=` is what is left, `t=` the seconds until it resets, `q=` the quota and
`w=` the window. Both fields are lists, which is why two policies fit in one
answer.

A refusal adds `Retry-After` and travels the same `AdmissionError` path every
other rejection takes, so it is rendered by the registered
[`ErrorResponses`](errors.md) as `application/problem+json`, and one `except`
still covers every way a caller is turned away.

`legacy_headers=True` adds `X-RateLimit-Limit`, `-Remaining` and `-Reset`, the
superseded fields, for a client that reads only those. They carry whichever
limiter is closest to being spent.

!!! note "A token bucket states no policy"
    `RateLimit-Policy` describes a quota over a window. A token bucket refills
    continuously, so its reset is the wait for the next token rather than the
    edge of a window, and a policy built from it would promise a reset that
    never comes. A window shorter than a second is left out for the same
    reason: written as the whole second the header takes, it would publish
    half the rate it enforces. Both state `RateLimit` and nothing else.

## Who is metered

The bucket is the resolved client address: the socket peer, unless a proxy you
trust vouched for another one.

```python
RateLimitedRequests(burst, trusted=TrustedProxies(["10.0.0.0/8"]))
```

That is not a detail. A limiter keyed on the peer meters the ingress, so one
caller spends everybody's budget. A limiter keyed on a raw `X-Forwarded-For`
meters whatever the caller wrote there, so nobody spends anything.
[`TrustedProxies`](../security/clientip.md) is what tells the two apart, and
it is required: without it, and without a `key` of your own, the component is
refused where it is written rather than metering the wrong thing. So is a
route's own `RateLimited`, which takes the same `trusted=`. FastAPI's
`RateLimited` shipped without that rule, so it warns with
`Grelmicro047Warning` until 0.47.0 and raises `TypeError` from then.

The address is resolved once per request and left where
`ClientAddressMiddleware` leaves it, so a route that meters itself reads the
same caller.

!!! warning "A bucket is only as good as its key"
    A key a caller controls is a key a caller can rotate. Behind a trusted
    proxy the address is vouched for and cannot be, which is the point of the
    trusted set. In front of one, a spoofed source address is a spoofed
    bucket, and rate limiting is not the tool that stops that.

`key=` replaces the whole thing, for a service that meters by tenant or by API
key. It takes the ASGI scope and returns the bucket, or `None` to leave a
request unmetered, on the component and on a route alike. Without `trusted=`,
each limiter logs a warning the first time your key returns `None`. A key that
calls `by_caller` or `by_claim(...)` itself returns `None` for a request with
no verified caller and never meters it by its address: pass either as `key=`,
with `trusted=`.

### Metering each authenticated caller

Behind a shared egress, many callers share one address. One caller spread
over many addresses spends many budgets. With
[`AuthenticatedRequests`](authentication.md), meter the caller instead:

```python
RateLimitedRequests(burst, key=by_caller, trusted=TrustedProxies(["10.0.0.0/8"]))
```

Each caller spends its own budget, named by the issuer and the subject of
its verified token. Two issuers never share a budget, even for the same
subject.

A request without a verified caller is metered by its address, through
`trusted=`. That covers an `Anonymous()` route and a path
`AuthenticatedRequests` excludes. A token sent to an `Anonymous()` route is
verified, so that caller spends its own budget there too.

`by_claim` meters by another claim of the verified token:

| Key | Meters by |
|---|---|
| `by_caller` | the issuer and the subject |
| `by_claim("azp")` | the client the token was issued to |
| `by_claim("tenant_id")` | the tenant, as your provider names the claim |

A claim is a string or an integer. A token whose claim is missing, or of
another type, is metered by its issuer and subject, and the first one is
logged.

Meter by a claim the issuer sets for each caller. A claim the client
chooses, such as `scope`, lets a caller pick its own budget. A claim minted
anew with each token or session is refused where it is written: `jti`,
`iat`, `exp`, `nbf`, `auth_time`, `sid`, `nonce`, `at_hash`, `c_hash` and
`uti`.

The same key works on a route:

```python title="fragment"
@app.get("/search", dependencies=[RateLimited(search, key=by_caller, trusted=proxies)])
```

On each framework:

=== "FastAPI"

    ```python
    --8<-- "http/rate_limit_caller_fastapi.py"
    ```

=== "Litestar"

    ```python
    --8<-- "http/rate_limit_caller_litestar.py"
    ```

    A second `RateLimitedRequests` with `include=` and a `name=` of its own
    gives a group of paths its own budget. One handler takes
    `middleware=[RateLimited(search, key=by_claim("tenant_id"), trusted=proxies)]`, as
    [Declare it on a route](#declare-it-on-a-route) shows.

=== "Starlette"

    ```python
    --8<-- "http/rate_limit_caller_starlette.py"
    ```

Only a token that verified names a budget. The caller is read off the
token `AuthenticatedRequests` verified, never off `request.user`, so a
layer that sets another user changes no budget. No subject or claim value
is stored: the budget is named by a SHA-256 digest, so the subject never
reaches the store, a log or a response.

#### What meters a refused request

Authentication runs first, so a request it refuses spends no budget at all.
It never picks the budget of the caller its token claims.

| A request | Is metered by |
|---|---|
| With a verified token | its caller's budget |
| Without a token, on a public route | its address |
| Without a token, on a protected route | nothing, `401` before the limiter |
| With a forged, expired or misdirected token | nothing, `401` before the limiter. `bans=` stops a source that keeps forging. |
| Refused by `check=` | nothing, `401` before the limiter |

[What each flood meets](authentication.md#what-each-flood-meets) covers
what stops the requests no limiter sees.

`micro.install(app)`, and the app's startup for what was added later,
refuse `by_caller` and `by_claim` on a rate limit that runs before
authentication, since it would meter every request by its address:

- Any of them, without `AuthenticatedRequests`.
- On Starlette and FastAPI, a `RateLimitedRequestsMiddleware` the app added itself,
  unless the app added `AuthenticatedRequestsMiddleware` before it. The
  app's own middleware runs outside the registered components. Register
  `RateLimitedRequests` instead.
- On Litestar, a `RateLimitedRequestsMiddleware` the app, a controller or a handler
  declares ahead of the authentication it runs behind, and a registered
  `RateLimitedRequests` beside an `AuthenticatedRequestsMiddleware` the app
  declares with arguments of its own.

A rate limit on a mounted app, in a mount's middleware, on an included
router and on each route is read too. Install cannot read a middleware you
wrap around the app yourself, nor a subclass that sets its own key. The
first request such a limiter meters outside `AuthenticatedRequests` logs an
error naming it, and it keeps metering by address.

## Metering one route

`RateLimitedRequests` meters the app. A route that costs more than the rest,
or has a quota of its own, declares it:

```python title="fragment"
from grelmicro.integrations.fastapi import RateLimited


@app.get("/search", dependencies=[RateLimited(search, cost=5, trusted=proxies)])
async def do_search(query: str) -> list[Hit]: ...
```

### Declare it on a route

Each framework declares it its own way. Each line runs in the full
example of [Declared on a route](index.md#declared-on-a-route):

=== "FastAPI"

    ```python title="fragment"
    from grelmicro.integrations.fastapi import RateLimited


    @app.get("/search", dependencies=[RateLimited(search, cost=5, trusted=proxies)])
    async def do_search(query: str) -> list[Hit]: ...
    ```

=== "Litestar"

    ```python title="fragment"
    from grelmicro.integrations.litestar import RateLimited


    @get("/search", middleware=[RateLimited(search, cost=5, trusted=proxies)])
    async def do_search(query: str) -> list[Hit]: ...
    ```

    It is handler middleware rather than an `opt` entry, so it meters
    whether or not a component is registered, as on FastAPI.

=== "Starlette"

    ```python title="fragment"
    from grelmicro.integrations.starlette import RateLimited


    @RateLimited(search, cost=5, trusted=proxies)
    async def do_search(request: Request) -> JSONResponse: ...
    ```

    Put it above `@Authenticated`, so the caller is checked before a token
    is spent. With `AuthenticatedRequests`, the route's gate checks first
    anyway.

The tokens are spent once the route admitted the caller, so a request it
refuses spends nothing. A refusal is the same `429` on all three once
`ErrorResponses()` is registered. A route with a rate limit of its own runs a
check of its own: it is never cached, and its default idempotency key
replays nothing. The OpenAPI schema lists the `429` on that route.

On FastAPI, a route that returns a `Response` of its own needs the component
registered for those fields to reach the wire, because a framework merges what a
dependency states into the response it builds itself and not into one a
handler already built. The tokens are spent either way.

Both budgets are spent, and both are stated in the answer: the standard
fields are lists, so the route's policy and the app's join into one, and two
declarations on one route join the same way. One limiter metered twice is one
policy, stated with the smaller count, which is the one a client has to pace
itself off. The
superseded `X-RateLimit-*` fields are single integers that cannot be read
twice, so the meter with less left answers for both: a client reading only
those is told the budget that refuses it first.

`cost=` is how many tokens the call takes, for an endpoint worth more than
one. A cost no limiter could ever serve is refused where it is written rather
than failing every request, on the route and on the app alike. A route that
finds no caller to meter says so once rather than metering nothing in
silence.

## Limiting floods before routing

With `AuthenticatedRequests`, the route limits run at the route, so a scan of
URLs no route answers spends nothing of them. Give a flood limit to cap it:

```python
--8<-- "http/rate_limit_flood.py"
```

Every request spends one token of `flood` before routing, a URL no route
answers included. `burst` is still spent at the route, so the two budgets
never mix: a request a route refuses spends `flood` and leaves `burst`
whole.

The flood limit runs once authentication passed the request on. A token that does not verify is refused before it, and so is a
request without a token, unless the app has a public route and has to route it
to know. Authentication goes first because it is the cheaper check: a token
verifies in about 12 microseconds, and a limiter over Redis takes a round trip.
[What each flood meets](authentication.md#what-each-flood-meets) says what
stops the others.

Without `AuthenticatedRequests`, both run before routing, `flood` first, so
a request spends both wherever it goes.

The flood limit is keyed like the route limits, by `trusted=` or `key=`. Size
it as a ceiling for one address, since every caller behind it shares it. A
`key=` is then called before routing too, so build it from the caller, never
from the route: path parameters are not there yet.

A flood refusal is the same `429`, stating the flood policy alone. An allowed
response states the route policies and leaves the flood one out, since a
client paces itself off the route's budget.

Only `exclude=` applies to it, since a flood is made of the URLs `include=`
does not name. It spends one token and never waits, whatever `cost=` and
`max_wait=` say. Like the route limits, it meters HTTP requests and leaves
websocket handshakes alone.

An app that adds its own `RateLimitedRequestsMiddleware` keeps it, and the registered
one is not added beside it. `install` then refuses a registered `flood=`,
which would never run. On Starlette and FastAPI, pass `flood=` to the one the
app added instead.

On Litestar, register both components with `Grelmicro(uses=[...])`. A
middleware passed to `Litestar(middleware=[...])` runs behind the router, so
`install` refuses `flood=` when either one is passed there.

## Waiting instead of refusing

`max_wait=0.0` refuses as soon as the budget is spent, which is the default,
because waiting at the edge holds the connection open and a client that
retries is cheaper than a server that queues.

Give a budget where a short wait is better than a retry:

```python
RateLimitedRequests(burst, trusted=..., max_wait=0.5)
```

A budget that runs out is still a refusal: the caller is answered `429` with
the same headers, not an error.

On Litestar, a `RateLimitedRequestsMiddleware` can also be declared in the
`middleware=` of a router, a controller or a handler. It spends the budget of
the limiter it was given, so two routers given one limiter share its budget.

## Where it sits

Register it before `CachedResponses()` and `IdempotentRequests()`. Registration
order is wrapping order, and a cache hit or an idempotent replay answers
without reaching what sits inside it: put the limiter outside, or a caller
spends no tokens on the requests it repeats.

## Which endpoints it applies to

`include` names the paths metered and `exclude` names the ones left alone,
the same two words every grelmicro middleware takes. [Where a rule
applies](where.md) covers the matching and what wins.

## What is never metered

`exclude=` names the paths that pass through, and takes the same patterns
every grelmicro middleware takes. Put the probes there: Kubernetes polls
`/livez` and `/readyz` every few seconds forever, and that is not a caller's
budget to spend.

A request whose caller cannot be read at all is let through rather than
metered under a bucket that is not theirs, and the reason is logged once.

So is one whose caller the walk could only take as far as your own proxy.
That means `trusted=` does not describe this deployment, and metering every
caller behind that proxy as one would let any of them spend the budget of all
of them. It is logged once, as a configuration to fix.

## When a setting stops describing the deployment

Two of them are read again on every request, and both are answered by serving
the caller and saying so once, because a number that changed must not take
the service down with it: a quota reconfigured below the `cost` a request
spends, and a `trusted=` set that resolves nothing but your own proxy.

## When the backend is down

`RateLimiter` decides that, not this middleware. A limiter built with
`fail_open=True` serves the request and reports a full quota, so the headers
say a budget nobody counted. A limiter built without it raises, and the app
answers as it does for any dependency failure. One setting, on the limiter,
wherever it is used.

## In the schema

A registered `RateLimitedRequests` documents the `429`, and the `RateLimit`,
`RateLimit-Policy` and `Retry-After` fields it carries, on every operation in
the OpenAPI schema FastAPI or Litestar builds. So a generated client has a
branch for it.

Every operation, not the metered ones. Which paths are metered is tuned while
the service runs, and the schema is built once when the app starts, so naming
the current set would publish a document that stops being true the first time
an operator narrows it. A `429` says only what a client may be answered with,
never what it must send, so stating it everywhere stays true whichever paths
are metered.

Pass `openapi=False` to leave the schema alone.

## Options

Every option of `RateLimitedRequestsMiddleware` is taken by `RateLimitedRequests` and
forwarded, so a registered component and a hand-added middleware answer the
same.

| Option | What it does |
|---|---|
| `*limiters` | the limiters every request spends |
| `flood` | the limiter every request spends before routing |
| `trusted` | the proxies whose forwarded entries may be believed |
| `key` | builds the bucket key itself, or `by_caller` and `by_claim(...)` to meter the verified caller |
| `cost` | tokens one request spends of each |
| `max_wait` | seconds a throttled request waits before it is refused |
| `include` | paths metered, empty means every path |
| `exclude` | paths never metered, whatever `include` says |
| `legacy_headers` | also send the superseded `X-RateLimit-*` fields |
| `openapi` | describe the `429` on every operation in the schema |
| `name` | keep two sets of rules apart on one app |
