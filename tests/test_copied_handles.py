"""A pattern, a component or a cache keeps its identity when it is copied.

Each one is a handle to state it shares with every holder: a budget, a
store, a circuit, the configuration a live reconfigure swaps. `copy.copy`
and `copy.deepcopy` return the same object, so a framework that copies
what a route holds, such as a Litestar router, meters, caches and
reconfigures through the object the app was given.
"""

from __future__ import annotations

import copy
import importlib
import pkgutil
from typing import TYPE_CHECKING, Any

import anyio
import pytest
from litestar import Controller, Litestar, Router, get
from litestar.middleware import DefineMiddleware
from litestar.testing import TestClient

import grelmicro
from grelmicro._config import Live, Reconfigurable
from grelmicro.cache import TTLCache
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.cache.serializers import JsonSerializer
from grelmicro.coordination import Lock
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.http import (
    CachedResponsesMiddleware,
    ConditionalRequests,
    RateLimitedRequests,
    RateLimitedRequestsMiddleware,
)
from grelmicro.idempotency import Idempotency
from grelmicro.resilience import CircuitBreaker, RateLimiter, Retry
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter
from grelmicro.security import TrustedProxies

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [pytest.mark.timeout(5)]

HTTP_200_OK = 200
HTTP_429_TOO_MANY_REQUESTS = 429


def _limiter() -> RateLimiter:
    """Return a limiter of one call over a backend of its own."""
    return RateLimiter.sliding_window(
        "search", limit=1, window=60, backend=MemoryRateLimiterAdapter()
    )


def _store() -> TTLCache[Any]:
    """Return a store over a backend of its own."""
    return TTLCache(backend=MemoryCacheAdapter(), serializer=JsonSerializer())


HANDLES: dict[str, Callable[[], object]] = {
    "RateLimiter": _limiter,
    "TTLCache": _store,
    "CircuitBreaker": lambda: CircuitBreaker("payments"),
    "Retry": lambda: Retry("fetch", when=(OSError,)),
    "Lock": lambda: Lock("jobs", backend=MemoryLockAdapter()),
    "RateLimitedRequests": lambda: RateLimitedRequests(
        _limiter(), trusted=TrustedProxies(["10.0.0.0/8"])
    ),
    "ConditionalRequests": ConditionalRequests,
    "Idempotency": lambda: Idempotency("http", cache=_store()),
    "Live": lambda: Live(object()),
}


@pytest.mark.parametrize("name", list(HANDLES))
def test_a_copy_is_the_same_object(name: str) -> None:
    """Copying, deep or shallow, hands back the object itself."""
    # Arrange
    handle = HANDLES[name]()

    # Act
    copies = [copy.copy(handle), copy.deepcopy(handle)]

    # Assert
    assert all(each is handle for each in copies)


def _subclasses(cls: type[Any]) -> set[type[Any]]:
    """Return every subclass of `cls`, at any depth."""
    found: set[type[Any]] = set()
    sub: type[Any]
    for sub in cls.__subclasses__():
        found |= {sub, *_subclasses(sub)}
    return found


def test_every_pattern_and_component_copies_as_itself() -> None:
    """No pattern or component replaces the copy every one of them shares."""
    # Arrange
    for info in pkgutil.walk_packages(grelmicro.__path__, "grelmicro."):
        importlib.import_module(info.name)
    found = _subclasses(Reconfigurable)

    # Act
    apart = sorted(
        cls.__qualname__
        for cls in found
        if {"__copy__", "__deepcopy__"} & vars(cls).keys()
    )

    # Assert
    assert len(found) > len(HANDLES)
    assert apart == []


def test_a_deep_copy_of_what_holds_a_handle_shares_it() -> None:
    """A copied container still holds the handle it was given."""
    # Arrange
    limiter = _limiter()
    held = {"limiters": [limiter]}

    # Act
    copied = copy.deepcopy(held)

    # Assert
    assert copied is not held
    assert copied["limiters"][0] is limiter


def _defined(middleware: Any, **options: Any) -> DefineMiddleware:  # noqa: ANN401
    """Return `middleware` defined for Litestar with `options`."""
    return DefineMiddleware(middleware, **options)


def _metered(limiter: RateLimiter) -> DefineMiddleware:
    """Return a rate limit of `limiter` keyed on one bucket."""
    return _defined(
        RateLimitedRequestsMiddleware, limiters=[limiter], key=lambda _: "k"
    )


def _on_router(middleware: DefineMiddleware, calls: list[int]) -> Litestar:
    """Return an app whose router declares `middleware`."""

    @get("/search", sync_to_thread=False)
    def search() -> dict[str, int]:
        calls.append(1)
        return {"hits": len(calls)}

    return Litestar(
        [Router("/r", route_handlers=[search], middleware=[middleware])]
    )


def _on_handler_in_router(
    middleware: DefineMiddleware, calls: list[int]
) -> Litestar:
    """Return an app whose handler declares `middleware`, under a router."""

    @get("/search", sync_to_thread=False, middleware=[middleware])
    def search() -> dict[str, int]:
        calls.append(1)
        return {"hits": len(calls)}

    return Litestar([Router("/r", route_handlers=[search])])


def _on_controller_in_router(
    middleware: DefineMiddleware, calls: list[int]
) -> Litestar:
    """Return an app whose controller handler declares `middleware`, under a router."""

    class Search(Controller):
        path = "/"

        @get("/search", sync_to_thread=False, middleware=[middleware])
        def search(self) -> dict[str, int]:
            calls.append(1)
            return {"hits": len(calls)}

    return Litestar([Router("/r", route_handlers=[Search])])


LAYOUTS: dict[str, Callable[[DefineMiddleware, list[int]], Litestar]] = {
    "router": _on_router,
    "handler in a router": _on_handler_in_router,
    "controller in a router": _on_controller_in_router,
}


@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_a_litestar_rate_limit_under_a_router_meters_its_limiter(
    layout: str,
) -> None:
    """The app builds, and the second call spends the budget the first left."""
    # Arrange
    limiter = _limiter()
    app = LAYOUTS[layout](_metered(limiter), [])

    # Act
    with TestClient(app) as client:
        first = client.get("/r/search")
        refused = client.get("/r/search")

    # Assert
    assert first.status_code == HTTP_200_OK
    assert refused.status_code == HTTP_429_TOO_MANY_REQUESTS


@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_a_litestar_response_cache_under_a_router_stores_in_its_cache(
    layout: str,
) -> None:
    """Clearing the cache the app was given clears what the router serves."""
    # Arrange
    store = _store()
    calls: list[int] = []
    app = LAYOUTS[layout](
        _defined(
            CachedResponsesMiddleware, cache=store, include={"/r/search": 60}
        ),
        calls,
    )

    # Act
    with TestClient(app) as client:
        client.get("/r/search")
        client.get("/r/search")
        served_from_cache = len(calls)
        anyio.run(store.clear)
        client.get("/r/search")

    # Assert
    assert served_from_cache == 1
    assert len(calls) == 2  # noqa: PLR2004
