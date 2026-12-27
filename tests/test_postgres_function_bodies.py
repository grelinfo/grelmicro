"""One body per stored function name, in this release and across releases.

`CREATE OR REPLACE FUNCTION` makes whichever statement runs last win,
with no error. Two bodies under one name in this package, or a body that
differs from the one 0.45.9 installs under the same name, would let one
replica replace another's function during a rolling deploy.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from pytest_mock import MockerFixture

from grelmicro.providers.postgres import PostgresProvider
from grelmicro.resilience.circuitbreaker.postgres import (
    PostgresCircuitBreakerAdapter,
)
from grelmicro.resilience.ratelimiter.postgres import PostgresRateLimiterAdapter
from tests._postgres import executed_statements, mock_pool
from tests.resilience import _postgres_0_45_9_functions as released

_FUNCTION = re.compile(r"CREATE OR REPLACE FUNCTION\s+(\w+)\s*\(")


def _bodies(statements: list[str]) -> dict[str, set[str]]:
    """Return each function name with the bodies the statements give it."""
    bodies: dict[str, set[str]] = {}
    for sql in statements:
        for match in _FUNCTION.finditer(sql):
            end = sql.find("$$ LANGUAGE", match.end())
            body = " ".join(sql[match.start() : end].split())
            bodies.setdefault(match.group(1), set()).add(body)
    return bodies


async def _installed(mocker: MockerFixture, adapter: Any) -> list[str]:  # noqa: ANN401
    """Return the statements `adapter` runs when it migrates its schema."""
    pool = mock_pool()
    mocker.patch.object(
        PostgresProvider, "client", new=mocker.PropertyMock(return_value=pool)
    )
    await adapter._migrate()
    return executed_statements(pool)


@pytest.fixture
async def installed(mocker: MockerFixture) -> list[str]:
    """Every statement the stores with stored functions run on migration."""
    provider = PostgresProvider("postgresql://test:test@test_host:5432/test")
    statements: list[str] = []
    for adapter in (
        PostgresRateLimiterAdapter(provider=provider),
        PostgresCircuitBreakerAdapter(provider=provider),
    ):
        statements += await _installed(mocker, adapter)
    return statements


def test_bodies_counts_each_distinct_body() -> None:
    """The check itself tells two bodies under one name apart."""
    sql = "CREATE OR REPLACE FUNCTION f(a INT) AS $$ BEGIN {} END; $$ LANGUAGE plpgsql;"

    assert _bodies([sql.format("x"), sql.format("x")]) == {
        "f": {"CREATE OR REPLACE FUNCTION f(a INT) AS $$ BEGIN x END;"}
    }
    assert len(_bodies([sql.format("x"), sql.format("y")])["f"]) == 2  # noqa: PLR2004


def test_each_function_name_has_one_body(installed: list[str]) -> None:
    """No stored function name is created with two different bodies."""
    twice = {
        name: bodies
        for name, bodies in _bodies(installed).items()
        if len(bodies) > 1
    }

    assert twice == {}


def test_a_name_0_45_9_installs_keeps_its_body(installed: list[str]) -> None:
    """A function name 0.45.9 also installs keeps the body 0.45.9 gives it."""
    current = _bodies(installed)
    earlier = _bodies([*released.RATE_LIMITER, *released.CIRCUIT_BREAKER])

    changed = sorted(
        name
        for name, bodies in earlier.items()
        if name in current and current[name] != bodies
    )

    assert changed == []
