"""The reference apps load no more of grelmicro than today.

Each app from `benchmarks/memory_benchmark.py` runs in a fresh interpreter, so
a module another test already loaded cannot hide one the app pulls in.

The expected sets and counts below pin what each app loads today. Lowering
them is the goal of #1127: a change that loads less edits them down on
purpose, and a change that loads more fails here.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any, cast

import pytest

from benchmarks.memory_benchmark import APPS, probe

_APP = frozenset({"errors", "health", "providers", "types"})
"""The public subpackages a `Grelmicro` app loads."""

_COMMON = _APP | {"metrics"}
"""The public subpackages every reference app with a `Grelmicro` app loads."""

_EXPECTED_SUBPACKAGES = {
    "import": frozenset(),
    "scheduler": frozenset(
        {"coordination", "errors", "metrics", "task", "types"}
    ),
    "tasks": _COMMON
    | {
        "cache",
        "clock",
        "coordination",
        "http",
        "integrations",
        "log",
        "resilience",
        "task",
    },
    "starlette": _COMMON
    | {
        "cache",
        "clock",
        "coordination",
        "integrations",
        "log",
        "resilience",
        "task",
        "trace",
    },
    "litestar": _COMMON
    | {
        "cache",
        "clock",
        "coordination",
        "http",
        "integrations",
        "log",
        "resilience",
        "task",
        "trace",
    },
    "redis": _COMMON
    | {
        "cache",
        "clock",
        "coordination",
        "http",
        "integrations",
        "resilience",
        "task",
    },
    "postgres": _COMMON
    | {"cache", "clock", "coordination", "outbox", "resilience", "task"},
}
"""The public grelmicro subpackages each case loads, by case."""

_MAX_MODULES = {
    "import": 1,
    "scheduler": 30,
    "tasks": 132,
    "starlette": 128,
    "litestar": 127,
    # A bare `CircuitBreaker` loads every algorithm config to check env, and a
    # client that does not bound replies (redis-py before 8.0) loads the warning.
    "redis": 111,
    # 104: a provider with no command timeout loads the warning for it.
    "postgres": 104,
}
"""The most grelmicro modules each case may load, by case."""


def _loaded(case: str) -> list[str]:
    """Return the grelmicro modules a case loads in a fresh interpreter."""
    if case in APPS:
        return probe(case)["grelmicro"]
    code = (
        "import json, sys\n"
        "import grelmicro\n"
        "print(json.dumps(sorted(sys.modules)))"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        check=True,
        text=True,
    )
    return [
        name
        for name in json.loads(result.stdout)
        if name.split(".")[0] == "grelmicro"
    ]


@pytest.mark.parametrize("case", sorted(_MAX_MODULES))
def test_loaded_modules_stay_within_budget(case: str) -> None:
    """A case loads exactly its pinned subpackages and at most its module count."""
    # Act
    modules = _loaded(case)

    # Assert
    subpackages = {
        name.split(".")[1]
        for name in modules
        if "." in name and not name.split(".")[1].startswith("_")
    }
    assert subpackages == _EXPECTED_SUBPACKAGES[case]
    assert len(modules) <= _MAX_MODULES[case]


def test_scheduler_loads_no_app_and_no_coordination_pattern() -> None:
    """An ungated task with no app loads no app module and only the coordination errors."""
    # Act
    modules = set(_loaded("scheduler"))

    # Assert
    unwanted = {
        name
        for name in modules
        if name.startswith(("grelmicro._app", "grelmicro._component"))
        or (
            name.startswith("grelmicro.coordination.")
            and name != "grelmicro.coordination.errors"
        )
    }
    assert unwanted == set()


_STATE_MODULES = (
    "grelmicro.resilience.circuitbreaker",
    "grelmicro.resilience.ratelimiter",
)
"""Modules with a lazy loader and a `_State` dataclass."""


@pytest.mark.parametrize("module", _STATE_MODULES)
def test_reading_state_annotations_loads_nothing(module: str) -> None:
    """Reading `_State` field annotations by name loads no grelmicro module.

    Python 3.15 `dataclasses` reads each field annotation from the module, so
    a name the lazy loader resolves would load its module at import.
    """
    # Arrange
    code = (
        "import importlib, json, sys\n"
        f"module = importlib.import_module({module!r})\n"
        "before = set(sys.modules)\n"
        "for annotation in module._State.__annotations__.values():\n"
        "    getattr(module, annotation.split()[0], None)\n"
        "print(json.dumps(sorted(set(sys.modules) - before)))"
    )

    # Act
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        check=True,
        text=True,
    )

    # Assert
    assert json.loads(result.stdout) == []


_ERROR_MODULES = ("grelmicro.http._authentication", "grelmicro.http._kinds")
"""Modules that raise or catch the security errors without verifying a token."""


@pytest.mark.parametrize("module", _ERROR_MODULES)
def test_security_errors_load_no_settings(module: str) -> None:
    """A module that raises or catches security errors loads no JWT verifier.

    The verifier pulls in `pydantic_settings`, which a service that never
    verifies a token should not pay for.
    """
    # Arrange
    code = (
        "import importlib, json, sys\n"
        f"importlib.import_module({module!r})\n"
        "print(json.dumps(sorted(sys.modules)))"
    )

    # Act
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        check=True,
        text=True,
    )

    # Assert
    loaded = set(json.loads(result.stdout))
    assert "pydantic_settings" not in loaded
    assert "grelmicro.security.jwt" not in loaded


def _run(code: str) -> object:
    """Run `code` in a fresh interpreter and return the JSON it printed last."""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        check=True,
        text=True,
    )
    return json.loads(result.stdout.splitlines()[-1])


def test_starlette_integration_loads_no_route_features() -> None:
    """Importing the Starlette integration loads no authentication and no route gate."""
    # Arrange
    code = (
        "import json, sys\n"
        "import grelmicro.integrations.starlette\n"
        "print(json.dumps(sorted(sys.modules)))"
    )

    # Act
    loaded = set(cast("list[str]", _run(code)))

    # Assert
    assert "pydantic_settings" not in loaded
    assert "grelmicro.integrations._route_gate" not in loaded
    assert "grelmicro.http._authentication" not in loaded


_SERVE = """\
import json, sys
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from grelmicro import Grelmicro
from grelmicro.providers.memory import MemoryProvider
{imports}
async def hello(request):
    return PlainTextResponse("hello")
micro = Grelmicro(uses=[MemoryProvider(){components}])
app = Starlette(routes=[Route("/hello", hello)])
micro.install(app)
with TestClient(app) as client:
    client.get("/hello")
    client.get("/missing")
    before = set(sys.modules)
    statuses = [client.get("/hello").status_code, client.get("/missing").status_code]
    loaded = sorted(set(sys.modules) - before)
print(json.dumps({{"statuses": statuses, "loaded": loaded}}))
"""
"""Serve a route and a missing path, then both again, and print what the second round loaded.

The first round loads what the test client itself loads on its first
request, so only the second round reads what answering loads.
"""


@pytest.mark.parametrize(
    ("imports", "components"),
    [
        pytest.param("", "", id="plain"),
        pytest.param(
            "from grelmicro.http import ErrorResponses",
            ", ErrorResponses()",
            id="error-responses",
        ),
    ],
)
def test_starlette_requests_load_no_module(
    imports: str, components: str
) -> None:
    """A Starlette app loads no module while it answers, an error response included."""
    # Arrange
    code = _SERVE.format(imports=imports, components=components)

    # Act
    printed = cast("dict[str, list[Any]]", _run(code))

    # Assert
    assert printed["statuses"] == [200, 404]
    assert printed["loaded"] == []


def test_fastapi_integration_loads_no_route_features() -> None:
    """Importing the FastAPI integration loads no authentication, no route gate and no settings."""
    # Arrange
    code = (
        "import json, sys\n"
        "import grelmicro.integrations.fastapi\n"
        "print(json.dumps(sorted(sys.modules)))"
    )

    # Act
    loaded = set(cast("list[str]", _run(code)))

    # Assert
    assert "pydantic_settings" not in loaded
    assert "grelmicro.security.jwt" not in loaded
    assert "grelmicro.integrations._route_gate" not in loaded
    assert "grelmicro.http._authentication" not in loaded


def test_tasks_app_loads_no_settings() -> None:
    """The Tasks reference app loads no `pydantic_settings` with `GREL_ENV_LOAD=0`."""
    # Arrange
    code = (
        "import asyncio, json, os, sys\n"
        "os.environ['GREL_ENV_LOAD'] = '0'\n"
        f"{APPS['tasks']}"
        "print(json.dumps(sorted(sys.modules)))"
    )

    # Act
    loaded = set(cast("list[str]", _run(code)))

    # Assert
    assert "pydantic_settings" not in loaded


_SERVE_FASTAPI = """\
import json, sys
from fastapi import FastAPI
from fastapi.testclient import TestClient
from grelmicro import Grelmicro
from grelmicro.cache import Cache
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.http import AuthenticatedRequests, CachedResponses, ErrorResponses
from grelmicro.integrations.fastapi import (
    Anonymous,
    CachedResponse,
    Claims,
    Conditional,
    CurrentPrincipal,
    RateLimited,
)
from grelmicro.resilience import RateLimiter
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter
from grelmicro.testing import FakeVerifier, fake_claims
limiter = RateLimiter.sliding_window(
    "search", limit=1, window=3600, backend=MemoryRateLimiterAdapter()
)
micro = Grelmicro(uses=[
    ErrorResponses(),
    AuthenticatedRequests(FakeVerifier(alice=fake_claims("alice"))),
    Cache(MemoryCacheAdapter()),
    CachedResponses(),
])
app = FastAPI()
micro.install(app)
@app.get("/me")
async def me(principal: CurrentPrincipal, claims: Claims) -> dict:
    return {"sub": principal.subject, "claims": claims.subject}
@app.get(
    "/search", dependencies=[Anonymous(), RateLimited(limiter, key=lambda scope: "k")]
)
async def search() -> dict:
    return {}
@app.put("/carts/1", dependencies=[Anonymous()])
async def update(conditional: Conditional) -> dict:
    conditional.check("v2")
    return {}
@app.get("/feed", dependencies=[Anonymous(), CachedResponse(ttl=60)])
async def feed() -> dict:
    return {}
def serve():
    return [
        client.get("/me", headers={"Authorization": "Bearer alice"}).status_code,
        client.get("/me").status_code,
        client.get("/search").status_code,
        client.put("/carts/1", headers={"If-Match": '"v1"'}).status_code,
        client.get("/feed").status_code,
    ]
with TestClient(app) as client:
    client.get("/search")
    serve()
    before = set(sys.modules)
    statuses = serve()
    loaded = sorted(set(sys.modules) - before)
print(json.dumps({"statuses": statuses, "loaded": loaded}))
"""
"""Serve each route feature twice, and print what the second round loaded.

The first round loads what the test client and each answer load on first
use, so only the second round reads what answering loads.
"""


def test_fastapi_requests_load_no_module() -> None:
    """A FastAPI app loads no module while its route features answer."""
    # Act
    printed = cast("dict[str, list[Any]]", _run(_SERVE_FASTAPI))

    # Assert
    assert printed["statuses"] == [200, 401, 429, 412, 200]
    assert printed["loaded"] == []


def test_fastapi_route_added_after_install_is_gated() -> None:
    """A route declaring `CurrentPrincipal` after `install` is authenticated."""
    # Arrange
    code = """\
import json, sys
from fastapi import FastAPI
from fastapi.testclient import TestClient
from grelmicro import Grelmicro
from grelmicro.http import AuthenticatedRequests, ErrorResponses
from grelmicro.testing import FakeVerifier, fake_claims
micro = Grelmicro(uses=[
    ErrorResponses(),
    AuthenticatedRequests(FakeVerifier(alice=fake_claims("alice"))),
])
app = FastAPI()
micro.install(app)
installed = "grelmicro.integrations._fastapi_auth" in sys.modules
from grelmicro.integrations.fastapi import Anonymous, CurrentPrincipal
@app.get("/me")
async def me(principal: CurrentPrincipal) -> dict:
    return {"sub": principal.subject}
@app.get("/catalog", dependencies=[Anonymous()])
async def catalog() -> dict:
    return {}
with TestClient(app) as client:
    statuses = [
        client.get("/me").status_code,
        client.get("/me", headers={"Authorization": "Bearer alice"}).status_code,
        client.get("/catalog").status_code,
    ]
print(json.dumps({"installed": installed, "statuses": statuses}))
"""

    # Act
    printed = cast("dict[str, Any]", _run(code))

    # Assert
    assert printed == {"installed": False, "statuses": [401, 200, 200]}


def test_litestar_integration_loads_no_route_features() -> None:
    """Importing the Litestar integration loads no authentication, no route gate and no settings."""
    # Arrange
    code = (
        "import json, sys\n"
        "import grelmicro.integrations.litestar\n"
        "print(json.dumps(sorted(sys.modules)))"
    )

    # Act
    loaded = set(cast("list[str]", _run(code)))

    # Assert
    assert "pydantic_settings" not in loaded
    assert "grelmicro.integrations._route_gate" not in loaded
    assert "grelmicro.http._authentication" not in loaded


_SERVE_LITESTAR = """\
import json, sys
from litestar import Litestar, Request, get
from litestar.testing import TestClient
from grelmicro import Grelmicro
from grelmicro.providers.memory import MemoryProvider
{imports}
{handlers}
micro = Grelmicro(uses=[MemoryProvider(){components}])
app = Litestar(route_handlers=[{routes}])
micro.install(app)
def serve():
    return [{requests}]
with TestClient(app) as client:
    serve()
    before = set(sys.modules)
    statuses = serve()
    loaded = sorted(set(sys.modules) - before)
print(json.dumps({{"statuses": statuses, "loaded": loaded}}))
"""
"""Serve each route twice, and print what the second round loaded.

The first round loads what the test client and each answer load on first
use, so only the second round reads what answering loads.
"""

_PLAIN_LITESTAR = {
    "imports": "",
    "handlers": """\
@get('/hello')
async def hello() -> str:
    return 'hello'
""",
    "components": "",
    "routes": "hello",
    "requests": (
        "client.get('/hello').status_code, client.get('/missing').status_code"
    ),
}
"""A Litestar app that uses no route feature."""

_FEATURED_LITESTAR = {
    "imports": (
        "from grelmicro.http import AuthenticatedRequests, ErrorResponses, "
        "RateLimitedRequests\n"
        "from grelmicro.integrations.litestar import Anonymous, "
        "Authenticated, current_token\n"
        "from grelmicro.resilience import RateLimiter\n"
        "from grelmicro.resilience.ratelimiter.memory import "
        "MemoryRateLimiterAdapter\n"
        "from grelmicro.testing import FakeVerifier, fake_claims\n"
        "limiter = RateLimiter.sliding_window(\n"
        "    'search', limit=1, window=3600, backend=MemoryRateLimiterAdapter()\n"
        ")\n"
    ),
    "handlers": (
        "@get('/hello', opt=Anonymous())\n"
        "async def hello() -> str:\n"
        "    return 'hello'\n"
        "@get('/me', guards=[Authenticated()])\n"
        "async def me(request: Request) -> dict:\n"
        "    return {'sub': request.user.subject, "
        "'token': current_token(request).value}\n"
        "@get('/search', opt=Anonymous())\n"
        "async def search() -> dict:\n"
        "    return {}\n"
    ),
    "components": (
        ", ErrorResponses()"
        ", AuthenticatedRequests(FakeVerifier(alice=fake_claims('alice')))"
        ", RateLimitedRequests(limiter, key=lambda scope: 'k', "
        "include=('/search',))"
    ),
    "routes": "hello, me, search",
    "requests": (
        "client.get('/hello').status_code, "
        "client.get('/missing').status_code, "
        "client.get('/me', headers={'Authorization': 'Bearer alice'})"
        ".status_code, "
        "client.get('/me').status_code, "
        "client.get('/search').status_code"
    ),
}
"""A Litestar app with error responses, authentication and a rate limit."""


@pytest.mark.parametrize(
    ("app", "statuses"),
    [
        pytest.param(_PLAIN_LITESTAR, [200, 404], id="plain"),
        pytest.param(
            _FEATURED_LITESTAR, [200, 401, 200, 401, 429], id="features"
        ),
    ],
)
def test_litestar_requests_load_no_module(
    app: dict[str, str], statuses: list[int]
) -> None:
    """A Litestar app loads no module while it answers, its route features included."""
    # Arrange
    code = _SERVE_LITESTAR.format(**app)

    # Act
    printed = cast("dict[str, list[Any]]", _run(code))

    # Assert
    assert printed["statuses"] == statuses
    assert printed["loaded"] == []


_FACADES = (
    "grelmicro.integrations.fastapi",
    "grelmicro.integrations.litestar",
    "grelmicro.integrations.starlette",
)
"""Integration modules that load some public names on first access."""


@pytest.mark.parametrize("module", _FACADES)
def test_reading_facade_annotations_loads_nothing(module: str) -> None:
    """Reading the annotations of each class a facade defines loads no grelmicro module.

    Python 3.15 `dataclasses` reads each field annotation from the module, so
    a name the lazy loader resolves would load its module at import.
    """
    # Arrange
    code = (
        "import importlib, json, sys\n"
        f"module = importlib.import_module({module!r})\n"
        "before = set(sys.modules)\n"
        "for value in list(vars(module).values()):\n"
        "    if isinstance(value, type) and value.__module__ == module.__name__:\n"
        "        for annotation in vars(value).get('__annotations__', {}).values():\n"
        "            getattr(module, str(annotation).split()[0], None)\n"
        "print(json.dumps(sorted(set(sys.modules) - before)))"
    )

    # Act
    loaded = _run(code)

    # Assert
    assert loaded == []
