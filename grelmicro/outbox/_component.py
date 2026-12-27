"""Outbox component for the Grelmicro app object."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Final, Self, cast
from uuid import uuid7

from typing_extensions import Doc

from grelmicro._app import resolve_ambient
from grelmicro._backend_kinds import resolve_source
from grelmicro._config import env_prefixes, resolve_config
from grelmicro._duration import NO_LIMIT, check_retention
from grelmicro._environment import required_scope
from grelmicro._unset import UNSET, Unset
from grelmicro.metrics import _emit
from grelmicro.outbox._codec import encode_payload
from grelmicro.outbox._config import OutboxConfig
from grelmicro.outbox._message import OutboxRecord
from grelmicro.outbox._otel import inject_trace_context
from grelmicro.outbox._protocol import OutboxBackend
from grelmicro.outbox._registry import OutboxRegistry, derive_topic
from grelmicro.outbox._relay import Relay
from grelmicro.outbox._router import OutboxRouter
from grelmicro.providers._base import Provider
from grelmicro.types import BackendScope

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from types import TracebackType


_NOT_AVAILABLE: Final = (
    "Outbox({name!r}) is not available.",
    (
        "Run inside `async with micro:`, with an Outbox registered in "
        "uses=[...]."
    ),
)
"""What `current` raises when no `Outbox` resolves under the name.

The lead names the miss, and the fix is given when no app is bound.
"""


def _keep_delivered_kwarg(
    value: int | timedelta | Unset | None,
) -> int | timedelta | str | None:
    """Return `keep_delivered` as `resolve_config` takes it.

    Left out, it is `None`, so the environment or the default decides. A
    `None` the caller passed becomes the text that reads as keep forever.
    """
    if isinstance(value, Unset):
        return None
    if value is None:
        return NO_LIMIT
    return value


class Outbox(OutboxRouter):
    """Outbox component: stages messages and runs their handlers.

    Registered as `micro.outbox` after `Grelmicro(uses=[Outbox(...)])`.
    Accepts a `Provider` or an `OutboxBackend`. When given a Provider, the
    component calls `provider.outbox_backend()` to build the matching adapter.

    Example:
        ```python
        from grelmicro import Grelmicro
        from grelmicro.outbox import Message, Outbox
        from grelmicro.providers.postgres import PostgresProvider

        postgres = PostgresProvider("postgresql://localhost:5432/app")
        outbox = Outbox(postgres)


        @outbox.handler("email.welcome")
        async def send_welcome(message: Message) -> None:
            await mailer.send(to=message.payload["to"])


        micro = Grelmicro(uses=[outbox])
        ```

    Read more in the [Outbox](../outbox/index.md) docs.
    """

    kind: ClassVar[str] = "outbox"

    default_requires: ClassVar[BackendScope] = "cluster"
    """Default `requires=`: a staged message reaches a relay on any replica."""

    _open_rank: ClassVar[int] = 1
    """A `Grelmicro` app opens the outbox after every other item but the
    tasks, so the relay finds every backend open and a task can publish."""

    def __init__(  # noqa: PLR0913
        self,
        source: Annotated[
            Provider | OutboxBackend | type[Provider | OutboxBackend],
            Doc(
                """
                A `Provider` (e.g. `PostgresProvider`) or an `OutboxBackend`.
                When a Provider is given, the component calls
                `provider.outbox_backend()` to build the matching adapter.
                """,
            ),
        ],
        *,
        requires: Annotated[
            BackendScope | None,
            Doc(
                """
                The smallest backend scope this component accepts:
                `"process"`, `"host"` or `"cluster"`. Defaults to
                `"cluster"`, so a message staged on one replica reaches the
                relay running on another. Lower it to declare a
                single-process or single-host deployment. Checked when the
                app opens, see
                [the backend check](../deployment.md#the-backend-check).
                """,
            ),
        ] = None,
        routers: Annotated[
            Iterable[OutboxRouter] | None,
            Doc("Routers to include, the same as `include_router` for each."),
        ] = None,
        name: Annotated[str, Doc("Registration name.")] = "default",
        relay: Annotated[
            bool | None, Doc("Run the relay on this replica.")
        ] = None,
        table: Annotated[str | None, Doc("Table that stores messages.")] = None,
        poll_interval: Annotated[
            float | None, Doc("Seconds between fallback polls.")
        ] = None,
        batch_size: Annotated[
            int | None, Doc("Claim ceiling per cycle.")
        ] = None,
        lease_duration: Annotated[
            int | timedelta | None,
            Doc(
                "How long a claimed message stays invisible, in whole "
                "seconds or as a `timedelta`. A float is refused."
            ),
        ] = None,
        max_attempts: Annotated[
            int | None, Doc("Attempts before dead-lettering.")
        ] = None,
        retry_base: Annotated[
            float | None, Doc("Base backoff in seconds.")
        ] = None,
        retry_max: Annotated[
            float | None, Doc("Maximum backoff in seconds.")
        ] = None,
        retry_jitter: Annotated[
            float | None, Doc("Jitter fraction applied to the backoff.")
        ] = None,
        concurrency: Annotated[
            int | None, Doc("Maximum handlers running at once.")
        ] = None,
        dead_letter: Annotated[
            bool | None, Doc("Move exhausted messages to the dead state.")
        ] = None,
        keep_delivered: Annotated[
            int | timedelta | Unset | None,
            Doc(
                "How long delivered rows are kept, in whole seconds or as a "
                "`timedelta`, then the relay purges them. `0` deletes a row "
                "on delivery, and `None` keeps it for good. A float or a bool "
                "is refused. Left out, it is read from the environment, or "
                "defaults to `0`."
            ),
        ] = UNSET,
        auto_migrate: Annotated[
            bool | None, Doc("Create the table on first connect.")
        ] = None,
        notify: Annotated[
            bool | None, Doc("Use LISTEN/NOTIFY for low-latency wakeups.")
        ] = None,
        env_load: Annotated[
            bool | None, Doc("Read missing settings from the environment.")
        ] = None,
        shutdown_timeout: Annotated[
            float, Doc("Seconds to let in-flight handlers drain on shutdown.")
        ] = 30.0,
    ) -> None:
        """Initialize the component and resolve its config and backend."""
        instance_prefix, kind_prefix = env_prefixes("OUTBOX", name)
        config = resolve_config(
            OutboxConfig,
            explicit=None,
            kwargs={
                "relay": relay,
                "table": table,
                "poll_interval": poll_interval,
                "batch_size": batch_size,
                "lease_duration": lease_duration,
                "max_attempts": max_attempts,
                "retry_base": retry_base,
                "retry_max": retry_max,
                "retry_jitter": retry_jitter,
                "concurrency": concurrency,
                "dead_letter": dead_letter,
                "keep_delivered": _keep_delivered_kwarg(keep_delivered),
                "auto_migrate": auto_migrate,
                "notify": notify,
            },
            env_prefix=instance_prefix,
            kind_env_prefix=kind_prefix,
            env_load=env_load,
        )
        if table is None and "table" in config.model_fields_set:
            _warn_env_table(name, config.table, instance_prefix, kind_prefix)
        self._setup(
            source,
            config,
            requires=requires,
            routers=routers,
            name=name,
            shutdown_timeout=shutdown_timeout,
        )

    def _setup(
        self,
        source: Provider | OutboxBackend | type[Provider | OutboxBackend],
        config: OutboxConfig,
        *,
        requires: BackendScope | None,
        routers: Iterable[OutboxRouter] | None,
        name: str,
        shutdown_timeout: float,
    ) -> None:
        """Wire the resolved config, backend, and registry onto the instance."""
        self._name = name
        self._requires: BackendScope = required_scope(
            requires, self.default_requires
        )
        self._config = config
        resolved = cast(
            "Provider | OutboxBackend",
            resolve_source(
                source,
                owner="Outbox",
                expects="an OutboxBackend",
                protocols=(OutboxBackend,),
            ),
        )
        if isinstance(resolved, Provider):
            self._backend = resolved.outbox_backend(
                table=self._config.table,
                auto_migrate=self._config.auto_migrate,
                notify=self._config.notify,
            )
        else:
            self._backend = resolved
        self._registry = OutboxRegistry()
        self._relay: Relay | None = None
        self._shutdown_timeout = shutdown_timeout
        super().__init__(routers=routers)

    @classmethod
    def from_config(
        cls,
        source: Annotated[
            Provider | OutboxBackend | type[Provider | OutboxBackend],
            Doc(
                "A `Provider` (e.g. `PostgresProvider`) or an `OutboxBackend`."
            ),
        ],
        config: Annotated[
            OutboxConfig,
            Doc("The pre-built outbox configuration."),
        ],
        *,
        requires: Annotated[
            BackendScope | None,
            Doc("The smallest backend scope this component accepts."),
        ] = None,
        routers: Annotated[
            Iterable[OutboxRouter] | None,
            Doc("Routers to include, the same as `include_router` for each."),
        ] = None,
        name: Annotated[str, Doc("Registration name.")] = "default",
        shutdown_timeout: Annotated[
            float, Doc("Seconds to let in-flight handlers drain on shutdown.")
        ] = 30.0,
    ) -> Self:
        """Construct an `Outbox` from a source and a pre-built `OutboxConfig`.

        The config is taken as-is, so no environment variable is read.
        """
        instance = cls.__new__(cls)
        instance._setup(  # noqa: SLF001
            source,
            config,
            requires=requires,
            routers=routers,
            name=name,
            shutdown_timeout=shutdown_timeout,
        )
        return instance

    def _owned_registry(self) -> OutboxRegistry:
        """Return the registry the relay reads."""
        return self._registry

    @property
    def name(self) -> str:
        """Return the registration name."""
        return self._name

    @property
    def requires(self) -> BackendScope:
        """The smallest backend scope this component accepts."""
        return self._requires

    @property
    def config(self) -> OutboxConfig:
        """Return the resolved configuration."""
        return self._config

    @property
    def backend(self) -> OutboxBackend:
        """The underlying `OutboxBackend`."""
        return self._backend

    @classmethod
    def current(
        cls,
        name: Annotated[str, Doc("Registration name.")] = "default",
    ) -> Outbox:
        """Return the registered `Outbox` from the active `Grelmicro` app.

        Lets a producer publish without holding the constructed instance or
        a config-bound module singleton:

        ```python
        await Outbox.current().publish(conn, WelcomeEmail(to=email))
        ```

        Raises:
            OutOfContextError: No active app, or no `Outbox` registered under
                `name`. With no app, run inside `async with micro:`, with an
                `Outbox` in `uses=[...]`. `micro.install(app)` covers request
                and message handlers, and not a lifespan of your own. In an
                open app, register the `Outbox`.
        """
        return resolve_ambient((cls.kind, name), _NOT_AVAILABLE, name)

    async def publish(
        self,
        handle: Annotated[
            object,
            Doc("Your connection or session, already inside a transaction."),
        ],
        target: Annotated[
            object,
            Doc("A payload model instance, or a topic string with `payload`."),
        ],
        payload: Annotated[
            Mapping[str, Any] | None,
            Doc("The payload dict when `target` is a topic string."),
        ] = None,
        *,
        key: Annotated[str | None, Doc("Ordering or partition key.")] = None,
        headers: Annotated[
            Mapping[str, Any] | None, Doc("Metadata to carry with the message.")
        ] = None,
        dedup_key: Annotated[
            str | None, Doc("Producer-side deduplication key.")
        ] = None,
        delay: Annotated[
            float | timedelta | None,
            Doc("Hold the message back for this long before delivery."),
        ] = None,
    ) -> bool:
        """Stage a message inside the caller's transaction.

        Returns True when the message is staged, False when a `dedup_key`
        collides and the message is skipped.
        """
        topic, body = _resolve_payload(target, payload)
        message_headers = dict(headers) if headers else {}
        inject_trace_context(message_headers)
        record = OutboxRecord(
            id=uuid7(),
            topic=topic,
            payload=body,
            key=key,
            headers=message_headers,
            dedup_key=dedup_key,
            available_at=_resolve_available_at(delay),
        )
        attributes: dict[str, str] = {
            "grelmicro.outbox.name": self._name,
            "grelmicro.outbox.topic": topic,
        }
        try:
            staged = await self._backend.enqueue(handle, record)
        except Exception as error:
            _emit.incr(
                "grelmicro.outbox.publishes",
                {
                    **attributes,
                    "grelmicro.outcome": "error",
                    "error.type": type(error).__name__,
                },
                unit="{message}",
            )
            raise
        if staged:
            _emit.incr(
                "grelmicro.outbox.published",
                {"grelmicro.outbox.topic": topic},
                unit="{message}",
            )
            _emit.incr(
                "grelmicro.outbox.publishes",
                {**attributes, "grelmicro.outcome": "success"},
                unit="{message}",
            )
        return staged

    async def redrive(self, *, topic: str | None = None) -> int:
        """Move dead messages back to pending. Returns the count moved."""
        return await self._backend.redrive(topic=topic)

    async def purge(
        self,
        *,
        older_than: Annotated[
            int | timedelta | None,
            Doc(
                "Only purge terminal rows older than this, in whole seconds "
                "or as a `timedelta`. `0` purges every row settled before "
                "now. A float is refused. None purges all."
            ),
        ] = None,
    ) -> int:
        """Delete delivered and dead rows. Returns the count removed.

        Use it to trim the table once delivered or dead messages are no
        longer needed. Pending and in-flight messages are never touched.

        Raises:
            ValueError: If `older_than` is not whole seconds or a
                `timedelta`, is negative, or is over 100 years.
        """
        return await self._backend.purge(
            older_than=check_retention(older_than, "older_than")
            if older_than is not None
            else None
        )

    async def __aenter__(self) -> Self:
        """Open the backend and start the relay when enabled."""
        await self._backend.__aenter__()
        try:
            if self._config.relay:
                self._relay = await Relay(
                    backend=self._backend,
                    registry=self._registry,
                    config=self._config,
                    shutdown_timeout=self._shutdown_timeout,
                    name=self._name,
                ).__aenter__()
        except BaseException:
            await self._backend.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Stop the relay and close the backend.

        The backend is closed even when the relay shutdown raises, so its
        pool and listener never leak.
        """
        try:
            if self._relay is not None:
                await self._relay.__aexit__(exc_type, exc, tb)
                self._relay = None
        finally:
            await self._backend.__aexit__(exc_type, exc, tb)
        return None


def _resolve_payload(
    target: object, payload: Mapping[str, Any] | None
) -> tuple[str, Mapping[str, Any]]:
    """Return the topic and payload dict from the publish arguments."""
    if isinstance(target, str):
        if payload is None:
            msg = "publish with a topic string needs a payload dict"
            raise TypeError(msg)
        return target, payload
    if payload is not None:
        msg = "publish with a payload model does not take a separate payload"
        raise TypeError(msg)
    return derive_topic(type(target)), encode_payload(target)


def _resolve_available_at(delay: float | timedelta | None) -> datetime | None:
    """Return the absolute time a delayed message becomes available."""
    if delay is None:
        return None
    span = delay if isinstance(delay, timedelta) else timedelta(seconds=delay)
    return datetime.now(UTC) + span


def _warn_env_table(
    name: str, table: str, instance_prefix: str, kind_prefix: str | None
) -> None:
    """Warn that the table of the outbox `name` came from the environment."""
    import os  # noqa: PLC0415

    from grelmicro._deprecation import env_outbox_table  # noqa: PLC0415

    variable = f"{instance_prefix}TABLE"
    if variable not in os.environ and kind_prefix is not None:
        variable = f"{kind_prefix}TABLE"
    env_outbox_table(name, variable, table).warn(outside=True)
