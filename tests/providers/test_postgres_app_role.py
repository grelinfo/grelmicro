"""Prove a Postgres app role that does not own the schema starts and works.

The owner creates the schema once. An app role granted only the rights it
reads and writes with then starts every Postgres store, as long as the
schema is in place, and gets a note naming the SQL to run when it is not.
"""

import re
import secrets
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from asyncpg.exceptions import InsufficientPrivilegeError
from testcontainers.community.postgres import PostgresContainer

from grelmicro.coordination import Coordination
from grelmicro.coordination.postgres import (
    _READ_WRITE_ADVISORY_NAMESPACE,
    PostgresLeaderElectionAdapter,
    PostgresReadWriteLockAdapter,
    PostgresSemaphoreAdapter,
)
from grelmicro.providers.postgres import PostgresProvider, _apply_schema

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]

FACTORIES = (
    "lock_backend",
    "readwritelock_backend",
    "leaderelection_backend",
    "schedule_backend",
    "job_backend",
    "semaphore_backend",
    "cache_backend",
    "outbox_backend",
    "idempotency_backend",
    "ratelimiter_backend",
    "circuitbreaker_backend",
)
"""Every Postgres store a provider builds."""

ROLES = ("lock-only", "create-not-owner")
"""App roles: table and function rights only, or those plus CREATE."""


def _downgrade(table: str) -> tuple[str, str]:
    """Return the read-write lock's downgrade function: its SQL and name.

    Both come from the statement the store runs, so a new version of the
    function moves these tests with it.
    """
    sql = PostgresReadWriteLockAdapter._SQL_CREATE_FN_DOWNGRADE.format(
        table_name=table, lock_namespace=_READ_WRITE_ADVISORY_NAMESPACE
    )
    match = re.search(r"FUNCTION\s+(\w+)\(", sql)
    assert match is not None
    return sql, match.group(1)


@pytest.fixture(scope="module")
def postgres_url() -> Generator[str]:
    """Start one Postgres for the module, and return its URL."""
    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        yield f"postgresql://test:test@localhost:{port}/test"


async def _open(provider: PostgresProvider, factory: str) -> None:
    """Open one store, and make the semaphore build its schema."""
    async with getattr(provider, factory)() as backend:
        if factory == "semaphore_backend":
            await backend.permits_held(name="exports")


@pytest.fixture(scope="module")
async def owned_schema(postgres_url: str) -> None:
    """Let the owner create every store's schema, as a first deploy does."""
    async with PostgresProvider(postgres_url) as owner:
        for factory in FACTORIES:
            await _open(owner, factory)


@asynccontextmanager
async def _app_role(postgres_url: str, kind: str) -> AsyncGenerator[str]:
    """Create an app role with only the rights it needs, and yield its URL."""
    role = f"app_{secrets.token_hex(4)}"
    create = (
        f"GRANT CREATE ON SCHEMA public TO {role};"
        if kind != "lock-only"
        else ""
    )
    async with PostgresProvider(postgres_url) as owner:
        await owner.client.execute(
            f"CREATE ROLE {role} LOGIN PASSWORD 'app';"
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC;"
            "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public"
            f" TO {role};"
            "GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public"
            f" TO {role};" + create
        )
        try:
            yield postgres_url.replace("test:test@", f"{role}:app@")
        finally:
            await owner.client.execute(
                f"DROP OWNED BY {role}; DROP ROLE {role};"
            )


@pytest.mark.usefixtures("owned_schema")
async def test_owner_restarts_on_its_own_schema(postgres_url: str) -> None:
    """The owner starts again and locks, with the schema in place."""
    async with (
        PostgresProvider(postgres_url) as owner,
        Coordination(owner) as coordination,
        coordination.lock("exports"),
    ):
        pass


@pytest.mark.usefixtures("owned_schema")
@pytest.mark.parametrize("kind", ROLES)
async def test_app_role_starts_coordination_and_locks(
    postgres_url: str, kind: str
) -> None:
    """`Coordination(provider)` starts and locks on a role that owns nothing."""
    async with (
        _app_role(postgres_url, kind) as url,
        PostgresProvider(url) as app,
        Coordination(app) as coordination,
    ):
        async with coordination.lock("exports"):
            locked = True
        async with coordination.readwritelock("exports").read:
            read = True
        async with coordination.semaphore("exports", limit=2):
            held = True

    assert (locked, read, held) == (True, True, True)


@pytest.mark.usefixtures("owned_schema")
@pytest.mark.parametrize("kind", ROLES)
@pytest.mark.parametrize("factory", FACTORIES)
async def test_app_role_opens_every_store(
    postgres_url: str, kind: str, factory: str
) -> None:
    """Every Postgres store opens on a role that owns nothing."""
    async with (
        _app_role(postgres_url, kind) as url,
        PostgresProvider(url) as app,
    ):
        await _open(app, factory)


@pytest.mark.usefixtures("owned_schema")
async def test_app_role_locks_through_the_lock_keyword(
    postgres_url: str,
) -> None:
    """`Coordination(lock=...)` starts on a role without CREATE.

    The lock store has no `auto_migrate`, so this is the only way such an
    app takes a lock.
    """
    async with (
        _app_role(postgres_url, "lock-only") as url,
        PostgresProvider(url) as app,
        Coordination(lock=app.lock_backend()) as coordination,
        coordination.lock("exports"),
    ):
        pass


@pytest.mark.usefixtures("owned_schema")
async def test_auto_migrate_off_starts_the_stores_that_have_it(
    postgres_url: str,
) -> None:
    """`auto_migrate=False` starts the stores that take it, on any role."""
    async with (
        _app_role(postgres_url, "lock-only") as url,
        PostgresProvider(url) as app,
        Coordination(
            readwritelock=PostgresReadWriteLockAdapter(
                provider=app, auto_migrate=False
            ),
            leaderelection=PostgresLeaderElectionAdapter(
                provider=app, auto_migrate=False
            ),
            semaphore=PostgresSemaphoreAdapter(
                provider=app, auto_migrate=False
            ),
        ) as coordination,
        coordination.readwritelock("exports").read,
        coordination.semaphore("exports", limit=2),
    ):
        pass


async def test_missing_function_names_the_sql_to_run(postgres_url: str) -> None:
    """A function the owner never created fails with the SQL to run."""
    table = f"rw_{secrets.token_hex(4)}"
    async with PostgresProvider(postgres_url) as owner:
        async with PostgresReadWriteLockAdapter(
            provider=owner, table_name=table
        ):
            pass
        await owner.client.execute(f"DROP FUNCTION {_downgrade(table)[1]};")
    async with (
        _app_role(postgres_url, "lock-only") as url,
        PostgresProvider(url) as app,
    ):
        with pytest.raises(InsufficientPrivilegeError) as caught:
            async with PostgresReadWriteLockAdapter(
                provider=app, table_name=table
            ):
                pass

    notes = "\n".join(getattr(caught.value, "__notes__", []))
    assert "Run this SQL as the schema owner" in notes
    assert f"CREATE OR REPLACE FUNCTION {_downgrade(table)[1]}(" in notes


async def test_outdated_function_names_the_sql_to_run(
    postgres_url: str,
) -> None:
    """A function body that differs from this release fails with the SQL to run."""
    table = f"rw_{secrets.token_hex(4)}"
    current, _ = _downgrade(table)
    async with PostgresProvider(postgres_url) as owner:
        async with PostgresReadWriteLockAdapter(
            provider=owner, table_name=table
        ):
            pass
        await owner.client.execute(
            current.replace("BEGIN", "BEGIN\n-- an older release", 1)
        )
    async with (
        _app_role(postgres_url, "create-not-owner") as url,
        PostgresProvider(url) as app,
    ):
        with pytest.raises(
            InsufficientPrivilegeError, match="must be owner"
        ) as caught:
            async with PostgresReadWriteLockAdapter(
                provider=app, table_name=table
            ):
                pass

    notes = "\n".join(getattr(caught.value, "__notes__", []))
    assert f"CREATE OR REPLACE FUNCTION {_downgrade(table)[1]}(" in notes


async def test_missing_table_names_the_sql_to_run(postgres_url: str) -> None:
    """A table the owner never created fails on a role without CREATE."""
    table = f"lk_{secrets.token_hex(4)}"
    async with (
        _app_role(postgres_url, "lock-only") as url,
        PostgresProvider(url) as app,
    ):
        with pytest.raises(InsufficientPrivilegeError) as caught:
            async with app.lock_backend(table_name=table):
                pass

    notes = "\n".join(getattr(caught.value, "__notes__", []))
    assert f"CREATE TABLE IF NOT EXISTS {table}" in notes


@pytest.mark.usefixtures("owned_schema")
async def test_missing_table_rights_are_not_hidden(postgres_url: str) -> None:
    """A role with no right on the lock table still fails when it locks."""
    role = f"app_{secrets.token_hex(4)}"
    async with PostgresProvider(postgres_url) as owner:
        await owner.client.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'app';")
        try:
            url = postgres_url.replace("test:test@", f"{role}:app@")
            async with PostgresProvider(url) as app:
                backend = app.lock_backend()
                with pytest.raises(
                    InsufficientPrivilegeError,
                    match="permission denied for table grelmicro_locks",
                ):
                    async with backend:
                        await backend.acquire(
                            name="exports",
                            token="t",
                            duration=timedelta(seconds=5),
                        )
        finally:
            await owner.client.execute(
                f"DROP OWNED BY {role}; DROP ROLE {role};"
            )


async def test_owner_installs_a_function_whose_attributes_changed(
    postgres_url: str,
) -> None:
    """A release that changes a function's signature or volatility installs it.

    The body stays the same, so only running the DDL tells the versions apart.
    """
    name = f"f_{secrets.token_hex(4)}"
    body = " SELECT 1 "

    def create(arguments: str, volatility: str) -> str:
        return (
            f"CREATE OR REPLACE FUNCTION {name}({arguments}) RETURNS INT"
            f" AS $${body}$$ LANGUAGE sql {volatility};"
        )

    async with (
        PostgresProvider(postgres_url) as owner,
        owner.client.acquire() as conn,
        conn.transaction(),
    ):
        await _apply_schema(conn, create("", "VOLATILE"))
        await _apply_schema(conn, create("", "IMMUTABLE"))
        await _apply_schema(conn, create("p INT", "VOLATILE"))
        rows = await conn.fetch(
            "SELECT pg_get_function_identity_arguments(oid), provolatile::text"
            " FROM pg_proc WHERE proname = $1 ORDER BY 1;",
            name,
        )

    assert [tuple(row) for row in rows] == [("", "i"), ("p integer", "v")]


async def test_a_changed_function_names_the_sql_to_run(
    postgres_url: str,
) -> None:
    """A function that differs from this release names the SQL to run.

    The role gets the note at startup, not a missing function at its first
    call.
    """
    name = f"f_{secrets.token_hex(4)}"
    body = " SELECT 1 "
    async with PostgresProvider(postgres_url) as owner:
        await owner.client.execute(
            f"CREATE FUNCTION {name}(p INT) RETURNS INT"
            f" AS $${body}$$ LANGUAGE sql;"
        )
    statement = (
        f"CREATE OR REPLACE FUNCTION {name}() RETURNS INT"
        f" AS $${body}$$ LANGUAGE sql;"
    )
    async with (
        _app_role(postgres_url, "lock-only") as url,
        PostgresProvider(url) as app,
        app.client.acquire() as conn,
    ):
        with pytest.raises(InsufficientPrivilegeError) as caught:
            async with conn.transaction():
                await _apply_schema(conn, statement)

    notes = "\n".join(getattr(caught.value, "__notes__", []))
    assert statement in notes
