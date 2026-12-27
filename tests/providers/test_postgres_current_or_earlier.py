"""Tests for a call to a stored function of this release or an earlier one."""

from typing import Any

import pytest
from asyncpg.exceptions import UndefinedFunctionError

from grelmicro._deprecation import PENDING, POSTGRES_EARLIER_FUNCTIONS
from grelmicro.errors import Grelmicro047Warning
from grelmicro.providers.postgres import _CurrentOrEarlierCall


class _Pool:
    """A pool whose database has only the functions named `installed`."""

    def __init__(self, *installed: str) -> None:
        self.installed = installed
        self.calls: list[str] = []

    def _run(self, sql: str) -> str:
        self.calls.append(sql)
        if sql not in self.installed:
            raise UndefinedFunctionError(sql)
        return sql

    async def fetchrow(self, sql: str, *args: Any) -> str:  # noqa: ANN401, ARG002
        return self._run(sql)

    async def execute(self, sql: str, *args: Any) -> None:  # noqa: ANN401, ARG002
        self._run(sql)


async def test_calls_the_function_of_this_release() -> None:
    """With the new function installed, nothing falls back or warns."""
    pool = _Pool("new")
    call = _CurrentOrEarlierCall("new", "old")

    assert await call.fetchrow(pool) == "new"  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    await call.execute(pool)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    assert pool.calls == ["new", "new"]


@pytest.mark.parametrize("method", ["fetchrow", "execute"])
async def test_falls_back_to_the_earlier_function_and_warns(
    method: str,
) -> None:
    """Without the new function, the earlier one runs from then on, with a warning."""
    pool = _Pool("old")
    call = _CurrentOrEarlierCall("new", "old")

    with pytest.warns(Grelmicro047Warning, match="auto_migrate=True"):
        await getattr(call, method)(pool)
    await getattr(call, method)(pool)

    assert pool.calls == ["new", "old", "old"]


@pytest.mark.parametrize("method", ["fetchrow", "execute"])
async def test_raises_when_neither_function_is_there(method: str) -> None:
    """A schema with neither function raises the database error."""
    pool = _Pool()
    call = _CurrentOrEarlierCall("new", "old")

    with (
        pytest.warns(Grelmicro047Warning),
        pytest.raises(UndefinedFunctionError),
    ):
        await getattr(call, method)(pool)
    with pytest.raises(UndefinedFunctionError):
        await getattr(call, method)(pool)


def test_earlier_functions_change_is_pending_for_0_47() -> None:
    """The change is declared, and switches in 0.47.0."""
    assert POSTGRES_EARLIER_FUNCTIONS in PENDING
    assert POSTGRES_EARLIER_FUNCTIONS.category is Grelmicro047Warning
