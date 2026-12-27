"""grelmicro Test Config."""

import logging
import os
from collections.abc import AsyncIterator, Generator
from typing import Any

import pytest
import structlog
from loguru import logger as loguru_logger

from grelmicro import _config, _environment
from grelmicro.clock import VirtualClock
from grelmicro.log import _queue as log_queue
from tests import _open_stores

pytest_plugins = [
    "tests._redis_cluster",
    "tests._redis_sentinel",
    "tests._timeouts",
]
"""The Redis Cluster, Valkey Cluster and Redis Sentinel fixtures, and the
hook that keeps a worker's session teardown out of its last test's timeout.
"""

os.environ.setdefault("TESTCONTAINERS_RYUK_PRIVILEGED", "true")
"""Run Ryuk, the container testcontainers cleans up with, privileged.

Ryuk reads the container runtime through its socket. On a host that
enforces SELinux, such as rootless Podman on Fedora, an unprivileged
container may not use that socket: Ryuk exits a second after it starts,
every container start then waits on a Ryuk that never answers, and the
integration tier fails with refused connections. Privileged, Ryuk reaches
the socket there and on Docker alike. Only the environment variable
overrides this default: a ryuk.container.privileged value in
~/.testcontainers.properties is read after it, so it no longer applies.
"""


@pytest.fixture
async def clock() -> AsyncIterator[VirtualClock]:
    """Install a `VirtualClock` for the test and yield it.

    Time-dependent primitives read `grelmicro.clock.monotonic` and `sleep`
    through the clock seam, so under this fixture they advance only when the
    test calls `clock.advance(...)`, with no real waiting. Use it instead of
    `async with VirtualClock() as clock:`.
    """
    async with VirtualClock() as virtual_clock:
        yield virtual_clock


@pytest.fixture(autouse=True)
def _opt_in_env_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable the Environmental config path for all tests by default.

    Env reads run by default, so this pins the flag against a
    ``GREL_ENV_LOAD=0`` inherited from the shell. Tests that exercise the
    OFF behavior set it to ``0``. Tests of the unset default delete it with
    ``monkeypatch.delenv("GREL_ENV_LOAD", raising=False)``.
    """
    monkeypatch.setenv("GREL_ENV_LOAD", "true")


@pytest.fixture(scope="session", autouse=True)
def _declare_test_environment() -> Generator[None]:
    """Declare the tier so the backend scope check stays quiet by default.

    The suite wires memory backends everywhere, which an undeclared
    environment reports once per app, and `filterwarnings = ["error"]` turns
    every report into a failure. Declaring `test` is what the docs ask of a
    test suite, so the suite does it. Tests that exercise the check set
    `GREL_ENVIRONMENT` themselves or pass `environment=`.

    It is declared for the whole session, so a module-scoped fixture, set
    up before any function-scoped one, opens its app in the `test` tier
    too. Undeclared, that app would report every pattern recorded before
    it, such as one a test module built at import.
    """
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("GREL_ENVIRONMENT", "test")
        yield


@pytest.fixture(scope="session", autouse=True)
def _track_idempotency_stores() -> Generator[None]:
    """Record every Postgres idempotency store a test opens."""
    with _open_stores.track_opens():
        yield


@pytest.fixture(autouse=True)
def _no_idempotency_store_left_open(
    request: pytest.FixtureRequest,
) -> Generator[None]:
    """Fail a test that leaves a Postgres idempotency store open.

    The store's cleanup task would stay on the shared event loop and stall
    a later test that advances a `VirtualClock`. A store a wider fixture
    opened is set up before this one, so it is not counted.
    """
    with _open_stores.watching():
        yield
    left = _open_stores.left_open()
    if left:
        _open_stores.stop_cleanup(left)
        pytest.fail(
            f"{request.node.nodeid} left {len(left)} Postgres idempotency "
            "store(s) open. Close every store a test opens."
        )


@pytest.fixture(autouse=True)
def _no_recorded_patterns() -> None:
    """Start each test with no pattern waiting for the backend check.

    A pattern holding a memory backend is kept until an app checks it, so
    one left alive by an earlier test would be reported by the next app
    that opens in `production`.
    """
    _environment._recorded.clear()
    _environment._reported_constructions.clear()


@pytest.fixture(autouse=True)
def _no_leaked_log_backend() -> Generator[None]:
    """Take out a log sink bound to another test's stream.

    A backend writes to the stream it was handed when it was configured,
    and under `capsys` that stream belongs to the test that configured it.
    Any test that calls `configure()` leaves one behind, and the next test
    to assert on `capsys` reads nothing back, because the record went to a
    stream pytest stopped capturing when the other test ended.

    `tests/logging` asks for `reset_backend` and is safe. Every other
    directory configures logging without it, which is most of the suite,
    so the guard belongs here rather than in each of them.
    """
    loguru_logger.configure(handlers=[], patcher=lambda _record: None)
    structlog.reset_defaults()
    root = logging.getLogger()
    old_handlers = root.handlers.copy()
    old_level = root.level
    # pytest owns the capture handler it installs before fixtures run, and
    # dropping it loses the setup phase of every failure report.
    root.handlers[:] = [
        handler
        for handler in root.handlers
        if type(handler).__module__.startswith("_pytest")
    ]

    yield

    loguru_logger.remove()
    loguru_logger.configure(patcher=lambda _record: None)
    structlog.reset_defaults()
    root.handlers[:] = old_handlers
    # `install_root` sets the root level with the handler, so a test that
    # configured WARNING would drop the next test's INFO records before
    # any handler saw them, and `capsys` would read back nothing.
    root.setLevel(old_level)


@pytest.fixture(autouse=True)
def _no_leaked_log_queue() -> Generator[None]:
    """Take out a log queue a test left installed.

    `configure(queue_enabled=True)` starts a writer that lives until the
    process ends, and a snippet or a component test can leave one behind.
    The next test to configure logging would bind the sink to that writer,
    which holds the stream of the test that started it, and read nothing
    back from `capsys`.

    Taking one out on the way in as well as on the way out is what makes
    that impossible rather than unlikely. A writer installed at import
    time, or left by a teardown that did not run, reaches the next test
    otherwise, and `install_if_absent` keeps it rather than replacing it.
    """
    log_queue.uninstall()

    yield

    log_queue.uninstall()


@pytest.fixture(autouse=True)
def _reset_ignored_env_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the process-wide ignored-variable report state.

    A report is deduplicated for the life of the process and queued until
    logging is configured. Without a reset, a report made in one test would
    be missing from, or surface in, another.
    """
    _config._warned_ignored_env.clear()
    _config._pending_ignored_env.clear()
    _config._pending_reports.clear()
    _config._reported_service_links.clear()
    _environment._reported_unknown.clear()
    _environment._undeclared_queued.clear()
    monkeypatch.setattr(_config, "_logging_configured", False)


_running: list[pytest.Item | None] = [None]
"""The test being set up or run, read by the container guard."""


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Note the test about to run, before any of its fixtures start."""
    _running[0] = item


@pytest.fixture(scope="session", autouse=True)
def _containers_only_in_the_integration_tier() -> Generator[None]:
    """Fail a test that starts a container without the `integration` mark.

    Such a test errors in the unit tier wherever Docker is missing, far from
    its cause. The check runs when the container is built, so it also covers a
    container a module or session fixture starts for its first test.
    """
    from testcontainers.core.container import DockerContainer  # noqa: PLC0415

    init = DockerContainer.__init__

    def guarded(self: DockerContainer, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        item = _running[0]
        if item is not None and item.get_closest_marker("integration") is None:
            pytest.fail(
                f"{item.nodeid} starts a container but is not marked "
                "integration. Mark it `@pytest.mark.integration`."
            )
        init(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(DockerContainer, "__init__", guarded)
        yield
