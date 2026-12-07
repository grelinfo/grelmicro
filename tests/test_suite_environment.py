"""The suite declares the `test` tier for fixtures of every scope.

A module-scoped fixture is set up before any function-scoped one, so a
tier declared per test reaches it too late. An app it opened would then
run undeclared, and report every memory-backed pattern still recorded,
such as one a test module built at import.
"""

from collections.abc import AsyncIterator

import pytest

from grelmicro import Grelmicro
from grelmicro.idempotency import Idempotency


@pytest.fixture(scope="module")
async def opened() -> AsyncIterator[Grelmicro]:
    """Open an app with a memory-backed pattern recorded before it."""
    pattern = Idempotency("suite")
    micro = Grelmicro()
    async with micro:
        yield micro
    del pattern


def test_a_module_scoped_fixture_runs_in_the_test_tier(
    opened: Grelmicro,
) -> None:
    """The app opened by the fixture reads the `test` tier."""
    assert opened.environment == "test"
