"""Tests for metering each authenticated caller: `by_caller` and `by_claim`."""

from __future__ import annotations

import hashlib
import logging
import sys
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Annotated, Any

import anyio
import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from litestar import Controller, Litestar, get
from litestar.middleware import DefineMiddleware
from litestar.testing import TestClient as LitestarTestClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from grelmicro import Grelmicro
from grelmicro._caller import encoded_field, issuer_field
from grelmicro.http import (
    AuthenticatedRequests,
    AuthenticatedRequestsMiddleware,
    ErrorResponses,
    RateLimitedRequests,
    RateLimitedRequestsMiddleware,
    by_caller,
    by_claim,
    caller_scoped,
)
from grelmicro.http._ratelimit import _CallerKey, bucket_of
from grelmicro.http._requirement import TOKEN_SCOPE_KEY
from grelmicro.integrations.fastapi import Anonymous, RateLimited
from grelmicro.integrations.litestar import Anonymous as LitestarAnonymous
from grelmicro.resilience import RateLimiter
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter
from grelmicro.security import JWTClaims, JWTKey, JWTVerifier, TrustedProxies
from grelmicro.security.principal import _verified_token
from tests._logs import records_of
from tests.security.jwt_signing import Signer

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, MutableMapping

    Scope = MutableMapping[str, Any]

pytestmark = [pytest.mark.timeout(10)]

AUDIENCE = "orders-api"
ISSUER = "https://auth.grel.info/"
SUBJECT = "alice@example.com"
OTHER_SUBJECT = "bob@example.com"
ADDRESS = ("203.0.113.7", 5000)
PROXIES = ["10.0.0.0/8"]
HTTP_200_OK = 200
HTTP_401_UNAUTHORIZED = 401
HTTP_429_TOO_MANY_REQUESTS = 429
LIMIT = 2
DIGEST_LENGTH = 64
LOGGER = "grelmicro.http.ratelimit"

SIGNER = Signer()
FORGER = Signer()


def token(
    subject: str = SUBJECT,
    signer: Signer = SIGNER,
    **claims: Any,  # noqa: ANN401
) -> str:
    """Return a token `signer` signed for the suite's audience."""
    now = int(time.time())
    payload = {
        "sub": subject,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "exp": now + 3600,
        "iat": now,
        **claims,
    }
    return signer.token(payload, algorithm="RS256", header={"kid": "k1"})


def bearer(value: str) -> dict[str, str]:
    """Return the header carrying `value` as a bearer token."""
    return {"authorization": f"Bearer {value}"}


def verifier() -> JWTVerifier:
    """Return a verifier holding the suite signer's public key."""
    return JWTVerifier.keys(
        JWTKey.pem(SIGNER.public_pem("RS256"), algorithm="RS256", kid="k1"),
        audience=AUDIENCE,
    )


def limiter(name: str = "burst", limit: int = LIMIT) -> RateLimiter:
    """Return a limiter over a backend of its own."""
    return RateLimiter.sliding_window(
        name, limit=limit, window=60, backend=MemoryRateLimiterAdapter()
    )


def caller(
    subject: str | None = SUBJECT,
    issuer: object = ISSUER,
    **claims: Any,  # noqa: ANN401
) -> JWTClaims:
    """Return the caller a verified token names."""
    return JWTClaims(
        claims={"sub": subject, "iss": issuer, **claims},
        subject=subject,
        issuer=issuer,  # ty: ignore[invalid-argument-type]
        audience=AUDIENCE,
        expires_at=None,
        issued_at=None,
        token_id=None,
    )


def verified(user: object) -> Scope:
    """Return the scope of a request `AuthenticatedRequests` verified as `user`."""
    return {
        "type": "http",
        "user": user,
        TOKEN_SCOPE_KEY: _verified_token("token", None, user),
    }


@asynccontextmanager
async def async_client(app: Any) -> AsyncGenerator[httpx.AsyncClient]:  # noqa: ANN401
    """Start `app` through its lifespan, and yield a client calling it from `ADDRESS`.

    The app's startup runs first, as a server runs it, so a check it makes
    there fails the test.
    """
    sending, receiving = anyio.create_memory_object_stream[dict[str, Any]](4)
    started = anyio.Event()
    stopped = anyio.Event()
    failed: list[str] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "lifespan.startup.failed":
            failed.append(message.get("message", ""))
        if message["type"].startswith("lifespan.startup"):
            started.set()
        if message["type"].startswith("lifespan.shutdown"):
            stopped.set()

    async with anyio.create_task_group() as group:
        scope = {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}
        group.start_soon(app, scope, receiving.receive, send)
        await sending.send({"type": "lifespan.startup"})
        await started.wait()
        assert not failed, failed
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=ADDRESS),
                base_url="http://testserver",
            ) as client:
                yield client
        finally:
            await sending.send({"type": "lifespan.shutdown"})
            await stopped.wait()


# --- The bucket ---


def test_a_verified_caller_is_named_by_a_digest() -> None:
    """The bucket is `caller:` and the hex SHA-256, never the subject."""
    # Act
    bucket = by_caller(verified(caller()))

    # Assert
    assert bucket is not None
    prefix, digest = bucket.split(":")
    assert prefix == "caller"
    assert len(digest) == DIGEST_LENGTH
    assert int(digest, 16) >= 0
    assert SUBJECT not in bucket


def test_the_caller_is_hashed_as_caller_scoped_hashes_it() -> None:
    """The issuer and the subject are the fields idempotency keys a caller by."""
    # Arrange
    material = "|".join(
        (
            "v1",
            issuer_field(caller()),
            encoded_field("subject", SUBJECT),
        )
    ).encode("ascii")

    # Act
    bucket = by_caller(verified(caller()))

    # Assert
    assert bucket == f"caller:{hashlib.sha256(material).hexdigest()}"


def test_caller_scoped_keeps_its_key() -> None:
    """Sharing the field helper changes no stored idempotency key."""
    # Arrange
    scope = {
        **verified(caller()),
        "method": "POST",
        "path": "/orders",
        "headers": [(b"host", b"api.grel.info")],
        "scheme": "https",
        "root_path": "",
        "query_string": b"",
    }

    # Act
    key = caller_scoped(scope, "k-1")

    # Assert
    assert key.startswith("v4:caller:")
    assert key == caller_scoped(dict(scope), "k-1")


def test_two_issuers_never_share_a_bucket() -> None:
    """A subject is unique only within the issuer that assigned it."""
    # Act
    ours = by_caller(verified(caller(issuer="https://a.example/")))
    theirs = by_caller(verified(caller(issuer="https://b.example/")))

    # Assert
    assert ours != theirs


def test_an_issuer_that_is_not_a_string_is_no_issuer() -> None:
    """It is hashed the way `caller_scoped` hashes it."""
    # Act
    odd = by_caller(verified(caller(issuer=7)))
    none = by_caller(verified(caller(issuer=None)))

    # Assert
    assert odd == none


@given(
    first=st.tuples(st.text(), st.text(min_size=1)),
    second=st.tuples(st.text(), st.text(min_size=1)),
)
def test_two_callers_never_share_a_bucket(
    first: tuple[str, str], second: tuple[str, str]
) -> None:
    """No separator inside a value can forge another caller's bucket."""
    # Act
    one = by_caller(verified(caller(issuer=first[0], subject=first[1])))
    two = by_caller(verified(caller(issuer=second[0], subject=second[1])))

    # Assert
    assert (one == two) is (first == second)


@given(issuer=st.text(), subject=st.text(min_size=4))
def test_the_subject_never_reaches_the_bucket(
    issuer: str, subject: str
) -> None:
    """Whatever the subject, the bucket is the prefix and the hex digest."""
    # Act
    bucket = by_caller(verified(caller(issuer=issuer, subject=subject)))

    # Assert
    assert bucket is not None
    assert len(bucket) == len("caller:") + DIGEST_LENGTH
    assert set(bucket.removeprefix("caller:")) <= set("0123456789abcdef")


@given(value=st.text(min_size=1) | st.integers())
def test_a_claim_value_never_reaches_the_bucket(value: str | int) -> None:
    """A claim value is hashed like the subject."""
    # Act
    bucket = by_claim("tenant_id")(verified(caller(tenant_id=value)))

    # Assert
    assert bucket is not None
    assert len(bucket) == len("caller:") + DIGEST_LENGTH


def test_a_caller_bucket_never_collides_with_an_address() -> None:
    """An address bucket is an IP literal, which never starts with `caller:`."""
    # Arrange
    scope: Scope = {"type": "http", "client": ADDRESS}

    # Act
    address = bucket_of(scope, key=None, trusted=TrustedProxies(PROXIES)).key
    bucket = by_caller(verified(caller()))

    # Assert
    assert address is not None
    assert not address.startswith("caller:")
    assert bucket is not None
    assert bucket.startswith("caller:")


# --- Who counts as verified ---


@pytest.mark.parametrize(
    "scope",
    [
        {"type": "http"},
        {"type": "http", "user": caller()},
        {"type": "http", "user": caller(), TOKEN_SCOPE_KEY: True},
        {"type": "http", "user": caller(), TOKEN_SCOPE_KEY: "token"},
        verified(SimpleNamespace(is_authenticated=1, subject=SUBJECT)),
        verified(None),
    ],
    ids=[
        "nobody",
        "a caller another middleware set",
        "a marker that is not a verified token",
        "a token as a string",
        "a caller that is only truthy",
        "no caller",
    ],
)
def test_only_a_verified_caller_names_a_bucket(scope: Scope) -> None:
    """A `request.user` another middleware set never names a budget."""
    # Act and Assert
    assert by_caller(scope) is None
    assert by_claim("azp")(scope) is None


def test_a_caller_with_no_subject_names_no_bucket(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It is metered by its address, and said once."""
    # Arrange
    caplog.set_level(logging.WARNING, logger=LOGGER)
    key = _CallerKey(None)
    scope = verified(caller(subject=None))

    # Act
    first = key(scope)
    second = key(scope)

    # Assert
    assert first is None
    assert second is None
    said = records_of(caplog, LOGGER)
    assert len(said) == 1
    assert "by_caller found a verified caller with no subject" in (
        said[0].getMessage()
    )


# --- by_claim ---


def test_a_claim_names_its_own_bucket() -> None:
    """Two callers of one tenant share it, and it is not the caller's."""
    # Arrange
    tenant = by_claim("tenant_id")

    # Act
    alice = tenant(verified(caller(SUBJECT, tenant_id="acme")))
    bob = tenant(verified(caller(OTHER_SUBJECT, tenant_id="acme")))
    other = tenant(verified(caller(SUBJECT, tenant_id="globex")))

    # Assert
    assert alice == bob
    assert alice != other
    assert alice != by_caller(verified(caller(SUBJECT)))
    assert alice is not None
    assert "acme" not in alice


def test_a_claim_needs_no_subject() -> None:
    """A client credentials token is metered by its client alone."""
    # Act
    bucket = by_claim("azp")(verified(caller(subject=None, azp="billing")))

    # Assert
    assert bucket is not None
    assert bucket.startswith("caller:")


def test_the_claim_name_is_part_of_the_bucket() -> None:
    """One value under two claims is two buckets."""
    # Arrange
    scope = verified(caller(azp="billing", client_id="billing"))

    # Act and Assert
    assert by_claim("azp")(scope) != by_claim("client_id")(scope)


def test_a_number_and_its_text_are_two_tenants() -> None:
    """A tenant `7` and a tenant `"7"` are typed apart."""
    # Arrange
    tenant = by_claim("tenant_id")

    # Act
    number = tenant(verified(caller(tenant_id=7)))
    text = tenant(verified(caller(tenant_id="7")))

    # Assert
    assert number is not None
    assert text is not None
    assert number != text


@pytest.mark.parametrize(
    "value",
    [None, "", True, False, 1.5, ["acme"], {"id": "acme"}],
    ids=["missing", "empty", "true", "false", "float", "list", "object"],
)
def test_a_claim_that_names_nobody_falls_back_to_the_caller(
    value: object, caplog: pytest.LogCaptureFixture
) -> None:
    """The issuer and the subject meter it, which no address can spread."""
    # Arrange
    caplog.set_level(logging.WARNING, logger=LOGGER)
    tenant = by_claim("tenant_id")
    claims: dict[str, Any] = {} if value is None else {"tenant_id": value}
    scope = verified(caller(**claims))

    # Act
    first = tenant(scope)
    second = tenant(scope)

    # Assert
    assert first == by_caller(verified(caller()))
    assert second == first
    said = records_of(caplog, LOGGER)
    assert len(said) == 1
    assert "'tenant_id'" in said[0].getMessage()
    assert SUBJECT not in said[0].getMessage()


def test_a_caller_without_claims_falls_back_to_the_caller() -> None:
    """A `check=` that returned its own object keeps a caller's budget."""
    # Arrange
    user = SimpleNamespace(
        is_authenticated=True, subject=SUBJECT, issuer=ISSUER
    )

    # Act
    bucket = by_claim("tenant_id")(verified(user))

    # Assert
    assert bucket == by_caller(verified(caller()))


def test_a_claim_and_a_subject_both_missing_name_no_bucket(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It is metered by its address, each reason said once."""
    # Arrange
    caplog.set_level(logging.WARNING, logger=LOGGER)
    tenant = by_claim("tenant_id")
    scope = verified(caller(subject=None))

    # Act
    first = tenant(scope)
    second = tenant(scope)

    # Assert
    assert first is None
    assert second is None
    messages = [record.getMessage() for record in records_of(caplog, LOGGER)]
    assert len(messages) == 2  # noqa: PLR2004
    assert "without 'tenant_id'" in messages[0]
    assert "no subject" in messages[1]


@pytest.mark.parametrize(
    "name", ["", "sub", "iss", "jti", "iat", "exp", "nbf", "auth_time"]
)
def test_a_claim_that_cannot_name_a_caller_is_refused(name: str) -> None:
    """The subject has `by_caller`, and a rotating claim dodges the limit."""
    # Act and Assert
    with pytest.raises(ValueError, match="by_claim"):
        by_claim(name)


def test_a_claim_name_that_is_not_a_string_is_refused() -> None:
    """The name of a claim is a string."""
    # Act and Assert
    with pytest.raises(TypeError, match="name of a claim"):
        by_claim(7)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


def test_a_key_is_written_as_in_code() -> None:
    """An error names the key the way the app wrote it."""
    # Act and Assert
    assert repr(by_claim("tenant_id")) == "by_claim('tenant_id')"


# --- Falling back to the address ---


def test_a_request_without_a_caller_is_metered_by_its_address() -> None:
    """The component's address, resolved through `trusted=`."""
    # Arrange
    scope: Scope = {"type": "http", "client": ADDRESS}

    # Act
    bucket = bucket_of(scope, key=by_caller, trusted=TrustedProxies(PROXIES))

    # Assert
    assert bucket.key == ADDRESS[0]


def test_a_key_of_your_own_still_leaves_a_request_unmetered() -> None:
    """`None` keeps its meaning, and `trusted=` is still ignored beside it."""
    # Arrange
    scope: Scope = {"type": "http", "client": ADDRESS}

    # Act
    bucket = bucket_of(
        scope, key=lambda _scope: None, trusted=TrustedProxies(PROXIES)
    )

    # Assert
    assert bucket.key is None


@pytest.mark.parametrize(
    "key", [by_caller, by_claim("tenant_id")], ids=["caller", "claim"]
)
def test_a_caller_key_without_trusted_is_refused(
    key: Callable[[Scope], str | None],
) -> None:
    """The fallback needs an address, on the component and the middleware."""
    # Act and Assert
    with pytest.raises(TypeError, match=r"needs trusted="):
        RateLimitedRequests(limiter(), key=key)
    with pytest.raises(TypeError, match=r"needs trusted="):
        RateLimitedRequests.from_config(
            RateLimitedRequests(
                limiter(), key=key, trusted=TrustedProxies(PROXIES)
            )._config,
            limiter(),
            key=key,
        )
    with pytest.raises(TypeError, match=r"needs trusted="):
        RateLimitedRequestsMiddleware(_ok, limiters=[limiter()], key=key)


def test_a_route_keeps_trusted_optional() -> None:
    """It reads the address a middleware already resolved."""
    # Act and Assert
    assert (
        RateLimited(limiter(), key=by_caller, trusted=TrustedProxies(PROXIES))
        is not None
    )


async def _ok(scope: Scope, receive: Any, send: Any) -> None:  # noqa: ANN401
    """Answer `200` with an empty body."""
    await JSONResponse({})(scope, receive, send)


async def test_a_request_with_no_address_either_is_said_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It is let through, and the reason logged once."""
    # Arrange
    caplog.set_level(logging.WARNING, logger=LOGGER)
    app = RateLimitedRequestsMiddleware(
        _ok,
        limiters=[limiter()],
        key=by_caller,
        trusted=TrustedProxies(PROXIES),
    )
    transport = httpx.ASGITransport(app=app, client=None)  # ty: ignore[invalid-argument-type]

    # Act
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        statuses = [
            (await client.get("/")).status_code for _ in range(LIMIT + 1)
        ]

    # Assert
    assert statuses == [HTTP_200_OK] * (LIMIT + 1)
    said = [
        record
        for record in records_of(caplog, LOGGER)
        if "found no caller" in record.getMessage()
    ]
    assert len(said) == 1


def test_a_route_with_no_address_either_is_said_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A route metering by the caller logs once when nobody can be metered."""
    # Arrange
    caplog.set_level(logging.WARNING)
    app = FastAPI()

    @app.get(
        "/search",
        dependencies=[
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            )
        ],
    )
    async def search() -> dict[str, int]:
        return {}

    client = TestClient(app, client=("testclient", 50000))

    # Act
    statuses = [client.get("/search").status_code for _ in range(LIMIT + 1)]

    # Assert
    assert statuses == [HTTP_200_OK] * (LIMIT + 1)
    said = [
        record
        for record in records_of(caplog, "grelmicro.integrations.fastapi")
        if "found no caller" in record.getMessage()
    ]
    assert len(said) == 1


# --- Refused at install ---


def _no_authentication(key: Callable[[Scope], str | None]) -> Grelmicro:
    """Return an app registering a rate limit keyed by `key` and no authentication."""
    return Grelmicro(
        uses=[
            ErrorResponses(),
            RateLimitedRequests(
                limiter(), key=key, trusted=TrustedProxies(PROXIES)
            ),
        ]
    )


@pytest.mark.parametrize(
    "build",
    [FastAPI, Starlette, lambda: Litestar([])],
    ids=["fastapi", "starlette", "litestar"],
)
@pytest.mark.parametrize(
    "key", [by_caller, by_claim("azp")], ids=["caller", "claim"]
)
def test_a_caller_key_without_authentication_is_refused(
    build: Callable[[], Any], key: Callable[[Scope], str | None]
) -> None:
    """No caller would ever be verified."""
    # Arrange
    micro = _no_authentication(key)

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"RateLimitedRequests meters with"):
        micro.install(build())


def test_a_named_component_is_named_in_the_refusal() -> None:
    """The second set of rules says which one it is."""
    # Arrange
    micro = Grelmicro(
        uses=[
            RateLimitedRequests(
                limiter(),
                key=by_caller,
                trusted=TrustedProxies(PROXIES),
                name="search",
            ),
        ]
    )

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"name='search'"):
        micro.install(FastAPI())


def test_a_key_of_your_own_without_authentication_is_installed() -> None:
    """Only the ready keys need a verified caller."""
    # Arrange
    micro = _no_authentication(lambda _scope: "tenant")

    # Act and Assert
    micro.install(FastAPI())


@pytest.mark.parametrize(
    "build", [FastAPI, Starlette], ids=["fastapi", "starlette"]
)
def test_a_middleware_the_app_added_is_refused(build: type[Starlette]) -> None:
    """Install already reads the `RateLimitedRequestsMiddleware` the app added."""
    # Arrange
    app = build()
    app.add_middleware(
        RateLimitedRequestsMiddleware,
        limiters=[limiter()],
        key=by_caller,
        trusted=TrustedProxies(PROXIES),
    )

    # Act and Assert
    with pytest.raises(
        RuntimeError, match=r"app's own RateLimitedRequestsMiddleware"
    ):
        Grelmicro(uses=[ErrorResponses()]).install(app)


def test_a_middleware_passed_to_litestar_is_refused() -> None:
    """The one passed to `Litestar(middleware=[...])` too."""
    # Arrange
    app = Litestar(
        [],
        middleware=[
            DefineMiddleware(
                RateLimitedRequestsMiddleware,  # ty: ignore[invalid-argument-type]
                limiters=[limiter()],
                key=by_caller,
                trusted=TrustedProxies(PROXIES),
            )
        ],
    )

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"Litestar\(middleware"):
        Grelmicro(uses=[ErrorResponses()]).install(app)


BY_CLIENT = RateLimited(
    limiter(), key=by_claim("azp"), trusted=TrustedProxies(PROXIES)
)
"""A route rate limit metering each client."""


def nested(_: Annotated[None, BY_CLIENT]) -> None:
    """Run the route rate limit beneath another dependency."""


def test_a_route_keyed_by_the_caller_is_refused() -> None:
    """The dependency tree of every route is read, all the way down."""
    # Arrange
    app = FastAPI()

    @app.get(
        "/search",
        dependencies=[
            RateLimited(limiter(), trusted=TrustedProxies(PROXIES)),
            Depends(nested),
        ],
    )
    async def search() -> dict[str, int]:
        return {}  # pragma: no cover

    # Act and Assert
    with pytest.raises(
        RuntimeError, match=r"RateLimited\(\) on /search meters with"
    ):
        Grelmicro(uses=[ErrorResponses()]).install(app)


def test_a_route_added_after_install_is_refused_at_startup() -> None:
    """The app's startup reads the routes again."""
    # Arrange
    app = FastAPI()
    Grelmicro(uses=[ErrorResponses()]).install(app)

    @app.get(
        "/search",
        dependencies=[
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            )
        ],
    )
    async def search() -> dict[str, int]:
        return {}  # pragma: no cover

    # Act and Assert
    with (
        pytest.raises(RuntimeError, match=r"RateLimited\(\) on /search"),
        TestClient(app),
    ):
        pass  # pragma: no cover


def test_a_route_keyed_by_the_caller_with_authentication_is_installed() -> None:
    """With `AuthenticatedRequests` registered, every key is served."""
    # Arrange
    app = FastAPI()

    @app.get(
        "/search",
        dependencies=[
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            )
        ],
    )
    async def search() -> dict[str, int]:
        return {}  # pragma: no cover

    # Act and Assert
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)


# --- Real apps ---


def _uses(
    key: Callable[[Scope], str | None] = by_caller,
    burst: RateLimiter | None = None,
) -> list[Any]:
    """Return the components of an app metering each caller."""
    return [
        ErrorResponses(),
        AuthenticatedRequests(verifier()),
        RateLimitedRequests(
            burst or limiter(), key=key, trusted=TrustedProxies(PROXIES)
        ),
    ]


def _fastapi(uses: list[Any]) -> FastAPI:
    """Return a FastAPI app registering `uses`."""
    app = FastAPI()

    @app.get("/orders")
    async def orders() -> list[str]:
        return []

    @app.get("/catalog", dependencies=[Anonymous()])
    async def catalog() -> list[str]:
        return []

    Grelmicro(uses=uses).install(app)
    return app


def _starlette(uses: list[Any]) -> Starlette:
    """Return a Starlette app registering `uses`."""

    async def orders(_request: Request) -> JSONResponse:
        return JSONResponse([])

    async def catalog(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app = Starlette(
        routes=[Route("/orders", orders), Route("/catalog", catalog)]
    )
    # Starlette declares a public path with `exclude=`.
    public = [
        AuthenticatedRequests(verifier(), exclude=("/catalog",))
        if isinstance(component, AuthenticatedRequests)
        else component
        for component in uses
    ]
    Grelmicro(uses=public).install(app)
    return app


def _litestar(uses: list[Any]) -> Litestar:
    """Return a Litestar app registering `uses`."""

    @get("/orders")
    async def orders() -> list[str]:
        return []

    @get("/catalog", opt=LitestarAnonymous())
    async def catalog() -> list[str]:
        return []

    app = Litestar([orders, catalog])
    Grelmicro(uses=uses).install(app)
    return app


APPS = pytest.mark.parametrize(
    "build",
    [_fastapi, _starlette, _litestar],
    ids=["fastapi", "starlette", "litestar"],
)


@APPS
async def test_two_callers_behind_one_address_get_two_budgets(
    build: Callable[[list[Any]], Any],
) -> None:
    """Behind a shared egress, each caller spends its own budget."""
    # Arrange
    app = build(_uses())
    alice, bob = bearer(token(SUBJECT)), bearer(token(OTHER_SUBJECT))

    # Act
    async with async_client(app) as client:
        first = [
            (await client.get("/orders", headers=alice)).status_code
            for _ in range(LIMIT + 1)
        ]
        second = [
            (await client.get("/orders", headers=bob)).status_code
            for _ in range(LIMIT + 1)
        ]

    # Assert
    spent = [HTTP_200_OK] * LIMIT + [HTTP_429_TOO_MANY_REQUESTS]
    assert first == spent
    assert second == spent


@APPS
async def test_a_forged_token_spends_nothing(
    build: Callable[[list[Any]], Any],
) -> None:
    """It never picks the budget of the caller its token claims."""
    # Arrange
    app = build(_uses())
    forged = bearer(token(SUBJECT, signer=FORGER))

    # Act
    async with async_client(app) as client:
        refused = [
            (await client.get("/orders", headers=forged)).status_code
            for _ in range(LIMIT + 1)
        ]
        served = [
            (
                await client.get("/orders", headers=bearer(token(SUBJECT)))
            ).status_code
            for _ in range(LIMIT)
        ]
        anonymous = (await client.get("/catalog")).status_code

    # Assert
    assert refused == [HTTP_401_UNAUTHORIZED] * (LIMIT + 1)
    assert served == [HTTP_200_OK] * LIMIT
    assert anonymous == HTTP_200_OK


@APPS
async def test_an_anonymous_route_meters_by_address(
    build: Callable[[list[Any]], Any],
) -> None:
    """A request without a token spends the budget of its address."""
    # Arrange
    app = build(_uses())

    # Act
    async with async_client(app) as client:
        anonymous = [
            (await client.get("/catalog")).status_code for _ in range(LIMIT + 1)
        ]

    # Assert
    assert anonymous == [HTTP_200_OK] * LIMIT + [HTTP_429_TOO_MANY_REQUESTS]


@pytest.mark.parametrize(
    "build", [_fastapi, _litestar], ids=["fastapi", "litestar"]
)
async def test_a_token_sent_to_an_anonymous_route_spends_its_own_budget(
    build: Callable[[list[Any]], Any],
) -> None:
    """The token is verified there, so its caller is metered, not the address."""
    # Arrange
    app = build(_uses())

    # Act
    async with async_client(app) as client:
        anonymous = [
            (await client.get("/catalog")).status_code for _ in range(LIMIT + 1)
        ]
        caller_there = (
            await client.get("/catalog", headers=bearer(token()))
        ).status_code

    # Assert
    assert anonymous[-1] == HTTP_429_TOO_MANY_REQUESTS
    assert caller_there == HTTP_200_OK


@APPS
async def test_the_subject_never_reaches_the_store_logs_or_answers(
    build: Callable[[list[Any]], Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Only the digest is stored, logged and answered."""
    # Arrange
    caplog.set_level(logging.DEBUG)
    backend = MemoryRateLimiterAdapter()
    burst = RateLimiter.sliding_window(
        "burst", limit=1, window=60, backend=backend
    )
    app = build(_uses(burst=burst))
    alice = bearer(token(SUBJECT))

    # Act
    async with async_client(app) as client:
        answers = [await client.get("/orders", headers=alice) for _ in range(2)]

    # Assert
    assert answers[-1].status_code == HTTP_429_TOO_MANY_REQUESTS
    stored = " ".join(str(key) for key in backend._gcra_state)
    assert "caller:" in stored
    assert SUBJECT not in stored
    for answer in answers:
        assert SUBJECT not in answer.text
        assert SUBJECT not in str(answer.headers)
    for record in caplog.records:
        assert SUBJECT not in record.getMessage()


async def test_a_route_meters_each_caller_too() -> None:
    """`RateLimited(key=by_caller)` gives each caller its own route budget."""
    # Arrange
    app = FastAPI()

    @app.get(
        "/search",
        dependencies=[
            RateLimited(
                limiter("search"),
                key=by_caller,
                trusted=TrustedProxies(PROXIES),
            )
        ],
    )
    async def search() -> list[str]:
        return []

    Grelmicro(uses=_uses()).install(app)

    # Act
    async with async_client(app) as client:
        alice = [
            (
                await client.get("/search", headers=bearer(token(SUBJECT)))
            ).status_code
            for _ in range(LIMIT + 1)
        ]
        bob = (
            await client.get("/search", headers=bearer(token(OTHER_SUBJECT)))
        ).status_code

    # Assert
    assert alice[-1] == HTTP_429_TOO_MANY_REQUESTS
    assert bob == HTTP_200_OK


async def test_a_tenant_shares_one_budget_across_its_callers() -> None:
    """`by_claim("tenant_id")` meters the tenant, whoever calls."""
    # Arrange
    app = _litestar(_uses(by_claim("tenant_id")))

    # Act
    async with async_client(app) as client:
        statuses = [
            (
                await client.get(
                    "/orders", headers=bearer(token(subject, tenant_id="acme"))
                )
            ).status_code
            for subject in (SUBJECT, OTHER_SUBJECT, "carol")
        ]
        other = (
            await client.get(
                "/orders", headers=bearer(token(SUBJECT, tenant_id="globex"))
            )
        ).status_code

    # Assert
    assert statuses == [HTTP_200_OK] * LIMIT + [HTTP_429_TOO_MANY_REQUESTS]
    assert other == HTTP_200_OK


@pytest.mark.parametrize(
    "build",
    [Starlette, lambda: Litestar([])],
    ids=["starlette", "litestar"],
)
def test_an_app_that_never_built_a_rate_limit_loads_none(
    build: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Install reads no rate limit, and imports none, when none was built."""
    # Arrange
    monkeypatch.delitem(sys.modules, "grelmicro.http._ratelimit")

    # Act
    Grelmicro(uses=[]).install(build())

    # Assert
    assert "grelmicro.http._ratelimit" not in sys.modules


# --- Only the caller authentication verified names a budget ---


PER_CALLER = ([HTTP_200_OK] * LIMIT + [HTTP_429_TOO_MANY_REQUESTS], HTTP_200_OK)
"""Alice spends her budget, and Bob behind the same address still has his."""

BY_ADDRESS = (
    [HTTP_200_OK] * LIMIT + [HTTP_429_TOO_MANY_REQUESTS],
    HTTP_429_TOO_MANY_REQUESTS,
)
"""Alice spends the budget of the address, and Bob finds it spent."""


async def alice_then_bob(
    app: Any,  # noqa: ANN401
    path: str = "/orders",
    headers: Callable[[int], dict[str, str]] = lambda _: {},
) -> tuple[list[int], int]:
    """Send three requests as Alice, then one as Bob, from one address."""
    async with async_client(app) as client:
        alice = [
            (
                await client.get(
                    path, headers={**bearer(token(SUBJECT)), **headers(index)}
                )
            ).status_code
            for index in range(LIMIT + 1)
        ]
        bob = (
            await client.get(path, headers=bearer(token(OTHER_SUBJECT)))
        ).status_code
    return alice, bob


class _Somebody:
    """A caller another authentication layer named from a header."""

    is_authenticated = True
    issuer = ISSUER

    def __init__(self, subject: str) -> None:
        """Name the caller `subject`."""
        self.subject = subject
        self.claims = {"sub": subject, "azp": subject}


def _rotating(index: int) -> dict[str, str]:
    """Return a header naming another caller on each request."""
    return {"x-user": f"user-{index}"}


class RewriteUser:
    """Pure ASGI middleware that names the caller from the `x-user` header."""

    def __init__(self, app: Any) -> None:  # noqa: ANN401
        """Wrap `app`."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:  # noqa: ANN401
        """Overwrite `scope["user"]` when the header is there."""
        for name, value in scope.get("headers", ()):
            if name == b"x-user":
                scope["user"] = _Somebody(value.decode())
        await self.app(scope, receive, send)


def test_a_rewritten_user_never_changes_the_bucket() -> None:
    """The bucket is read off the verified token, never off `scope["user"]`."""
    # Arrange
    scope = verified(caller(SUBJECT))
    before = by_caller(scope)

    # Act
    scope["user"] = caller(OTHER_SUBJECT)

    # Assert
    assert by_caller(scope) == before
    assert by_claim("azp")(scope) == before


async def test_a_rewritten_user_is_ignored_on_fastapi() -> None:
    """A dependency naming another caller before the route limit changes nothing."""
    # Arrange
    app = FastAPI()

    def rewrite(request: Request) -> None:
        header = request.headers.get("x-user")
        if header is not None:
            request.scope["user"] = _Somebody(header)

    @app.get(
        "/orders",
        dependencies=[
            Depends(rewrite),
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            ),
        ],
    )
    async def orders() -> list[str]:
        return []

    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)

    # Act
    alice, bob = await alice_then_bob(app, headers=_rotating)

    # Assert
    assert (alice, bob) == PER_CALLER


async def test_a_rewritten_user_is_ignored_on_starlette() -> None:
    """A middleware between authentication and the limiter changes nothing."""

    # Arrange
    async def orders(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app = Starlette(
        routes=[Route("/orders", orders)],
        middleware=[
            Middleware(AuthenticatedRequestsMiddleware, verifier=verifier()),
            Middleware(RewriteUser),
            Middleware(
                RateLimitedRequestsMiddleware,
                limiters=[limiter()],
                key=by_caller,
                trusted=TrustedProxies(PROXIES),
            ),
        ],
    )
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)

    # Act
    alice, bob = await alice_then_bob(app, headers=_rotating)

    # Assert
    assert (alice, bob) == PER_CALLER


@pytest.mark.filterwarnings(
    "ignore::grelmicro.errors.MiddlewarePlacementWarning"
)
async def test_a_rewritten_user_is_ignored_on_litestar() -> None:
    """A middleware the app runs before its limiter changes nothing."""
    # Arrange
    app = Litestar(
        [_litestar_orders()],
        middleware=[  # ty: ignore[invalid-argument-type]
            RewriteUser,
            _declared_limiter(),
        ],
    )
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)

    # Act
    alice, bob = await alice_then_bob(app, headers=_rotating)

    # Assert
    assert (alice, bob) == PER_CALLER


def _litestar_orders(**options: Any) -> Any:  # noqa: ANN401
    """Return a Litestar handler serving `/orders`."""

    @get("/orders", **options)
    async def orders() -> list[str]:
        return []

    return orders


def _declared_limiter(
    cls: type[Any] = RateLimitedRequestsMiddleware,
) -> DefineMiddleware:
    """Return a rate limit by caller declared for `Litestar(middleware=[...])`."""
    return DefineMiddleware(
        cls,
        limiters=[limiter()],
        key=by_caller,
        trusted=TrustedProxies(PROXIES),
    )


def _declared_authentication() -> DefineMiddleware:
    """Return authentication declared for `Litestar(middleware=[...])`."""
    return DefineMiddleware(
        AuthenticatedRequestsMiddleware,  # ty: ignore[invalid-argument-type]
        verifier=verifier(),
    )


class OwnRateLimit(RateLimitedRequestsMiddleware):
    """A rate limit middleware of the app's own making."""


# --- A limiter running before authentication is refused ---


@pytest.mark.parametrize(
    "build", [FastAPI, Starlette], ids=["fastapi", "starlette"]
)
@pytest.mark.parametrize(
    "cls",
    [RateLimitedRequestsMiddleware, OwnRateLimit],
    ids=["ours", "subclass"],
)
def test_a_middleware_the_app_added_runs_before_authentication(
    build: type[Starlette], cls: type[RateLimitedRequestsMiddleware]
) -> None:
    """The app's own middleware sits outside the registered authentication."""
    # Arrange
    app = build()
    app.add_middleware(
        cls,
        limiters=[limiter()],
        key=by_caller,
        trusted=TrustedProxies(PROXIES),
    )
    micro = Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    )

    # Act and Assert
    with pytest.raises(
        RuntimeError, match=r"app's own RateLimitedRequestsMiddleware"
    ):
        micro.install(app)


def test_a_middleware_added_after_install_is_refused_at_startup() -> None:
    """`add_middleware` puts it outside everything install placed."""
    # Arrange
    app = FastAPI()
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)
    app.add_middleware(
        RateLimitedRequestsMiddleware,
        limiters=[limiter()],
        key=by_caller,
        trusted=TrustedProxies(PROXIES),
    )

    # Act and Assert
    with (
        pytest.raises(
            RuntimeError, match=r"app's own RateLimitedRequestsMiddleware"
        ),
        TestClient(app),
    ):
        pass  # pragma: no cover


@pytest.mark.parametrize(
    "build", [FastAPI, Starlette], ids=["fastapi", "starlette"]
)
@pytest.mark.parametrize(
    "registered", [True, False], ids=["registered", "unregistered"]
)
async def test_authentication_the_app_added_before_its_limiter_meters_each_caller(
    build: type[Starlette],
    registered: bool,  # noqa: FBT001
) -> None:
    """The app placed both, authentication outside, so each caller is metered."""

    # Arrange
    async def orders(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app = build(
        routes=[Route("/orders", orders)],
        middleware=[
            Middleware(AuthenticatedRequestsMiddleware, verifier=verifier()),
            Middleware(
                RateLimitedRequestsMiddleware,
                limiters=[limiter()],
                key=by_caller,
                trusted=TrustedProxies(PROXIES),
            ),
        ],
    )
    uses: list[Any] = [ErrorResponses()]
    if registered:
        uses.append(AuthenticatedRequests(verifier()))
    Grelmicro(uses=uses).install(app)

    # Act
    alice, bob = await alice_then_bob(app)

    # Assert
    assert (alice, bob) == PER_CALLER


def test_a_mounted_app_metering_by_caller_without_authentication_is_refused() -> (
    None
):
    """A mounted app's own middleware is read too."""

    # Arrange
    async def orders(_request: Request) -> JSONResponse:
        return JSONResponse([])  # pragma: no cover

    mounted = Starlette(
        routes=[Route("/orders", orders)],
        middleware=[
            Middleware(
                RateLimitedRequestsMiddleware,
                limiters=[limiter()],
                key=by_caller,
                trusted=TrustedProxies(PROXIES),
            )
        ],
    )
    app = Starlette(routes=[Mount("/v1", mounted)])

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"meters with key=by_caller"):
        Grelmicro(uses=[ErrorResponses()]).install(app)


def test_a_mounted_fastapi_route_without_authentication_is_refused() -> None:
    """A mounted FastAPI app's routes are read too."""
    # Arrange
    mounted = FastAPI()

    @mounted.get(
        "/orders",
        dependencies=[
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            )
        ],
    )
    async def orders() -> list[str]:
        return []  # pragma: no cover

    app = FastAPI()
    app.mount("/v1", mounted)

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"RateLimited\(\) on /v1/orders"):
        Grelmicro(uses=[ErrorResponses()]).install(app)


@pytest.mark.parametrize("where", ["route", "router"])
def test_an_included_route_without_authentication_is_refused(
    where: str,
) -> None:
    """The routes of an included router are read, and its own dependencies."""
    # Arrange
    limit = RateLimited(
        limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
    )
    router = APIRouter(dependencies=[limit] if where == "router" else [])

    @router.get("/orders", dependencies=[limit] if where == "route" else [])
    async def orders() -> list[str]:
        return []  # pragma: no cover

    app = FastAPI()
    app.include_router(router, prefix="/v1")

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"RateLimited\(\) on /v1/orders"):
        Grelmicro(uses=[ErrorResponses()]).install(app)


def test_a_router_included_after_install_is_refused_at_startup() -> None:
    """The app's startup reads included routers again."""
    # Arrange
    router = APIRouter()

    @router.get(
        "/orders",
        dependencies=[
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            )
        ],
    )
    async def orders() -> list[str]:
        return []  # pragma: no cover

    app = FastAPI()
    Grelmicro(uses=[ErrorResponses()]).install(app)
    app.include_router(router, prefix="/v1")

    # Act and Assert
    with (
        pytest.raises(RuntimeError, match=r"RateLimited\(\) on /v1/orders"),
        TestClient(app),
    ):
        pass  # pragma: no cover


async def test_an_included_route_with_authentication_meters_each_caller() -> (
    None
):
    """With `AuthenticatedRequests`, an included route meters each caller."""
    # Arrange
    router = APIRouter()

    @router.get(
        "/orders",
        dependencies=[
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            )
        ],
    )
    async def orders() -> list[str]:
        return []

    app = FastAPI()
    app.include_router(router, prefix="/v1")
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)

    # Act
    alice, bob = await alice_then_bob(app, "/v1/orders")

    # Assert
    assert (alice, bob) == PER_CALLER


@pytest.mark.parametrize(
    "registered", [True, False], ids=["registered", "unregistered"]
)
def test_a_litestar_limiter_declared_before_authentication_is_refused(
    registered: bool,  # noqa: FBT001
) -> None:
    """Declared ahead of the authentication, it meters before any caller is verified."""
    # Arrange
    app = Litestar(
        [_litestar_orders()],
        middleware=[_declared_limiter(), _declared_authentication()],
    )
    uses: list[Any] = [ErrorResponses()]
    if registered:
        uses.append(AuthenticatedRequests(verifier()))

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"meters with key=by_caller"):
        Grelmicro(uses=uses).install(app)


def test_a_litestar_component_beside_authentication_the_app_declared_is_refused() -> (
    None
):
    """The app's authentication runs behind the router, after the component."""
    # Arrange
    app = Litestar(
        [_litestar_orders()], middleware=[_declared_authentication()]
    )
    micro = Grelmicro(uses=_uses())

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"RateLimitedRequests meters with"):
        micro.install(app)


@pytest.mark.parametrize("layer", ["controller", "handler"])
def test_a_litestar_layer_limiter_without_authentication_is_refused(
    layer: str,
) -> None:
    """Middleware a controller or a handler declares is read too.

    A router copies its middleware arguments, which a limiter cannot be.
    """
    # Arrange
    limit = _declared_limiter(OwnRateLimit)
    if layer == "controller":

        class Orders(Controller):
            path = "/v1"
            middleware = [limit]  # noqa: RUF012

            @get("/orders")
            async def orders(self) -> list[str]:
                return []  # pragma: no cover

        handlers: list[Any] = [Orders]
    else:
        handlers = [_litestar_orders(middleware=[limit])]
    app = Litestar(handlers)

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"meters with key=by_caller"):
        Grelmicro(uses=[ErrorResponses()]).install(app)


def test_a_litestar_handler_limiter_before_its_authentication_is_refused() -> (
    None
):
    """The app's limiter runs before authentication a handler declares."""
    # Arrange
    app = Litestar(
        [_litestar_orders(middleware=[_declared_authentication()])],
        middleware=[_declared_limiter()],
    )

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"meters with key=by_caller"):
        Grelmicro(uses=[ErrorResponses()]).install(app)


async def test_a_litestar_limiter_declared_after_authentication_meters_each_caller() -> (
    None
):
    """Declared behind the app's own authentication, it meters each caller."""
    # Arrange
    app = Litestar(
        [_litestar_orders()],
        middleware=[_declared_authentication(), _declared_limiter()],
    )
    Grelmicro(uses=[ErrorResponses()]).install(app)

    # Act
    alice, bob = await alice_then_bob(app)

    # Assert
    assert (alice, bob) == PER_CALLER


async def test_a_litestar_handler_limiter_behind_authentication_meters_each_caller() -> (
    None
):
    """A handler's own limiter runs once the registered authentication passed it on."""
    # Arrange
    app = Litestar([_litestar_orders(middleware=[_declared_limiter()])])
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)

    # Act
    alice, bob = await alice_then_bob(app)

    # Assert
    assert (alice, bob) == PER_CALLER


@pytest.mark.parametrize("name", ["sid", "nonce", "at_hash", "c_hash", "uti"])
def test_a_claim_that_changes_per_session_or_token_is_refused(
    name: str,
) -> None:
    """Each of these is minted anew, so a caller could rotate it."""
    # Act and Assert
    with pytest.raises(ValueError, match="changes with every token"):
        by_claim(name)


def test_a_litestar_handler_registered_after_install_is_refused_at_startup() -> (
    None
):
    """The app's startup reads the handlers again."""
    # Arrange
    app = Litestar([])
    Grelmicro(uses=[ErrorResponses()]).install(app)
    app.register(_litestar_orders(middleware=[_declared_limiter()]))

    # Act
    with pytest.raises(BaseExceptionGroup) as raised, LitestarTestClient(app):
        pass  # pragma: no cover

    # Assert
    assert raised.group_contains(
        RuntimeError, match=r"Litestar runs for /orders"
    )


def _passing(app: Any) -> Any:  # noqa: ANN401
    """Return `app` as it is, a middleware that is a function."""
    return app


@pytest.mark.filterwarnings(
    "ignore::grelmicro.errors.MiddlewarePlacementWarning"
)
async def test_a_middleware_that_is_a_function_is_passed_over() -> None:
    """Only middleware classes are read, on every framework."""
    # Arrange
    starlette = _starlette(_uses())
    starlette.user_middleware.insert(0, Middleware(_passing))
    litestar = Litestar([_litestar_orders()], middleware=[_passing])
    Grelmicro(uses=_uses()).install(litestar)

    # Act
    alice, bob = await alice_then_bob(litestar)

    # Assert
    assert (alice, bob) == PER_CALLER
    with TestClient(starlette):
        pass


def test_an_app_mounted_inside_itself_is_read_once() -> None:
    """A router met again on its own path is not walked twice."""
    # Arrange
    app = Starlette()
    app.router.routes.append(Mount("/again", app))

    # Act and Assert
    _no_authentication(lambda _scope: "tenant").install(app)


def test_a_router_included_in_an_included_router_is_read() -> None:
    """An include within an include is read all the way down."""
    # Arrange
    inner = APIRouter()

    @inner.get(
        "/orders",
        dependencies=[
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            )
        ],
    )
    async def orders() -> list[str]:
        return []  # pragma: no cover

    outer = APIRouter()
    outer.include_router(inner, prefix="/inner")
    app = FastAPI()
    app.include_router(outer, prefix="/v1")

    # Act and Assert
    with pytest.raises(
        RuntimeError, match=r"RateLimited\(\) on /v1/inner/orders"
    ):
        Grelmicro(uses=[ErrorResponses()]).install(app)


async def _asgi_app(scope: Scope, receive: Any, send: Any) -> None:  # noqa: ANN401
    """Stand in for an app no walk enters."""
    await _ok(scope, receive, send)  # pragma: no cover


def test_mounts_and_plain_routes_carry_no_route_limit() -> None:
    """A router mount, an app mount and a plain route of an include are read."""

    # Arrange
    async def plain(_request: Request) -> JSONResponse:
        return JSONResponse([])  # pragma: no cover

    router = APIRouter()
    router.add_route("/plain", plain)
    app = FastAPI()
    app.include_router(router, prefix="/v1")
    app.router.routes.extend(
        [
            Mount("/routes", routes=[Route("/plain", plain)]),
            Mount("/asgi", app=_asgi_app),
        ]
    )

    # Act and Assert
    _no_authentication(lambda _scope: "tenant").install(app)


# --- Every working layout starts, and meters each caller ---


def _layout_registered_litestar() -> Litestar:
    """Return a Litestar app registering both components."""
    return _litestar(_uses())


def _layout_handler_litestar() -> Litestar:
    """Return a Litestar app whose handler declares the limiter."""
    app = Litestar([_litestar_orders(middleware=[_declared_limiter()])])
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)
    return app


def _layout_app_litestar() -> Litestar:
    """Return a Litestar app declaring the limiter in its own middleware."""
    app = Litestar([_litestar_orders()], middleware=[_declared_limiter()])
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)
    return app


def _layout_registered_starlette() -> Starlette:
    """Return a Starlette app registering both components."""
    return _starlette(_uses())


def _layout_own_starlette() -> Starlette:
    """Return a Starlette app adding authentication, then the limiter."""

    async def orders(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app = Starlette(
        routes=[Route("/orders", orders)],
        middleware=[
            Middleware(AuthenticatedRequestsMiddleware, verifier=verifier()),
            Middleware(
                RateLimitedRequestsMiddleware,
                limiters=[limiter()],
                key=by_caller,
                trusted=TrustedProxies(PROXIES),
            ),
        ],
    )
    Grelmicro(uses=[ErrorResponses()]).install(app)
    return app


def _layout_registered_fastapi() -> FastAPI:
    """Return a FastAPI app registering both components."""
    return _fastapi(_uses())


def _layout_route_fastapi() -> FastAPI:
    """Return a FastAPI app whose included route meters each caller."""
    router = APIRouter()

    @router.get(
        "/orders",
        dependencies=[
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            )
        ],
    )
    async def orders() -> list[str]:
        return []

    app = FastAPI()
    app.include_router(router)
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)
    return app


@pytest.mark.parametrize(
    "build",
    [
        _layout_registered_litestar,
        _layout_handler_litestar,
        _layout_app_litestar,
        _layout_registered_starlette,
        _layout_own_starlette,
        _layout_registered_fastapi,
        _layout_route_fastapi,
    ],
    ids=[
        "litestar registered",
        "litestar handler middleware",
        "litestar app middleware",
        "starlette registered",
        "starlette app middleware",
        "fastapi registered",
        "fastapi included route",
    ],
)
@pytest.mark.filterwarnings(
    "ignore::grelmicro.errors.MiddlewarePlacementWarning"
)
async def test_a_working_layout_starts_and_meters_each_caller(
    build: Callable[[], Any],
) -> None:
    """Install accepts it, the app's startup accepts it, and each caller has a budget."""
    # Arrange
    app = build()

    # Act
    alice, bob = await alice_then_bob(app)

    # Assert
    assert (alice, bob) == PER_CALLER


# --- What the install cannot see is said when it runs ---


def test_a_mount_middleware_metering_by_caller_without_authentication_is_refused() -> (
    None
):
    """Middleware a mount declares is read too."""

    # Arrange
    async def orders(_request: Request) -> JSONResponse:
        return JSONResponse([])  # pragma: no cover

    app = Starlette(
        routes=[
            Mount(
                "/v1",
                routes=[Route("/orders", orders)],
                middleware=[
                    Middleware(
                        RateLimitedRequestsMiddleware,
                        limiters=[limiter()],
                        key=by_caller,
                        trusted=TrustedProxies(PROXIES),
                    )
                ],
            )
        ]
    )

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"mounted at /v1 meters with"):
        Grelmicro(uses=[ErrorResponses()]).install(app)


def test_an_app_mounted_behind_a_wrapper_is_read() -> None:
    """A mounted app wrapped in a middleware is reached through it."""
    # Arrange
    mounted = FastAPI()

    @mounted.get(
        "/orders",
        dependencies=[
            RateLimited(
                limiter(), key=by_caller, trusted=TrustedProxies(PROXIES)
            )
        ],
    )
    async def orders() -> list[str]:
        return []  # pragma: no cover

    app = Starlette(routes=[Mount("/v1", app=GZipMiddleware(mounted))])

    # Act and Assert
    with pytest.raises(RuntimeError, match=r"RateLimited\(\) on /v1/orders"):
        Grelmicro(uses=[ErrorResponses()]).install(app)


async def test_a_mount_middleware_behind_authentication_meters_each_caller() -> (
    None
):
    """A mount's own limiter runs once the registered authentication passed it on."""

    # Arrange
    async def orders(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app = Starlette(
        routes=[
            Mount(
                "/v1",
                routes=[Route("/orders", orders)],
                middleware=[
                    Middleware(
                        RateLimitedRequestsMiddleware,
                        limiters=[limiter()],
                        key=by_caller,
                        trusted=TrustedProxies(PROXIES),
                    )
                ],
            )
        ]
    )
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)

    # Act
    alice, bob = await alice_then_bob(app, "/v1/orders")

    # Assert
    assert (alice, bob) == PER_CALLER


def _outside_said(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the records saying a limiter runs outside authentication."""
    return [
        record
        for record in records_of(caplog, LOGGER)
        if "outside AuthenticatedRequests" in record.getMessage()
    ]


async def test_a_limiter_wrapped_around_the_app_says_it_runs_outside(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Wrapped by hand around an installed app, it meters by address, said once."""
    # Arrange
    caplog.set_level(logging.WARNING, logger=LOGGER)
    app = RateLimitedRequestsMiddleware(
        _starlette(_uses()),
        limiters=[limiter()],
        key=by_caller,
        trusted=TrustedProxies(PROXIES),
    )

    # Act
    alice, bob = await alice_then_bob(app)

    # Assert
    assert (alice, bob) == BY_ADDRESS
    said = _outside_said(caplog)
    assert len(said) == 1
    assert said[0].levelno == logging.ERROR
    assert SUBJECT not in said[0].getMessage()


class FixedKey(RateLimitedRequestsMiddleware):
    """A rate limit that sets its own key, which no install can read."""

    def __init__(self, app: Any) -> None:  # noqa: ANN401
        """Meter each caller of `app`."""
        super().__init__(
            app,
            limiters=[FIXED_LIMITER],
            key=by_caller,
            trusted=TrustedProxies(PROXIES),
        )


FIXED_LIMITER = limiter()
"""The limiter `FixedKey` spends."""


async def test_a_subclass_setting_its_own_key_says_it_runs_outside(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Install cannot read its key, so the first request says it once."""
    # Arrange
    caplog.set_level(logging.WARNING, logger=LOGGER)

    async def orders(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app = Starlette(
        routes=[Route("/orders", orders)], middleware=[Middleware(FixedKey)]
    )
    Grelmicro(uses=[ErrorResponses()]).install(app)

    # Act
    alice, bob = await alice_then_bob(app)

    # Assert
    assert (alice, bob) == BY_ADDRESS
    assert len(_outside_said(caplog)) == 1


async def test_a_route_limit_outside_authentication_says_so_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A route limit on an app never installed says it once, and still meters."""
    # Arrange
    caplog.set_level(logging.WARNING)
    app = FastAPI()

    @app.get(
        "/orders",
        dependencies=[
            RateLimited(
                limiter(limit=10),
                key=by_caller,
                trusted=TrustedProxies(PROXIES),
            )
        ],
    )
    async def orders() -> list[str]:
        return []

    # Act
    async with async_client(app) as client:
        statuses = [
            (await client.get("/orders", headers=bearer(token()))).status_code
            for _ in range(2)
        ]

    # Assert
    assert statuses == [HTTP_200_OK, HTTP_200_OK]
    said = [
        record
        for record in records_of(caplog, "grelmicro.integrations.fastapi")
        if "outside AuthenticatedRequests" in record.getMessage()
    ]
    assert len(said) == 1


@APPS
async def test_a_limiter_behind_authentication_says_nothing(
    build: Callable[[list[Any]], Any], caplog: pytest.LogCaptureFixture
) -> None:
    """A request authentication handled, verified or not, is never reported."""
    # Arrange
    caplog.set_level(logging.WARNING)
    app = build(_uses())

    # Act
    async with async_client(app) as client:
        await client.get("/orders", headers=bearer(token()))
        await client.get("/catalog")

    # Assert
    assert not [
        record
        for record in caplog.records
        if "outside AuthenticatedRequests" in record.getMessage()
    ]


async def test_a_mount_authenticating_before_its_limiter_meters_each_caller() -> (
    None
):
    """A mount whose own middleware authenticates first needs no registered one."""

    # Arrange
    async def orders(_request: Request) -> JSONResponse:
        return JSONResponse([])

    app = Starlette(
        routes=[
            Mount(
                "/v1",
                routes=[Route("/orders", orders)],
                middleware=[
                    Middleware(
                        AuthenticatedRequestsMiddleware, verifier=verifier()
                    ),
                    Middleware(
                        RateLimitedRequestsMiddleware,
                        limiters=[limiter()],
                        key=by_caller,
                        trusted=TrustedProxies(PROXIES),
                    ),
                ],
            )
        ]
    )
    Grelmicro(uses=[ErrorResponses()]).install(app)

    # Act
    alice, bob = await alice_then_bob(app, "/v1/orders")

    # Assert
    assert (alice, bob) == PER_CALLER


class _Loop:
    """A wrapper that names itself as the app it wraps."""

    def __init__(self) -> None:
        """Wrap itself."""
        self.app = self

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:  # noqa: ANN401
        """Answer nothing."""  # pragma: no cover


def test_a_wrapper_wrapping_itself_is_read_a_bounded_number_of_times() -> None:
    """Install stops looking through layers that never end."""
    # Arrange
    app = Starlette(routes=[Mount("/loop", app=_Loop())])

    # Act and Assert
    _no_authentication(lambda _scope: "tenant").install(app)


# --- A log names the route, never what the client wrote ---


SECRET_PATH = "/jobs/reset-tok-9f8e7d%1B%5B31m"
"""A path carrying a token-like segment and a terminal escape."""


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    """Return every message the route rate limit logged."""
    return "\n".join(
        record.getMessage()
        for record in records_of(caplog, "grelmicro.integrations.fastapi")
    )


@pytest.mark.parametrize("installed", [True, False], ids=["installed", "bare"])
def test_a_route_with_no_caller_logs_its_template(
    installed: bool,  # noqa: FBT001
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The template, or the method when none is known, and never the path."""
    # Arrange
    caplog.set_level(logging.WARNING)
    app = FastAPI()

    @app.get(
        "/jobs/{job}",
        dependencies=[RateLimited(limiter(), trusted=TrustedProxies(PROXIES))],
    )
    async def job(job: str) -> str:
        return job

    if installed:
        Grelmicro(uses=[ErrorResponses()]).install(app)

    # Act
    with TestClient(app, client=("testclient", 50000)) as client:
        client.get(SECRET_PATH)

    # Assert
    logged = _logged(caplog)
    assert ("/jobs/{job}" if installed else "a GET route") in logged
    assert "reset-tok" not in logged
    assert "\x1b" not in logged
    assert "%1B" not in logged


def test_a_route_outside_authentication_logs_no_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The safety net names the method of a route it cannot template."""
    # Arrange
    caplog.set_level(logging.WARNING)
    app = FastAPI()

    @app.get(
        "/jobs/{job}",
        dependencies=[
            RateLimited(
                limiter(limit=10),
                key=by_caller,
                trusted=TrustedProxies(PROXIES),
            )
        ],
    )
    async def job(job: str) -> str:
        return job

    # Act
    with TestClient(app, client=ADDRESS) as client:
        client.get(SECRET_PATH)

    # Assert
    logged = _logged(caplog)
    assert "RateLimited() on a GET route meters with key=by_caller" in logged
    assert "reset-tok" not in logged
    assert "\x1b" not in logged
    assert "%1B" not in logged
