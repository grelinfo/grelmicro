"""Give a worker's session teardown its own budget, apart from its last test.

pytest-timeout times a test from its setup to its teardown unless the
marker says `func_only=True`. The last test a worker runs also ends every
session fixture in its teardown, such as the Redis Cluster containers. So a
test with a short timeout that happens to run last failed while containers
another test started were still being removed.

The last test's own fixtures still end under its own timeout. The session
fixtures then end under the suite's global timeout, so a hung teardown
still fails, and a short marker no longer covers it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from pytest_timeout import _get_item_settings, get_env_settings

if TYPE_CHECKING:
    from _pytest.nodes import Node


class _SessionOnly:
    """Stands for a next test that shares only the session with `item`.

    pytest tears down every node a next test does not descend from, so
    passing this one ends the item's own fixtures and keeps the session's.
    """

    def __init__(self, item: pytest.Item) -> None:
        self._chain = item.listchain()[:1]

    def listchain(self) -> list[Node]:
        return self._chain


def _time_the_session_teardown(item: pytest.Item, timeout: float) -> None:
    """Replace the last test's timer with the session teardown's budget."""
    hook = item.config.hook
    settings = _get_item_settings(item)._replace(timeout=timeout)
    hook.pytest_timeout_cancel_timer(item=item)
    hook.pytest_timeout_set_timer(item=item, settings=settings)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> None:
    """End the last test's own fixtures, then time the session's apart."""
    if nextitem is not None:
        return
    own = _get_item_settings(item)
    budget = get_env_settings(item.config).timeout
    if not own.timeout or own.func_only or not budget:
        return
    state = item.session._setupstate
    try:
        state.teardown_exact(cast("pytest.Item", _SessionOnly(item)))
    except BaseException:
        _time_the_session_teardown(item, budget)
        state.teardown_exact(None)
        raise
    _time_the_session_teardown(item, budget)
