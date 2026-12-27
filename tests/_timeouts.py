"""Keep a worker's session teardown out of its last test's timeout.

pytest-timeout times a test from its setup to its teardown unless the
marker says `func_only=True`. The last test a worker runs also ends every
session fixture in its teardown, such as the Redis Cluster containers. So a
test with a short timeout that happens to run last fails while containers
another test started are still being removed.
"""

from __future__ import annotations

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> None:
    """Stop the last test's timer before the session fixtures end."""
    if nextitem is None:
        item.config.hook.pytest_timeout_cancel_timer(item=item)
