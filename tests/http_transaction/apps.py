"""One app per framework, run in a request transaction, for the integration tests.

Each app serves `POST /orders`, which writes an order for the `ref` in its
body on the transaction connection, then does what the `mode` query
parameter asks: raise one way or another, answer a status, hold a cookie,
sleep, fail its commit, catch a database error with or without a savepoint,
or start a background task. The same module is
served by uvicorn in a subprocess, which reads `FRAMEWORK` and `DSN` from
the environment and builds `app`.

`KillSwitch` sits outside everything. Asked by a request header, it kills
the process the moment the response starts, which is after the commit.

Annotations are not postponed: FastAPI and Litestar read them at runtime,
and the handlers are built inside functions.
"""

import asyncio
import os
import signal
from collections.abc import AsyncIterator
from typing import Annotated, Any

import asyncpg

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id serial PRIMARY KEY, ref text NOT NULL, amount int
);
CREATE TABLE IF NOT EXISTS parents (id int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS children (
    parent int REFERENCES parents (id) DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE IF NOT EXISTS events (
    seq bigserial PRIMARY KEY, ref text NOT NULL, event text NOT NULL
);
"""
"""The tables the apps write to."""

FRAMEWORKS = ("fastapi", "litestar", "starlette")
"""The frameworks every test runs on."""

MAX_RESPONSE = 4096
"""The largest response the apps hold until the commit."""


async def log_event(dsn: str, ref: str, event: str) -> None:
    """Record what happened to `ref`, on a connection of its own."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO events (ref, event) VALUES ($1, $2)", ref, event
        )
    finally:
        await conn.close()


async def background(dsn: str, ref: str, conn: asyncpg.Connection) -> None:
    """Record whether the committed order is visible and the request connection usable."""
    reader = await asyncpg.connect(dsn)
    try:
        seen = await reader.fetchval(
            "SELECT count(*) FROM orders WHERE ref = $1", ref
        )
    finally:
        await reader.close()
    try:
        await conn.fetchval("SELECT 1")
        use = "usable"
    except asyncpg.InterfaceError:
        use = "released"
    await log_event(dsn, ref, f"background:{seen}:{use}")


async def work(
    conn: asyncpg.Connection, data: dict[str, Any], mode: str
) -> int:
    """Write the order, and what the mode adds to it."""
    order = await conn.fetchval(
        "INSERT INTO orders (ref, amount) VALUES ($1, $2) RETURNING id",
        data["ref"],
        data.get("amount"),
    )
    if mode == "commitfail":
        await conn.execute("INSERT INTO children (parent) VALUES (999)")
    if mode.startswith(("caught", "savepoint")):
        try:
            if mode.startswith("savepoint"):
                async with conn.transaction():
                    await conn.execute("SELECT 1 / 0")
            else:
                await conn.execute("SELECT 1 / 0")
        except asyncpg.DataError:
            pass
    if mode.startswith("sleep"):
        await asyncio.sleep(float(mode.removeprefix("sleep")))
    return order


class DomainError(Exception):
    """Raised by an endpoint, answered `200` by the app's handler."""


class LateError(Exception):
    """Raised by an endpoint, answered by a handler registered after install."""


class SubError(Exception):
    """Raised in a mounted sub-app, answered there."""


class KillSwitch:
    """Kills the process when a response starts, if the request asks."""

    def __init__(self, app: Any) -> None:  # noqa: ANN401
        """Wrap `app`."""
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        """Serve, killing the process on the first response message when asked."""
        if (
            scope["type"] != "http"
            or (
                b"x-test-kill",
                b"after-commit",
            )
            not in scope["headers"]
        ):
            await self.app(scope, receive, send)
            return

        async def killing(message: Any) -> None:  # noqa: ANN401
            if message["type"] == "http.response.start":
                os.kill(os.getpid(), signal.SIGKILL)
            await send(message)

        await self.app(scope, receive, killing)


def _components(dsn: str, **kwargs: Any) -> list[Any]:  # noqa: ANN401
    from grelmicro.http import IdempotentRequests, route_scoped  # noqa: PLC0415
    from grelmicro.providers.postgres import PostgresProvider  # noqa: PLC0415

    kwargs.setdefault("include", ("/orders", "/sub/orders"))
    kwargs.setdefault("max_response_size", MAX_RESPONSE)
    source = kwargs.pop("source", None) or PostgresProvider(
        dsn, table_names="prefixed"
    )
    return [IdempotentRequests(source, key=route_scoped, **kwargs)]


def build(framework: str, dsn: str, **kwargs: Any) -> Any:  # noqa: ANN401
    """Return the app of `framework`, installed."""
    builders = {
        "fastapi": build_fastapi,
        "litestar": build_litestar,
        "starlette": build_starlette,
    }
    return builders[framework](dsn, **kwargs)


def build_fastapi(dsn: str, **kwargs: Any) -> Any:  # noqa: ANN401, C901
    """Return the FastAPI app."""
    from fastapi import (  # noqa: PLC0415
        BackgroundTasks,
        Depends,
        FastAPI,
        HTTPException,
        Request,
    )
    from fastapi.responses import (  # noqa: PLC0415
        JSONResponse,
        StreamingResponse,
    )
    from starlette.exceptions import (  # noqa: PLC0415
        HTTPException as StarletteHTTPException,
    )

    from grelmicro import Grelmicro  # noqa: PLC0415
    from grelmicro.integrations.fastapi import (  # noqa: PLC0415
        TransactionConnection,
    )

    micro = Grelmicro(uses=_components(dsn, **kwargs))
    app = FastAPI()
    micro.install(app)

    def early(request: Request) -> None:
        if request.headers.get("x-mode") == "early403":
            raise HTTPException(403, "early")

    async def late(request: Request, conn: TransactionConnection) -> None:
        if request.headers.get("x-mode") == "late409":
            await conn.execute("INSERT INTO orders (ref) VALUES ('late')")
            raise HTTPException(409, "late")

    async def scoped(request: Request) -> AsyncIterator[None]:
        yield
        await log_event(
            dsn,
            request.headers.get("idempotency-key", "-"),
            "function-teardown",
        )

    @app.exception_handler(DomainError)
    async def domain(request: Request, exc: DomainError) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"handled": True}, status_code=200)

    @app.exception_handler(418)
    async def teapot(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"teapot": True}, status_code=418)

    @app.post("/orders", status_code=201)
    async def create(
        request: Request,
        data: dict[str, Any],
        _early: Annotated[None, Depends(early)],
        conn: TransactionConnection,
        _late: Annotated[None, Depends(late)],
        _scoped: Annotated[None, Depends(scoped, scope="function")],
        tasks: BackgroundTasks,
    ) -> Any:  # noqa: ANN401
        mode = request.headers.get("x-mode", "")
        order = await work(conn, data, mode)
        return _answer(
            mode,
            order,
            data,
            http=lambda: HTTPException(409, "refused"),
            starlette_http=lambda: StarletteHTTPException(409, "refused"),
            teapot=lambda: HTTPException(418),
            json=lambda body, status_code=201, headers=None: JSONResponse(
                body, status_code=status_code, headers=headers
            ),
            stream=lambda chunks: StreamingResponse(chunks, status_code=201),
            background=lambda: tasks.add_task(
                background, dsn, data["ref"], conn
            ),
        )

    sub = FastAPI()

    @sub.exception_handler(SubError)
    async def sub_handler(request: Request, exc: SubError) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"sub": True}, status_code=200)

    @sub.post("/orders", status_code=201)
    async def sub_create(
        data: dict[str, Any], conn: TransactionConnection
    ) -> Any:  # noqa: ANN401
        await work(conn, data, "")
        raise SubError

    app.mount("/sub", sub)

    @app.exception_handler(LateError)
    async def late_handler(request: Request, exc: LateError) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"late": True}, status_code=200)

    return app


def build_litestar(dsn: str, **kwargs: Any) -> Any:  # noqa: ANN401, C901
    """Return the Litestar app."""
    from litestar import Litestar, Request, Response, post, put  # noqa: PLC0415
    from litestar.background_tasks import BackgroundTask  # noqa: PLC0415
    from litestar.connection import ASGIConnection  # noqa: PLC0415
    from litestar.di import NamedDependency, Provide  # noqa: PLC0415
    from litestar.exceptions import (  # noqa: PLC0415
        HTTPException,
        NotAuthorizedException,
    )
    from litestar.handlers import BaseRouteHandler  # noqa: PLC0415
    from litestar.params import Body  # noqa: PLC0415
    from litestar.response import Stream  # noqa: PLC0415

    from grelmicro import Grelmicro  # noqa: PLC0415
    from grelmicro.integrations.litestar import (  # noqa: PLC0415
        transaction_connection,
    )

    async def writer(request: Request[Any, Any, Any]) -> None:
        if request.headers.get("x-mode") == "sibling409":
            conn = await transaction_connection(request)
            await conn.execute("INSERT INTO orders (ref) VALUES ('sibling')")

    async def failing(
        writer: NamedDependency[None],  # noqa: ARG001
        request: Request[Any, Any, Any],
    ) -> None:
        if request.headers.get("x-mode") == "sibling409":
            raise HTTPException(status_code=409, detail="sibling")

    def guard(
        connection: ASGIConnection[Any, Any, Any, Any], _: BaseRouteHandler
    ) -> None:
        if connection.headers.get("x-mode") == "guard":
            raise NotAuthorizedException

    async def before(request: Request[Any, Any, Any]) -> None:
        if request.headers.get("x-mode") == "before":
            raise HTTPException(status_code=409, detail="before")

    def domain(
        request: Request[Any, Any, Any],  # noqa: ARG001
        exc: DomainError,  # noqa: ARG001
    ) -> Response[Any]:
        return Response({"handled": True}, status_code=200)

    @post(
        "/orders",
        dependencies={
            "conn": Provide(transaction_connection),
            "writer": Provide(writer),
            "failing": Provide(failing),
        },
        guards=[guard],
        before_request=before,
        exception_handlers={DomainError: domain},
        status_code=201,
    )
    async def create(
        request: Request[Any, Any, Any],
        data: Annotated[dict[str, Any], Body()],
        conn: NamedDependency[asyncpg.Connection],
        failing: NamedDependency[None],  # noqa: ARG001
    ) -> Any:  # noqa: ANN401
        mode = request.headers.get("x-mode", "")
        order = await work(conn, data, mode)
        tasks: list[BackgroundTask] = []
        return _answer(
            mode,
            order,
            data,
            http=lambda: HTTPException(status_code=409, detail="refused"),
            starlette_http=lambda: HTTPException(status_code=409),
            teapot=lambda: HTTPException(status_code=418),
            json=lambda body, status_code=201, headers=None: Response(
                body,
                status_code=status_code,
                headers=headers,
                background=tasks[0] if tasks else None,
            ),
            stream=lambda chunks: Stream(chunks, status_code=201),
            background=lambda: tasks.append(
                BackgroundTask(background, dsn, data["ref"], conn)
            ),
        )

    @put("/orders", dependencies={"conn": Provide(transaction_connection)})
    async def update(conn: NamedDependency[asyncpg.Connection]) -> None:
        """Take the connection on a method no component covers."""

    micro = Grelmicro(uses=_components(dsn, **kwargs))
    app = Litestar([create, update])
    micro.install(app)
    return app


def build_starlette(dsn: str, **kwargs: Any) -> Any:  # noqa: ANN401
    """Return the Starlette app."""
    from starlette.applications import Starlette  # noqa: PLC0415
    from starlette.background import BackgroundTask  # noqa: PLC0415
    from starlette.exceptions import HTTPException  # noqa: PLC0415
    from starlette.requests import Request  # noqa: PLC0415
    from starlette.responses import (  # noqa: PLC0415
        JSONResponse,
        StreamingResponse,
    )
    from starlette.routing import Mount, Route  # noqa: PLC0415

    from grelmicro import Grelmicro  # noqa: PLC0415
    from grelmicro.integrations.starlette import (  # noqa: PLC0415
        transaction_connection,
    )

    async def create(request: Request) -> Any:  # noqa: ANN401
        data = await request.json()
        conn = await transaction_connection(request)
        mode = request.headers.get("x-mode", "")
        order = await work(conn, data, mode)
        tasks: list[BackgroundTask] = []
        return _answer(
            mode,
            order,
            data,
            http=lambda: HTTPException(409, "refused"),
            starlette_http=lambda: HTTPException(409, "refused"),
            teapot=lambda: HTTPException(418),
            json=lambda body, status_code=201, headers=None: JSONResponse(
                body,
                status_code=status_code,
                headers=headers,
                background=tasks[0] if tasks else None,
            ),
            stream=lambda chunks: StreamingResponse(chunks, status_code=201),
            background=lambda: tasks.append(
                BackgroundTask(background, dsn, data["ref"], conn)
            ),
        )

    async def domain(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"handled": True}, status_code=200)

    async def teapot(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"teapot": True}, status_code=418)

    async def sub_create(request: Request) -> Any:  # noqa: ANN401
        data = await request.json()
        conn = await transaction_connection(request)
        await work(conn, data, "")
        raise SubError

    async def sub_handler(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"sub": True}, status_code=200)

    sub = Starlette(
        routes=[Route("/orders", sub_create, methods=["POST"])],
        exception_handlers={SubError: sub_handler},
    )
    micro = Grelmicro(uses=_components(dsn, **kwargs))
    app = Starlette(
        routes=[
            Route("/orders", create, methods=["POST", "PUT"]),
            Mount("/sub", app=sub),
        ],
        exception_handlers={DomainError: domain, 418: teapot},
    )
    micro.install(app)
    return app


def _answer(  # noqa: C901, PLR0911, PLR0912
    mode: str,
    order: int,
    data: dict[str, Any],
    *,
    http: Any,  # noqa: ANN401
    starlette_http: Any,  # noqa: ANN401
    teapot: Any,  # noqa: ANN401
    json: Any,  # noqa: ANN401
    stream: Any,  # noqa: ANN401
    background: Any,  # noqa: ANN401
) -> Any:  # noqa: ANN401
    """Answer the way `mode` asks, after the work was written."""
    body = {"id": order, "ref": data["ref"]}
    if mode == "raise_http":
        raise http()
    if mode == "raise_starlette":
        raise starlette_http()
    if mode == "raise_value":
        raise ValueError(mode)
    if mode == "domain200":
        raise DomainError
    if mode == "late200":
        raise LateError
    if mode == "teapot":
        raise teapot()
    if mode == "return503":
        return json({"down": True}, status_code=503)
    if mode in {"return409", "caught409", "savepoint409"}:
        return json({"taken": True}, status_code=409)
    if mode == "cookie":
        return json(body, headers={"set-cookie": "session=1"})
    if mode == "cookie409":
        return json(
            {"taken": True}, status_code=409, headers={"set-cookie": "s=1"}
        )
    if mode == "big":
        return json({"pad": "x" * MAX_RESPONSE})
    if mode == "big400":
        return json({"pad": "x" * MAX_RESPONSE}, status_code=400)
    if mode == "stream":

        async def chunks() -> AsyncIterator[bytes]:
            yield b'{"streamed": '
            yield str(order).encode()
            yield b"}"

        return stream(chunks())
    if mode == "bg":
        background()
    return json(body)


if (
    "FRAMEWORK" in os.environ
):  # pragma: no cover - read by the served subprocess
    app = KillSwitch(build(os.environ["FRAMEWORK"], os.environ["DSN"]))
