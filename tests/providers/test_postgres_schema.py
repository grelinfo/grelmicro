"""Test how Postgres stores run their schema SQL, without a database."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from grelmicro.providers.postgres import (
    _apply_schema,
    _function_body,
    _in_place,
    _split_statements,
)

FUNCTION = """CREATE OR REPLACE FUNCTION app.f_v1(p TEXT) RETURNS INT AS $fn$
BEGIN RETURN 1; END;
$fn$ LANGUAGE plpgsql;"""


class _PrivilegeError(Exception):
    """Stand in for asyncpg's `InsufficientPrivilegeError`."""

    sqlstate = "42501"


class _Savepoint:
    """Stand in for `conn.transaction()`, counting the savepoints taken."""

    taken = 0

    async def __aenter__(self) -> None:
        type(self).taken += 1

    async def __aexit__(self, *exc: object) -> None:
        return None


def _conn(*, in_place: bool = False) -> MagicMock:
    """Return a connection whose catalog reads answer `in_place`."""
    conn = MagicMock()
    conn.fetchval = AsyncMock(return_value=in_place)
    conn.execute = AsyncMock()
    conn.transaction = _Savepoint
    return conn


def test_split_keeps_quoted_bodies_whole() -> None:
    """A `;` in a dollar-quoted body or a string literal splits nothing."""
    sql = (
        "CREATE TABLE IF NOT EXISTS t (a TEXT DEFAULT 'x;''y');\n"
        + FUNCTION
        + "\nDO $$ BEGIN PERFORM 1; END $$;\n;\nSELECT 2"
    )

    assert _split_statements(sql) == [
        "CREATE TABLE IF NOT EXISTS t (a TEXT DEFAULT 'x;''y');",
        FUNCTION,
        "DO $$ BEGIN PERFORM 1; END $$;",
        "SELECT 2",
    ]


@pytest.mark.parametrize(
    "sql", ["SELECT 'open;", "DO $$ BEGIN; END", "SELECT $1;"]
)
def test_split_reads_an_open_quote_to_the_end(sql: str) -> None:
    """An unterminated quote keeps the rest as one statement."""
    assert "".join(_split_statements(sql)).replace(" ", "") == sql.replace(
        " ", ""
    )


def test_function_body_is_the_text_between_its_quotes() -> None:
    """The body is what Postgres keeps as `prosrc`."""
    assert _function_body(FUNCTION) == "\nBEGIN RETURN 1; END;\n"


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE OR REPLACE FUNCTION f() RETURNS INT AS 'SELECT 1' LANGUAGE sql;",
        "CREATE OR REPLACE FUNCTION f() RETURNS INT AS $$ SELECT 1",
    ],
)
async def test_function_without_a_dollar_body_always_runs(
    statement: str,
) -> None:
    """A function whose body cannot be read is never taken as in place."""
    conn = _conn(in_place=True)

    assert _function_body(statement) is None
    assert await _in_place(conn, statement) is False
    conn.fetchval.assert_not_awaited()


@pytest.mark.parametrize(
    ("statement", "args"),
    [
        ("CREATE TABLE IF NOT EXISTS app.t (a INT);", ("app.t",)),
        ("CREATE UNIQUE INDEX IF NOT EXISTS t_idx ON t (a);", ("t_idx",)),
        ("CREATE INDEX IF NOT EXISTS t_idx ON t (a);", ("t_idx",)),
        (
            "ALTER TABLE t\n    ADD COLUMN IF NOT EXISTS c INT NOT NULL DEFAULT 0;",
            ("t", "c"),
        ),
        (FUNCTION, ("app.f_v1(TEXT)", "\nBEGIN RETURN 1; END;\n")),
        (
            "CREATE OR REPLACE FUNCTION f() RETURNS INT AS $$ 1 $$;",
            ("f()", " 1 "),
        ),
        (
            (
                "CREATE OR REPLACE FUNCTION f(p_a TEXT, p_b NUMERIC(10, 2),"
                " DOUBLE) RETURNS INT AS $$ 1 $$;"
            ),
            ("f(TEXT, NUMERIC(10, 2), DOUBLE)", " 1 "),
        ),
    ],
)
async def test_in_place_reads_the_catalog(
    statement: str, args: tuple[object, ...]
) -> None:
    """Tables, indexes, columns and functions are looked up by name."""
    conn = _conn(in_place=True)

    assert await _in_place(conn, statement) is True
    assert conn.fetchval.await_args.args[1:] == args


@pytest.mark.parametrize(
    "statement",
    [
        "DO $$ BEGIN END $$;",
        "SET LOCAL lock_timeout = '2s';",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c INT, DROP COLUMN d;",
    ],
)
async def test_other_statements_always_run(statement: str) -> None:
    """A statement grelmicro cannot check runs every time."""
    conn = _conn(in_place=True)

    assert await _in_place(conn, statement) is False


async def test_apply_runs_every_statement_in_a_savepoint() -> None:
    """An owner runs each statement, and reads no catalog."""
    conn = _conn(in_place=True)
    _Savepoint.taken = 0
    sql = (
        "CREATE TABLE IF NOT EXISTS t (a INT);"
        "CREATE INDEX IF NOT EXISTS t_idx ON t (a);"
        "SET LOCAL x = 1;"
    )

    await _apply_schema(conn, sql)

    assert [call.args[0] for call in conn.execute.await_args_list] == [
        "CREATE TABLE IF NOT EXISTS t (a INT);",
        "CREATE INDEX IF NOT EXISTS t_idx ON t (a);",
        "SET LOCAL x = 1;",
    ]
    assert _Savepoint.taken == len(conn.execute.await_args_list)
    conn.fetchval.assert_not_awaited()


async def test_refused_statement_in_place_is_skipped() -> None:
    """A statement refused for a missing right is skipped when in place."""
    conn = _conn(in_place=True)
    conn.execute.side_effect = [_PrivilegeError("must be owner"), None]

    await _apply_schema(
        conn,
        "CREATE TABLE IF NOT EXISTS t (a INT);SET LOCAL x = 1;",
    )

    assert conn.execute.await_count == len(("table", "set"))
    conn.fetchval.assert_awaited_once()


async def test_missing_right_names_the_sql_to_run() -> None:
    """A refused statement keeps its error, with a note holding the SQL."""
    conn = _conn()
    conn.execute.side_effect = _PrivilegeError(
        "permission denied for schema public"
    )
    sql = "CREATE TABLE IF NOT EXISTS t (a INT);"

    with pytest.raises(_PrivilegeError, match="permission denied") as caught:
        await _apply_schema(conn, sql)

    (note,) = caught.value.__notes__
    assert "Run this SQL as the schema owner" in note
    assert note.endswith(sql)


async def test_other_errors_pass_unchanged() -> None:
    """An error that is not a missing right gets no note."""
    conn = _conn()
    conn.execute.side_effect = RuntimeError("connection lost")

    with pytest.raises(RuntimeError, match="connection lost") as caught:
        await _apply_schema(conn, "CREATE TABLE IF NOT EXISTS t (a INT);")

    assert getattr(caught.value, "__notes__", None) is None
    conn.fetchval.assert_not_awaited()


async def test_function_with_open_arguments_always_runs() -> None:
    """A function whose argument list never closes is never taken as in place."""
    conn = _conn(in_place=True)
    statement = "CREATE OR REPLACE FUNCTION f(p INT RETURNS INT AS DQ 1 DQ"

    assert await _in_place(conn, statement.replace("DQ", "$" + "$")) is False
    conn.fetchval.assert_not_awaited()
