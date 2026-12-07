"""One Postgres for the request transaction tests.

Every test here carries `pytest.mark.xdist_group("http_transaction")`, so
`--dist loadgroup` sends them all to one worker, which starts one
container.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import asyncpg
import pytest

from tests.http_transaction.apps import SCHEMA

if TYPE_CHECKING:
    from collections.abc import Iterator


async def _create(dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(SCHEMA)
    finally:
        await conn.close()


@pytest.fixture(scope="package")
def dsn() -> Iterator[str]:
    """Start Postgres and create the tables the apps write to."""
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        url = f"postgresql://test:test@localhost:{port}/test"
        asyncio.run(_create(url))
        yield url
