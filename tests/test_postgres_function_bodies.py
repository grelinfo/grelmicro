"""One body per stored function name, in this release and across releases.

`CREATE OR REPLACE FUNCTION` makes whichever statement runs last win,
with no error. Two bodies under one name in this package, or a body that
differs from the one 0.45.9 installs under the same name, would let one
replica replace another's function during a rolling deploy.

The tests migrate every Postgres store that holds a function, found by
looking through the package, so a new store cannot be left out.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from pytest_mock import MockerFixture

import grelmicro
from grelmicro.providers.postgres import PostgresProvider
from tests._postgres import executed_statements, mock_pool, postgres_stores
from tests.resilience import _postgres_0_45_9_functions as released

_CREATE = "CREATE OR REPLACE FUNCTION"
_FUNCTION = re.compile(rf"{_CREATE}\s+(\w+)\s*\(")


def _bodies(statements: list[str]) -> dict[str, set[str]]:
    """Return each function name with the whole statements that create it.

    A statement runs from its `CREATE` to the next one or to its end, so
    what follows the body, such as `SECURITY DEFINER` or `STABLE`, counts.
    """
    bodies: dict[str, set[str]] = {}
    for sql in statements:
        matches = list(_FUNCTION.finditer(sql))
        for match, after in zip(matches, [*matches[1:], None], strict=False):
            end = after.start() if after else len(sql)
            body = " ".join(sql[match.start() : end].split()).rstrip(";")
            bodies.setdefault(match.group(1), set()).add(body)
    return bodies


def _holds_functions(store: type) -> bool:
    """Whether `store` carries SQL that creates a stored function."""
    return any(
        isinstance(value, str) and _CREATE in value
        for cls in store.__mro__
        for value in vars(cls).values()
    )


async def _installed(mocker: MockerFixture, adapter: Any) -> list[str]:  # noqa: ANN401
    """Return the statements `adapter` runs when it migrates its schema."""
    pool = mock_pool()
    for read in ("fetch", "fetchrow", "fetchval"):
        setattr(pool.connection, read, mocker.AsyncMock(return_value=None))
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
    for store in sorted(postgres_stores(), key=lambda cls: cls.__name__):
        if _holds_functions(store):
            statements += await _installed(mocker, store(provider=provider))
    return statements


def test_bodies_counts_each_distinct_body() -> None:
    """The check tells two bodies under one name apart, also after the body."""
    sql = "CREATE OR REPLACE FUNCTION f() AS $$ BEGIN {} END; $$ LANGUAGE plpgsql{};"
    x = "CREATE OR REPLACE FUNCTION f() AS $$ BEGIN x END; $$ LANGUAGE plpgsql"
    y = x.replace("BEGIN x", "BEGIN y")

    assert _bodies([sql.format("x", ""), sql.format("x", "")]) == {"f": {x}}
    assert _bodies([sql.format("x", ""), sql.format("y", "")]) == {"f": {x, y}}
    assert _bodies([sql.format("x", ""), sql.format("x", " STABLE")]) == {
        "f": {x, f"{x} STABLE"}
    }


def test_bodies_splits_a_statement_with_two_functions() -> None:
    """Each function in one statement keeps only its own text."""
    sql = (
        "CREATE OR REPLACE FUNCTION f() AS $$ x $$ LANGUAGE sql; "
        "CREATE OR REPLACE FUNCTION g() AS $$ y $$ LANGUAGE sql;"
    )

    assert _bodies([sql]) == {
        "f": {"CREATE OR REPLACE FUNCTION f() AS $$ x $$ LANGUAGE sql"},
        "g": {"CREATE OR REPLACE FUNCTION g() AS $$ y $$ LANGUAGE sql"},
    }


def test_every_function_in_the_package_is_installed(
    installed: list[str],
) -> None:
    """The migrated stores create every function the package's source holds.

    A function created outside the stores found here, or by a store this
    test does not migrate, makes the counts differ.
    """
    package = Path(grelmicro.__file__).parent
    in_source = sum(
        path.read_text(encoding="utf-8").count(_CREATE)
        for path in package.rglob("*.py")
    )

    assert len(_bodies(installed)) == in_source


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
    earlier = _bodies(
        [
            *released.RATE_LIMITER,
            *released.CIRCUIT_BREAKER,
            *released.READ_WRITE_LOCK,
            *released.LEADER_ELECTION,
        ]
    )

    changed = sorted(
        name
        for name, bodies in earlier.items()
        if name in current and current[name] != bodies
    )

    assert changed == []
