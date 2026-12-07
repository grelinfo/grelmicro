"""The request transaction across real uvicorn servers on one Postgres.

Each server is a subprocess serving `tests.http_transaction.apps`. What
only a real process shows is pinned here: the commit lands before the
client reads a byte, a duplicate on another replica is refused at once, a
process killed before or after the commit leaves exactly one execution,
and background tasks run once the work committed.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import asyncpg
import httpx
import pytest

from tests.http_transaction.apps import FRAMEWORKS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.xdist_group("http_transaction"),
    pytest.mark.timeout(120, func_only=True),
]

ROOT = Path(__file__).resolve().parents[2]
"""The repository root, where the served module imports from."""

REPLAYED = "idempotent-replayed"
"""The header a replay carries."""

HOST = "orders.test"
"""The host every request names, as replicas behind one balancer see it.

The key folds in the authority, so a request and its retry on another
replica share a record only when both carry the same `Host`.
"""

STARTUP = 60.0
"""Seconds a server has to start listening."""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    """One uvicorn process serving one framework's app."""

    def __init__(self, framework: str, dsn: str, log: Path) -> None:
        """Start the process and wait until it listens."""
        self.framework = framework
        self.port = _free_port()
        self._log = log.open("ab")
        self.process = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-m",
                "uvicorn",
                "tests.http_transaction.apps:app",
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ],
            cwd=ROOT,
            env={
                **os.environ,
                "FRAMEWORK": framework,
                "DSN": dsn,
                "PYTHONPATH": str(ROOT),
                "GREL_ENVIRONMENT": "test",
            },
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + STARTUP
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                msg = f"the {framework} server exited, see {log}"
                raise RuntimeError(msg)
            try:
                httpx.get(f"{self.url}/ready", timeout=1)
            except httpx.TransportError:
                time.sleep(0.1)
            else:
                return
        msg = f"the {framework} server did not start, see {log}"  # pragma: no cover
        raise RuntimeError(msg)  # pragma: no cover

    @property
    def url(self) -> str:
        """Return the base URL."""
        return f"http://127.0.0.1:{self.port}"

    def post(
        self,
        ref: str,
        *,
        mode: str = "",
        headers: dict[str, str] | None = None,
        timeout: float = 10,
    ) -> httpx.Response:
        """Send one order with `ref` as its key."""
        sent = {"Idempotency-Key": ref, "Host": HOST, **(headers or {})}
        if mode:
            sent["x-mode"] = mode
        return httpx.post(
            f"{self.url}/orders",
            json={"ref": ref},
            headers=sent,
            timeout=timeout,
        )

    def stop(self, sig: int = signal.SIGTERM) -> None:
        """Stop the process and wait for it."""
        if self.process.poll() is None:
            self.process.send_signal(sig)
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:  # pragma: no cover
                self.process.kill()
                self.process.wait(10)
        self._log.close()


def _query(dsn: str, sql: str, *args: Any) -> Any:  # noqa: ANN401
    async def run() -> Any:  # noqa: ANN401
        conn = await asyncpg.connect(dsn)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    return asyncio.run(run())


def _orders(dsn: str, ref: str) -> int:
    return _query(dsn, "SELECT count(*) FROM orders WHERE ref = $1", ref)


def _locked(dsn: str) -> bool:
    return bool(
        _query(
            dsn,
            "SELECT count(*) FROM pg_locks "
            "WHERE locktype = 'advisory' AND granted",
        )
    )


def _wait_for(check: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture(scope="module")
def logs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return where the servers write their output."""
    return tmp_path_factory.mktemp("servers")


@pytest.fixture(scope="module", params=FRAMEWORKS)
def replicas(
    request: pytest.FixtureRequest, dsn: str, logs: Path
) -> Iterator[tuple[Server, Server]]:
    """Start two servers of one framework on one database."""
    log = logs / f"{request.param}.log"
    first = Server(request.param, dsn, log)
    try:
        second = Server(request.param, dsn, log)
    except BaseException:
        first.stop()
        raise
    yield first, second
    first.stop()
    second.stop()


def _ref() -> str:
    return uuid.uuid4().hex


def test_commits_before_the_client_reads_a_byte(
    replicas: tuple[Server, Server], dsn: str
) -> None:
    """With only the headers in hand, the order is visible to anyone."""
    # Arrange
    server, _ = replicas
    ref = _ref()

    # Act
    with (
        httpx.Client(timeout=10) as client,
        client.stream(
            "POST",
            f"{server.url}/orders",
            json={"ref": ref},
            headers={"Idempotency-Key": ref, "Host": HOST},
        ) as response,
    ):
        seen = _orders(dsn, ref)
        body = response.read()

    # Assert
    assert response.status_code == 201  # noqa: PLR2004
    assert seen == 1
    again = server.post(ref)
    assert again.headers[REPLAYED] == "true"
    assert again.content == body


def test_a_duplicate_on_another_replica_gets_409_at_once(
    replicas: tuple[Server, Server], dsn: str
) -> None:
    """The second replica refuses in milliseconds, then replays."""
    # Arrange
    first, second = replicas
    ref = _ref()
    done: dict[str, httpx.Response] = {}
    thread = threading.Thread(
        target=lambda: done.setdefault("r", first.post(ref, mode="sleep2.0"))
    )
    thread.start()
    assert _wait_for(lambda: _locked(dsn))

    # Act
    started = time.monotonic()
    duplicate = second.post(ref)
    took = time.monotonic() - started
    thread.join()
    after = second.post(ref)

    # Assert
    assert duplicate.status_code == 409  # noqa: PLR2004
    assert duplicate.headers["retry-after"] == "1"
    assert took < 1.0
    assert done["r"].status_code == 201  # noqa: PLR2004
    assert after.headers[REPLAYED] == "true"
    assert after.content == done["r"].content
    assert _orders(dsn, ref) == 1


def test_background_tasks_run_after_the_commit(
    replicas: tuple[Server, Server], dsn: str
) -> None:
    """A task sees the committed order and a released connection."""
    # Arrange
    server, _ = replicas
    ref = _ref()

    # Act
    response = server.post(ref, mode="bg")

    # Assert
    assert response.status_code == 201  # noqa: PLR2004
    assert _wait_for(
        lambda: bool(
            _query(
                dsn,
                "SELECT count(*) FROM events WHERE ref = $1 "
                "AND event = 'background:1:released'",
                ref,
            )
        )
    )


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_kill_before_the_commit_runs_the_work_once_on_retry(
    framework: str, dsn: str, logs: Path
) -> None:
    """Postgres rolls back with the dropped connection, and the retry runs."""
    # Arrange
    server = Server(framework, dsn, logs / f"kill-before-{framework}.log")
    ref = _ref()
    thread = threading.Thread(
        target=lambda: _swallow(lambda: server.post(ref, mode="sleep5.0"))
    )
    thread.start()
    try:
        assert _wait_for(lambda: _locked(dsn))

        # Act
        server.stop(signal.SIGKILL)
        thread.join()
        assert _wait_for(lambda: not _locked(dsn))
    finally:
        server.stop()
    fresh = Server(framework, dsn, logs / f"kill-before-{framework}.log")
    try:
        retry = fresh.post(ref)
    finally:
        fresh.stop()

    # Assert
    assert retry.status_code == 201  # noqa: PLR2004
    assert REPLAYED not in retry.headers
    assert _orders(dsn, ref) == 1


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_kill_after_the_commit_replays_on_retry(
    framework: str, dsn: str, logs: Path
) -> None:
    """The work committed, so the retry from a fresh server replays it."""
    # Arrange
    server = Server(framework, dsn, logs / f"kill-after-{framework}.log")
    ref = _ref()

    # Act
    try:
        with pytest.raises(httpx.HTTPError):
            server.post(ref, headers={"x-test-kill": "after-commit"})
        server.process.wait(10)
    finally:
        server.stop()
    fresh = Server(framework, dsn, logs / f"kill-after-{framework}.log")
    try:
        retry = fresh.post(ref)
    finally:
        fresh.stop()

    # Assert
    assert retry.status_code == 201  # noqa: PLR2004
    assert retry.headers[REPLAYED] == "true"
    assert _orders(dsn, ref) == 1


def _swallow(call: Callable[[], object]) -> None:
    """Run `call`, ignoring the error a killed server leaves the client with."""
    with contextlib.suppress(httpx.HTTPError):
        call()
