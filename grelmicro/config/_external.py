"""The ExternalConfig component."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack, suppress
from typing import TYPE_CHECKING, Annotated, Self, cast

from typing_extensions import Doc

from grelmicro._config import reconfigure_all
from grelmicro._discovery import load_adapter
from grelmicro._redact import redact_url
from grelmicro.clock._seam import sleep
from grelmicro.config.file import FileConfigAdapter
from grelmicro.errors import SettingsValidationError

if TYPE_CHECKING:
    from collections.abc import Mapping
    from os import PathLike
    from types import TracebackType

    from grelmicro.config._protocol import ConfigBackend

logger = logging.getLogger("grelmicro")

_DEFAULT_INTERVAL = 10.0


def _detect_scheme(text: str) -> str:
    """Return the adapter short name for a source string.

    A URL picks the matching network adapter, anything else is a local
    filesystem path.
    """
    low = text.lower()
    if low.startswith(("http://", "https://")):
        return "http"
    if low.startswith(("git@", "git+", "git://", "ssh://")) or low.endswith(
        ".git"
    ):
        return "git"
    return "file"


def _coerce_source(value: ConfigBackend | str | PathLike[str]) -> ConfigBackend:
    """Build a `ConfigBackend` from a string, path, or pass one through.

    A `PathLike` builds a `FileConfigAdapter`. A `str` is routed by
    scheme: an `http(s)://` URL to the HTTP adapter, a git URL to the git
    adapter, anything else to `FileConfigAdapter`. The network adapters resolve through the
    `grelmicro.config.adapters` entry points, so they raise
    `AdapterNotRegisteredError` until a package registering one is
    installed. grelmicro itself ships only the file adapter.

    Raises:
        AdapterNotRegisteredError: The source needs an adapter that is
            not installed (for example a URL without the matching extra).
    """
    if isinstance(value, os.PathLike):
        # `isinstance` narrows to a bare `PathLike`, dropping the `[str]`
        # the signature already guarantees. mypy narrows it correctly, so
        # only ty needs the cast.
        return FileConfigAdapter(
            cast("os.PathLike[str]", value)  # type: ignore[redundant-cast]
        )
    if isinstance(value, str):
        text = value
        scheme = _detect_scheme(text)
        if scheme == "file":
            return FileConfigAdapter(text)
        return load_adapter("config", scheme)(text)
    return value


def _location(value: ConfigBackend | str | PathLike[str] | None) -> str | None:
    """Return where a source reads from, as a report may show it.

    A path as given, a URL with its credentials masked, or the class name
    of a `ConfigBackend` passed as an object, which names no place.
    """
    if value is None:
        return None
    if isinstance(value, (str, os.PathLike)):
        text = os.fspath(value)
        return redact_url(text, multi_host=True) if "://" in text else text
    return type(value).__name__


class ExternalConfig:
    """Reconfigure live components from an external source.

    Implements the Externalized Configuration pattern: configuration lives
    outside the image and is applied at runtime. Add it to a `Grelmicro`
    app and every component that resolves from the environment is kept in
    sync with a mounted ConfigMap, Secret, or any other
    [`ConfigBackend`][grelmicro.config._protocol.ConfigBackend], with no
    per-component wiring.

    ```python
    from grelmicro import Grelmicro, ExternalConfig
    from grelmicro.coordination import Coordination, Lock
    from grelmicro.coordination.redis import RedisLockAdapter

    ledger_lock = Lock("ledger")

    micro = Grelmicro(uses=[
        Coordination(RedisLockAdapter()),
        ExternalConfig(
            config="/etc/grelmicro/config",
            secrets="/etc/grelmicro/secrets",
        ),
    ])
    ```

    Config and secrets are separate sources so sensitive values live in a
    Secret and the rest in a ConfigMap, the same split the platform makes.
    Both carry the same `GREL_...` keys components read from the
    environment. On a key collision the secret wins.

    A `str` or path is routed by scheme: a local path uses
    [`FileConfigAdapter`][grelmicro.config.file.FileConfigAdapter], an
    `http(s)://` or git URL uses the matching adapter.

    The source is applied once when the app opens, then polled. Only keys
    present in the source are applied, so a generated lock `worker` and any
    field the source omits keep their value. An invalid value is logged and
    skipped, leaving the running config in place. List the component last in
    `uses=` so the components it reconfigures open first.

    Every named component is addressable by its `GREL_...` prefix
    (`GREL_RATELIMITER_API_*`, `GREL_CIRCUITBREAKER_PAYMENTS_*`, ...),
    whether or not it loaded any value from the environment. A component
    built through its `from_config` classmethod opts out of live reload and
    stays on the config it was constructed with.

    A bad poll never crashes the app or stops future polls: an adapter that
    raises on an unreadable source is logged and the last good config is
    kept. Call [`reload`][grelmicro.config.ExternalConfig.reload] for a
    deterministic load-and-apply pass instead of waiting for the next poll.
    """

    def __init__(
        self,
        config: Annotated[
            ConfigBackend | str | PathLike[str] | None,
            Doc(
                """
                The configuration source: a mounted ConfigMap directory, a
                `.env` or `.json` file, a URL, or a `ConfigBackend`. Holds
                the non-sensitive `GREL_...` keys.
                """,
            ),
        ] = None,
        *,
        secrets: Annotated[
            ConfigBackend | str | PathLike[str] | None,
            Doc(
                """
                The secrets source: a mounted Secret directory or any other
                `ConfigBackend`. Its keys override `config` on collision.
                """,
            ),
        ] = None,
        reload_interval: Annotated[
            float,
            Doc(
                """
                Seconds between reloads of the sources. Each reload
                re-applies only what changed.
                """,
            ),
        ] = _DEFAULT_INTERVAL,
    ) -> None:
        """Initialize the external config reloader.

        Raises:
            SettingsValidationError: If neither `config` nor `secrets` is
                given, or if `reload_interval` is not positive. A zero or
                negative interval would poll without pause.
        """
        if config is None and secrets is None:
            msg = (
                "ExternalConfig requires a config source, a secrets "
                "source, or both"
            )
            raise SettingsValidationError(msg)
        if not reload_interval > 0:
            msg = "reload_interval must be > 0"
            raise SettingsValidationError(msg)
        self._config_src = (
            _coerce_source(config) if config is not None else None
        )
        self._secrets_src = (
            _coerce_source(secrets) if secrets is not None else None
        )
        self._config_location = _location(config)
        self._secrets_location = _location(secrets)
        self._interval = reload_interval
        self._config_data: Mapping[str, str] | None = None
        self._secrets_data: Mapping[str, str] | None = None
        self._stack: AsyncExitStack | None = None
        self._task: asyncio.Task[None] | None = None
        self._reload_lock = asyncio.Lock()

    async def __aenter__(self) -> Self:
        """Open the sources, apply once, then start polling."""
        stack = AsyncExitStack()
        await stack.__aenter__()
        self._stack = stack
        try:
            if self._config_src is not None:
                await stack.enter_async_context(self._config_src)  # ty: ignore[invalid-argument-type]
            if self._secrets_src is not None:
                await stack.enter_async_context(self._secrets_src)  # ty: ignore[invalid-argument-type]
            await self.reload()
            self._task = asyncio.create_task(self._poll())
        except BaseException:
            self._stack = None
            await stack.aclose()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop polling and close the sources."""
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._stack is not None:
            await self._stack.__aexit__(exc_type, exc_value, traceback)
            self._stack = None

    async def reload(self) -> None:
        """Load the sources once and reconfigure every live component.

        Performs one immediate load-and-apply pass, the same pass the
        poll loop runs on each interval. Use it for a deterministic
        trigger in tests and ops runbooks instead of waiting for the next
        poll.

        An adapter that raises on an unreadable source is logged and the
        last good config is kept, so a single failed reload never raises.
        Values rejected by a component are logged and skipped by
        `reconfigure_all`, leaving the running config in place. A reload
        that starts while another runs waits for it to finish.
        """
        async with self._reload_lock:
            merged = await self._load_merged()
            if merged is None:
                return
            await reconfigure_all(merged, origins=self._origins(), origin=self)

    def _origins(self) -> dict[str, tuple[str | None, bool]]:
        """Return the source each loaded key comes from, secrets last.

        Secrets override config on a collision, so a key both hold is
        reported where its value came from: the secrets source.
        """
        origins: dict[str, tuple[str | None, bool]] = dict.fromkeys(
            self._config_data or {}, (self._config_location, False)
        )
        origins.update(
            dict.fromkeys(
                self._secrets_data or {}, (self._secrets_location, True)
            )
        )
        return origins

    async def _poll(self) -> None:
        """Re-apply the sources on every interval until cancelled."""
        while True:
            await sleep(self._interval)
            await self.reload()

    async def _load_merged(self) -> Mapping[str, str] | None:
        """Return the merged mapping, or `None` when no source has data yet.

        Each source loads under its own guard, so a failure is attributed to
        the failing source and the other source still applies. A source that
        raises is logged by role and its last seen mapping is kept. Each
        source reports `None` when unchanged, so the last seen mapping is kept
        and reused. Secrets override config on a key collision.
        """
        if self._config_src is not None:
            self._config_data = await self._load_source(
                "config", self._config_src, self._config_data
            )
        if self._secrets_src is not None:
            self._secrets_data = await self._load_source(
                "secrets", self._secrets_src, self._secrets_data
            )
        if self._config_data is None and self._secrets_data is None:
            return None
        return {**(self._config_data or {}), **(self._secrets_data or {})}

    async def _load_source(
        self,
        role: str,
        src: ConfigBackend,
        last: Mapping[str, str] | None,
    ) -> Mapping[str, str] | None:
        """Load one source, keeping its last good mapping on failure.

        Returns the new mapping when the source reports a change, the last
        seen mapping when it reports `None` or raises. A raising source is
        logged by role, never with its values, so the poll loop continues.
        """
        try:
            data = await src.load()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "External config reload failed for the %s source (%s), "
                "keeping last good config",
                role,
                type(exc).__name__,
            )
            return last
        return data if data is not None else last
