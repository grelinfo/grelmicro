"""Rate limit decisions at the HTTP edge."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from logging import getLogger
from math import ceil, inf
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    NamedTuple,
    Self,
    cast,
)
from weakref import WeakKeyDictionary

from pydantic import BaseModel, NonNegativeFloat, PositiveInt
from typing_extensions import Doc

from grelmicro._caller import (
    encoded_field,
    is_authenticated,
    issuer_field,
    subject_of,
)
from grelmicro._config import (
    Live,
    Reconfigurable,
    build_config,
    env_prefixes,
    resolve_config,
)
from grelmicro._paths import (
    PathPatterns,
    as_patterns,
    route_path,
    selects,
)
from grelmicro.http._component import ErrorResponses, send_error
from grelmicro.http._gate import answered
from grelmicro.http._openapi import (
    add_error_schema,
    error_format,
    operations_of,
)
from grelmicro.http._requirement import AUTHENTICATION_KEY, TOKEN_SCOPE_KEY
from grelmicro.resilience._protocol import RateLimitResult
from grelmicro.resilience.errors import RateLimitExceededError
from grelmicro.resilience.ratelimiter import _config_limit, _validate_cost
from grelmicro.resilience.ratelimiter._gcra import (
    MICROSECONDS,
    window_microseconds,
)
from grelmicro.resilience.ratelimiter.sliding_window import (
    SlidingWindowConfig,
)
from grelmicro.security.clientip import resolve_client_address
from grelmicro.security.principal import VerifiedToken, principal_of

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Iterable,
        MutableMapping,
        Sequence,
    )
    from types import TracebackType

    from grelmicro.http._routes import RouteDeclaration
    from grelmicro.resilience.ratelimiter import RateLimiter
    from grelmicro.security.clientip import TrustedProxies

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "RateLimitedRequests",
    "RateLimitedRequestsMiddleware",
    "by_caller",
    "by_claim",
]

logger = getLogger("grelmicro.http.ratelimit")

_STATED = "grelmicro_rate_limit_stated"
"""Where a route leaves what it metered, for the middleware to state."""

METERED_BY: Final = "__grelmicro_rate_limit_key__"
"""Set on a route's rate limit dependency, holding the key it meters by."""

RATE_LIMITED: Final = "__grelmicro_route_rate_limit__"
"""Set on what a route declares its own rate limit with, a middleware class included."""

_FLOODED = "grelmicro.flooded"
"""Where a request keeps the flood limiters it already spent."""

_REMAINING_HEADER = b"x-ratelimit-remaining"
"""The superseded field the two meters are compared on."""

_LEGACY_HEADERS = (
    b"x-ratelimit-limit",
    _REMAINING_HEADER,
    b"x-ratelimit-reset",
)
"""The superseded three fields, for a client that reads only those."""

_SF_UNSAFE = ('"', "\\", ",", ";", "=")
"""What a policy name cannot carry: quoting, and the field's own punctuation."""


def _policy_name(limiter: RateLimiter) -> str:
    """Return the limiter's name as a structured field String.

    Raises:
        ValueError: If the name cannot be written as one.
    """
    name = limiter.name
    if not name.isascii() or not name.isprintable():
        msg = (
            f"RateLimiter {name!r} cannot be named in a RateLimit header, "
            "which carries printable ASCII. Name the limiter in printable "
            "ASCII: the name is what the header calls the policy."
        )
        raise ValueError(msg)
    if any(character in name for character in _SF_UNSAFE):
        msg = (
            f"RateLimiter {name!r} cannot be named in a RateLimit header. "
            "The name is quoted into it and read back out of it, so it "
            'carries no `"`, `\\`, `,`, `;` or `=`.'
        )
        raise ValueError(msg)
    return name


def check_route_limiters(
    limiters: Annotated[
        Sequence[RateLimiter], Doc("The limiters a route declares.")
    ],
    *,
    cost: Annotated[int, Doc("Tokens one call of it spends of each.")],
) -> None:
    """Refuse what a route could never meter, where it is written.

    The middleware checks the same two things when it is built. A route
    declares its own, so it checks them itself rather than failing every
    call it was supposed to meter.

    Raises:
        ValueError: If a limiter is named something a `RateLimit` header
            cannot carry, or `cost` is more than one of them can serve.
    """
    for limiter in limiters:
        _policy_name(limiter)
        _validate_cost(cost, _config_limit(limiter._state.config))  # noqa: SLF001


_said_under_cost: WeakKeyDictionary[RateLimiter, set[tuple[int, int]]] = (
    WeakKeyDictionary()
)
"""The costs and quotas each limiter was reported unable to serve.

Every request spending that cost hits the same setting, so the reason is
said once for each pair rather than on every request it lets through.
"""


async def spend_one(
    limiter: Annotated[RateLimiter, Doc("The limiter to take tokens of.")],
    key: Annotated[str, Doc("The bucket the caller is metered under.")],
    *,
    cost: Annotated[int, Doc("Tokens the call spends.")],
    max_wait: Annotated[float, Doc("Seconds it waits before refusing.")],
) -> RateLimitResult:
    """Take one call's tokens, and return what the limiter decided.

    A budget that runs out is a refusal like any other, so the result
    says so rather than the wait raising it past the middleware that
    has to answer for it. What the limiter knew is kept: the quota from
    its own configuration, and the delay it named.

    A quota reconfigured below the cost this spends is a setting to
    fix, so the request is served and the reason said once. Any other
    `ValueError` the limiter raises reaches the caller.
    """
    try:
        if not max_wait:
            return await limiter.acquire(key=key, cost=cost)
        return await limiter.wait(key=key, cost=cost, max_wait=max_wait)
    except ValueError:
        limit = _config_limit(limiter._state.config)  # noqa: SLF001
        if cost <= limit:
            raise
        # The quota was reconfigured under the cost this spends. It is
        # a setting to fix, and refusing every caller for it would take
        # the service down for a number that changed.
        said = _said_under_cost.setdefault(limiter, set())
        if (cost, limit) not in said:
            said.add((cost, limit))
            logger.warning(
                "rate limiter %r cannot serve a cost of %d any more, "
                "letting requests through: its quota was reconfigured "
                "to %d",
                limiter.name,
                cost,
                limit,
            )
        return RateLimitResult(
            allowed=True,
            limit=limit,
            remaining=0,
            retry_after=0.0,
            reset_after=0.0,
        )
    except RateLimitExceededError as refusal:
        return RateLimitResult(
            allowed=False,
            limit=_config_limit(limiter._state.config),  # noqa: SLF001
            remaining=0,
            retry_after=refusal.retry_after,
            reset_after=refusal.retry_after,
        )


def _window_of(limiter: RateLimiter) -> int | None:
    """Return the seconds the limiter's quota is measured over.

    `None` for an algorithm that has no window, and for one shorter than
    the second the header is written in. A token bucket refills
    continuously, so its `reset_after` is the wait for the next token
    rather than the edge of a window, and a `RateLimit-Policy` built from
    it would tell a client to expect a reset that never comes. A window
    under a second would be published as a whole one, which is a rate a
    client pacing itself off it would be refused for. A longer one is
    rounded up for the same reason: published short, it invites a
    client to pace itself faster than the limiter allows.
    """
    config = limiter._state.config  # noqa: SLF001
    if not isinstance(config, SlidingWindowConfig):
        return None
    window = window_microseconds(config.window)
    if window < MICROSECONDS:
        return None
    return -(-window // MICROSECONDS)


def _seconds_until_reset(result: RateLimitResult) -> int:
    """Return the whole seconds until the quota is back.

    The wait is rounded to the millisecond first, as `Retry-After` is,
    then up to the second. A reset that lands on a whole second within
    float rounding states that second, and a refusal states the same
    wait in both headers. A wait above zero states at least one second.
    """
    if result.reset_after <= 0:
        return 0
    return max(ceil(round(result.reset_after, 3)), 1)


def _rate_limit_headers(
    seen: Sequence[tuple[RateLimiter, RateLimitResult]],
    *,
    legacy: bool,
) -> list[tuple[bytes, bytes]]:
    """Return the headers stating what every limiter had left.

    Both fields are Lists, so a service running a burst limit beside a
    daily one states both, which is what a client needs to know which one
    it is about to spend.
    """
    stated = [
        (_policy_name(limiter), result, _window_of(limiter))
        for limiter, result in seen
    ]
    served: list[tuple[bytes, bytes]] = [
        (
            b"ratelimit",
            ", ".join(
                f'"{name}";r={max(result.remaining, 0)};'
                f"t={_seconds_until_reset(result)}"
                for name, result, _ in stated
            ).encode("latin-1"),
        )
    ]
    policies = ", ".join(
        f'"{name}";q={result.limit};w={window}'
        for name, result, window in stated
        if window is not None
    )
    if policies:
        served.append((b"ratelimit-policy", policies.encode("latin-1")))
    if legacy:
        _, result = min(seen, key=lambda item: item[1].remaining)
        served.extend(
            zip(
                _LEGACY_HEADERS,
                (
                    str(result.limit).encode("latin-1"),
                    str(max(result.remaining, 0)).encode("latin-1"),
                    str(_seconds_until_reset(result)).encode("latin-1"),
                ),
                strict=True,
            )
        )
    return served


class RateLimitedRequestsConfig(BaseModel, frozen=True, extra="forbid"):
    """Rate Limited Requests Config.

    The budget itself lives on each `RateLimiter`, under
    `GREL_RATELIMITER_{NAME}_*`, because that is the object holding the
    buckets. This says what one request costs and where the rule applies.
    """

    cost: Annotated[
        PositiveInt,
        Doc("Tokens one request spends of every limiter."),
    ] = 1
    max_wait: Annotated[
        NonNegativeFloat,
        Doc(
            "Seconds a throttled request waits for tokens before it is "
            "refused. `0.0` refuses as soon as the budget is spent."
        ),
    ] = 0.0
    include: Annotated[
        PathPatterns,
        Doc("Paths this middleware meters. Empty means every path."),
    ] = ()
    exclude: Annotated[
        PathPatterns,
        Doc("Paths never metered, whatever `include` says."),
    ] = ()
    legacy_headers: Annotated[
        bool,
        Doc("Also send the superseded `X-RateLimit-*` fields."),
    ] = False


@dataclass(frozen=True, slots=True)
class _State:
    """What the middleware answers one request from."""

    config: RateLimitedRequestsConfig
    filtering: bool


def _state_of(config: RateLimitedRequestsConfig) -> _State:
    """Derive what the request path needs from a configuration.

    Nothing named means nothing to match, and the common deployment
    meters the whole app, so the check is one boolean rather than two
    walks through empty tuples.
    """
    return _State(
        config=config,
        filtering=bool(config.include or config.exclude),
    )


class RateLimitedRequestsMiddleware:
    """Turn a caller away at the edge, and say what it has left.

    Every request spends one token of every limiter it is given, keyed by
    the caller. A request the first of them refuses is answered `429`
    without reaching the app, through the same `AdmissionError` path a
    handler's own refusal takes, so one exception handler still covers
    every way a caller is turned away.

    ```python
    from grelmicro.http import RateLimitedRequestsMiddleware
    from grelmicro.resilience import RateLimiter
    from grelmicro.security import TrustedProxies

    app.add_middleware(
        RateLimitedRequestsMiddleware,
        limiters=[RateLimiter.sliding_window("api", limit=100, window=60)],
        trusted=TrustedProxies(["10.0.0.0/8"]),
    )
    ```

    Register `RateLimitedRequests(...)` instead to have
    `micro.install(app)` add it for you.

    Allowed or refused, the response carries what the caller has left, in
    the two fields of the RateLimit header specification: `RateLimit` with
    `r=` remaining and `t=` seconds to reset, and `RateLimit-Policy` with
    `q=` quota and `w=` window for every limiter that has a window. A
    refusal adds `Retry-After`.

    The caller is the resolved client address, which is the socket peer
    unless a trusted proxy vouched for another one. A limiter keyed on the
    peer would meter the ingress rather than the caller, and one keyed on
    a raw `X-Forwarded-For` would meter whatever the caller wrote there.

    The middleware is pure ASGI and works with any ASGI framework
    (Starlette, Litestar, ...). It acts on `http` scopes and passes every
    other scope through untouched.
    """

    def __init__(  # noqa: PLR0913
        self,
        app: Annotated[
            ASGIApp,
            Doc("The next ASGI application in the middleware chain."),
        ],
        *,
        limiters: Annotated[
            Sequence[RateLimiter],
            Doc(
                "The limiters every request spends. A request passes all "
                "of them or is refused by the first that says no."
            ),
        ],
        flood: Annotated[
            RateLimiter | None,
            Doc(
                "A limiter every request spends one token of before "
                "routing, a URL no route answers included. Behind "
                "`AuthenticatedRequests`, it runs once authentication "
                "passed the request on, and `limiters` run at the route. "
                "Only `exclude` applies to it, and `key` builds its bucket "
                "before routing. It meters the requests that reach this "
                "middleware, so one added to a single route or router sees "
                "only the requests routed there."
            ),
        ] = None,
        trusted: Annotated[
            TrustedProxies | None,
            Doc(
                "The proxies whose forwarded entries may be believed, "
                "for resolving the caller. Give this or `key`: without "
                "either, the only bucket left is the socket peer, which "
                "behind an ingress is the ingress. An address "
                "`ClientAddressMiddleware` already resolved is reused, "
                "and this says which proxies to believe when it has not."
            ),
        ] = None,
        key: Annotated[
            Callable[[Scope], str | None] | None,
            Doc(
                "Builds the bucket key from the ASGI scope, replacing the "
                "resolved caller. Return `None` to let a request through "
                "unmetered. `by_caller` and `by_claim(...)` meter the "
                "caller `AuthenticatedRequests` verified, and a request "
                "without one by its address, through `trusted`."
            ),
        ] = None,
        cost: Annotated[
            int,
            Doc("Tokens one request spends of every limiter."),
        ] = 1,
        max_wait: Annotated[
            float,
            Doc(
                "Seconds a throttled request waits for tokens before it is "
                "refused. `0.0` (the default) refuses as soon as the "
                "budget is spent, because waiting at the edge holds the "
                "connection open."
            ),
        ] = 0.0,
        include: Annotated[
            tuple[str, ...],
            Doc(
                "Paths this middleware meters. Empty (the default) means "
                "every path. Exact match unless the pattern ends with "
                "`*`, which matches as a prefix."
            ),
        ] = (),
        exclude: Annotated[
            tuple[str, ...],
            Doc(
                "Paths this middleware leaves alone, whatever `include` "
                "says. Same matching."
            ),
        ] = (),
        legacy_headers: Annotated[
            bool,
            Doc(
                "Also send `X-RateLimit-Limit`, `-Remaining` and `-Reset`, "
                "the superseded fields, for a client that reads only "
                "those. They carry the limiter closest to being spent."
            ),
        ] = False,
        live: Annotated[
            Live[_State] | None,
            Doc(
                "The cell a registered `RateLimitedRequests` publishes its "
                "snapshot into, filled by `micro.install(app)`. Passing it "
                "makes the other options the component's to decide."
            ),
        ] = None,
    ) -> None:
        """Initialize the middleware with the limiters it spends.

        Raises:
            TypeError: If no limiter is given, the caller cannot be
                resolved because neither `trusted` nor `key` was given, or
                `key` is `by_caller` or `by_claim(...)` without `trusted`.
            ValueError: If a limiter is named something a `RateLimit`
                header cannot carry, `flood` is named as one of
                `limiters`, or `cost` is more than one of them can ever
                serve.
        """
        self.app = app
        self._limiters = tuple(limiters)
        if not self._limiters:
            msg = (
                "RateLimitedRequestsMiddleware takes at least one limiter. A "
                "middleware that meters nothing would let every request "
                "through while reporting that it is limited."
            )
            raise TypeError(msg)
        if trusted is None and key is None:
            msg = (
                "RateLimitedRequestsMiddleware needs trusted= to resolve the caller "
                "it meters, or key= to build the bucket key itself. "
                "Without either, the only key left is the socket peer, "
                "which is the ingress rather than the caller behind it."
            )
            raise TypeError(msg)
        if trusted is None and is_caller_key(key):
            msg = (
                f"RateLimitedRequestsMiddleware(key={key!r}) needs trusted= too. A "
                f"request without a verified caller is metered by its client "
                f"address, and trusted= says which proxies to believe when "
                f"resolving it."
            )
            raise TypeError(msg)
        self._flood = flood
        self._trusted = trusted
        self._key = key
        self._reported = False
        self._caller_keyed = is_caller_key(key)
        self._said_outside = False
        # A middleware built by hand owns its cell and never sees a new
        # snapshot, so the two doors read exactly the same way.
        self._live = (
            live
            if live is not None
            else Live(
                _state_of(
                    build_config(
                        RateLimitedRequestsConfig,
                        cost=cost,
                        max_wait=max_wait,
                        include=as_patterns(include, name="include"),
                        exclude=as_patterns(exclude, name="exclude"),
                        legacy_headers=legacy_headers,
                    )
                )
            )
        )
        for limiter in self._limiters:
            _policy_name(limiter)
            _validate_cost(
                self._live.state.config.cost,
                _config_limit(limiter._state.config),  # noqa: SLF001
            )
        if flood is not None:
            name = _policy_name(flood)
            if name in {_policy_name(limiter) for limiter in self._limiters}:
                msg = (
                    f"RateLimitedRequestsMiddleware takes flood= named {name!r}, the "
                    "name of one of its limiters. Both would be stated as "
                    "one policy in the RateLimit fields, so give the flood "
                    "limit a name of its own."
                )
                raise ValueError(msg)

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Spend the caller's tokens, then serve or refuse."""
        # One read, at the top, for the whole request.
        state = self._live.state
        config = state.config
        flood = self._flood
        if (
            flood is not None
            and scope["type"] == "http"
            and await self._flooded(flood, scope, send, config)
        ):
            return
        if scope["type"] != "http" or (
            state.filtering
            and not selects(
                route_path(scope),
                include=config.include,
                exclude=config.exclude,
            )
        ):
            await self.app(scope, receive, send)
            return
        key = self._key_of(scope)
        if key is None:
            await self.app(scope, receive, send)
            return
        seen: list[tuple[RateLimiter, RateLimitResult]] = []
        for limiter in self._limiters:
            result = await self._spend(limiter, key, config)
            seen.append((limiter, result))
            if not result.allowed:
                await self._refuse(
                    scope, send, key=key, seen=seen, config=config
                )
                return
        await self.app(
            scope,
            receive,
            _stating(
                send,
                _rate_limit_headers(seen, legacy=config.legacy_headers),
                scope,
            ),
        )

    def before_routing(self, app: ASGIApp) -> ASGIApp:
        """Return `app` behind the flood limit, for where authentication hands a request on.

        The limiters run at the route reached, and the flood limit runs
        here, for every request that crossed authentication. Without a
        flood limit, `app` is returned as it is.
        """
        flood = self._flood
        if flood is None:
            return app

        async def flooding(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "http" and await self._flooded(
                flood, scope, send, self._live.state.config
            ):
                return
            await app(scope, receive, send)

        return flooding

    async def _flooded(
        self,
        flood: RateLimiter,
        scope: Scope,
        send: Send,
        config: RateLimitedRequestsConfig,
    ) -> bool:
        """Spend one token of `flood`, and answer `429` when it says no.

        A request spends it once. On an app whose routes carry a gate, the
        edge spends it, and the copy of this middleware built for the route
        the request reached skips it. Return whether the request was
        answered.
        """
        if config.exclude and not selects(
            route_path(scope), include=(), exclude=config.exclude
        ):
            return False
        spent: set[RateLimiter] | None = scope.get(_FLOODED)
        if spent is None:
            scope[_FLOODED] = {flood}
        elif flood in spent:
            return False
        else:
            spent.add(flood)
        key = self._key_of(scope)
        if key is None:
            return False
        result = await spend_one(flood, key, cost=1, max_wait=0.0)
        if result.allowed:
            return False
        answered(scope)
        await self._refuse(
            scope, send, key=key, seen=[(flood, result)], config=config
        )
        return True

    async def _spend(
        self,
        limiter: RateLimiter,
        key: str,
        config: RateLimitedRequestsConfig,
    ) -> RateLimitResult:
        """Take this request's tokens, waiting only if there is a budget.

        Takes the snapshot `__call__` read rather than reading its own,
        so every limiter of one request is spent at one cost.
        """
        return await spend_one(
            limiter, key, cost=config.cost, max_wait=config.max_wait
        )

    def _key_of(self, scope: Scope) -> str | None:
        """Return the bucket this request is metered under."""
        if (
            self._caller_keyed
            and not self._said_outside
            and AUTHENTICATION_KEY not in scope
        ):
            self._said_outside = True
            logger.error(
                "RateLimitedRequestsMiddleware meters with key=%s outside "
                "AuthenticatedRequests, so it meters every request by its "
                "address. Register RateLimitedRequests, or add it after "
                "AuthenticatedRequestsMiddleware.",
                key_name(self._key),
            )
        bucket = bucket_of(scope, key=self._key, trusted=self._trusted)
        if bucket.key is None and (
            self._key is None or is_caller_key(self._key)
        ):
            self._report_no_caller(degraded=bucket.degraded)
        elif (
            bucket.key is None and self._trusted is None and not self._reported
        ):
            self._reported = True
            logger.warning(
                "RateLimitedRequestsMiddleware lets a request through "
                "unmetered: %s",
                unmetered_by_key(self._key),
            )
        return bucket.key

    def _report_no_caller(self, *, degraded: bool) -> None:
        """Say once that there is nobody to meter, and which nobody.

        Neither cause changes from one request to the next, so saying
        it on each of them would only fill the log.
        """
        if self._reported:
            logger.debug("rate limiter found no caller to meter")
            return
        self._reported = True
        if degraded:
            logger.warning(
                "rate limiter found only one of your own proxies to "
                "meter, letting requests through: trusted= names a "
                "proxy that forwarded no caller, so every caller "
                "behind it would share one budget"
            )
            return
        logger.warning(
            "rate limiter found no caller to meter, letting the request "
            "through: no proxy vouched for one and the transport peer "
            "is absent or unreadable"
        )

    async def _refuse(
        self,
        scope: Scope,
        send: Send,
        *,
        key: str,
        seen: Sequence[tuple[RateLimiter, RateLimitResult]],
        config: RateLimitedRequestsConfig,
    ) -> None:
        """Answer `429` in the format the app answers every refusal with.

        Takes the snapshot `__call__` read, so the refusal states what
        the request was actually metered against.
        """
        _, result = seen[-1]
        error = RateLimitExceededError(key=key, retry_after=result.retry_after)
        app = scope.get("app")
        registered = getattr(
            getattr(app, "state", None), "grelmicro_error_responses", None
        )
        errors = registered if registered is not None else ErrorResponses()
        rendered = errors.render(error, instance=scope["path"])
        if rendered is None:  # pragma: no cover - the kind is always known
            raise error
        for name, value in _rate_limit_headers(
            seen, legacy=config.legacy_headers
        ):
            rendered.headers[name.decode("latin-1")] = value.decode("latin-1")
        await send_error(send, rendered)


def spend(
    limiters: Annotated[
        Sequence[RateLimiter], Doc("The limiters this call spends.")
    ],
    key: Annotated[str, Doc("The bucket the caller is metered under.")],
    *,
    cost: Annotated[int, Doc("Tokens the call spends of each.")] = 1,
    max_wait: Annotated[float, Doc("Seconds it waits before refusing.")] = 0.0,
    legacy_headers: Annotated[
        bool, Doc("Also state the superseded fields.")
    ] = False,
) -> Any:  # noqa: ANN401
    """Return the coroutine spending one call's tokens.

    What the middleware does per request, for a route that meters itself.
    It returns the headers stating what is left, and raises
    `RateLimitExceededError` carrying them when a limiter says no, so the
    refusal reaches the client with the quota it just spent.
    """

    async def spending() -> dict[str, str]:
        seen: list[tuple[RateLimiter, RateLimitResult]] = []
        for limiter in limiters:
            result = await spend_one(limiter, key, cost=cost, max_wait=max_wait)
            seen.append((limiter, result))
            if not result.allowed:
                error = RateLimitExceededError(
                    key=key, retry_after=result.retry_after
                )
                error.headers = _stated(seen, legacy=legacy_headers)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
                raise error
        return _stated(seen, legacy=legacy_headers)

    return spending()


def _stated(
    seen: Sequence[tuple[RateLimiter, RateLimitResult]], *, legacy: bool
) -> dict[str, str]:
    """Return the same headers, named the way a response sets them."""
    return {
        name.decode("latin-1"): value.decode("latin-1")
        for name, value in _rate_limit_headers(seen, legacy=legacy)
    }


def _stating(
    send: Send, headers: Sequence[tuple[bytes, bytes]], scope: Scope
) -> Send:
    """Return a `send` that states what the caller has left.

    A route metering itself has already stated its own quota, so the two
    are merged rather than appended: the standard fields are Lists and
    join into one, and the superseded ones are single integers that a
    client cannot read twice, so the route's stand.
    """
    ours = dict(headers)

    async def stating(message: Message) -> None:
        if message["type"] == "http.response.start":
            # Read here rather than at wrap time: the routes ran since.
            message["headers"] = _merged(
                message.get("headers", []),
                _combined(_stated_on(scope), ours),
            )
        await send(message)

    return stating


def _has_less_left(
    already: Sequence[tuple[bytes, bytes]], ours: dict[bytes, bytes]
) -> bool:
    """Return whether what is already stated is the tighter budget.

    Only the superseded fields need this. They are single integers, so
    one of the two meters has to answer for both, and the one a caller
    will be refused by first is the honest one. A count that cannot be
    read is not one, so the other answers whatever it says.
    """
    theirs = _remaining(
        next(
            (
                value
                for name, value in already
                if name.lower() == _REMAINING_HEADER
            ),
            None,
        )
    )
    mine = _remaining(ours.get(_REMAINING_HEADER))
    if theirs is None and mine is None:
        return True
    if theirs is None:
        return False
    if mine is None:
        return True
    return theirs <= mine


def _remaining(value: bytes | None) -> int | None:
    """Return a stated remaining count, or `None` when it is not one.

    The value beside ours was written by something else, so a word
    where a number was expected leaves the two meters incomparable
    rather than failing a response the handler already produced.
    """
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


_CALLER_PREFIX: Final = "caller:"
"""What starts a caller's bucket, which an address never starts with."""

_CALLER_KEY_VERSION: Final = "v1"
"""The version of the material a caller's bucket is a digest of."""

_CALLER_CLAIMS: Final = frozenset({"sub", "iss"})
"""The claims `by_caller` meters by already."""

_ROTATING_CLAIMS: Final = frozenset(
    {
        "jti",
        "iat",
        "exp",
        "nbf",
        "auth_time",
        "sid",
        "nonce",
        "at_hash",
        "c_hash",
        "uti",
    }
)
"""The claims a caller changes by fetching another token."""


def _digest(*fields: str) -> str:
    """Return the bucket named by a SHA-256 digest of `fields`."""
    material = "|".join((_CALLER_KEY_VERSION, *fields)).encode("ascii")
    return _CALLER_PREFIX + hashlib.sha256(material).hexdigest()


def _claim_field(caller: object, claim: str) -> str | None:
    """Return the claim of the caller's token as an encoded field, or `None`.

    A string names the value as it is, and an integer names it as a
    number, so a tenant `"7"` and a tenant `7` are two. An empty string,
    a boolean, and any other type name nothing.
    """
    claims = getattr(caller, "claims", None)
    if not isinstance(claims, Mapping):
        return None
    value = claims.get(claim)
    if isinstance(value, str):
        return encoded_field("value", value) if value else None
    if isinstance(value, int) and not isinstance(value, bool):
        return encoded_field("number", str(value))
    return None


class _CallerKey:
    """Meter a request by its verified caller, or by one claim of its token.

    The middleware and `RateLimited` recognize it, and meter a request
    for which it returns `None` by its client address.
    """

    __slots__ = ("_claim", "_said")

    def __init__(self, claim: str | None) -> None:
        """Meter by `claim`, or by the issuer and the subject for `None`."""
        self._claim = claim
        self._said: set[str] = set()

    def __repr__(self) -> str:
        """Return how the key is written in code."""
        if self._claim is None:
            return "by_caller"
        return f"by_claim({self._claim!r})"

    def __call__(self, scope: Scope) -> str | None:
        """Return the bucket of the verified caller, or `None` for none."""
        token = scope.get(TOKEN_SCOPE_KEY)
        if not isinstance(token, VerifiedToken):
            return None
        # The caller the verifier read off the token, never `scope["user"]`,
        # which a later layer may have rewritten.
        caller = principal_of(token)
        if not is_authenticated(caller):
            return None
        claim = self._claim
        if claim is not None:
            value = _claim_field(caller, claim)
            if value is not None:
                return _digest(
                    issuer_field(caller), encoded_field("claim", claim), value
                )
            self._say(
                "claim",
                f"{self!r} found a verified token without {claim!r} as a "
                f"non-empty string or an integer, so its requests are "
                f"metered by the issuer and the subject",
            )
        subject = subject_of(caller)
        if subject is None:
            self._say(
                "subject",
                f"{self!r} found a verified caller with no subject, so its "
                f"requests are metered by their client address",
            )
            return None
        return _digest(issuer_field(caller), encoded_field("subject", subject))

    def _say(self, reason: str, message: str) -> None:
        """Log `message` the first time `reason` happens, and never again."""
        if reason in self._said:
            return
        self._said.add(reason)
        logger.warning(message)


_BY_CALLER = _CallerKey(None)
"""The key `by_caller` meters with."""


def by_caller(
    scope: Annotated[Scope, Doc("The ASGI scope of the request.")],
) -> str | None:
    """Return the bucket of the caller `AuthenticatedRequests` verified.

    Pass it as `key=` to `RateLimitedRequests`, `RateLimitedRequestsMiddleware` or
    `RateLimited`. The bucket is a digest of the caller's issuer and subject
    together, so two issuers never share one and the subject never reaches
    the store in clear. The caller is read off the verified token, never
    off `scope["user"]`, which a later layer may set to someone else.

    A request without a verified caller returns `None`. Passed as `key=`,
    such a request is metered by its client address, resolved through
    `trusted=`.
    """
    return _BY_CALLER(scope)


def by_claim(
    name: Annotated[str, Doc("The claim of the verified token to meter by.")],
) -> Callable[[Scope], str | None]:
    """Return a key that meters by one claim of the verified token.

    Use it for the client, such as `azp` or `client_id`, or the tenant. The
    bucket is a digest of the issuer, the claim name and its value. Use a
    claim the issuer sets for each caller, never one the client chooses,
    such as `scope`.

    A token whose claim is missing, or is not a non-empty string or an
    integer, is metered by its issuer and subject, as `by_caller` meters
    it, and the first one is logged. A request without a verified caller
    returns `None`. Passed as `key=`, such a request is metered by its
    client address.

    Raises:
        TypeError: If `name` is not a string.
        ValueError: If `name` is empty, is `sub` or `iss`, or is a claim
            that changes with every token or session (`jti`, `iat`, `exp`,
            `nbf`, `auth_time`, `sid`, `nonce`, `at_hash`, `c_hash`,
            `uti`), which a caller could rotate to dodge the limit.
    """
    if not isinstance(name, str):
        msg = f"by_claim() takes the name of a claim, not a {type(name).__name__}."
        raise TypeError(msg)
    if not name:
        msg = "by_claim() takes the name of a claim, such as 'azp' or 'tenant_id'."
        raise ValueError(msg)
    if name in _CALLER_CLAIMS:
        msg = (
            f"by_claim({name!r}) meters by the issuer or the subject alone. "
            f"Use key=by_caller, which meters by both together."
        )
        raise ValueError(msg)
    if name in _ROTATING_CLAIMS:
        msg = (
            f"by_claim({name!r}) names a claim that changes with every token, "
            f"so a caller would get a new budget by fetching a new token. "
            f"Meter by a claim that names the caller, such as 'azp' or "
            f"'tenant_id', or use key=by_caller."
        )
        raise ValueError(msg)
    return _CallerKey(name)


def is_caller_key(key: object) -> bool:
    """Return whether `key` is `by_caller` or one `by_claim` returned."""
    return key is by_caller or isinstance(key, _CallerKey)


def key_name(key: object) -> str:
    """Return `key` the way an app writes it, for a message."""
    return "by_caller" if key is by_caller else repr(key)


def is_rate_limit(middleware: object) -> bool:
    """Return whether `middleware` is `RateLimitedRequestsMiddleware`, a subclass, or a route's own.

    A route's own is the middleware Litestar's `RateLimited(...)` adds.
    """
    return isinstance(middleware, type) and (
        issubclass(middleware, RateLimitedRequestsMiddleware)
        or bool(getattr(middleware, RATE_LIMITED, False))
    )


def refuse_unverified(
    where: Annotated[str, Doc("The rate limit, named for the error.")],
    key: Annotated[object, Doc("The key it meters with.")],
) -> None:
    """Refuse a caller key on a rate limit no authentication runs before.

    A key of your own is never refused.

    Raises:
        RuntimeError: Naming the rate limit, its key and the fix.
    """
    if not is_caller_key(key):
        return
    msg = (
        f"{where} meters with key={key_name(key)}, and no AuthenticatedRequests "
        f"verifies a caller before it runs, so every request would be "
        f"metered by its address. Register AuthenticatedRequests so it runs "
        f"first, or drop key= to meter by address with trusted= alone."
    )
    raise RuntimeError(msg)


def registered_keys(
    components: Annotated[
        Iterable[object], Doc("The components that carry a middleware.")
    ],
) -> list[tuple[str, object]]:
    """Return the key of each registered rate limit, named for an error."""
    keys: list[tuple[str, object]] = []
    for component in components:
        middleware, options = cast("Any", component).asgi_middleware()
        if middleware is RateLimitedRequestsMiddleware:
            name = getattr(component, "name", "default")
            label = (
                "RateLimitedRequests"
                if name == "default"
                else f"RateLimitedRequests(name={name!r})"
            )
            keys.append((label, options.get("key")))
    return keys


def bucket_of(
    scope: Annotated[Scope, Doc("The ASGI scope of the request.")],
    *,
    key: Annotated[
        Callable[[Scope], str | None] | None,
        Doc("Builds the bucket itself, replacing the resolved caller."),
    ],
    trusted: Annotated[
        TrustedProxies | None,
        Doc("The proxies whose forwarded entries may be believed."),
    ],
) -> _Bucket:
    """Return the bucket this request is metered under, and why not.

    The address a middleware already resolved is reused, and one this
    resolves is left where the next reader looks, so the forwarded header
    is walked once however many meters a request passes.

    An address the walk could only take as far as one of your own
    proxies is nobody's bucket: metering every caller behind it as
    one would let any of them spend the budget of all of them. It is
    said so rather than logged here, because what to say about it
    belongs to whoever asked, and each of them says it once.

    `by_caller` and `by_claim(...)` fall back to the address for a
    request without a verified caller. Any other `key` is taken as it
    answers, `None` included.
    """
    if key is not None:
        built = key(scope)
        if built is not None or not is_caller_key(key):
            return _Bucket(built, degraded=False)
    state = scope.setdefault("state", {})
    resolved = state.get("client_address")
    if resolved is None and trusted is not None:
        resolved = resolve_client_address(scope, trusted)
        if resolved is not None:
            state["client_address"] = resolved
    if resolved is None:
        return _Bucket(None, degraded=False)
    if resolved.degraded:
        return _Bucket(None, degraded=True)
    return _Bucket(resolved.key, degraded=False)


def unmetered_by_key(key: Callable[[Scope], str | None]) -> str:
    """Return why a request your own `key` returned `None` for went through."""
    name = getattr(key, "__qualname__", type(key).__qualname__)
    return (
        f"key={name} returned None for it, and None leaves a request "
        "unmetered. A key that calls by_caller or by_claim(...) itself never "
        "meters by the address: pass either as key= with trusted= for that. "
        "Said once per limiter."
    )


class _Bucket(NamedTuple):
    """The bucket a request is metered under, and why there is none."""

    key: str | None
    """What to meter under, or `None` when there is nobody to meter."""

    degraded: bool
    """Whether the only address left was one of your own proxies."""


def state_on(
    scope: Annotated[Scope, Doc("The ASGI scope of the request.")],
    headers: Annotated[
        dict[str, str], Doc("What one meter has to tell the caller.")
    ],
) -> dict[str, str]:
    """Leave what a route metered where the middleware will state it.

    A framework merges a dependency's headers into the response it
    builds, and not into a `Response` a handler returned itself. The
    middleware writes the response start either way, so what it is
    handed here reaches the caller whatever the route returned.

    A second meter on the same route joins the first rather than
    replacing it, so both budgets are stated and both are spent. What
    every meter on this request has stated so far is returned, for a
    caller that also has to write them somewhere itself.
    """
    stated = scope.setdefault("state", {}).setdefault(_STATED, {})
    combined = _combined(
        {
            name.lower().encode("latin-1"): value.encode("latin-1")
            for name, value in stated.items()
        },
        {
            name.lower().encode("latin-1"): value.encode("latin-1")
            for name, value in headers.items()
        },
    )
    stated.clear()
    stated.update(
        {
            name.decode("latin-1"): value.decode("latin-1")
            for name, value in combined.items()
        }
    )
    return dict(stated)


def _stated_on(scope: Scope) -> dict[bytes, bytes]:
    """Return what the routes under this request have already stated."""
    return {
        name.lower().encode("latin-1"): value.encode("latin-1")
        for name, value in scope.get("state", {}).get(_STATED, {}).items()
    }


def _combined(
    theirs: dict[bytes, bytes], ours: dict[bytes, bytes]
) -> dict[bytes, bytes]:
    """Return what two meters state as one set of fields.

    The standard fields are Lists and hold both, keyed by the policy
    name so the same meter counted twice appears once. The superseded
    ones are single integers, so the meter with less left answers.
    """
    combined = dict(theirs)
    for name, mine in ours.items():
        theirs_value = combined.get(name)
        if theirs_value is None or name in _LEGACY_HEADERS:
            combined[name] = mine
            continue
        combined[name] = _joined(theirs_value, mine)
    if _has_less_left(list(theirs.items()), ours):
        for name in _LEGACY_HEADERS:
            if name in theirs:
                combined[name] = theirs[name]
    return combined


def _joined(theirs: bytes, mine: bytes) -> bytes:
    """Return two Lists as one, with each policy named once.

    One policy metered twice is one policy, and the count a client
    has to pace itself off is the smaller of the two.
    """
    items: dict[bytes, bytes] = {}
    for value in (theirs, mine):
        for item in value.split(b", "):
            name = item.split(b";", 1)[0]
            seen = items.get(name)
            if seen is None or _left(item) <= _left(seen):
                items[name] = item
    return b", ".join(items.values())


def _left(item: bytes) -> float:
    """Return what one stated policy says is left, for comparing two."""
    for parameter in item.split(b";")[1:]:
        if parameter.startswith(b"r="):
            remaining = _remaining(parameter[2:])
            if remaining is not None:
                return remaining
    return inf


def _merged(
    already: Sequence[tuple[bytes, bytes]], ours: dict[bytes, bytes]
) -> list[tuple[bytes, bytes]]:
    """Return one field per name, with both meters in the Lists."""
    kept: list[tuple[bytes, bytes]] = []
    stated = dict(ours)
    narrower = _has_less_left(already, ours)
    for name, value in already:
        lowered = name.lower()
        mine = stated.pop(lowered, None)
        if mine is None:
            kept.append((name, value))
        elif lowered in _LEGACY_HEADERS:
            # A single integer a client cannot read twice, so the meter
            # with less left is the one that answers for the pair.
            kept.append((name, value if narrower else mine))
        else:
            kept.append((name, _joined(value, mine)))
    kept.extend(stated.items())
    return kept


class RateLimitedRequests(Reconfigurable[RateLimitedRequestsConfig]):
    """Turn a caller away at the edge, wired by `micro.install(app)`.

    Register it and `install` adds `RateLimitedRequestsMiddleware` to the app:

    ```python
    from grelmicro import Grelmicro
    from grelmicro.http import ErrorResponses, RateLimitedRequests
    from grelmicro.resilience import RateLimiter
    from grelmicro.security import TrustedProxies

    micro = Grelmicro(
        uses=[
            ErrorResponses(),
            RateLimitedRequests(
                RateLimiter.sliding_window("burst", limit=100, window=60),
                RateLimiter.sliding_window("daily", limit=10000, window=86400),
                trusted=TrustedProxies(["10.0.0.0/8"]),
            ),
        ]
    )
    ```

    A request spends one token of every limiter listed, so a burst limit
    stands beside a daily one and the response states both.

    Every option of `RateLimitedRequestsMiddleware` is taken here and forwarded, so
    a registered component and a hand-added middleware answer the same.

    A framework that serves no HTTP, such as FastStream, ignores it.

    Read more in the [Rate Limit](../http/rate-limit.md) docs.
    """

    kind: ClassVar[str] = "rate_limited_requests"

    def __init__(  # noqa: PLR0913
        self,
        *limiters: Annotated[
            RateLimiter,
            Doc("The limiters every request spends, in the order given."),
        ],
        flood: Annotated[
            RateLimiter | None,
            Doc(
                "A limiter every request spends one token of before "
                "routing, a URL no route answers included. Only `exclude` "
                "applies to it."
            ),
        ] = None,
        trusted: Annotated[
            TrustedProxies | None,
            Doc(
                "The proxies whose forwarded entries may be believed, for "
                "resolving the caller."
            ),
        ] = None,
        key: Annotated[
            Callable[[Scope], str | None] | None,
            Doc(
                "Builds the bucket key from the ASGI scope, replacing the "
                "resolved caller. Return `None` to leave a request "
                "unmetered. `by_caller` and `by_claim(...)` meter the "
                "caller `AuthenticatedRequests` verified, and a request "
                "without one by its address, through `trusted`."
            ),
        ] = None,
        cost: Annotated[
            int | None,
            Doc("Tokens one request spends of every limiter."),
        ] = None,
        max_wait: Annotated[
            float | None,
            Doc(
                "Seconds a throttled request waits before it is refused. "
                "`0.0` refuses as soon as the budget is spent."
            ),
        ] = None,
        include: Annotated[
            tuple[str, ...] | None,
            Doc(
                "Paths metered. Empty (the default) means every path. "
                "Same matching as every other middleware."
            ),
        ] = None,
        exclude: Annotated[
            tuple[str, ...] | None,
            Doc("Paths never metered, whatever `include` says."),
        ] = None,
        legacy_headers: Annotated[
            bool | None,
            Doc("Also send the superseded `X-RateLimit-*` fields."),
        ] = None,
        openapi: Annotated[
            bool,
            Doc(
                "Describe the `429` and the `RateLimit` fields on every "
                "operation in the OpenAPI schema. Read once when the schema "
                "is built, so it is not live."
            ),
        ] = True,
        name: Annotated[
            str,
            Doc("Registration name, for a second set of rules on one app."),
        ] = "default",
        env_prefix: Annotated[
            str | None,
            Doc(
                "Override the derived prefix, "
                "`GREL_RATE_LIMITED_REQUESTS_` for the default instance."
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read environment variables. `None` follows the "
                "process-wide `GREL_ENV_LOAD` flag."
            ),
        ] = None,
    ) -> None:
        """Meter every request through the registered middleware.

        Raises:
            TypeError: If no limiter is given, neither `trusted` nor `key`
                says how to key the buckets, or `key` is `by_caller` or
                `by_claim(...)` without `trusted`.
            ValueError: If a limiter is named something a `RateLimit`
                header cannot carry, or `flood` is named as one of
                `limiters`.
        """
        resolved_env_prefix, kind_prefix = env_prefixes(
            "RATE_LIMITED_REQUESTS", name, env_prefix
        )
        config = resolve_config(
            RateLimitedRequestsConfig,
            explicit=None,
            kwargs={
                "cost": cost,
                "max_wait": max_wait,
                "include": include,
                "exclude": exclude,
                "legacy_headers": legacy_headers,
            },
            env_prefix=resolved_env_prefix,
            kind_env_prefix=kind_prefix,
            env_load=env_load,
        )
        self._setup(
            config,
            name=name,
            limiters=limiters,
            flood=flood,
            trusted=trusted,
            key=key,
            openapi=openapi,
        )
        self._track_reconfigure(resolved_env_prefix)

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            RateLimitedRequestsConfig,
            Doc("The pre-built rate limited requests configuration."),
        ],
        *limiters: Annotated[
            RateLimiter,
            Doc("The limiters every request spends, in the order given."),
        ],
        name: Annotated[
            str,
            Doc("Registration name, for a second set of rules on one app."),
        ] = "default",
        flood: Annotated[
            RateLimiter | None,
            Doc("A limiter every request spends one token of before routing."),
        ] = None,
        trusted: Annotated[
            TrustedProxies | None,
            Doc("The proxies whose forwarded entries may be believed."),
        ] = None,
        key: Annotated[
            Callable[[Scope], str | None] | None,
            Doc("Builds the bucket key from the ASGI scope."),
        ] = None,
        openapi: Annotated[
            bool,
            Doc("Describe the `429` in the OpenAPI schema."),
        ] = True,
    ) -> RateLimitedRequests:
        """Build the component from a configuration that is already whole.

        The one declarative door. What you pass is what runs: no
        environment variable is read, and the instance is not registered
        for live reload. The limiters stay here rather than in the
        config, because they are objects with buckets of their own, each
        tuned under its own `GREL_RATELIMITER_` address.
        """
        instance = cls.__new__(cls)
        instance._setup(  # noqa: SLF001
            config,
            name=name,
            limiters=limiters,
            flood=flood,
            trusted=trusted,
            key=key,
            openapi=openapi,
        )
        return instance

    def _setup(
        self,
        config: RateLimitedRequestsConfig,
        *,
        name: str,
        limiters: tuple[RateLimiter, ...],
        flood: RateLimiter | None,
        trusted: TrustedProxies | None,
        key: Callable[[Scope], str | None] | None,
        openapi: bool,
    ) -> None:
        """Hold the configuration, the limiters, and the middleware's cell.

        Raises:
            TypeError: If no limiter is given, neither `trusted` nor `key`
                says how to key the buckets, or `key` is `by_caller` or
                `by_claim(...)` without `trusted`.
        """
        if not limiters:
            msg = (
                "RateLimitedRequests takes at least one limiter, such as "
                "`RateLimitedRequests(RateLimiter(...), trusted=...)`. With "
                "none, every request would pass while the app reports that "
                "it is limited."
            )
            raise TypeError(msg)
        if trusted is None and key is None:
            msg = (
                "RateLimitedRequests needs to know who the caller is. Pass "
                "`trusted=TrustedProxies([...])` with the proxies in front "
                "of the app, or `key=` to build the bucket key from the "
                "request. Without either, every caller behind a proxy "
                "would share one bucket."
            )
            raise TypeError(msg)
        if trusted is None and is_caller_key(key):
            msg = (
                f"RateLimitedRequests(key={key!r}) needs trusted= too. A "
                f"request without a verified caller is metered by its client "
                f"address, and trusted= says which proxies to believe when "
                f"resolving it. Pass `trusted=TrustedProxies([...])` with the "
                f"proxies in front of the app."
            )
            raise TypeError(msg)
        self._name = name
        self._openapi = openapi
        self._limiters = limiters
        self._flood = flood
        self._trusted = trusted
        self._key = key
        self._config = config
        self._reconfigure_lock = asyncio.Lock()
        self._live: Live[_State] = Live(_state_of(config))
        # Built once here so a mistake is refused where it is written,
        # rather than on the first request the app serves.
        RateLimitedRequestsMiddleware(
            _nothing,
            limiters=limiters,
            flood=flood,
            trusted=trusted,
            key=key,
            live=self._live,
        )

    async def _apply_reconfigure(
        self, new_config: RateLimitedRequestsConfig
    ) -> None:
        """Publish the snapshot the next request reads.

        A `cost` raised past what a limiter can ever serve is refused
        here, so a mounted file that would leave every request refused
        is skipped and the running configuration is kept.
        """
        for limiter in self._limiters:
            _validate_cost(
                new_config.cost,
                _config_limit(limiter._state.config),  # noqa: SLF001
            )
        self._live.state = _state_of(new_config)

    @property
    def name(self) -> str:
        """Return the registration name."""
        return self._name

    @property
    def limiters(self) -> tuple[RateLimiter, ...]:
        """Return the limiters every request spends."""
        return self._limiters

    @property
    def flood(self) -> RateLimiter | None:
        """Return the limiter every request spends before routing, if any."""
        return self._flood

    def asgi_middleware(self) -> tuple[type[Any], dict[str, Any]]:
        """Return the middleware class and the arguments to build it with."""
        return RateLimitedRequestsMiddleware, {
            "limiters": self._limiters,
            "flood": self._flood,
            "trusted": self._trusted,
            "key": self._key,
            "live": self._live,
        }

    def handled_exceptions(self) -> tuple[type[Exception], ...]:
        """Return what this component answers rather than letting through.

        The middleware answers what it refuses itself. This is what the
        limiter raises inside a handler, and registering the component is
        the opt-in for answering those the same way.
        """
        return (RateLimitExceededError,)

    def _document_openapi(
        self,
        schema: Annotated[
            dict[str, Any],
            Doc("The OpenAPI schema to describe the component in."),
        ],
        *,
        routes: Annotated[  # noqa: ARG002
            Iterable[RouteDeclaration],
            Doc("The app's route declarations. This component reads none."),
        ] = (),
        errors: Annotated[
            ErrorResponses | None,
            Doc(
                "The registered format refusals are answered in. `None` "
                "publishes RFC 9457 problem details."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Describe the `429` a metered app can answer with, and return the schema.

        Every operation gains the `429` and the `RateLimit` fields,
        whichever paths are metered, and each `2xx` it declares gains the
        fields too. The schema is edited in place, and a second call
        changes nothing. With `openapi=False` it is returned untouched.

        `micro.install(app)` calls it when FastAPI or Litestar builds the
        schema.
        """
        if self._openapi:
            describe_rate_limit(schema, errors)
        return schema

    async def __aenter__(self) -> Self:
        """Open the component.

        Nothing to open. The wiring happens in `micro.install(app)`, which
        reads the registration and adds the middleware to the framework
        before it serves. This is the declaration that it should.
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Close the component. Nothing to close."""
        return None


_RATE_LIMIT_HEADERS: Final = {
    "RateLimit": (
        "What the caller has left of each policy, as the RateLimit header "
        "fields specify."
    ),
    "RateLimit-Policy": "The policies this request was metered against.",
}
"""Fields every metered answer carries, refused or not."""


def describe_rate_limit(
    schema: dict[str, Any],
    errors: ErrorResponses | None,
    *,
    only: Callable[[str, str], bool] | None = None,
) -> None:
    """Add the `429` and the `RateLimit` fields to every operation.

    With `only`, to each operation it accepts, called with the path and the
    method in lower case.
    """
    operations = [
        operation
        for path, _item, operation, method in operations_of(schema)
        if only is None or only(path, method)
    ]
    if not operations:
        return
    media_type, model = error_format(errors)
    ref = add_error_schema(schema, model)
    for operation in operations:
        responses = operation.setdefault("responses", {})
        headers = {
            name: {"schema": {"type": "string"}, "description": text}
            for name, text in _RATE_LIMIT_HEADERS.items()
        }
        # A client reads its remaining budget off a `2xx`, before the
        # refusal arrives.
        for status, response in responses.items():
            if status.startswith("2") and isinstance(response, dict):
                response.setdefault("headers", {}).update(headers)
        responses.setdefault(
            "429",
            {
                "description": (
                    "The caller is over its budget. Retry after the delay "
                    "in `Retry-After`."
                ),
                "headers": {
                    **headers,
                    "Retry-After": {
                        "schema": {"type": "integer"},
                        "description": "Seconds to wait before retrying.",
                    },
                },
                "content": {media_type: {"schema": {"$ref": ref}}},
            },
        )


async def _nothing(scope: Scope, receive: Receive, send: Send) -> None:
    """Stand in for the app, so the options can be checked without one."""
