"""The request transaction on a real Postgres, each framework served in process.

One test body per row of the design's HTTP behavior table, run on FastAPI,
Litestar and Starlette. A rollback is proven by the work being gone and a
retry with the same key and body running once more. A commit is proven by
the work being there and the retry replaying it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from typing import TYPE_CHECKING, Any

import asyncpg
import httpx
import pytest

from tests.http_transaction.apps import FRAMEWORKS, MAX_RESPONSE, build

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

pytestmark = [
    pytest.mark.integration,
    pytest.mark.xdist_group("http_transaction"),
    pytest.mark.timeout(60, func_only=True),
]

REPLAYED = "idempotent-replayed"
"""The header a replay carries."""


@contextlib.asynccontextmanager
async def _lifespan(app: Any) -> AsyncGenerator[None]:  # noqa: ANN401
    """Run the app's startup and shutdown around the block."""
    if hasattr(app, "router") and hasattr(app.router, "lifespan_context"):
        async with app.router.lifespan_context(app):
            yield
    else:
        async with app.lifespan():
            yield


@contextlib.asynccontextmanager
async def _running(app: Any) -> AsyncGenerator[None]:  # noqa: ANN401
    """Keep the app started, its startup and shutdown in one task of their own.

    A fixture's setup and teardown run in two tasks, and a lifespan has to
    end in the task it began in.
    """
    ready = asyncio.Event()
    stop = asyncio.Event()

    async def run() -> None:
        async with _lifespan(app):
            ready.set()
            await stop.wait()

    task = asyncio.create_task(run())
    started = asyncio.create_task(ready.wait())
    await asyncio.wait({task, started}, return_when=asyncio.FIRST_COMPLETED)
    if task.done():
        started.cancel()
        await task
    try:
        yield
    finally:
        stop.set()
        await task


class Served:
    """One framework's app, open, with a client and the database."""

    def __init__(self, framework: str, app: Any, dsn: str) -> None:  # noqa: ANN401
        """Hold the app."""
        self.framework = framework
        self.app = app
        self.dsn = dsn

    async def post(
        self,
        key: str | None,
        body: Any = None,  # noqa: ANN401
        *,
        mode: str = "",
        path: str = "/orders",
        method: str = "POST",
    ) -> httpx.Response:
        """Send one request, the mode in a header that is not part of the key."""
        headers = {} if key is None else {"Idempotency-Key": key}
        if mode:
            headers["x-mode"] = mode
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=self.app, raise_app_exceptions=False
            ),
            base_url="http://test",
        ) as client:
            return await client.request(
                method,
                path,
                content=json.dumps(body if body is not None else {}),
                headers={**headers, "content-type": "application/json"},
            )

    async def fetchval(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
        """Run one query on a connection of its own."""
        conn = await asyncpg.connect(self.dsn)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    async def orders(self, ref: str) -> int:
        """Return how many orders of `ref` are committed."""
        return await self.fetchval(
            "SELECT count(*) FROM orders WHERE ref = $1", ref
        )

    async def events(self, ref: str, *, wait: float = 2.0) -> list[str]:
        """Return the events of `ref`, once at least one landed or `wait` ran out."""
        deadline = asyncio.get_running_loop().time() + wait
        while True:
            conn = await asyncpg.connect(self.dsn)
            try:
                rows = await conn.fetch(
                    "SELECT event FROM events WHERE ref = $1 ORDER BY seq", ref
                )
            finally:
                await conn.close()
            if rows or asyncio.get_running_loop().time() > deadline:
                return [row["event"] for row in rows]
            await asyncio.sleep(0.05)

    async def edit_record(self, ref: str, sql: str) -> None:
        """Change the committed record whose stored body names `ref`."""
        await self.fetchval(
            f"UPDATE grelmicro_idempotency SET {sql} "  # noqa: S608
            "WHERE position($1::bytea in response) > 0",
            ref.encode(),
        )

    async def locked(self) -> bool:
        """Return whether a transaction holds an advisory lock."""
        return bool(
            await self.fetchval(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND granted"
            )
        )


@pytest.fixture(scope="module", params=FRAMEWORKS)
async def served(
    request: pytest.FixtureRequest, dsn: str
) -> AsyncIterator[Served]:
    """Return one framework's app, open for the whole module."""
    app = build(request.param, dsn)
    async with _running(app):
        yield Served(request.param, app, dsn)


def _ref() -> str:
    return uuid.uuid4().hex


async def _runs_once_more(served: Served, ref: str) -> None:
    """Check a retry with the same key and body runs, since nothing was kept."""
    retry = await served.post(ref, {"ref": ref})
    assert retry.status_code == 201, retry.text  # noqa: PLR2004
    assert REPLAYED not in retry.headers
    assert await served.orders(ref) == 1


class TestCommit:
    """A returned response commits the work and the record together."""

    async def test_replays_the_first_response_byte_for_byte(
        self, served: Served
    ) -> None:
        """A retry replays, and another body is refused."""
        # Arrange
        ref = _ref()

        # Act
        first = await served.post(ref, {"ref": ref})
        again = await served.post(ref, {"ref": ref})
        other = await served.post(ref, {"ref": ref, "amount": 2})

        # Assert
        assert first.status_code == 201, first.text  # noqa: PLR2004
        assert REPLAYED not in first.headers
        assert again.status_code == 201  # noqa: PLR2004
        assert again.headers[REPLAYED] == "true"
        assert again.content == first.content
        assert other.status_code == 422  # noqa: PLR2004
        assert await served.orders(ref) == 1

    async def test_commits_before_the_first_byte(self, served: Served) -> None:
        """When the response starts, another connection already sees the work."""
        # Arrange
        ref = _ref()
        seen: list[int] = []
        sent: list[dict[str, Any]] = []
        body = json.dumps({"ref": ref}).encode()
        delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": False,
                }
            await asyncio.sleep(3600)
            return {"type": "http.disconnect"}  # pragma: no cover

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                seen.append(await served.orders(ref))
            sent.append(message)

        # Act
        await served.app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/orders",
                "raw_path": b"/orders",
                "root_path": "",
                "query_string": b"",
                "server": ("test", 80),
                "client": ("127.0.0.1", 5000),
                "headers": [
                    (b"host", b"test"),
                    (b"idempotency-key", ref.encode()),
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            },
            receive,
            send,
        )

        # Assert
        assert sent[0]["status"] == 201  # noqa: PLR2004
        assert seen == [1]

    async def test_a_returned_refusal_commits_and_replays(
        self, served: Served
    ) -> None:
        """A returned `409` is remembered with its work."""
        ref = _ref()
        first = await served.post(ref, {"ref": ref}, mode="return409")
        again = await served.post(ref, {"ref": ref})
        assert first.status_code == 409  # noqa: PLR2004
        assert again.status_code == 409  # noqa: PLR2004
        assert again.headers[REPLAYED] == "true"
        assert await served.orders(ref) == 1

    async def test_a_returned_stream_is_held_and_stored(
        self, served: Served
    ) -> None:
        """A stream returned at runtime is held whole and replayed."""
        ref = _ref()
        first = await served.post(ref, {"ref": ref}, mode="stream")
        again = await served.post(ref, {"ref": ref})
        assert first.status_code == 201  # noqa: PLR2004
        assert first.json()["streamed"] > 0
        assert again.content == first.content
        assert again.headers[REPLAYED] == "true"

    async def test_a_keyless_request_commits_and_stores_nothing(
        self, served: Served
    ) -> None:
        """Without a key, the work commits and a retry runs again."""
        ref = _ref()
        first = await served.post(None, {"ref": ref})
        again = await served.post(None, {"ref": ref})
        assert first.status_code == again.status_code == 201  # noqa: PLR2004
        assert await served.orders(ref) == 2  # noqa: PLR2004

    async def test_background_tasks_run_after_the_commit(
        self, served: Served
    ) -> None:
        """They see the order, and the request connection is back in the pool."""
        ref = _ref()
        response = await served.post(ref, {"ref": ref}, mode="bg")
        assert response.status_code == 201  # noqa: PLR2004
        events = await served.events(ref)
        assert [event for event in events if "background" in event] == [
            "background:1:released"
        ]
        if served.framework == "fastapi":
            assert events == ["function-teardown", "background:1:released"]

    async def test_an_expired_record_is_taken_over(
        self, served: Served
    ) -> None:
        """A retry past the record's lifetime runs again."""
        ref = _ref()
        await served.post(ref, {"ref": ref})
        await served.edit_record(
            ref, "expires_at = now() - interval '1 second'"
        )
        again = await served.post(ref, {"ref": ref})
        assert again.status_code == 201  # noqa: PLR2004
        assert REPLAYED not in again.headers
        assert await served.orders(ref) == 2  # noqa: PLR2004

    async def test_an_unreadable_record_is_refused(
        self, served: Served
    ) -> None:
        """A record in another format answers `503` and never runs the route."""
        ref = _ref()
        await served.post(ref, {"ref": ref})
        await served.edit_record(ref, "response = '\\x09'::bytea || response")
        again = await served.post(ref, {"ref": ref})
        assert again.status_code == 503  # noqa: PLR2004
        assert again.headers["retry-after"] == "1"
        assert await served.orders(ref) == 1


RAISES = {
    "fastapi": [
        ("raise_http", 409),
        ("raise_starlette", 409),
        ("raise_value", 500),
        ("domain200", 200),
        ("late200", 200),
        ("teapot", 418),
        ("early403", 403),
        ("late409", 409),
    ],
    "litestar": [
        ("raise_http", 409),
        ("raise_value", 500),
        ("domain200", 200),
        ("teapot", 418),
        ("sibling409", 409),
        ("guard", 401),
        ("before", 409),
    ],
    "starlette": [
        ("raise_http", 409),
        ("raise_value", 500),
        ("domain200", 200),
        ("teapot", 418),
    ],
}
"""Each raise path a framework offers, and the status its handler answers."""


class TestRollback:
    """A raise, or a returned server error, rolls back and is forgotten."""

    async def test_every_raise_path_rolls_back(self, served: Served) -> None:
        """Nothing commits, the handler's answer is sent, and a retry runs once."""
        for mode, status in RAISES[served.framework]:
            # Arrange
            ref = _ref()

            # Act
            response = await served.post(ref, {"ref": ref}, mode=mode)

            # Assert
            assert response.status_code == status, (mode, response.text)
            assert await served.orders(ref) == 0, mode
            await _runs_once_more(served, ref)
        assert await served.orders("late") == 0
        assert await served.orders("sibling") == 0

    async def test_a_body_validation_failure_rolls_back(
        self, served: Served
    ) -> None:
        """A body the framework refuses leaves nothing behind."""
        # Arrange
        ref = _ref()

        # Act
        response = await served.post(ref, [ref])

        # Assert
        assert response.status_code in {400, 422, 500}, response.text
        await _runs_once_more(served, ref)

    async def test_a_raise_in_a_mounted_app_rolls_back(
        self, served: Served
    ) -> None:
        """A sub-app's own handler marks the transaction too."""
        if served.framework == "litestar":
            pytest.skip("A Litestar mount is refused at install.")
        # Arrange
        ref = _ref()

        # Act
        first = await served.post(ref, {"ref": ref}, path="/sub/orders")
        again = await served.post(ref, {"ref": ref}, path="/sub/orders")

        # Assert
        assert first.status_code == again.status_code == 200  # noqa: PLR2004
        assert first.json() == {"sub": True}
        assert REPLAYED not in again.headers
        assert await served.orders(ref) == 0

    async def test_a_returned_server_error_rolls_back(
        self, served: Served
    ) -> None:
        """A returned `503` is sent as is and forgotten."""
        ref = _ref()
        response = await served.post(ref, {"ref": ref}, mode="return503")
        assert response.status_code == 503  # noqa: PLR2004
        assert await served.orders(ref) == 0
        await _runs_once_more(served, ref)

    @pytest.mark.parametrize(
        ("mode", "status"),
        [("cookie", 500), ("cookie409", 409), ("big", 500), ("big400", 400)],
    )
    async def test_a_response_that_cannot_be_stored_rolls_back(
        self,
        served: Served,
        mode: str,
        status: int,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A success becomes `500`, an error is sent as is, and nothing commits."""
        # Arrange
        ref = _ref()

        # Act
        with caplog.at_level(logging.ERROR, logger="grelmicro"):
            response = await served.post(ref, {"ref": ref}, mode=mode)

        # Assert
        assert response.status_code == status
        if status == 500:  # noqa: PLR2004
            assert "transaction-failed" in response.text
        if mode == "big400":
            assert len(response.content) > MAX_RESPONSE
        assert await served.orders(ref) == 0
        assert any(
            "rolled back" in record.getMessage() for record in caplog.records
        )
        await _runs_once_more(served, ref)

    @pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "keyless"])
    async def test_a_caught_database_error_sends_the_refusal(
        self, served: Served, *, keyed: bool
    ) -> None:
        """An error caught without a savepoint keeps nothing, and the `409` is sent as is."""
        # Arrange
        ref = _ref()
        key = ref if keyed else None

        # Act
        first = await served.post(key, {"ref": ref}, mode="caught409")
        again = await served.post(key, {"ref": ref}, mode="caught409")

        # Assert
        assert first.status_code == again.status_code == 409, first.text  # noqa: PLR2004
        assert first.json() == again.json() == {"taken": True}
        assert REPLAYED not in again.headers
        assert await served.orders(ref) == 0

    @pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "keyless"])
    async def test_a_caught_database_error_never_reads_as_success(
        self, served: Served, *, keyed: bool
    ) -> None:
        """A success returned after the error becomes `500`, since nothing was kept."""
        # Arrange
        ref = _ref()

        # Act
        response = await served.post(
            ref if keyed else None, {"ref": ref}, mode="caught201"
        )

        # Assert
        assert response.status_code == 500  # noqa: PLR2004
        assert "transaction-failed" in response.text
        assert await served.orders(ref) == 0
        if keyed:
            await _runs_once_more(served, ref)

    @pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "keyless"])
    async def test_a_savepoint_lets_the_route_go_on(
        self, served: Served, *, keyed: bool
    ) -> None:
        """An error caught inside `conn.transaction()` keeps the rest of the work."""
        # Arrange
        ref = _ref()
        key = ref if keyed else None

        # Act
        first = await served.post(key, {"ref": ref}, mode="savepoint409")
        again = await served.post(key, {"ref": ref}, mode="savepoint409")

        # Assert
        assert first.status_code == again.status_code == 409, first.text  # noqa: PLR2004
        if keyed:
            assert again.headers[REPLAYED] == "true"
            assert await served.orders(ref) == 1
        else:
            assert await served.orders(ref) == 2  # noqa: PLR2004

    async def test_a_failed_commit_answers_500_and_runs_no_task(
        self, served: Served
    ) -> None:
        """A deferred constraint fails the commit, and the retry runs once."""
        ref = _ref()
        response = await served.post(ref, {"ref": ref}, mode="commitfail")
        assert response.status_code == 500  # noqa: PLR2004
        assert "transaction-failed" in response.text
        assert await served.orders(ref) == 0
        events = await served.events(ref, wait=0.3)
        assert not [event for event in events if "background" in event]
        await _runs_once_more(served, ref)


class TestDuplicates:
    """Two requests with one key at once."""

    async def test_a_duplicate_in_flight_gets_409_then_replays(
        self, served: Served
    ) -> None:
        """The duplicate is refused at once, the retry after replays."""
        # Arrange
        ref = _ref()
        first = asyncio.create_task(
            served.post(ref, {"ref": ref}, mode="sleep1.0")
        )
        while not await served.locked():  # noqa: ASYNC110
            await asyncio.sleep(0.02)

        # Act
        started = asyncio.get_running_loop().time()
        duplicate = await served.post(ref, {"ref": ref})
        other = await served.post(ref, {"ref": ref, "amount": 3})
        took = asyncio.get_running_loop().time() - started
        done = await first
        after = await served.post(ref, {"ref": ref})
        reused = await served.post(ref, {"ref": ref, "amount": 3})

        # Assert
        assert duplicate.status_code == other.status_code == 409  # noqa: PLR2004
        assert duplicate.headers["retry-after"] == "1"
        assert took < 0.5  # noqa: PLR2004
        assert done.status_code == 201  # noqa: PLR2004
        assert after.headers[REPLAYED] == "true"
        assert after.content == done.content
        assert reused.status_code == 422  # noqa: PLR2004
        assert await served.orders(ref) == 1


class TestRefusals:
    """What the middleware answers before any connection."""

    async def test_a_method_no_component_covers_answers_500(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The accessor on an uncovered method fails and is logged."""
        if served.framework == "fastapi":
            pytest.skip("FastAPI refuses such a route at install.")
        with caplog.at_level(logging.ERROR, logger="grelmicro"):
            response = await served.post(None, {}, method="PUT")
        assert response.status_code == 500  # noqa: PLR2004
        assert any(
            "asked for the transaction connection" in record.getMessage()
            for record in caplog.records
        )


async def test_a_full_pool_answers_503(dsn: str) -> None:
    """With the only connection held, a request waits `pool_timeout`, then `503`."""
    from grelmicro.providers.postgres import PostgresProvider  # noqa: PLC0415

    # Arrange
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1)
    try:
        provider = PostgresProvider.from_client(pool, table_names="prefixed")
        app = build("starlette", dsn, source=provider, pool_timeout=0.3)
        async with _lifespan(app):
            served = Served("starlette", app, dsn)
            ref = _ref()
            held = asyncio.create_task(
                served.post(ref, {"ref": ref}, mode="sleep1.0")
            )
            while not await served.locked():  # noqa: ASYNC110
                await asyncio.sleep(0.02)

            # Act
            keyed = await served.post(_ref(), {"ref": "other"})
            keyless = await served.post(None, {"ref": "other"})
            done = await held

        # Assert
        assert keyed.status_code == keyless.status_code == 503  # noqa: PLR2004
        assert keyed.headers["retry-after"] == "1"
        assert "transaction-unavailable" in keyless.text
        assert done.status_code == 201  # noqa: PLR2004
    finally:
        await pool.close()


@pytest.mark.parametrize("aborted", [False, True], ids=["live", "aborted"])
async def test_the_commit_reads_its_own_tag(dsn: str, *, aborted: bool) -> None:
    """`COMMIT` answers `ROLLBACK` on an aborted transaction, and the connection goes back clean."""
    from grelmicro.http._transaction import (  # noqa: PLC0415
        RequestTransaction,
        TransactionAbortedError,
    )

    # Arrange
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1)
    loop = asyncio.get_running_loop()
    complaints: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: complaints.append(context))
    ref = _ref()
    try:
        transaction = RequestTransaction(pool, timeout=1.0)
        conn = await transaction.connection()
        pid = conn.get_server_pid()
        await conn.execute("INSERT INTO orders (ref) VALUES ($1)", ref)
        async with conn.transaction():
            await conn.execute("INSERT INTO orders (ref) VALUES ($1)", ref)
        if aborted:
            with contextlib.suppress(asyncpg.DataError):
                await conn.execute("SELECT 1 / 0")

        # Act
        if aborted:
            with pytest.raises(TransactionAbortedError):
                await transaction.end(commit=True)
        else:
            await transaction.end(commit=True)

        # Assert
        async with pool.acquire() as again:
            assert again.get_server_pid() == pid
            assert not again.is_in_transaction()
            count = await again.fetchval(
                "SELECT count(*) FROM orders WHERE ref = $1", ref
            )
            async with again.transaction():
                assert await again.fetchval("SELECT 1") == 1
        assert count == (0 if aborted else 2)
        assert complaints == []
    finally:
        loop.set_exception_handler(previous)
        await pool.close()
