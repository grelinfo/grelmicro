"""Tests for FastAPI Health Check Router."""

import importlib
import sys
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI, HTTPException, Security
from fastapi import Request as _Request
from fastapi.params import Depends as _DependsParam
from fastapi.security import SecurityScopes
from fastapi.testclient import TestClient
from starlette.status import (
    HTTP_200_OK,
    HTTP_401_UNAUTHORIZED,
    HTTP_503_SERVICE_UNAVAILABLE,
)

from grelmicro.errors import DependencyNotFoundError
from grelmicro.health._checks import HealthChecks
from grelmicro.integrations.fastapi import health_router
from tests.health.conftest import healthy, healthy_with_details, unhealthy

pytestmark = [pytest.mark.timeout(10)]


@pytest.fixture
def health() -> HealthChecks:
    """Health checks component with caching disabled."""
    return HealthChecks(cache_ttl=0)


@pytest.fixture
def app(health: HealthChecks) -> FastAPI:
    """FastAPI app with health router bound to the test component."""
    application = FastAPI()
    application.include_router(health_router(component=health))
    return application


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Test client for the FastAPI app."""
    with TestClient(app) as client:
        yield client


# ---------- /livez ----------


def test_livez_returns_empty_200(client: TestClient) -> None:
    """Livez returns 200 with an empty body."""
    response = client.get("/livez")

    assert response.status_code == HTTP_200_OK
    assert response.content == b""
    assert response.headers["cache-control"] == "no-store"


def test_livez_head_method(client: TestClient) -> None:
    """Livez accepts HEAD."""
    response = client.head("/livez")

    assert response.status_code == HTTP_200_OK
    assert response.headers["cache-control"] == "no-store"


def test_livez_never_runs_checkers() -> None:
    """A failing registered checker does not affect /livez."""
    health = HealthChecks(cache_ttl=0)
    health.add("db", unhealthy())
    app = FastAPI()
    app.include_router(health_router(component=health))
    client = TestClient(app)

    response = client.get("/livez")

    assert response.status_code == HTTP_200_OK
    assert response.content == b""


# ---------- /readyz ----------


@pytest.mark.usefixtures("health")
def test_readyz_ok_when_no_checkers(client: TestClient) -> None:
    """Readyz returns 200 with empty body when no checkers."""
    response = client.get("/readyz")

    assert response.status_code == HTTP_200_OK
    assert response.content == b""
    assert response.headers["cache-control"] == "no-store"


def test_readyz_ok_with_healthy_critical(
    health: HealthChecks, client: TestClient
) -> None:
    """Readyz returns 200 when critical checkers pass."""
    health.add("db", healthy())

    response = client.get("/readyz")

    assert response.status_code == HTTP_200_OK
    assert response.content == b""


def test_readyz_503_on_critical_failure(
    health: HealthChecks, client: TestClient
) -> None:
    """Readyz returns 503 when any critical check fails."""
    health.add("db", unhealthy())

    response = client.get("/readyz")

    assert response.status_code == HTTP_503_SERVICE_UNAVAILABLE
    assert response.content == b""


def test_readyz_ignores_non_critical(
    health: HealthChecks, client: TestClient
) -> None:
    """Readyz skips non-critical checkers entirely."""
    health.add("db", healthy())
    health.add("analytics", unhealthy(), critical=False)

    response = client.get("/readyz")

    assert response.status_code == HTTP_200_OK


def test_readyz_exclude_critical_checker(
    health: HealthChecks, client: TestClient
) -> None:
    """Excluding the failing critical checker makes /readyz pass."""
    health.add("db", unhealthy())
    health.add("cache", healthy())

    response = client.get("/readyz?exclude=db")

    assert response.status_code == HTTP_200_OK


def test_readyz_exclude_multiple_comma_separated(
    health: HealthChecks, client: TestClient
) -> None:
    """The ?exclude param accepts a comma-separated list."""
    health.add("db", unhealthy())
    health.add("cache", unhealthy())

    response = client.get("/readyz?exclude=db,cache")

    assert response.status_code == HTTP_200_OK


def test_readyz_head_method(health: HealthChecks, client: TestClient) -> None:
    """Readyz accepts HEAD."""
    health.add("db", unhealthy())

    response = client.head("/readyz")

    assert response.status_code == HTTP_503_SERVICE_UNAVAILABLE


# ---------- /healthz ----------


@pytest.mark.usefixtures("health")
def test_healthz_empty_ok(client: TestClient) -> None:
    """Healthz with no checkers is ok with empty checks dict."""
    response = client.get("/healthz")

    assert response.status_code == HTTP_200_OK
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"status": "ok", "checks": {}}


def test_healthz_includes_all_checkers(
    health: HealthChecks, client: TestClient
) -> None:
    """Healthz includes critical and non-critical in the checks dict."""
    health.add("db", healthy())
    health.add("analytics", unhealthy(), critical=False)

    response = client.get("/healthz")

    assert response.status_code == HTTP_200_OK
    data = response.json()
    # non-critical failure does NOT flip the aggregate
    assert data["status"] == "ok"
    assert set(data["checks"]) == {"db", "analytics"}
    assert data["checks"]["db"]["status"] == "ok"
    assert data["checks"]["analytics"]["status"] == "error"
    assert data["checks"]["analytics"]["critical"] is False


def test_healthz_503_on_critical_failure(
    health: HealthChecks, client: TestClient
) -> None:
    """Healthz returns 503 when any critical check fails."""
    health.add("db", unhealthy())

    response = client.get("/healthz")

    assert response.status_code == HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["status"] == "error"


def test_healthz_omits_error_on_passing_check(
    health: HealthChecks, client: TestClient
) -> None:
    """A passing check reports status and critical alone, with no null error."""
    health.add("db", healthy())

    response = client.get("/healthz")

    assert response.json()["checks"]["db"] == {"status": "ok", "critical": True}


def test_healthz_keeps_error_on_failing_check(
    health: HealthChecks, client: TestClient
) -> None:
    """A failing check still carries its error string."""
    health.add("db", unhealthy())

    response = client.get("/healthz")

    assert response.json()["checks"]["db"]["error"]


def test_healthz_omits_details_when_check_returned_none() -> None:
    """A check with no details omits the field even when details are shown."""
    health = HealthChecks(cache_ttl=0)
    health.add("db", healthy())
    app = FastAPI()
    app.include_router(health_router(component=health, show_details=True))
    client = TestClient(app)

    response = client.get("/healthz")

    assert response.json()["checks"]["db"] == {"status": "ok", "critical": True}


def test_healthz_schema_types_optional_fields_as_absent() -> None:
    """OpenAPI types the omitted fields as plain values, never as null."""
    app = FastAPI()
    app.include_router(
        health_router(component=HealthChecks(), include_in_schema=True)
    )

    schema = app.openapi()["components"]["schemas"]["CheckResultResponse"]

    assert schema["properties"]["error"] == {"type": "string", "title": "Error"}
    assert "null" not in str(schema["properties"]["details"])
    assert "error" not in schema["required"]
    assert "details" not in schema["required"]


def test_healthz_details_hidden_by_default(
    health: HealthChecks, client: TestClient
) -> None:
    """Details are stripped from /healthz by default."""
    health.add("redis", healthy_with_details({"latency_ms": 1.5}))

    response = client.get("/healthz")

    assert "details" not in response.json()["checks"]["redis"]


def test_healthz_details_true_always_shown() -> None:
    """show_details=True always includes details."""
    health = HealthChecks(cache_ttl=0)

    health.add("redis", healthy_with_details({"latency_ms": 1.5}))
    app = FastAPI()
    app.include_router(health_router(component=health, show_details=True))
    client = TestClient(app)

    response = client.get("/healthz")

    assert response.json()["checks"]["redis"]["details"] == {"latency_ms": 1.5}


def test_healthz_details_dep_returns_false_strips() -> None:
    """A dep returning False strips details, endpoint returns 200."""
    health = HealthChecks(cache_ttl=0)

    health.add("redis", healthy_with_details({"latency_ms": 1.5}))

    def allow() -> bool:
        return False

    app = FastAPI()
    app.include_router(
        health_router(component=health, show_details=Depends(allow))
    )
    client = TestClient(app)

    response = client.get("/healthz")

    assert response.status_code == HTTP_200_OK
    assert "details" not in response.json()["checks"]["redis"]


def test_healthz_details_dep_returns_true_shows() -> None:
    """A dep returning True includes details."""
    health = HealthChecks(cache_ttl=0)

    health.add("redis", healthy_with_details({"latency_ms": 1.5}))

    def allow() -> bool:
        return True

    app = FastAPI()
    app.include_router(
        health_router(component=health, show_details=Depends(allow))
    )
    client = TestClient(app)

    response = client.get("/healthz")

    assert response.json()["checks"]["redis"]["details"] == {"latency_ms": 1.5}


@pytest.mark.parametrize(
    ("granted", "shown"),
    [((), False), (("health:details",), True)],
    ids=["missing-scope", "granted-scope"],
)
def test_healthz_details_security_dep_keeps_its_scopes(
    granted: tuple[str, ...], *, shown: bool
) -> None:
    """`Security(fn, scopes=...)` reaches `fn` with its scopes."""
    health = HealthChecks(cache_ttl=0)
    health.add("redis", healthy_with_details({"latency_ms": 1.5}))
    seen: list[list[str]] = []

    def has_scopes(security_scopes: SecurityScopes) -> bool:
        seen.append(security_scopes.scopes)
        return set(security_scopes.scopes) <= set(granted)

    app = FastAPI()
    app.include_router(
        health_router(
            component=health,
            show_details=Security(has_scopes, scopes=["health:details"]),
        )
    )
    client = TestClient(app)

    response = client.get("/healthz")

    assert seen == [["health:details"]]
    assert ("details" in response.json()["checks"]["redis"]) is shown


def test_healthz_details_async_dep_shows() -> None:
    """An async dep is awaited by FastAPI's DI."""
    health = HealthChecks(cache_ttl=0)

    health.add("redis", healthy_with_details({"latency_ms": 1.5}))

    async def allow_async() -> bool:
        return True

    app = FastAPI()
    app.include_router(
        health_router(component=health, show_details=Depends(allow_async))
    )
    client = TestClient(app)

    response = client.get("/healthz")

    assert response.json()["checks"]["redis"]["details"] == {"latency_ms": 1.5}


def test_healthz_details_dep_with_request() -> None:
    """A Request-annotated dep receives the request via FastAPI DI."""
    health = HealthChecks(cache_ttl=0)

    health.add("redis", healthy_with_details({"latency_ms": 1.5}))

    def allow_if_admin(request: _Request) -> bool:
        return request.headers.get("x-admin") == "yes"

    app = FastAPI()
    app.include_router(
        health_router(component=health, show_details=Depends(allow_if_admin))
    )
    client = TestClient(app)

    assert "details" not in client.get("/healthz").json()["checks"]["redis"]
    allowed = client.get("/healthz", headers={"x-admin": "yes"})
    assert allowed.json()["checks"]["redis"]["details"] == {"latency_ms": 1.5}


def test_healthz_details_dep_with_sub_dependency() -> None:
    """FastAPI sub-dependencies resolve through ``Depends`` chains."""
    health = HealthChecks(cache_ttl=0)

    health.add("redis", healthy_with_details({"latency_ms": 1.5}))

    def current_role(request: _Request) -> str:
        return request.headers.get("x-role", "guest")

    def is_admin(role: str = Depends(current_role)) -> bool:
        return role == "admin"

    app = FastAPI()
    app.include_router(
        health_router(component=health, show_details=Depends(is_admin))
    )
    client = TestClient(app)

    assert "details" not in client.get("/healthz").json()["checks"]["redis"]
    allowed = client.get("/healthz", headers={"x-role": "admin"})
    assert allowed.json()["checks"]["redis"]["details"] == {"latency_ms": 1.5}


def test_healthz_details_dep_http_exception_blocks_endpoint() -> None:
    """Raising HTTPException in the dep blocks the endpoint (documented)."""
    health = HealthChecks(cache_ttl=0)

    health.add("redis", healthy_with_details({"latency_ms": 1.5}))

    def deny() -> bool:
        raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)

    app = FastAPI()
    app.include_router(
        health_router(component=health, show_details=Depends(deny))
    )
    client = TestClient(app)

    response = client.get("/healthz")

    assert response.status_code == HTTP_401_UNAUTHORIZED


def test_healthz_details_dep_none_rejected() -> None:
    """``Depends(None)`` is rejected at router build time."""
    with pytest.raises(TypeError, match="Depends\\(None\\)"):
        health_router(show_details=_DependsParam(dependency=None))


def test_healthz_details_invalid_type_rejected() -> None:
    """An invalid ``show_details`` value is rejected at router build time."""
    with pytest.raises(TypeError, match="show_details"):
        health_router(show_details="yes")  # ty: ignore[invalid-argument-type]


def test_healthz_exclude_checker(
    health: HealthChecks, client: TestClient
) -> None:
    """?exclude removes the named checker from the response."""
    health.add("db", healthy())
    health.add("redis", unhealthy())

    response = client.get("/healthz?exclude=redis")

    data = response.json()
    assert set(data["checks"]) == {"db"}
    assert data["status"] == "ok"
    assert response.status_code == HTTP_200_OK


def test_healthz_dependencies_block_endpoint() -> None:
    """healthz_dependencies block the entire endpoint on failure."""
    HealthChecks(cache_ttl=0)

    def deny() -> None:
        raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)

    app = FastAPI()
    app.include_router(health_router(healthz_dependencies=[Depends(deny)]))
    client = TestClient(app)

    response = client.get("/healthz")

    assert response.status_code == HTTP_401_UNAUTHORIZED


def test_healthz_head_method(health: HealthChecks, client: TestClient) -> None:
    """Healthz accepts HEAD."""
    health.add("db", healthy())

    response = client.head("/healthz")

    assert response.status_code == HTTP_200_OK
    assert response.headers["cache-control"] == "no-store"


# ---------- OpenAPI + misc ----------


@pytest.mark.usefixtures("health")
def test_openapi_schema_hides_endpoints_by_default(
    client: TestClient,
) -> None:
    """The endpoints are served, and none of them is in the schema."""
    schema = client.get("/openapi.json").json()

    paths = schema["paths"]
    assert "/livez" not in paths
    assert "/readyz" not in paths
    assert "/healthz" not in paths
    assert client.get("/livez").status_code == HTTP_200_OK
    assert client.get("/healthz").status_code == HTTP_200_OK


def test_openapi_schema_includes_endpoints_when_asked(
    health: HealthChecks,
) -> None:
    """include_in_schema=True documents all three endpoints."""
    app = FastAPI()
    app.include_router(health_router(component=health, include_in_schema=True))
    client = TestClient(app)

    schema = client.get("/openapi.json").json()

    paths = schema["paths"]
    assert "/livez" in paths
    assert "/readyz" in paths
    assert "/healthz" in paths
    healthz_responses = paths["/healthz"]["get"]["responses"]
    assert "200" in healthz_responses
    assert "503" in healthz_responses


def test_openapi_documents_the_empty_probe_bodies(
    health: HealthChecks,
) -> None:
    """The probes send no body, so the schema documents no content."""
    app = FastAPI()
    app.include_router(health_router(component=health, include_in_schema=True))
    client = TestClient(app)

    paths = client.get("/openapi.json").json()["paths"]

    assert "content" not in paths["/livez"]["get"]["responses"]["200"]
    assert "content" not in paths["/readyz"]["get"]["responses"]["200"]
    assert paths["/healthz"]["get"]["responses"]["200"]["content"] == {
        "application/json": {
            "schema": {"$ref": "#/components/schemas/HealthzResponse"}
        }
    }


def test_health_router_raises_without_fastapi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """health_router raises DependencyNotFoundError without FastAPI."""
    package = importlib.import_module("grelmicro.integrations")
    # Restore the module every other test imported, on the package too.
    monkeypatch.setattr(
        package, "fastapi", sys.modules[health_router.__module__]
    )
    with patch.dict(sys.modules, {"fastapi": None, "fastapi.responses": None}):
        del sys.modules["grelmicro.integrations.fastapi"]
        module = importlib.import_module("grelmicro.integrations.fastapi")

        with pytest.raises(DependencyNotFoundError):
            module.health_router()


def test_router_prefix(health: HealthChecks) -> None:
    """The prefix kwarg mounts endpoints under a custom path."""
    app = FastAPI()
    app.include_router(health_router(component=health, prefix="/api/v1"))
    client = TestClient(app)

    assert client.get("/api/v1/livez").status_code == HTTP_200_OK
    assert client.get("/api/v1/readyz").status_code == HTTP_200_OK
    assert client.get("/api/v1/healthz").status_code == HTTP_200_OK


def test_unhealthy_produces_503_on_both_endpoints(
    health: HealthChecks, client: TestClient
) -> None:
    """Critical failure flips both /readyz and /healthz to 503."""
    health.add("db", unhealthy())

    assert client.get("/readyz").status_code == HTTP_503_SERVICE_UNAVAILABLE
    assert client.get("/healthz").status_code == HTTP_503_SERVICE_UNAVAILABLE
