"""The suite finds a Postgres idempotency store a test left open."""

from grelmicro.providers.postgres import PostgresProvider
from tests import _open_stores
from tests._postgres import mock_pool


async def test_finds_a_store_left_open_and_forgets_it_once_closed() -> None:
    """A store opened while watched is reported until it closes."""
    # Arrange
    store = PostgresProvider.from_client(
        mock_pool(), table_names="prefixed"
    ).idempotency_backend(auto_migrate=False)

    # Act
    with _open_stores.watching():
        await store.__aenter__()
    left = _open_stores.left_open()
    await store.__aexit__(None, None, None)

    # Assert
    assert left == [store]
    assert _open_stores.left_open() == []


async def test_ignores_a_store_opened_while_not_watched() -> None:
    """A store a wider fixture opened is not the test's to close."""
    # Arrange
    store = PostgresProvider.from_client(
        mock_pool(), table_names="prefixed"
    ).idempotency_backend(auto_migrate=False)

    # Act
    await store.__aenter__()
    with _open_stores.watching():
        left = _open_stores.left_open()
    await store.__aexit__(None, None, None)

    # Assert
    assert left == []
