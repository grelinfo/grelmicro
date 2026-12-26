"""Idempotent requests.

`IdempotentRequestsMiddleware` replays a stored response when a request repeats its
idempotency key, and `IdempotentRequests` registers it through `uses=[...]`
so `micro.install(app)` adds it.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sys
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, replace
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    Self,
    TypedDict,
    cast,
)

from pydantic import (
    BaseModel,
    NonNegativeFloat,
    PositiveFloat,
    PositiveInt,
    StrictStr,
)
from typing_extensions import Doc

from grelmicro._caller import encoded_field as _encoded_key_field
from grelmicro._caller import is_authenticated, issuer_field, subject_of
from grelmicro._component import instantiate_if_class
from grelmicro._config import (
    Live,
    Reconfigurable,
    build_config,
    env_prefixes,
    resolve_config,
)
from grelmicro._environment import Binding, label, required_scope, unrecorded
from grelmicro._guards import is_instance, type_name
from grelmicro._key_checks import check_key_function
from grelmicro._paths import (
    BARE_METHOD_MESSAGE,
    MethodNames,
    PathPatterns,
    _request_authority,
    _request_root_path,
    _request_scheme,
    _scope_text,
    as_patterns,
    route_path,
    selects,
)
from grelmicro._redact import PUBLIC
from grelmicro.cache.ttl import _CACHE_KEY
from grelmicro.errors import (
    OutOfContextError,
    SettingsValidationError,
    _AmbientMissError,
)
from grelmicro.http._component import ErrorResponses
from grelmicro.http._gate import (
    DECLARATION_KEY,
    AnswersAtRoute,
    AtRoute,
    edge_at,
    hand_on,
)
from grelmicro.http._kinds import (
    _IN_FLIGHT_RETRY_AFTER,
    BODYLESS_STATUSES,
    IDEMPOTENCY_IN_FLIGHT,
    IDEMPOTENCY_KEY_INVALID,
    IDEMPOTENCY_KEY_REUSED,
    REQUEST_BODY_TOO_LARGE,
    Kind,
)
from grelmicro.http._openapi import (
    add_error_schema,
    add_parameter,
    declaration_of,
    declared_operations,
    error_format,
    merge_response,
    operations_of,
)
from grelmicro.http._routes import RouteDeclaration, runs_checks
from grelmicro.http._transaction import answer, name_owner
from grelmicro.http._transaction_checks import Reach
from grelmicro.http._unhandled import UNHANDLED_KEY, Unhandled
from grelmicro.http.errors import TransactionUnavailableError
from grelmicro.idempotency import Idempotency, Operation
from grelmicro.idempotency.errors import (
    IdempotencyConflictError,
    IdempotencyKeyFunctionError,
    IdempotencyWaitTimeoutError,
)

Scope = MutableMapping[str, Any]
"""An ASGI connection scope."""

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Collection,
        Iterable,
        Sequence,
    )
    from datetime import timedelta
    from types import TracebackType

    from grelmicro.cache import TTLCache
    from grelmicro.idempotency.postgres import PostgresIdempotencyAdapter
    from grelmicro.providers.postgres import PostgresProvider
    from grelmicro.types import BackendScope

    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "IdempotentRequests",
    "IdempotentRequestsMiddleware",
    "StoredResponse",
]

_logger = logging.getLogger(__name__)

type RequestKeyFunction = Callable[[Scope, str], str]
"""A function building the stored idempotency key for one request.

It receives the ASGI scope and the client's idempotency key, and returns the
whole stored key.
"""


_KEY_PATTERN = r"^[\x20-\x7e]+$"
"""The key rule, as the OpenAPI schema publishes it."""

_KEY_CHARS = re.compile(_KEY_PATTERN)
"""What an idempotency key may hold: printable US-ASCII, and nothing else.

A control byte or a byte above `0x7e` reaches the cache as a key, travels
through proxies that may rewrite it, and reads back as mojibake. The schema
publishes this, so the wire enforces it.
"""


_MAX_KEY_LENGTH = 255
"""Longest accepted idempotency key, in characters.

A longer key is answered with `400`.
"""


_DEFAULT_REPLAY_HEADER = "Idempotent-Replayed"
"""Response header marking a replayed response.

No standard names one. The Idempotency-Key header draft registers the
request header alone, so this is the name most APIs answer a replay with.
`replay_header` takes another.
"""


_FIELD_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
"""What an HTTP field name may hold, as RFC 9110 spells a token.

A name holding anything else, a space, a colon, or a newline above all, is
refused at construction rather than reaching the wire as a broken header.
"""


_RESERVED_REPLAY_HEADERS = frozenset(
    {
        "age",
        "allow",
        "cache-control",
        "connection",
        "content-disposition",
        "content-encoding",
        "content-length",
        "content-range",
        "content-type",
        "etag",
        "expires",
        "last-modified",
        "location",
        "retry-after",
        "set-cookie",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "vary",
        "www-authenticate",
    }
)
"""Names `replay_header` is refused.

Each one frames the response, labels it, or tells a cache what to do with
it, so the marker taking its place would break the exchange rather than
annotate it. `ETag: true` is the sharpest case: every replay would carry
one entity tag, and a later `If-None-Match` would match a resource the
client never held. Any other name the stored response carries is logged
when the marker replaces it.
"""


_REPLAY_VALUE = "true"
"""What the replay marker carries."""


_REPLAY_MARK = _REPLAY_VALUE.encode("ascii")
"""What the replay marker carries, as it goes on the wire."""


_REPLAYED_SCOPE_KEY = "grelmicro.idempotency.replayed"
"""Set on the scope by the middleware that answers a request with a replay.

A middleware of this kind running above that one reads it to tell a marker
of ours from one a handler wrote, which look the same on the wire.
"""


_MIN_CONTENT_STATUS = 200
"""Lowest status that may carry content."""


_DEFAULT_KEY_VERSION = "v4"
"""Version isolating safe default keys from entries written before this policy."""


_PRIVATE_REQUEST_HEADERS = frozenset({b"authorization", b"cookie"})
"""Headers proving that a response was computed for one caller."""


_SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})
"""The methods a route declaring `Idempotent()` takes no key on."""


def declared_key(scope: Scope) -> RouteDeclaration | None:
    """Return the declaration of a route taking an idempotency key on this request.

    At a route whose declaration is `idempotent`, for a method other than
    `GET`, `HEAD` and `OPTIONS`. `None` anywhere else, so the component's
    own `methods`, `include` and `exclude` decide.
    """
    declaration: RouteDeclaration | None = scope.get(DECLARATION_KEY)
    if (
        declaration is None
        or not declaration.idempotent
        or scope["method"] in _SAFE_METHODS
    ):
        return None
    return declaration


def _authenticated_scope(scope: Scope) -> bool:
    """Return whether authentication already established a caller identity.

    Any truthy `is_authenticated` counts, so the default key is never shared
    by two callers when an authentication layer marks its caller loosely. A
    user without one counts too, as a Litestar user model carries none, and
    so does a credential without `scopes`, such as a Litestar API key.
    """
    user = scope.get("user")
    if user is not None and getattr(user, "is_authenticated", True):
        return True
    auth = scope.get("auth")
    if auth is None:
        return False
    return bool(getattr(auth, "scopes", True))


_AUTH_MISSING: Any = object()
"""Marks an authentication field absent before child dispatch."""

_AUTH_UNREADABLE: Any = object()
"""Marks an authentication attribute that could not be inspected safely."""


@dataclass(frozen=True)
class _AuthenticationSnapshot:
    """Authentication objects and identity state visible before dispatch."""

    user: Any
    auth: Any
    user_state: tuple[Any, ...]
    auth_state: tuple[Any, ...]


def _authentication_attribute(value: Any, name: str) -> Any:  # noqa: ANN401
    """Read one conventional authentication attribute without trusting it."""
    try:
        return getattr(value, name, _AUTH_MISSING)
    except Exception:  # noqa: BLE001
        return _AUTH_UNREADABLE


def _authentication_state(value: Any, *, user: bool) -> tuple[Any, ...]:  # noqa: ANN401
    """Snapshot conventional user or credential state without object equality."""
    if value is _AUTH_MISSING:
        return ()
    if user:
        return (
            type(value),
            _authentication_attribute(value, "is_authenticated"),
            _authentication_attribute(value, "identity"),
            _authentication_attribute(value, "display_name"),
            _authentication_attribute(value, "username"),
        )
    scopes = _authentication_attribute(value, "scopes")
    if scopes is not _AUTH_MISSING and scopes is not _AUTH_UNREADABLE:
        try:
            scopes = tuple(scopes)
        except TypeError, ValueError:
            scopes = _AUTH_UNREADABLE
    return type(value), scopes


def _authentication_snapshot(scope: Scope) -> _AuthenticationSnapshot:
    """Remember authentication presence, object identity, and public state."""
    user = scope.get("user", _AUTH_MISSING)
    auth = scope.get("auth", _AUTH_MISSING)
    return _AuthenticationSnapshot(
        user=user,
        auth=auth,
        user_state=_authentication_state(user, user=True),
        auth_state=_authentication_state(auth, user=False),
    )


def _authentication_changed(
    before: _AuthenticationSnapshot,
    scope: Scope,
) -> bool:
    """Return whether child dispatch added, replaced, or mutated auth state."""
    user = scope.get("user", _AUTH_MISSING)
    auth = scope.get("auth", _AUTH_MISSING)
    return (
        user is not before.user
        or auth is not before.auth
        or _authentication_state(user, user=True) != before.user_state
        or _authentication_state(auth, user=False) != before.auth_state
    )


def _field_name(value: str, argument: str, example: str) -> str:
    """Return `value`, or raise when it is not an HTTP field name.

    Only the shape is checked here. Whether it is a string at all is
    settled by the config's `StrictStr`, which refuses `bytes` rather
    than decoding them, so this is only ever handed one.

    Raises:
        SettingsValidationError: If it is not an HTTP field name.
    """
    if not _FIELD_NAME.fullmatch(value):
        msg = (
            f"{argument} is not an HTTP field name. Use letters, digits, "
            f"and the punctuation a header name takes, such as "
            f"{example!r}."
        )
        raise SettingsValidationError(msg)
    return value


_RESERVED_KEY_HEADERS = frozenset(
    {
        "accept",
        "authorization",
        "connection",
        "content-length",
        "content-type",
        "cookie",
        "host",
        "origin",
        "referer",
        "transfer-encoding",
        "user-agent",
    }
)
"""Names `key_header` is refused.

Every request carries one of these, so keying on it would merge callers
that share a value rather than a key. `Content-Type` is the sharpest
case: every JSON POST to one route would read as the same key, and one
caller's stored response would replay to the next.
"""


def _key_name(value: str) -> str:
    """Return `value`, or raise when it cannot carry an idempotency key."""
    _field_name(value, "key_header", "Idempotency-Key")
    if value.lower() in _RESERVED_KEY_HEADERS:
        msg = (
            "key_header cannot name a header every request already "
            "carries, such as Content-Type or Authorization. Callers "
            "sharing that value would share one stored response. Pick a "
            "header of your own, such as 'Idempotency-Key'."
        )
        raise SettingsValidationError(msg)
    return value


def _replay_name(value: str) -> str:
    """Return `value`, or raise when it cannot carry the replay marker."""
    _field_name(value, "replay_header", _DEFAULT_REPLAY_HEADER)
    if value.lower() in _RESERVED_REPLAY_HEADERS:
        msg = (
            "replay_header cannot name a header that directs the client, "
            "such as Content-Type, Location, or Content-Length. The marker "
            "would take its place. Pick a name of your own, such as "
            "'Idempotent-Replayed'."
        )
        raise SettingsValidationError(msg)
    return value


class StoredResponse(TypedDict):
    """The response `IdempotentRequestsMiddleware` is about to store.

    Handed to `skip` so a handler's own rule decides whether a response
    replays. `headers` maps lowercased names to their value, keeping the
    last of a repeated name.
    """

    status: int
    headers: dict[str, str]
    body: bytes


class _Entry(TypedDict):
    """A stored response as it rides the cache.

    Header values and the body are `latin-1` strings, which round-trip
    any byte sequence through the cache serializers without loss.
    """

    status: int
    headers: Sequence[Sequence[str]]
    body: str


class IdempotentRequestsConfig(BaseModel, frozen=True, extra="forbid"):
    """Idempotent Requests Config.

    The window a key replays for lives on the `Idempotency` this rides,
    because that is the object that stores the response. It is named
    after the namespace, so the address is
    `GREL_IDEMPOTENCY_{NAMESPACE}_TTL`, `GREL_IDEMPOTENCY_HTTP_TTL` by
    default.
    """

    _RETIRED_FIELDS: ClassVar[Mapping[str, str]] = {
        "wait_timeout": "is no longer read, set {prefix}MAX_WAIT instead",
    }
    """Fields no longer read, each with its fix."""

    key_header: Annotated[
        StrictStr,
        PUBLIC,
        Doc("Request header carrying the idempotency key."),
    ] = "Idempotency-Key"
    replay_header: Annotated[
        StrictStr,
        Doc("Response header marking a replayed response."),
    ] = _DEFAULT_REPLAY_HEADER
    methods: Annotated[
        MethodNames,
        Doc(
            "Methods that take an idempotency key. Every other method "
            "passes through."
        ),
    ] = ("POST",)
    require_key: Annotated[
        bool,
        Doc(
            "Answer `400` when a method in `methods` arrives without the "
            "header, instead of passing it through."
        ),
    ] = False
    fingerprint_body: Annotated[
        bool,
        Doc(
            "Hash the request body and store the hash with the response, "
            "so a key reused with a different body is refused. The body is "
            "buffered before the handler runs, so one over `max_body_size` "
            "is answered with `413`. `False` replays the first response "
            "to a key reused with a different body."
        ),
    ] = True
    max_body_size: Annotated[
        PositiveInt,
        Doc("Largest body held in memory, in bytes."),
    ] = 1024 * 1024
    max_response_size: Annotated[
        PositiveInt | None,
        Doc(
            "Largest response held in memory, in bytes. `None` is the same "
            "as `max_body_size`."
        ),
    ] = None
    pool_timeout: Annotated[
        PositiveFloat,
        Doc(
            "Seconds a request waits for a pool connection before `503`. "
            "Read only with a Postgres source."
        ),
    ] = 5.0
    max_wait: Annotated[
        NonNegativeFloat,
        Doc(
            "Seconds a duplicate waits for an execution already in "
            "flight, before it is answered with `409`."
        ),
    ] = 10.0
    include: Annotated[
        PathPatterns,
        Doc("Paths this middleware acts on. Empty means every path."),
    ] = ()
    exclude: Annotated[
        PathPatterns,
        Doc("Paths this middleware leaves alone, whatever `include` says."),
    ] = ()
    reused_status: Annotated[
        int,
        Doc("Status answering a key reused with a different payload."),
    ] = IDEMPOTENCY_KEY_REUSED.status


@dataclass(frozen=True, slots=True)
class _State:
    """What the middleware answers one request from.

    Holds the configuration beside the values derived from it, so a
    reader takes both in one read. The header names are folded to the
    lower-case bytes a scope carries, and the methods to the upper case,
    because a request is matched against them and a caller may have
    written either.
    """

    config: IdempotentRequestsConfig
    methods: frozenset[str]
    header: bytes
    replay_header: bytes
    reused: Kind
    routed: AtRoute | None = None
    """Where a registered component runs the middleware at the route."""


def _state_of(
    config: IdempotentRequestsConfig, routed: AtRoute | None = None
) -> _State:
    """Derive what the request path needs from a configuration."""
    return _State(
        config=config,
        methods=frozenset(method.upper() for method in config.methods),
        header=_key_name(config.key_header).lower().encode("ascii"),
        replay_header=(
            _replay_name(config.replay_header).lower().encode("ascii")
        ),
        reused=(
            IDEMPOTENCY_KEY_REUSED
            if config.reused_status == IDEMPOTENCY_KEY_REUSED.status
            else replace(IDEMPOTENCY_KEY_REUSED, status=config.reused_status)
        ),
        routed=routed,
    )


class IdempotentRequestsMiddleware:
    """Replay a stored HTTP response when a request repeats its idempotency key.

    A request whose method is listed in `methods` and which carries the
    `key_header` runs once. A retry with the same key replays the stored
    status, headers, and body without reaching the handler, and carries
    the `replay_header` marker, `Idempotent-Replayed: true` by default. A
    request without the `key_header` passes straight through, so adding
    the middleware changes nothing until a client opts in.

    ```python
    from fastapi import FastAPI

    from grelmicro import Grelmicro
    from grelmicro.http import IdempotentRequestsMiddleware
    from grelmicro.cache import TTLCache
    from grelmicro.idempotency import Idempotency

    micro = Grelmicro(uses=[...])
    app = FastAPI()
    micro.install(app)

    app.add_middleware(
        IdempotentRequestsMiddleware, idempotency=Idempotency("http", ttl=3600)
    )
    ```

    Register `IdempotentRequests()` instead to have `micro.install(app)`
    add it for you, along with the OpenAPI documentation.

    Added by hand, it goes before or after `micro.install(app)`. It
    resolves its `Cache` through the grelmicro request scope, which
    `install` keeps outside every other middleware.

    A duplicate that arrives while the first execution is in flight waits
    for it and replays its response. The wait folds across replicas when
    a `Coordination` lock backend is configured, and in-process
    otherwise. It is bounded by `max_wait`.

    Every response the app returns is stored, errors included. A handler
    that raises an unhandled exception stores nothing, so the framework's
    `500` never replays.

    Without a custom `key=` function, a request carrying `Authorization` or
    `Cookie` bypasses idempotency and runs the app. Its response cannot be
    stored under a key shared across callers, and a replay cannot skip
    authentication inside the app. Configure an identity-aware `key=` function
    to make authenticated requests idempotent.

    Four kinds of response are not stored, and each one lets a retry re-run
    the handler: one carrying `Set-Cookie`, one carrying `Content-Encoding`,
    one declaring trailers, and one whose body is over `max_body_size`. All
    four are logged. Pass `skip` to add a rule of your own.

    Background tasks run after the response is sent, so a replay can be
    served while the original request's background work is still in
    flight.

    Registered through `IdempotentRequests`, it runs at the route on every
    app whose integration gates its routes, with authentication or
    without, so a URL no route answers is never stored or replayed. There
    it reads whether the route runs checks of its own from the route's
    declaration. Added by hand, it decides from `include`, `exclude` and
    the request headers alone, and does not see a route's own checks.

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
        idempotency: Annotated[
            Idempotency[Any],
            Doc(
                "The `Idempotency` that stores responses. Its `ttl` sets "
                "how long a key replays."
            ),
        ],
        key_header: Annotated[
            str,
            Doc("Request header carrying the idempotency key."),
        ] = "Idempotency-Key",
        replay_header: Annotated[
            str,
            Doc(
                """
                Response header marking a replayed response.

                No standard names one, so pick what the clients already
                read. `Idempotent-Replayed` is what most APIs answer with.
                """
            ),
        ] = _DEFAULT_REPLAY_HEADER,
        methods: Annotated[
            Collection[str],
            Doc(
                "Methods that take an idempotency key. Every other method "
                "passes through."
            ),
        ] = ("POST",),
        key: Annotated[
            RequestKeyFunction | None,
            Doc(
                """
                Build the stored key from the ASGI scope and the client key.

                Defaults to the authority, scheme, root path, method, route
                path, query string, and client key, so two public resources
                never replay each other. Requests carrying `Authorization`
                or `Cookie` bypass that unscoped default. Set this to an
                identity-aware key in a multi-tenant app that needs
                authenticated replay.
                """
            ),
        ] = None,
        skip: Annotated[
            Callable[[StoredResponse], bool] | None,
            Doc(
                """
                Predicate receiving the response. Return `True` to not store it.

                Mirrors `skip` on `@cached`. Use it for a response that
                is technically replayable but should not be, such as one
                whose body embeds a timestamp the caller must not see
                twice. Responses that are never safe to replay are
                dropped before this runs.
                """
            ),
        ] = None,
        require_key: Annotated[
            bool,
            Doc(
                "Answer `400` when a method in `methods` arrives without "
                "the header, instead of passing it through."
            ),
        ] = False,
        fingerprint_body: Annotated[
            bool | None,
            Doc(
                """
                Hash the request body and store the hash with the response.

                A key reused with a different body then gets `422` instead
                of a wrong replay. Buffers the request body before the
                handler runs, and answers `413` when it is over
                `max_body_size`.

                Left out, it is `True`. `False` replays the first response
                to a key reused with a different body.
                """
            ),
        ] = None,
        max_body_size: Annotated[
            int,
            Doc(
                "Largest body held in memory, in bytes. A larger response "
                "is sent to the client and not stored. With "
                "`fingerprint_body`, a larger request body is answered "
                "with `413`."
            ),
        ] = 1024 * 1024,
        max_response_size: Annotated[
            int | None,
            Doc(
                "Largest response held in memory, in bytes. A larger "
                "response is sent to the client and not stored. `None` is "
                "the same as `max_body_size`."
            ),
        ] = None,
        max_wait: Annotated[
            float,
            Doc(
                """
                Seconds a duplicate waits for an execution already in flight.

                Past it the duplicate is answered with `409` and a
                `Retry-After` header.
                """
            ),
        ] = 10.0,
        include: Annotated[
            tuple[str, ...],
            Doc(
                "Paths this middleware acts on. Empty means every path. "
                "Exact match unless the pattern ends with `*`, which "
                "matches as a prefix, so a router mounted under "
                '`/payments` is `"/payments/*"`.'
            ),
        ] = (),
        exclude: Annotated[
            tuple[str, ...],
            Doc(
                "Paths this middleware leaves alone, whatever `include` "
                "says. Same matching."
            ),
        ] = (),
        reused_status: Annotated[
            int,
            Doc(
                """
                Status answering a key reused with a different payload.

                `422` is what the Idempotency-Key header draft asks for.
                Pass `400` where the clients expect that instead. The body
                is the same either way, so a client reading the `type`
                identifier is unaffected.
                """
            ),
        ] = IDEMPOTENCY_KEY_REUSED.status,
        live: Annotated[
            Live[_State] | None,
            Doc(
                "The cell a registered `IdempotentRequests` publishes its "
                "snapshot into, filled by `micro.install(app)`. Passing it "
                "makes the other options the component's to decide."
            ),
        ] = None,
    ) -> None:
        """Initialize the middleware with the idempotency store and policy.

        Raises:
            TypeError: If `methods` is a string, `key` is not a
                function, or `key` is `route_scoped` or `caller_scoped`,
                which take a source.
            IdempotencyStateError: If `idempotency` has a `backend=`, which
                writes in a transaction this middleware does not own.
        """
        if isinstance(methods, str):
            raise TypeError(BARE_METHOD_MESSAGE)
        check_key_function(key)
        _refuse_ready_key(key, "IdempotentRequestsMiddleware")
        idempotency._refuse_backend("IdempotentRequestsMiddleware")  # noqa: SLF001
        self.app = app
        self._idempotency = idempotency
        self._key_function = key
        self._skip = skip
        self._replay_collision_logged = False
        self._caller_behind_logged = False
        if live is not None:
            self._live = live
            return
        # A middleware built by hand owns its cell and never sees a new
        # snapshot, so the two doors read exactly the same way.
        fingerprint = (
            {}
            if fingerprint_body is None
            else {"fingerprint_body": fingerprint_body}
        )
        config = build_config(
            IdempotentRequestsConfig,
            key_header=key_header,
            replay_header=replay_header,
            methods=tuple(methods),
            require_key=require_key,
            max_body_size=max_body_size,
            max_response_size=max_response_size,
            max_wait=max_wait,
            include=as_patterns(include, name="include"),
            exclude=as_patterns(exclude, name="exclude"),
            reused_status=reused_status,
            **fingerprint,
        )
        self._live = Live(_state_of(config))

    async def __call__(  # noqa: PLR0911
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Replay, execute, or pass the request through."""
        # One read, at the top, for the whole request. A reconfigure
        # publishes a new snapshot between requests, and one already
        # running finishes on the one it started with.
        state = self._live.state
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Handed on whatever the method, so a route declaring `Idempotent()`
        # on a method the component does not name is answered at the route.
        edge = edge_at(state.routed, scope)
        if edge is not None:
            await hand_on(self.app, edge, scope, receive, send)
            return
        declared = declared_key(scope)
        config = state.config
        if declared is None and (
            scope["method"] not in state.methods
            or not selects(
                route_path(scope),
                include=config.include,
                exclude=config.exclude,
            )
        ):
            await self.app(scope, receive, send)
            return

        header_name = config.key_header
        key = _header_value(scope["headers"], state.header)
        if not key:
            if config.require_key or (
                declared is not None and declared.idempotency_key_required
            ):
                await _refuse(
                    send,
                    scope,
                    IDEMPOTENCY_KEY_INVALID,
                    f"The {header_name} header is required on this "
                    f"request and was not sent.",
                )
                return
            await self.app(scope, receive, send)
            return

        if len(key) > _MAX_KEY_LENGTH:
            await _refuse(
                send,
                scope,
                IDEMPOTENCY_KEY_INVALID,
                f"The {header_name} header is longer than "
                f"{_MAX_KEY_LENGTH} characters.",
            )
            return

        if not _KEY_CHARS.fullmatch(key):
            await _refuse(
                send,
                scope,
                IDEMPOTENCY_KEY_INVALID,
                f"The {header_name} header holds a character it "
                f"cannot carry. Use printable ASCII, such as a UUID.",
            )
            return

        if self._unscoped_private(scope):
            await self.app(scope, receive, send)
        else:
            await self._execute_key(scope, receive, send, state, key)

    def _unscoped_private(self, scope: Scope) -> bool:
        """Return whether the default key cannot safely replay this request.

        At a route, its declaration says whether checks run before its
        handler. Without one, only the request headers say so.
        """
        if self._key_function is not None:
            return False
        if _has_private_request_header(scope["headers"]) or (
            _authenticated_scope(scope)
        ):
            return True
        declaration: RouteDeclaration | None = scope.get(DECLARATION_KEY)
        return declaration is not None and runs_checks(declaration)

    async def _execute_key(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        state: _State,
        key: str,
    ) -> None:
        """Fingerprint the request when configured, then execute its key."""
        fingerprint = None
        whole = False
        if state.config.fingerprint_body:
            body, too_large, receive = await _buffer_request(
                receive, state.config.max_body_size
            )
            if too_large:
                await _refuse(send, scope, REQUEST_BODY_TOO_LARGE)
                return
            if body is not None:
                fingerprint = hashlib.sha256(body).hexdigest()
                whole = True

        await self._execute(
            scope,
            receive,
            send,
            state,
            self._storage_key(scope, key),
            fingerprint,
            whole=whole,
        )

    async def _execute(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        state: _State,
        storage_key: str,
        fingerprint: str | None,
        *,
        whole: bool = False,
    ) -> None:
        """Run the request under the idempotency block, or replay it.

        `whole` says the request body was read whole already, so there is
        no need to watch for the client leaving before it ends.

        Takes the snapshot `__call__` read rather than reading its own, so
        one request answers from one configuration throughout.
        """
        config = state.config
        header_name = config.key_header
        block = self._idempotency(
            storage_key,
            fingerprint=fingerprint,
            max_wait=config.max_wait,
        )
        try:
            operation = await block.__aenter__()
        except IdempotencyConflictError:
            await _refuse(
                send,
                scope,
                state.reused,
                f"The {header_name} header was already used with a "
                f"different request payload. Use a fresh key, or resend the "
                f"original payload.",
            )
            return
        except IdempotencyWaitTimeoutError:
            await _refuse(
                send,
                scope,
                IDEMPOTENCY_IN_FLIGHT,
                f"A request with this {header_name} is still running. "
                f"Retry after the delay in the Retry-After header to read "
                f"its response.",
                retry_after=_IN_FLIGHT_RETRY_AFTER,
            )
            return
        # Only a miss resolving the cache is reworded. A backend that is not
        # open raises its own error, which names its own fix.
        except _AmbientMissError as exc:
            if exc.key != _CACHE_KEY:
                raise
            hint = _NOT_REGISTERED_HINT if exc.bound else _OUT_OF_CONTEXT_HINT
            raise OutOfContextError(hint) from exc

        try:
            if operation.replayed:
                # Read by a middleware of this kind running above this one,
                # which would otherwise take the marker for a handler's.
                scope[_REPLAYED_SCOPE_KEY] = True
                await _send_stored(
                    send,
                    operation.result(),
                    head=scope["method"] == "HEAD",
                    replay_header=state.replay_header,
                )
            else:
                capture = _ResponseCapture(
                    send,
                    config.max_response_size or config.max_body_size,
                    self._skip,
                    state.replay_header,
                    scope,
                )
                unhandled: Unhandled | None = scope.get(UNHANDLED_KEY)
                if unhandled is None:
                    unhandled = scope[UNHANDLED_KEY] = Unhandled()
                authentication = _authentication_snapshot(scope)
                request = None if whole else _WatchedRequest(receive, capture)
                await self.app(scope, request or receive, capture)
                self._report_collision(
                    config.replay_header, replaced=capture.replaced
                )
                if (
                    capture.stored is not None
                    and not unhandled.raised
                    and not self._caller_set_behind(authentication, scope)
                ):
                    _store(operation, capture.stored, request)
        except BaseException as exc:
            await block.__aexit__(type(exc), exc, exc.__traceback__)
            raise
        else:
            await block.__aexit__(None, None, None)

    def _caller_set_behind(
        self, before: _AuthenticationSnapshot, scope: Scope
    ) -> bool:
        """Return whether authentication behind this middleware set a caller.

        Litestar runs the middleware an app declares behind the route, so
        when `install` wraps the app, its authentication sets the caller
        only once the request passed here. The default key would then
        replay one caller's response to another, so it is not stored, and
        that is said once.
        """
        if self._key_function is not None or not _authentication_changed(
            before, scope
        ):
            return False
        if not self._caller_behind_logged:
            self._caller_behind_logged = True
            _logger.warning(
                "A response was not stored, because authentication behind "
                "the idempotency middleware set its caller. A retry runs "
                "the handler again. Declare the middleware after the "
                "authentication, or pass key= to fold in the caller."
            )
        return True

    def _report_collision(self, name: str, *, replaced: bool) -> None:
        """Say once that a response carried the marker's name itself.

        A response is captured without the marker, so this is a value of
        the app's own making way, whether it came from a handler or from a
        middleware of this kind running under this one.
        """
        if not replaced or self._replay_collision_logged:
            return
        self._replay_collision_logged = True
        _logger.warning(
            "The %s header a response carried made way for the replay "
            "marker. Give replay_header a name of its own where that "
            "value matters.",
            name,
        )

    def _storage_key(self, scope: Scope, key: str) -> str:
        """Build the stored key, scoped by route unless `key=` says otherwise."""
        if self._key_function is not None:
            return _checked_key(self._key_function(scope, key), key)
        return _default_storage_key(scope, key)


def _default_storage_key(
    scope: Scope,
    key: str,
    *,
    include_query: bool = True,
) -> str:
    """Build a fixed-size digest of the complete public request scope."""
    query_present = include_query and "query_string" in scope
    query = scope.get("query_string") if query_present else None
    fields = (
        _DEFAULT_KEY_VERSION,
        _encoded_key_field("authority", _request_authority(scope)),
        _encoded_key_field("scheme", _request_scheme(scope)),
        _encoded_key_field("root_path", _request_root_path(scope)),
        _encoded_key_field("method", _scope_text(scope["method"])),
        _encoded_key_field("path", route_path(scope)),
        _encoded_key_field(
            "query_policy", "included" if include_query else "excluded"
        ),
        _encoded_key_field(
            "query_present",
            "yes" if query_present else ("no" if include_query else None),
        ),
        _encoded_key_field("query", query),
        _encoded_key_field("client_key", key),
    )
    material = "|".join(fields).encode("ascii")
    return f"{_DEFAULT_KEY_VERSION}:{hashlib.sha256(material).hexdigest()}"


def route_scoped(scope: Scope, key: str) -> str:
    """Key a request by its route and the client's key.

    Pass it as `key=` to `IdempotentRequests` with a Postgres source. The
    stored key folds in the authority, the scheme, the root path, the
    method, the route, the query string and the client's key, so two
    routes never share a record. Two callers who send the same key to one
    route share it, so use it on routes that take no credential, and
    `caller_scoped` on the others.
    """
    return _default_storage_key(scope, key)


def caller_scoped(scope: Scope, key: str) -> str:
    """Key a request by its route, its caller and the client's key.

    `route_scoped` plus the caller `AuthenticatedRequests` verified, read
    as its issuer and subject together. Two callers who send the same key
    never share a record.

    A request with no verified caller is keyed as `route_scoped` keys it.
    This holds on a route that checks a credential itself too, such as a
    FastAPI dependency or a Litestar guard, so its callers share a record.
    Pass a function of your own that folds in that caller there.

    Raises:
        IdempotencyKeyFunctionError: If the caller is authenticated and
            names no subject, so it cannot be told from another caller.
    """
    route = _default_storage_key(scope, key)
    caller = scope.get("user")
    if not is_authenticated(caller):
        return route
    subject = subject_of(caller)
    if subject is None:
        msg = (
            "caller_scoped found an authenticated caller with no subject, so "
            "it cannot keep this caller apart from another. Authenticate "
            "callers with a subject, or pass a key= function of your own."
        )
        raise IdempotencyKeyFunctionError(msg)
    material = "|".join(
        (route, issuer_field(caller), _encoded_key_field("subject", subject))
    ).encode("ascii")
    return (
        f"{_DEFAULT_KEY_VERSION}:caller:{hashlib.sha256(material).hexdigest()}"
    )


name_owner("IdempotentRequests(postgres, include=...)")

_READY_KEYS: frozenset[object] = frozenset({route_scoped, caller_scoped})
"""The key functions grelmicro ships, whose keys need no check."""


def _trusted_key(built: object, client_key: str) -> str:  # noqa: ARG001
    """Return the key one of grelmicro's key functions built, as it is."""
    return cast("str", built)


_UNRESOLVED_TOKEN = re.compile(r"(?:^|[^0-9A-Za-z_])None(?:$|[^0-9A-Za-z_])")
"""A formatted `None` sitting on its own between separators in a key."""


def _checked_key(built: object, client_key: str) -> str:
    """Return `built`, or raise when it cannot separate one caller from another.

    A key that is partly missing does not fail, it merges. Every caller whose
    key lost the same component lands in one entry, and the request still
    answers normally, so the widening is invisible. That is a confidentiality
    boundary quietly removed, which is worth refusing over.

    Raises:
        IdempotencyKeyFunctionError: If the key is not a non-empty string, drops
            the client's key, or carries an unresolved `None`.
    """
    if not is_instance(built, str):
        # Named by its type, never printed: what a `key=` function returns is
        # built from caller data, and reading its `__repr__` runs caller
        # code that a detached object raises from.
        msg = (
            f"key= returned a {type_name(built)}, expected a non-empty string."
        )
        raise IdempotencyKeyFunctionError(msg)
    # An exact `str`, whatever subclass it arrived as: a subclass runs
    # caller code again from `__str__` the moment it is interpolated.
    built = str.__str__(cast("str", built))
    if not built:
        msg = "key= returned an empty string, expected a non-empty key."
        raise IdempotencyKeyFunctionError(msg)
    if client_key not in built:
        msg = (
            "key= returned a key that drops the client's idempotency key. "
            "Every request to this route would then share one entry. "
            "Include the key it was given."
        )
        raise IdempotencyKeyFunctionError(msg)
    if _UNRESOLVED_TOKEN.search(built):
        msg = (
            "key= returned a key that carries an unresolved None. Something "
            "the key reads was not set yet, so that component is the same "
            "for every caller and they share one entry. A middleware the key "
            "depends on must run outside IdempotentRequestsMiddleware, which means "
            "adding it after."
        )
        raise IdempotencyKeyFunctionError(msg)
    return built


_OUT_OF_CONTEXT_HINT = (
    "IdempotentRequestsMiddleware resolved no cache backend. Call micro.install(app) "
    "so the grelmicro request scope wraps it, register a Cache component, or "
    "pass an explicit cache= to Idempotency."
)
"""What a cache miss raises when no app is bound around the request."""

_NOT_REGISTERED_HINT = (
    "IdempotentRequestsMiddleware resolved no cache backend. Register a Cache "
    "component in Grelmicro(uses=[...]), or pass an explicit cache= to "
    "Idempotency."
)
"""What a cache miss raises when the app is bound but has no `Cache`."""


class _ResponseCapture:
    """Forward an ASGI response downstream while copying it for storage.

    Each chunk reaches the client as the handler produces it, so storing
    a response adds no latency. `stored` stays None until the final body
    message arrives, so a response torn off midway is never replayed.
    """

    def __init__(
        self,
        send: Send,
        max_body_size: int,
        skip: Callable[[StoredResponse], bool] | None = None,
        replay_header: bytes = b"",
        scope: Scope | None = None,
    ) -> None:
        """Initialize the capture around the downstream `send`."""
        self._send = send
        self._max_body_size = max_body_size
        self._skip = skip
        self._replay_header = replay_header
        self._scope = scope if scope is not None else {}
        self.replaced = False
        self._status = 0
        self._headers: list[tuple[str, str]] = []
        self._chunks: list[bytes] = []
        self._size = 0
        self._storable = False
        self.stored: _Entry | None = None
        self.answered = False

    async def __call__(self, message: Message) -> None:
        """Capture the message, then forward it downstream."""
        if message["type"] == "http.response.start":
            self._start(message)
        elif message["type"] == "http.response.body":
            self._body(message)
            self.answered = not message.get("more_body", False)
        await self._send(message)

    def _start(self, message: Message) -> None:
        """Record the status and headers, and decide whether to store."""
        message.setdefault("headers", [])
        blockers: list[str] = []
        replayed_below = self._scope.get(_REPLAYED_SCOPE_KEY, False)
        for name, _value in message["headers"]:
            lowered = name.lower()
            if lowered == b"set-cookie":
                blockers.append("Set-Cookie")
            elif lowered == b"content-encoding":
                blockers.append("Content-Encoding")
            elif lowered == self._replay_header and not replayed_below:
                # The marker says a response is a replay, and this one is
                # not: a middleware of this kind under this one would have
                # said so on the scope. A handler writing the name would
                # have every fresh response read as a replay, so its value
                # makes way.
                self.replaced = True
        if self.replaced:
            message["headers"] = [
                (name, value)
                for name, value in message["headers"]
                if name.lower() != self._replay_header
            ]
        if message.get("trailers"):
            blockers.append("trailers")
        self._status = message["status"]
        # Content-Length is recomputed on replay, so a stored value that
        # drifts from the stored body can never reach a client. A HEAD
        # body is empty, so its stated length is kept instead.
        # The stored copy carries no marker at all, whoever set it: a
        # replay of this response adds one, and two would say it twice.
        dropped = (
            (self._replay_header,)
            if self._scope.get("method") == "HEAD"
            else (b"content-length", self._replay_header)
        )
        self._headers = [
            (name.decode("latin-1"), value.decode("latin-1"))
            for name, value in message["headers"]
            if name.lower() not in dropped
        ]
        self._storable = not blockers
        if blockers:
            _logger.warning(
                "Idempotent response not stored: it carries %s. A retry with "
                "the same key will run the handler again.",
                " and ".join(blockers),
            )

    def _body(self, message: Message) -> None:
        """Accumulate the body, or give up once it outgrows the limit."""
        if not self._storable:
            return
        chunk = message.get("body", b"")
        self._size += len(chunk)
        if self._size > self._max_body_size:
            self._storable = False
            self._chunks.clear()
            _logger.warning(
                "Idempotent response not stored: body exceeds max_body_size "
                "(%d bytes). A retry with the same key will run the handler "
                "again.",
                self._max_body_size,
            )
            return
        self._chunks.append(chunk)
        if message.get("more_body", False):
            return
        body = b"".join(self._chunks)
        if self._skip is not None and self._skip(
            StoredResponse(
                status=self._status,
                headers=dict(self._headers),
                body=body,
            )
        ):
            return
        self.stored = _Entry(
            status=self._status,
            headers=self._headers,
            body=body.decode("latin-1"),
        )


def _header_value(
    headers: Sequence[tuple[bytes, bytes]], name: bytes
) -> str | None:
    """Return the first value of `name`, or None when it is absent."""
    for raw_name, raw_value in headers:
        if raw_name.lower() == name:
            return raw_value.decode("latin-1").strip(" \t")
    return None


def _has_private_request_header(
    headers: Sequence[tuple[bytes, bytes]],
) -> bool:
    """Return whether the request carries credentials for one caller."""
    return any(
        name.lower() in _PRIVATE_REQUEST_HEADERS for name, _value in headers
    )


async def _buffer_request(
    receive: Receive, max_body_size: int
) -> tuple[bytes | None, bool, Receive]:
    """Read the request body, and return it with a receive that replays it.

    Returns `(body, too_large, receive)`. `body` is None when the client
    disconnected before the last chunk, so the caller fingerprints
    nothing rather than hashing a truncated payload as if it were whole.
    `too_large` reports a body over `max_body_size`, which the caller
    answers with `413` instead of buffering without bound.

    The returned receive replays the consumed messages one for one,
    trailing disconnect included, so the app downstream reads exactly
    what the client sent.
    """
    consumed: list[Message] = []
    chunks: list[bytes] = []
    size = 0
    complete = False
    while True:
        message = await receive()
        consumed.append(message)
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > max_body_size:
            return None, True, receive
        chunks.append(chunk)
        if not message.get("more_body", False):
            complete = True
            break
    pending = iter(consumed)

    async def replay_receive() -> Message:
        message = next(pending, None)
        if message is None:
            return await receive()
        return message

    return (b"".join(chunks) if complete else None), False, replay_receive


def _store(
    operation: Operation[_Entry],
    stored: _Entry,
    request: _WatchedRequest | None,
) -> None:
    """Store the captured response, unless the client left before its body ended."""
    if request is not None and request.torn:
        _logger.warning(
            "Idempotent response not stored: the client left before its "
            "request body arrived. A retry with the same key will run the "
            "handler again."
        )
        return
    operation.store(stored)


class _WatchedRequest:
    """The receive the app reads, watching whether its body arrived whole.

    A disconnect read before the last body chunk, while the response is
    still unfinished, marks the request torn. The response the app gave it
    then answered a request that never arrived, so it is not stored and
    the retry runs the handler. A disconnect read once the response is
    finished is the server saying the exchange is over.
    """

    __slots__ = ("_capture", "_receive", "_whole", "torn")

    def __init__(self, receive: Receive, capture: _ResponseCapture) -> None:
        """Watch `receive` while `capture` copies the response."""
        self._receive = receive
        self._capture = capture
        self._whole = False
        self.torn = False

    async def __call__(self) -> Message:
        """Return the next message, noting whether the body arrived whole."""
        message = await self._receive()
        if not self._whole:
            if message["type"] == "http.request":
                self._whole = not message.get("more_body", False)
            elif (
                message["type"] == "http.disconnect"
                and not self._capture.answered
            ):
                self.torn = True
        return message


async def _send_stored(
    send: Send, stored: _Entry, *, head: bool, replay_header: bytes
) -> None:
    """Send a stored response, marked as a replay.

    Content-Length is recomputed from the stored body, and left off the
    statuses that carry no content, so a replay stays a valid response. A
    HEAD replay keeps the length its handler stated, if it stated one.
    Nothing here carries the replay name: a response is captured without
    it, so the marker is the only value under it.
    """
    body = stored["body"].encode("latin-1")
    status = stored["status"]
    headers = [
        (name.encode("latin-1"), value.encode("latin-1"))
        for name, value in stored["headers"]
    ]
    stated = head and any(
        name.lower() == b"content-length" for name, _value in headers
    )
    if (
        not stated
        and status >= _MIN_CONTENT_STATUS
        and status not in BODYLESS_STATUSES
    ):
        headers.append((b"content-length", str(len(body)).encode("latin-1")))
    headers.append((replay_header, _REPLAY_MARK))
    await send(
        {
            "type": "http.response.start",
            "status": stored["status"],
            "headers": headers,
        }
    )
    await send({"type": "http.response.body", "body": b"" if head else body})


async def _refuse(
    send: Send,
    scope: Scope,
    kind: Kind,
    detail: str | None = None,
    *,
    retry_after: float | None = None,
) -> None:
    """Answer a request the middleware refuses itself, before the app runs.

    A middleware sits outside the routing layer, so no exception handler
    sees what it decides. It renders through whichever `ErrorResponses` the
    app registered, read from the app the ASGI scope carries, so what the
    schema publishes for these responses is what the wire returns. An app
    that registered none gets RFC 9457, which an error body always needs.
    """
    await answer(send, scope, kind, detail, retry_after=retry_after)


class IdempotentRequests(
    AnswersAtRoute, Reconfigurable[IdempotentRequestsConfig]
):
    """Replay repeated requests, wired by `micro.install(app)`.

    Register it and `install` adds `IdempotentRequestsMiddleware` to the app and
    describes it in the OpenAPI schema, so the container holds the whole
    wiring:

    ```python
    from fastapi import FastAPI

    from grelmicro import Grelmicro
    from grelmicro.cache import Cache
    from grelmicro.http import ErrorResponses, IdempotentRequests
    from grelmicro.providers.redis import RedisProvider

    redis = RedisProvider("redis://localhost:6379/0")
    micro = Grelmicro(uses=[Cache(redis), ErrorResponses(), IdempotentRequests()])
    app = FastAPI()
    micro.install(app)
    ```

    The bare form stores responses under `Idempotency("http")`, which keeps
    them for a day and rides the registered `Cache`. Pass an `Idempotency`
    of your own to set the lifetime, the namespace, or the cache it uses.

    Every option of `IdempotentRequestsMiddleware` is taken here and forwarded,
    so a registered component and a hand-added middleware answer the same.

    A framework that serves no HTTP, such as FastStream, ignores it.

    Pass a Postgres source first, such as a `PostgresProvider`, and every
    covered request runs in one transaction that holds the endpoint's writes
    and the stored response, committed before the first byte is sent. The
    endpoint takes the transaction's connection with `TransactionConnection`
    on FastAPI, or `transaction_connection(request)` on Litestar and
    Starlette. A returned response below `500` commits and replays. A raise,
    or a returned `5xx`, rolls back and is forgotten. `key=` is required
    with a source: pass `route_scoped`, `caller_scoped`, or a function of
    your own.

    Read more in the [Idempotency Middleware](../http/idempotency.md)
    docs.
    """

    kind: ClassVar[str] = "idempotent_requests"

    default_requires: ClassVar[BackendScope] = "cluster"
    """Default `requires=`: a retry replays on whichever replica it lands."""

    _IMMUTABLE_RECONFIGURE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        IdempotentRequestsConfig.model_fields
    )
    """Every field, because every one of them protects a repeat.

    Live reload tunes what a request costs, never what it is protected
    by. Take a path out of the reach and the next retry runs the
    operation a second time. Turn `fingerprint_body` off and a key reused
    with a different payload replays the first response instead of being
    refused. Lower `max_body_size` and a large response stops being
    stored at all. Each of those is the outcome idempotency exists to
    prevent, and none of them announces itself, so this component is
    configured at startup and changed by a deploy, where it is reviewed.

    The header names, `require_key` and `reused_status` are fixed for a
    second reason: the OpenAPI schema states them, and the schema is
    built once from the app as installed.

    Read off the config rather than listed, so a field added later is
    covered by this decision instead of becoming live by omission.
    """

    def __init__(  # noqa: PLR0913
        self,
        source: Annotated[
            PostgresProvider
            | type[PostgresProvider]
            | PostgresIdempotencyAdapter
            | None,
            Doc(
                """
                Where the records live. `None` stores responses in the
                registered `Cache`. A `PostgresProvider`, its class, or a
                `PostgresIdempotencyAdapter` runs each covered request in
                a transaction on that database, and stores the response in
                the same transaction. A provider builds its own store with
                `idempotency_backend()`. An adapter shares a store already
                built.
                """
            ),
        ] = None,
        *,
        ttl: Annotated[
            int | timedelta | None,
            Doc(
                "How long a stored response replays for, in whole seconds "
                "or as a `timedelta`. Defaults to a day. Held by the "
                "`Idempotency` this rides, which is named after the "
                "namespace, so it is tuned live under "
                "`GREL_IDEMPOTENCY_HTTP_TTL`."
            ),
        ] = None,
        namespace: Annotated[
            str,
            Doc(
                "Namespace the stored keys sit under, so two sets of rules "
                "on one app never read each other's responses. Part of "
                "every stored key, so it is not live."
            ),
        ] = "http",
        cache: Annotated[
            TTLCache[Any] | None,
            Doc(
                "The `TTLCache` responses are stored in. Defaults to the "
                "registered `Cache` component. Refused with a source."
            ),
        ] = None,
        requires: Annotated[
            BackendScope | None,
            Doc(
                "The smallest scope the cache backend, or the source, must reach: "
                '`"process"`, `"host"` or `"cluster"`. Defaults to '
                '`"cluster"`, so a retry finds the stored response on '
                "whichever replica it lands. Checked when the app opens, "
                "see [the backend check](../deployment.md#the-backend-check)."
            ),
        ] = None,
        key_header: Annotated[
            str | None,
            Doc("Request header carrying the idempotency key."),
        ] = None,
        replay_header: Annotated[
            str | None,
            Doc(
                "Response header marking a replayed response. No standard "
                "names one, so pick what the clients already read."
            ),
        ] = None,
        methods: Annotated[
            Collection[str] | None,
            Doc(
                "Methods that take an idempotency key. Every other method "
                "passes through."
            ),
        ] = None,
        key: Annotated[
            RequestKeyFunction | None,
            Doc(
                "Build the stored key from the ASGI scope and the client "
                "key. **Set this in any multi-tenant app**, folding in the "
                "caller identity. Required with a source: pass "
                "`route_scoped`, `caller_scoped`, or a function of your own. "
                "Without a source, both are refused."
            ),
        ] = None,
        skip: Annotated[
            Callable[[StoredResponse], bool] | None,
            Doc(
                "Predicate receiving the response. Return `True` to not "
                "store it. Refused with a source."
            ),
        ] = None,
        require_key: Annotated[
            bool | None,
            Doc(
                "Answer `400` when a method in `methods` arrives without "
                "the header, instead of passing it through."
            ),
        ] = None,
        fingerprint_body: Annotated[
            bool | None,
            Doc(
                "Hash the request body and store the hash with the "
                "response, so a key reused with a different body gets "
                "`422` instead of a wrong replay. Defaults to `True`. "
                "Always on with a source, where `False` is refused."
            ),
        ] = None,
        max_body_size: Annotated[
            int | None,
            Doc("Largest body held in memory, in bytes."),
        ] = None,
        max_response_size: Annotated[
            int | None,
            Doc(
                "Largest response held in memory, in bytes. `None` is the "
                "same as `max_body_size`. With a source, a larger response "
                "rolls back."
            ),
        ] = None,
        pool_timeout: Annotated[
            float | None,
            Doc(
                "Seconds a request waits for a pool connection before it is "
                "answered `503`. Defaults to `5.0`. Only with a source."
            ),
        ] = None,
        max_wait: Annotated[
            float | None,
            Doc(
                "Seconds a duplicate waits for an execution already in "
                "flight, before it is answered with `409`. Not read with a "
                "source, where a duplicate gets `409` at once, so a value "
                "is refused."
            ),
        ] = None,
        include: Annotated[
            tuple[str, ...] | None,
            Doc(
                "Paths this middleware acts on. Empty means every path. "
                "Name the prefix of a router to select it, as "
                '`"/payments/*"`.'
            ),
        ] = None,
        exclude: Annotated[
            tuple[str, ...] | None,
            Doc(
                "Paths this middleware leaves alone, whatever `include` "
                "says. Same matching."
            ),
        ] = None,
        reused_status: Annotated[
            int | None,
            Doc(
                "Status answering a key reused with a different payload. "
                "`422` is what the Idempotency-Key header draft asks for, "
                "and `400` is what some APIs answer instead."
            ),
        ] = None,
        openapi: Annotated[
            bool,
            Doc(
                "Describe both headers and the responses the middleware "
                "returns in the OpenAPI schema. Read once when the schema "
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
                "Override the derived prefix, `GREL_IDEMPOTENT_REQUESTS_` "
                "for the default instance."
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
        """Replay repeated requests through the registered cache."""
        resolved_env_prefix, kind_prefix = env_prefixes(
            "IDEMPOTENT_REQUESTS", name, env_prefix
        )
        config = resolve_config(
            IdempotentRequestsConfig,
            explicit=None,
            kwargs={
                "key_header": key_header,
                "replay_header": replay_header,
                "methods": methods,
                "require_key": require_key,
                "fingerprint_body": fingerprint_body,
                "max_body_size": max_body_size,
                "max_response_size": max_response_size,
                "pool_timeout": pool_timeout,
                "max_wait": max_wait,
                "include": include,
                "exclude": exclude,
                "reused_status": reused_status,
            },
            env_prefix=resolved_env_prefix,
            kind_env_prefix=kind_prefix,
            env_load=env_load,
        )
        store = _source_store(source, key=key, cache=cache, skip=skip)
        # Registered, this component answers for the store at open, under
        # its own name.
        with unrecorded():
            idempotency = (
                Idempotency(
                    namespace,
                    ttl=ttl,
                    cache=cache,
                    requires=requires,
                    env_load=env_load,
                )
                if store is None
                else Idempotency(
                    namespace, ttl=ttl, backend=store, env_load=env_load
                )
            )
        self._setup(
            config,
            name=name,
            openapi=openapi,
            idempotency=idempotency,
            key_function=key,
            skip=skip,
            store=store,
            requires=requires,
        )
        self._track_reconfigure(resolved_env_prefix)

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            IdempotentRequestsConfig,
            Doc("The pre-built idempotent requests configuration."),
        ],
        *,
        source: Annotated[
            PostgresProvider
            | type[PostgresProvider]
            | PostgresIdempotencyAdapter
            | None,
            Doc(
                "Where the records live. `None` stores responses in the "
                "registered `Cache`. A Postgres provider or store runs each "
                "covered request in a transaction."
            ),
        ] = None,
        name: Annotated[
            str,
            Doc("Registration name, for a second set of rules on one app."),
        ] = "default",
        namespace: Annotated[
            str,
            Doc("Namespace the stored keys sit under."),
        ] = "http",
        ttl: Annotated[
            int | timedelta | None,
            Doc(
                "How long a stored response replays for, in whole seconds "
                "or as a `timedelta`."
            ),
        ] = None,
        cache: Annotated[
            TTLCache[Any] | None,
            Doc("The `TTLCache` responses are stored in."),
        ] = None,
        requires: Annotated[
            BackendScope | None,
            Doc("The smallest scope the cache backend must reach."),
        ] = None,
        key: Annotated[
            RequestKeyFunction | None,
            Doc("Build the stored key from the scope and the client key."),
        ] = None,
        skip: Annotated[
            Callable[[StoredResponse], bool] | None,
            Doc("Return `True` to leave one response unstored."),
        ] = None,
        openapi: Annotated[
            bool,
            Doc("Describe the headers in the OpenAPI schema."),
        ] = True,
    ) -> IdempotentRequests:
        """Build the component from a configuration that is already whole.

        The one declarative door. What you pass is what runs: no
        environment variable is read, and the instance is not registered
        for live reload. The store, the key function and the skip predicate
        are passed here, next to the config.
        """
        instance = cls.__new__(cls)
        store = _source_store(source, key=key, cache=cache, skip=skip)
        with unrecorded():
            idempotency = (
                Idempotency(
                    namespace,
                    ttl=ttl,
                    cache=cache,
                    requires=requires,
                    env_load=False,
                )
                if store is None
                else Idempotency(
                    namespace, ttl=ttl, backend=store, env_load=False
                )
            )
        instance._setup(  # noqa: SLF001
            config,
            name=name,
            openapi=openapi,
            idempotency=idempotency,
            key_function=key,
            skip=skip,
            store=store,
            requires=requires,
        )
        return instance

    def _setup(
        self,
        config: IdempotentRequestsConfig,
        *,
        name: str,
        openapi: bool,
        idempotency: Idempotency[Any],
        key_function: RequestKeyFunction | None,
        skip: Callable[[StoredResponse], bool] | None,
        store: PostgresIdempotencyAdapter | None = None,
        requires: BackendScope | None = None,
    ) -> None:
        """Hold the configuration and the cell the middleware reads.

        Raises:
            SettingsValidationError: If a source is given with an explicit
                `fingerprint_body=False` or `max_wait`, or `pool_timeout`
                is set without one.
        """
        _refuse_settings(config, source=store is not None)
        self._store = store
        # The cache form's `Idempotency` reads `requires=` itself.
        self._requires: BackendScope = (
            idempotency.requires
            if store is None
            else required_scope(requires, self.default_requires)
        )
        self._name = name
        self._openapi = openapi
        self._idempotency = idempotency
        check_key_function(key_function)
        self._key_function = key_function
        self._skip = skip
        self._config = config
        self._reconfigure_lock = asyncio.Lock()
        self._routed = AtRoute(self.asgi_middleware)
        self._live: Live[_State] = Live(_state_of(config, self._routed))

    async def _apply_reconfigure(
        self, new_config: IdempotentRequestsConfig
    ) -> None:
        """Publish the snapshot the next request reads."""
        self._live.state = _state_of(new_config, self._routed)

    @property
    def name(self) -> str:
        """Return the registration name."""
        return self._name

    @property
    def requires(self) -> BackendScope:
        """The smallest scope the cache and lock backends, or the source, must reach."""
        if self._store is not None:
            return self._requires
        return self._idempotency.requires

    @property
    def backend(self) -> PostgresIdempotencyAdapter | TTLCache[Any]:
        """The store records live in: the Postgres store with a source, else the cache."""
        if self._store is not None:
            return self._store
        return self._idempotency._get_cache()  # noqa: SLF001

    @property
    def asgi_innermost(self) -> bool:
        """Whether its middleware runs innermost at the route.

        With a source it does, so every other grelmicro layer answers
        before a connection is taken, and a `429` or a `401` is never
        stored.
        """
        return self._store is not None

    def _reach(self) -> Reach:
        """Return the routes it covers, for the setup checks."""
        config = self._live.state.config
        return Reach(
            label=label(self),
            include=config.include,
            exclude=config.exclude,
            methods=frozenset(method.upper() for method in config.methods),
            owns=self._store is not None,
            key=self._key_function,
            declared=True,
        )

    def _scope_bindings(self) -> tuple[Binding, ...]:
        """Describe the store and the lock responses go through, for the check."""
        if self._store is not None:
            return (Binding(label(self), self._requires, backend=self._store),)
        store, lock = self._idempotency._scope_bindings()  # noqa: SLF001
        return replace(store, label=label(self)), replace(
            lock, label=label(self)
        )

    @property
    def idempotency(self) -> Idempotency[Any]:
        """Return the `Idempotency` the middleware stores through.

        For code that has to reach the store itself, such as clearing a key
        an operator asked about. Handlers need none of it: the middleware
        does the storing.
        """
        return self._idempotency

    def asgi_middleware(self) -> tuple[type[Any], dict[str, Any]]:
        """Return the middleware class and the arguments to build it with.

        `micro.install(app)` reads this from every registered component
        that carries it and hands the pair to the integration, which adds
        the middleware the way its framework takes one. A component
        without it wires no middleware.
        """
        if self._store is not None:
            from grelmicro.http._idempotency_transaction import (  # noqa: PLC0415
                TransactionIdempotencyMiddleware,
            )

            key = cast("RequestKeyFunction", self._key_function)
            return TransactionIdempotencyMiddleware, {
                "idempotency": self._idempotency,
                "store": self._store,
                "key": key,
                "live": self._live,
                "checked": _trusted_key if key in _READY_KEYS else _checked_key,
            }
        return IdempotentRequestsMiddleware, {
            "idempotency": self._idempotency,
            "key": self._key_function,
            "skip": self._skip,
            "live": self._live,
        }

    def handled_exceptions(self) -> tuple[type[Exception], ...]:
        """Return what this component answers rather than letting through.

        The middleware answers what it refuses itself. These are what the
        block form raises inside a handler, and registering the component
        is the opt-in for answering those the same way.
        """
        if self._store is not None:
            return (
                IdempotencyConflictError,
                IdempotencyWaitTimeoutError,
                TransactionUnavailableError,
            )
        return (IdempotencyConflictError, IdempotencyWaitTimeoutError)

    def _document_openapi(
        self,
        schema: Annotated[
            dict[str, Any],
            Doc("The OpenAPI schema to describe the component in."),
        ],
        *,
        routes: Annotated[
            Iterable[RouteDeclaration],
            Doc(
                "The app's route declarations. A route declaring "
                "`idempotent` gets the key header on its writes."
            ),
        ] = (),
        errors: Annotated[
            ErrorResponses | None,
            Doc(
                "The registered format refusals are answered in. `None` "
                "publishes RFC 9457 problem details."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Describe both headers and the middleware's responses, and return the schema.

        Every operation the middleware covers, by method and by `include`
        and `exclude`, and every write of a route declaring `idempotent`,
        gains the key header parameter, the replay header on
        its responses, and the refusals the middleware answers. An
        operation that already declares the key header keeps its own
        declaration, and a `422` the framework generated keeps its schema
        and gains the reuse case in its description. The schema is edited
        in place, and a second call changes nothing. With `openapi=False`
        it is returned untouched.

        `micro.install(app)` calls it when FastAPI or Litestar builds the
        schema.
        """
        if self._openapi:
            describe_idempotency(
                schema,
                self._live.state.config,
                errors,
                transaction=self._store is not None,
                routes=routes,
            )
        return schema

    async def __aenter__(self) -> Self:
        """Open the component.

        On the cache, there is nothing to open. The wiring happens in
        `micro.install(app)`, which reads the registration and adds the
        middleware to the framework before it serves. This is the
        declaration that it should. With a source, it opens the store,
        which creates its tables and starts its cleanup.

        Raises:
            RuntimeError: If an app without authentication lists a route
                that carries no gate, so the middleware never runs there.
        """
        self._routed.refuse_ungated()
        if self._store is not None:
            await self._store.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Close the component, and the store of a source."""
        if self._store is not None:
            await self._store.__aexit__(exc_type, exc, tb)
        return None


_SOURCES = (
    "IdempotentRequests takes a PostgresProvider, the PostgresProvider "
    "class, or a PostgresIdempotencyAdapter as its source"
)
"""The sources the component takes, as an error names them."""


def _loaded(module: str, name: str) -> Any | None:  # noqa: ANN401
    """Return `name` from `module`, or `None` while `module` is not loaded.

    An object can be an instance of a class only once its module is
    loaded, so a source of another kind never imports the Postgres driver.
    """
    loaded = sys.modules.get(module)
    return None if loaded is None else getattr(loaded, name, None)


def _source_store(
    source: object,
    *,
    key: RequestKeyFunction | None,
    cache: object,
    skip: object,
) -> PostgresIdempotencyAdapter | None:
    """Return the Postgres store a source names, or `None` without one.

    Raises:
        TypeError: If the source is not a Postgres provider or store, its
            provider borrows a SQLAlchemy engine, or it comes without
            `key=`, or with `cache=` or `skip=`. Also without a source,
            when `key=` is `route_scoped` or `caller_scoped`.
    """
    if source is None:
        _refuse_ready_key(key, "IdempotentRequests")
        return None
    resolved = instantiate_if_class(source)
    adapter = _loaded(
        "grelmicro.idempotency.postgres", "PostgresIdempotencyAdapter"
    )
    provider_class = _loaded("grelmicro.providers.postgres", "PostgresProvider")
    if adapter is not None and isinstance(resolved, adapter):
        store = cast("PostgresIdempotencyAdapter", resolved)
        provider = store.provider
    elif provider_class is not None and isinstance(resolved, provider_class):
        provider = cast("PostgresProvider", resolved)
        store = None
    else:
        msg = f"{_SOURCES}, got {type_name(resolved)}."
        raise TypeError(msg)
    if getattr(provider, "_engine", None) is not None:
        msg = (
            "IdempotentRequests cannot run requests in a transaction on a "
            "PostgresProvider built with from_engine: the connection it hands "
            "the endpoint is an asyncpg one, and SQLAlchemy sessions are not "
            "supported yet. Pass a PostgresProvider built from a URL."
        )
        raise TypeError(msg)
    if key is None:
        msg = (
            "IdempotentRequests with a source needs key=, which decides who "
            "shares a stored response. Pass route_scoped for routes that take "
            "no credential, caller_scoped for routes behind "
            "AuthenticatedRequests, or a function of your own."
        )
        raise TypeError(msg)
    if cache is not None:
        msg = (
            "IdempotentRequests with a source stores in its table, so it takes "
            "no cache=. Drop cache=."
        )
        raise TypeError(msg)
    if skip is not None:
        msg = (
            "IdempotentRequests with a source takes no skip=: skipping the "
            "record would roll back the work. Return the response to keep, "
            "or raise to roll back, and leave a route out with exclude=."
        )
        raise TypeError(msg)
    return store if store is not None else provider.idempotency_backend()


def _refuse_ready_key(key: object, owner: str) -> None:
    """Refuse `route_scoped` and `caller_scoped` on the cache form.

    They key the form with a source, whose setup checks keep callers
    apart. The cache form's own default key already folds in the route,
    and passes a request carrying credentials through.

    Raises:
        TypeError: If `key` is `route_scoped` or `caller_scoped`.
    """
    if key not in _READY_KEYS:
        return
    name = getattr(key, "__name__", "key")
    msg = (
        f"{owner} takes {name} only with a source, such as "
        f"IdempotentRequests(postgres, key={name}). Without a source, leave "
        f"key= out: the default key folds in the route, and a request "
        f"carrying Authorization or Cookie passes through. Pass a key= "
        f"function of your own that folds in the caller to replay "
        f"authenticated requests."
    )
    raise TypeError(msg)


def _refuse_settings(config: IdempotentRequestsConfig, *, source: bool) -> None:
    """Refuse a setting the form of the component does not read.

    A setting counts when it was passed in code or read from the
    environment. A default left alone does not.

    Raises:
        SettingsValidationError: If a source comes with
            `fingerprint_body=False` or a `max_wait`, or `pool_timeout` is
            set without a source.
    """
    chosen = config.model_fields_set
    if not source:
        if "pool_timeout" in chosen:
            msg = (
                "pool_timeout is read only by IdempotentRequests with a "
                "Postgres source. Drop it, or pass the source."
            )
            raise SettingsValidationError(msg)
        return
    if "fingerprint_body" in chosen and not config.fingerprint_body:
        msg = (
            "fingerprint_body is always on with a source, so a key reused "
            "with another body is refused. Drop fingerprint_body=False."
        )
        raise SettingsValidationError(msg)
    if "max_wait" in chosen:
        msg = (
            "max_wait is not read with a source: a duplicate in flight gets "
            "409 at once, because a wait would hold a pool connection. Drop "
            "max_wait."
        )
        raise SettingsValidationError(msg)


def describe_idempotency(
    schema: dict[str, Any],
    config: IdempotentRequestsConfig,
    errors: ErrorResponses | None,
    *,
    transaction: bool = False,
    routes: Iterable[RouteDeclaration] = (),
) -> None:
    """Add the key header and the middleware's responses to covered operations.

    With `transaction`, the body is always fingerprinted, and a `503` says
    no connection came free in time, or the commit met a concurrent
    transaction. A write of a route in `routes` declaring `idempotent` is
    covered whatever `methods`, `include` and `exclude` say, and its key is
    required when the route requires it.
    """
    if transaction:
        config = config.model_copy(update={"fingerprint_body": True})
    media_type, model = error_format(errors)
    methods = {method.lower() for method in config.methods}
    header = config.key_header
    parameter = {
        "name": header,
        "in": "header",
        "required": config.require_key,
        "schema": {
            "type": "string",
            "maxLength": _MAX_KEY_LENGTH,
            "pattern": _KEY_PATTERN,
        },
        "description": (
            "Key that makes this request safe to retry. A repeat within the "
            "replay window returns the first response instead of running the "
            f"operation again. Up to {_MAX_KEY_LENGTH} printable ASCII "
            f"characters, such as a UUID."
        ),
    }
    responses = {
        "400": f"`{header}` is missing or longer than {_MAX_KEY_LENGTH} characters."
        if config.require_key
        else f"`{header}` is longer than {_MAX_KEY_LENGTH} characters.",
        "409": (
            f"A request with this `{header}` is still in flight. Retry after "
            f"the delay in `Retry-After`."
        ),
    }
    if transaction:
        responses["503"] = (
            "No database connection came free in time to run the request, "
            "or its commit met a concurrent transaction. Retry after the "
            "delay in `Retry-After`."
        )
    if config.fingerprint_body:
        responses["413"] = "Request body too large to fingerprint."
        reused = str(config.reused_status)
        description = (
            f"This `{header}` was already used with a different request "
            f"payload."
        )
        # A service answering the reuse case with `400` shares the status
        # with the missing-key case, so both descriptions have to survive.
        responses[reused] = (
            f"{responses[reused]} {description}"
            if reused in responses
            else description
        )
    declared = declared_operations(routes)
    covered: list[tuple[dict[str, Any], dict[str, Any], bool]] = []
    for path, path_item, operation, method in operations_of(schema):
        route = declaration_of(declared, path, method)
        if (
            route is not None
            and route.idempotent
            and method.upper() not in _SAFE_METHODS
        ):
            covered.append(
                (path_item, operation, route.idempotency_key_required)
            )
        # The patterns select the same path here as on the wire, because the
        # middleware matches them against the route rather than the prefix a
        # mount or a proxy adds.
        elif method in methods and selects(
            path, include=config.include, exclude=config.exclude
        ):
            covered.append((path_item, operation, False))
    if not covered:
        return
    ref = add_error_schema(schema, model)
    for path_item, operation, required in covered:
        needed = config.require_key or required
        add_parameter(
            operation,
            path_item,
            {**parameter, "required": True} if needed else parameter,
        )
        for status, text in responses.items():
            merge_response(
                operation,
                status,
                _missing_key(header) if needed and status == "400" else text,
                ref,
                media_type,
            )
        _add_replay_header(operation, config.replay_header)


def _missing_key(header: str) -> str:
    """Return what a `400` says on an operation that requires the key."""
    return f"`{header}` is missing or longer than {_MAX_KEY_LENGTH} characters."


def _add_replay_header(operation: dict[str, Any], name: str) -> None:
    """Describe the replay marker on every response of an operation.

    Every status the app answers is stored and replayed, errors included,
    and which statuses those are is decided at runtime rather than by the
    schema. The marker is published as a header that may appear. A
    response that declares the header itself, under any casing, keeps its
    own.
    """
    lowered = name.lower()
    for response in operation.get("responses", {}).values():
        headers = response.setdefault("headers", {})
        if any(declared.lower() == lowered for declared in headers):
            continue
        headers[name] = {
            "schema": {"type": "string", "enum": ["true"]},
            "description": (
                "Sent when this response replays an earlier request that "
                "carried the same idempotency key. Absent when the "
                "operation ran."
            ),
        }
