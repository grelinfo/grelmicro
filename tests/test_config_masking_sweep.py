"""A credential never reaches a report, whatever its value, source or owner.

One password, `hunter2`, crossed with every way a value reaches a report:
its type, the source that set it and the object that holds it. Every case
checks every output both reports have: the `describe()` data and text, the
`describe_config()` text, the `str` and `repr` of each report, each field
of each `FieldReport` and the `report.of(obj)` mapping. A plain value in
the same report stays visible, so the sweep cannot pass by masking all.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import pathlib
import re
import string
import uuid
import weakref
from collections import OrderedDict, deque
from collections.abc import Sequence
from enum import Enum, StrEnum
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, cast, overload

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import (
    AnyUrl,
    BaseModel,
    PrivateAttr,
    RedisDsn,
    SecretStr,
    ValidationError,
    create_model,
    field_serializer,
)
from redis.asyncio import Redis

from grelmicro import Grelmicro
from grelmicro._config import Reconfigurable, _mark_secret, reconfigure_all
from grelmicro._describe import _config_of as describe_config_of
from grelmicro._redact import (
    _reads_as,
    mask_setting,
    redact_text,
    redact_url,
)
from grelmicro.config import ExternalConfig
from grelmicro.config._external import _location
from grelmicro.errors import SettingsValidationError
from grelmicro.outbox._message import OutboxRecord
from grelmicro.providers.postgres import PostgresConfig, PostgresProvider
from grelmicro.providers.redis import RedisConfig, RedisProvider
from grelmicro.providers.sqlite import SQLiteConfig
from grelmicro.providers.valkey import ValkeyConfig, ValkeyProvider
from grelmicro.resilience import Fallback, Match, Retry, Timeout, TimeoutConfig
from grelmicro.resilience.fallback import FallbackConfig
from grelmicro.security.jwt import JWKSConfig
from grelmicro.security.oauth import OAuthClientConfig
from grelmicro.trace import Trace
from grelmicro.types import SecretUrl
from tests._live_patterns import only_patterns

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from asyncpg import Pool

    from grelmicro.describe import InstanceReport
    from grelmicro.providers._base import Provider

DOCS = pathlib.Path(__file__).parent.parent / "docs"

PASSWORD = "hunter2"
URL = f"redis://app:{PASSWORD}@db:6379/0"


class _UserCreds(BaseModel, frozen=True):
    """A model of the user's own, holding a credential as plain text."""

    user: str = "app"
    password: str = PASSWORD


class _Wrapper(BaseModel, frozen=True):
    """A model of the user's own, holding another one."""

    label: str = "outer"
    creds: _UserCreds = _UserCreds()


_SCALARS: dict[str, Callable[[], object]] = {
    "secret-str": lambda: SecretStr(PASSWORD),
    "secret-url": lambda: SecretUrl(AnyUrl(URL)),
    "url-text": lambda: URL,
    "user-model": _UserCreds,
    "nested-user-model": _Wrapper,
}


def _values() -> dict[str, Callable[[], object]]:
    """Return each value, alone and inside a list, a set and a dict."""
    values = dict(_SCALARS)
    for name, build in _SCALARS.items():
        values[f"list-of-{name}"] = lambda build=build: [build(), "plain"]
        values[f"set-of-{name}"] = lambda build=build: {build()}
        values[f"dict-of-{name}"] = lambda build=build: {"item": build()}
    for name in ("user-model", "nested-user-model", "url-text", "secret-str"):
        build = _SCALARS[name]
        values[f"deque-of-{name}"] = lambda build=build: deque([build()])
        values[f"frozenset-of-{name}"] = lambda build=build: frozenset(
            [build()]
        )
        values[f"ordered-dict-of-{name}"] = lambda build=build: OrderedDict(
            item=build()
        )
        values[f"mapping-proxy-of-{name}"] = lambda build=build: (
            MappingProxyType({"item": build()})
        )
        values[f"named-tuple-of-{name}"] = lambda build=build: _Pair(
            build(), "plain"
        )
        values[f"custom-sequence-of-{name}"] = lambda build=build: _Items(
            [build()]
        )
    values["dict-keyed-by-url-text"] = lambda: {URL: "plain"}
    values["dict-keyed-by-user-model"] = lambda: {_UserCreds(): "plain"}
    values["user-model-with-extra-fields"] = lambda: _Open(token=PASSWORD)
    values["dataclass"] = _DataCreds
    values["list-of-url-text-and-user-model"] = lambda: [URL, _UserCreds()]
    values["self-referencing-list"] = _self_referencing_list
    return values


class _Open(BaseModel, frozen=True, extra="allow"):
    """A model of the user's own that takes any extra field."""

    label: str = "open"


@dataclasses.dataclass(frozen=True)
class _DataCreds:
    """A dataclass of the user's own, holding a credential as plain text."""

    user: str = "app"
    password: str = PASSWORD


class _Pair(NamedTuple):
    """A tuple subclass of the user's own."""

    first: object
    second: object


class _Items(Sequence[object]):
    """A read-only sequence of the user's own, no builtin under it."""

    def __init__(self, items: list[object]) -> None:
        self._items = items

    @overload
    def __getitem__(self, index: int) -> object: ...
    @overload
    def __getitem__(self, index: slice) -> Sequence[object]: ...
    def __getitem__(self, index: int | slice) -> object:
        return self._items[index]

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"_Items({self._items!r})"


def _self_referencing_list() -> list[object]:
    """Return a list that holds a URL and itself."""
    items: list[object] = [URL]
    items.append(items)
    return items


_VALUES = _values()


def _texts(item: object, micro: Grelmicro) -> list[str]:
    """Return every output both reports give for `item`, as text."""
    with only_patterns(item):
        report = micro.describe_config()
    of = report.of(item)
    described = micro.describe()
    texts = [
        report.render(),
        str(report),
        repr(report),
        of.render(),
        str(of),
        repr(of),
        repr(dict(of)),
        json.dumps(dataclasses.asdict(described), default=repr),
        described.render(),
        json.dumps(describe_config_of(item), default=repr),
    ]
    for field in of.values():
        texts.extend(
            (
                str(field),
                repr(field),
                repr(field.value),
                str(field.value),
                str(field.variable),
                str(field.location),
                repr(field.unapplied),
            )
        )
        texts.extend(repr(lost) for lost in field.unapplied)
    return texts


def _assert_masked(item: object, micro: Grelmicro, visible: str) -> None:
    """Assert no output holds the password, and `visible` still shows."""
    texts = _texts(item, micro)
    leaks = [text for text in texts if PASSWORD in text]
    assert not leaks, leaks[0]
    assert any(visible in text for text in texts)


def _report(item: object, micro: Grelmicro) -> InstanceReport:
    with only_patterns(item):
        return micro.describe_config().of(item)


# --- A grelmicro config: the default of a Fallback --------------------------


@pytest.mark.parametrize("value", _VALUES.values(), ids=_VALUES.keys())
def test_a_keyword_value_is_masked(value: Callable[[], object]) -> None:
    """A value passed in code."""
    # Arrange
    fallback = Fallback("sweepkw", when=ValueError, default=value())

    # Act and Assert
    _assert_masked(fallback, Grelmicro(), "ValueError")


@pytest.mark.parametrize("value", _VALUES.values(), ids=_VALUES.keys())
async def test_a_reconfigured_value_is_masked(
    value: Callable[[], object],
) -> None:
    """A value a `reconfigure()` call set, which replaced a keyword."""
    # Arrange
    fallback = Fallback("sweepre", when=ValueError, default=value())

    # Act
    await fallback.reconfigure(FallbackConfig(when=ValueError, default=value()))
    await fallback.reconfigure(FallbackConfig(when=KeyError, default=value()))

    # Assert
    _assert_masked(fallback, Grelmicro(), "KeyError")


_ENV_VALUES = {
    "url-text": URL,
    "list-of-url-text": json.dumps([URL, "plain"]),
    "dict-of-url-text": json.dumps({"item": URL}),
}


@pytest.mark.parametrize("raw", _ENV_VALUES.values(), ids=_ENV_VALUES.keys())
def test_an_env_value_is_masked(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """A value read from a variable."""
    # Arrange
    monkeypatch.setenv("GREL_FALLBACK_SWEEPENV_DEFAULT", raw)
    fallback = Fallback("sweepenv", when=ValueError)

    # Act and Assert
    _assert_masked(fallback, Grelmicro(), "GREL_FALLBACK_SWEEPENV_DEFAULT")
    assert _report(fallback, Grelmicro())["default"].source == "env"


@pytest.mark.filterwarnings("ignore")
@pytest.mark.parametrize("raw", _ENV_VALUES.values(), ids=_ENV_VALUES.keys())
def test_a_variable_the_gate_skips_is_masked(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """A variable `GREL_ENV_LOAD=0` left unread is named, never read."""
    # Arrange
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    monkeypatch.setenv("GREL_FALLBACK_SWEEPGATE_DEFAULT", raw)

    # Act
    fallback = Fallback("sweepgate", when=ValueError, default="plain")

    # Assert
    _assert_masked(fallback, Grelmicro(), "GREL_FALLBACK_SWEEPGATE_DEFAULT")
    assert _report(fallback, Grelmicro())["default"].unapplied


@pytest.mark.parametrize(
    "raw", [PASSWORD, *_ENV_VALUES.values()], ids=["plain", *_ENV_VALUES]
)
async def test_a_value_from_a_secret_mount_is_masked(
    tmp_path: Path, raw: str
) -> None:
    """Any value of the `secrets=` source, plain text included."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_FALLBACK_SWEEPMOUNT_DEFAULT").write_text(raw)
    fallback = Fallback("sweepmount", when=ValueError, default="plain")
    external = ExternalConfig(secrets=secrets)

    # Act
    async with Grelmicro(uses=[external]) as micro:
        # Assert
        assert _report(fallback, micro)["default"].source == "external"
        _assert_masked(fallback, micro, str(secrets))


@pytest.mark.parametrize("raw", _ENV_VALUES.values(), ids=_ENV_VALUES.keys())
async def test_a_reloaded_value_is_masked(tmp_path: Path, raw: str) -> None:
    """A value an `ExternalConfig` reload set, over a keyword secret."""
    # Arrange
    config = tmp_path / "config"
    config.mkdir()
    key = config / "GREL_FALLBACK_SWEEPEXT_DEFAULT"
    fallback = Fallback(
        "sweepext", when=ValueError, default=SecretStr(PASSWORD)
    )
    external = ExternalConfig(config)

    # Act
    async with Grelmicro(uses=[external]) as micro:
        key.write_text(raw)
        await external.reload()
        reloaded = _report(fallback, micro)["default"]
        _assert_masked(fallback, micro, str(config))
        key.unlink()
        await external.reload()

        # Assert
        assert reloaded.source == "external"
        assert reloaded.unapplied
        assert _report(fallback, micro)["default"].key_removed
        _assert_masked(fallback, micro, str(config))


async def test_a_reload_through_the_mapping_is_masked() -> None:
    """A reload with no source object replaces a keyword URL."""
    # Arrange
    fallback = Fallback("sweepmap", when=ValueError, default=URL)

    # Act
    await reconfigure_all({"GREL_FALLBACK_SWEEPMAP_DEFAULT": URL})

    # Assert
    _assert_masked(fallback, Grelmicro(), "GREL_FALLBACK_SWEEPMAP_DEFAULT")


# --- A config of the user's own ---------------------------------------------


class _UserConfig(BaseModel, frozen=True):
    """A component config grelmicro does not own."""

    label: str = "visible-label"
    password: str = "start"
    api_key: SecretStr | None = None
    dsn: str = "none"


class _UserComponent(Reconfigurable[_UserConfig]):
    """A component of the user's own, reloaded like any other."""

    def __init__(self, prefix: str, config: _UserConfig | None = None) -> None:
        self._config = config or _UserConfig()
        self._reconfigure_lock = asyncio.Lock()
        self._track_reconfigure(prefix)


def test_a_user_config_passed_whole_is_masked() -> None:
    """A config built in code reports `from_config`, its credentials masked."""
    # Arrange
    item = _UserComponent(
        "GREL_SWEEPUSER_WHOLE_",
        _UserConfig(password=PASSWORD, api_key=SecretStr(PASSWORD), dsn=URL),
    )

    # Act and Assert
    _assert_masked(item, Grelmicro(), "visible-label")
    assert _report(item, Grelmicro())["password"].source == "from_config"


async def test_a_user_config_reconfigured_is_masked() -> None:
    """A user config moved by `reconfigure()`."""
    # Arrange
    item = _UserComponent("GREL_SWEEPUSER_RE_")

    # Act
    await item.reconfigure(
        _UserConfig(password=PASSWORD, api_key=SecretStr(PASSWORD), dsn=URL)
    )

    # Assert
    _assert_masked(item, Grelmicro(), "visible-label")
    assert _report(item, Grelmicro())["password"].source == "reconfigure"


async def test_a_user_config_reloaded_is_masked(tmp_path: Path) -> None:
    """A user config reloaded from both sources, then a key removed."""
    # Arrange
    config = tmp_path / "config"
    secrets = tmp_path / "secrets"
    config.mkdir()
    secrets.mkdir()
    (config / "GREL_SWEEPUSER_EXT_PASSWORD").write_text(PASSWORD)
    (config / "GREL_SWEEPUSER_EXT_DSN").write_text(URL)
    (secrets / "GREL_SWEEPUSER_EXT_LABEL").write_text(PASSWORD)
    item = _UserComponent("GREL_SWEEPUSER_EXT_")
    external = ExternalConfig(config, secrets=secrets)

    # Act
    async with Grelmicro(uses=[external]) as micro:
        _assert_masked(item, micro, str(config))
        (config / "GREL_SWEEPUSER_EXT_PASSWORD").unlink()
        await external.reload()

        # Assert
        assert _report(item, micro)["password"].key_removed
        _assert_masked(item, micro, str(config))


# --- Providers --------------------------------------------------------------

_PROVIDERS: dict[str, tuple[Callable[..., Provider], str, str]] = {
    "redis": (RedisProvider, "redis", "REDIS_"),
    "valkey": (ValkeyProvider, "valkey", "VALKEY_"),
    "postgres": (PostgresProvider, "postgresql", "POSTGRES_"),
}


def _url(scheme: str) -> str:
    return f"{scheme}://app:{PASSWORD}@db.internal:1234/0"


@pytest.mark.parametrize(
    ("build", "scheme", "prefix"), _PROVIDERS.values(), ids=_PROVIDERS.keys()
)
def test_a_provider_keyword_url_is_masked(
    build: Callable[..., Provider], scheme: str, prefix: str
) -> None:
    """A URL passed in code."""
    # Arrange
    provider = build(_url(scheme))

    # Act and Assert
    _assert_masked(provider, Grelmicro(uses=[provider]), "db.internal")
    assert prefix


@pytest.mark.parametrize(
    ("build", "scheme", "prefix"), _PROVIDERS.values(), ids=_PROVIDERS.keys()
)
def test_a_provider_keyword_password_is_masked(
    build: Callable[..., Provider], scheme: str, prefix: str
) -> None:
    """A password passed beside a host."""
    # Arrange
    provider = build(host="db.internal", password=PASSWORD)

    # Act and Assert
    _assert_masked(provider, Grelmicro(uses=[provider]), "db.internal")
    assert scheme
    assert prefix


@pytest.mark.parametrize(
    ("build", "scheme", "prefix"), _PROVIDERS.values(), ids=_PROVIDERS.keys()
)
def test_a_provider_env_url_is_masked(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[..., Provider],
    scheme: str,
    prefix: str,
) -> None:
    """A URL read from a variable, and a password variable beside a host."""
    # Arrange
    monkeypatch.setenv(f"{prefix}URL", _url(scheme))
    from_url = build()
    monkeypatch.delenv(f"{prefix}URL")
    monkeypatch.setenv(f"{prefix}HOST", "db.internal")
    monkeypatch.setenv(f"{prefix}PASSWORD", PASSWORD)
    from_host = build()

    # Act and Assert
    _assert_masked(from_url, Grelmicro(uses=[from_url]), "db.internal")
    _assert_masked(from_host, Grelmicro(uses=[from_host]), "db.internal")


@pytest.mark.parametrize(
    ("build", "scheme", "prefix"), _PROVIDERS.values(), ids=_PROVIDERS.keys()
)
def test_a_provider_keyword_over_a_variable_is_masked(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[..., Provider],
    scheme: str,
    prefix: str,
) -> None:
    """A variable a keyword beat is named, never read."""
    # Arrange
    monkeypatch.setenv(f"{prefix}URL", _url(scheme))
    provider = build(_url(scheme).replace("db.internal", "db.kw"))

    # Act and Assert
    _assert_masked(provider, Grelmicro(uses=[provider]), f"{prefix}URL")


@pytest.mark.parametrize(
    ("config", "build", "scheme"),
    [
        pytest.param(RedisConfig, RedisProvider, "redis", id="redis"),
        pytest.param(ValkeyConfig, ValkeyProvider, "valkey", id="valkey"),
        pytest.param(
            PostgresConfig, PostgresProvider, "postgresql", id="postgres"
        ),
    ],
)
def test_a_provider_from_config_is_masked(
    config: Callable[..., Any],
    build: type[RedisProvider | PostgresProvider],
    scheme: str,
) -> None:
    """A URL, and a password beside a host, in a config passed whole."""
    # Arrange
    from_url = build.from_config(config(url=_url(scheme)))
    from_host = build.from_config(config(host="db.internal", password=PASSWORD))

    # Act and Assert
    _assert_masked(from_url, Grelmicro(uses=[from_url]), "db.internal")
    _assert_masked(from_host, Grelmicro(uses=[from_host]), "db.internal")


# --- The secret flag follows the value ----------------------------------------


async def test_a_secret_value_handed_to_another_object_stays_masked(
    tmp_path: Path,
) -> None:
    """A value from the `secrets=` source is masked on every object it reaches."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_FALLBACK_SWEEPFIRST_DEFAULT").write_text(PASSWORD)
    first = Fallback("sweepfirst", when=ValueError, default="plain")
    second = Fallback("sweepsecond", when=ValueError, default="plain")
    external = ExternalConfig(secrets=secrets)

    # Act
    async with Grelmicro(uses=[external]) as micro:
        await second.reconfigure(first.config)

        # Assert
        assert second.config.default == PASSWORD
        assert _report(second, micro)["default"].sensitive
        _assert_masked(second, micro, "ValueError")


# --- A model that holds itself, or nests too deep -----------------------------


class _Node(BaseModel, frozen=True):
    """A model of the user's own that can hold another one."""

    label: str = "node"
    password: str = PASSWORD
    child: Any = None


def _cyclic_node() -> _Node:
    node = _Node()
    node.__dict__["child"] = node
    return node


def _deep_node(depth: int = 64) -> _Node:
    node = _Node()
    for _ in range(depth):
        node = _Node(child=node)
    return node


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_cyclic_node, id="self-referencing-model"),
        pytest.param(_deep_node, id="deep-model"),
        pytest.param(lambda: [_cyclic_node()], id="list-of-self-referencing"),
    ],
)
def test_a_model_that_holds_itself_or_nests_deep_is_masked(
    build: Callable[[], object],
) -> None:
    """Both reports finish, and mask what they cannot walk."""
    # Arrange
    fallback = Fallback("sweepcycle", when=ValueError, default=build())

    # Act and Assert
    _assert_masked(fallback, Grelmicro(), "ValueError")


# --- Every provider constructor ------------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(RedisProvider.sentinel, id="redis-sentinel"),
        pytest.param(ValkeyProvider.sentinel, id="valkey-sentinel"),
    ],
)
def test_a_sentinel_provider_is_reported_and_masked(
    build: Callable[..., Provider],
) -> None:
    """A Sentinel provider reports its URL, its password masked."""
    # Arrange
    provider = build(
        sentinels=[("db.internal", 26379)],
        service_name="primary",
        password=PASSWORD,
    )
    micro = Grelmicro(uses=[provider])

    # Act
    url = _report(provider, micro)["url"]

    # Assert
    assert url.source == "keyword"
    assert url.sensitive
    _assert_masked(provider, micro, "db.internal")


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(RedisProvider.cluster, id="redis-cluster"),
        pytest.param(ValkeyProvider.cluster, id="valkey-cluster"),
    ],
)
def test_a_cluster_provider_is_reported_and_masked(
    build: Callable[..., Provider],
) -> None:
    """A Cluster provider reports its URL, its password masked."""
    # Arrange
    provider = build(nodes=[("db.internal", 7000)], password=PASSWORD)
    micro = Grelmicro(uses=[provider])

    # Act
    url = _report(provider, micro)["url"]

    # Assert
    assert url.source == "keyword"
    assert url.sensitive
    _assert_masked(provider, micro, "db.internal")


# --- Deny by default: what a value no rule knows becomes -----------------------


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        pytest.param(_UserCreds, "<_UserCreds>", id="user-model"),
        pytest.param(_Wrapper, "<_Wrapper>", id="nested-user-model"),
        pytest.param(
            lambda: _Open(token=PASSWORD), "<_Open>", id="extra-fields"
        ),
        pytest.param(_DataCreds, "<_DataCreds>", id="dataclass"),
        pytest.param(
            lambda: {_UserCreds(): "plain"}, "<dict>", id="model-as-key"
        ),
        pytest.param(lambda: deque([URL]), "<deque>", id="deque"),
        pytest.param(
            lambda: [_UserCreds(), "plain"],
            ["<_UserCreds>", "plain"],
            id="list-of-user-model",
        ),
        pytest.param(
            lambda: {"item": SecretStr(PASSWORD), "port": 5432},
            {"item": "***", "port": 5432},
            id="dict-of-secret-and-plain",
        ),
    ],
)
def test_a_value_no_rule_knows_shows_its_type_alone(
    value: Callable[[], object], shown: object
) -> None:
    """Both reports show the type name, never the content."""
    # Arrange
    fallback = Fallback("sweeptype", when=ValueError, default=value())

    # Act
    reported = _report(fallback, Grelmicro())["default"]
    described = describe_config_of(fallback)["default"]

    # Assert
    assert reported.value == shown
    assert reported.sensitive
    assert described == shown


# --- The secret mark stays with the config object -------------------------------


async def test_a_secret_stays_masked_after_its_first_owner_moves_on(
    tmp_path: Path,
) -> None:
    """The mark holds on the object handed the config, whatever the first does."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_FALLBACK_SWEEPOWNER_DEFAULT").write_text(PASSWORD)
    first = Fallback("sweepowner", when=ValueError, default="plain")
    second = Fallback("sweepheir", when=ValueError, default="plain")
    external = ExternalConfig(secrets=secrets)

    # Act
    async with Grelmicro(uses=[external]) as micro:
        await second.reconfigure(first.config)
        await first.reconfigure(
            FallbackConfig(when=KeyError, default="moved-on")
        )
        await first.reconfigure(FallbackConfig(when=KeyError, default="again"))

        # Assert
        assert second.config.default == PASSWORD
        assert _report(second, micro)["default"].value == "***"
        _assert_masked(second, micro, "ValueError")


async def test_a_secret_stays_masked_when_another_key_reloads(
    tmp_path: Path,
) -> None:
    """A reload of a plain key keeps the mark of the field it left alone."""
    # Arrange
    config = tmp_path / "config"
    secrets = tmp_path / "secrets"
    config.mkdir()
    secrets.mkdir()
    (secrets / "GREL_SWEEPUSER_KEEP_LABEL").write_text(PASSWORD)
    item = _UserComponent("GREL_SWEEPUSER_KEEP_")
    external = ExternalConfig(config, secrets=secrets)

    # Act
    async with Grelmicro(uses=[external]) as micro:
        (config / "GREL_SWEEPUSER_KEEP_DSN").write_text("plain-dsn")
        await external.reload()
        handed = _UserComponent("GREL_SWEEPUSER_HANDED_", item.config)

        # Assert
        _assert_masked(item, micro, "plain-dsn")
        _assert_masked(handed, micro, "plain-dsn")


async def test_a_self_referencing_model_reconfigures_without_recursing() -> (
    None
):
    """The comparison `reconfigure` makes stops at a model that holds itself."""
    # Arrange
    fallback = Fallback("sweepselfre", when=ValueError, default=_cyclic_node())

    # Act
    await fallback.reconfigure(
        FallbackConfig(when=ValueError, default=_cyclic_node())
    )

    # Assert
    assert _report(fallback, Grelmicro())["default"].value == "<_Node>"
    _assert_masked(fallback, Grelmicro(), "ValueError")


# --- A provider built from a client or an engine ------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            lambda: RedisProvider.from_client(Redis(host="db.internal")),
            id="redis",
        ),
        pytest.param(
            lambda: ValkeyProvider.from_client(Redis(host="db.internal")),
            id="valkey",
        ),
        pytest.param(
            lambda: PostgresProvider.from_client(cast("Pool", object())),
            id="postgres",
        ),
    ],
)
def test_a_provider_from_a_client_is_reported_with_no_field(
    build: Callable[[], Provider],
) -> None:
    """It is listed, with nothing grelmicro did not read."""
    # Arrange
    provider = build()

    # Act
    report = _report(provider, Grelmicro(uses=[provider]))

    # Assert
    assert dict(report) == {}


def test_a_provider_from_an_engine_reports_its_url() -> None:
    """The engine's URL is reported as a keyword, its password masked."""
    # Arrange
    pytest.importorskip("sqlalchemy")
    from sqlalchemy.ext.asyncio import create_async_engine  # noqa: PLC0415

    engine = create_async_engine(
        f"postgresql+asyncpg://app:{PASSWORD}@db.internal:5432/app"
    )
    provider = PostgresProvider.from_engine(engine)
    micro = Grelmicro(uses=[provider])

    # Act
    url = _report(provider, micro)["url"]

    # Assert
    assert url.source == "keyword"
    _assert_masked(provider, micro, "db.internal")


# --- The variable `default` was read from ----------------------------------------


def test_the_default_variable_is_the_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The variable reported is the one the value came from, as it is spelled.

    A `default` variable in its exact name is read first, as JSON, so it
    wins over a more specific one written in another case.
    """
    # Arrange
    monkeypatch.setenv("grel_fallback_sweepcase_default", '"instance"')
    monkeypatch.setenv("GREL_FALLBACK_DEFAULT", '"kind"')

    # Act
    fallback = Fallback("sweepcase", when=ValueError)

    # Assert
    default = _report(fallback, Grelmicro())["default"]
    assert fallback.config.default == "kind"
    assert default.variable == "GREL_FALLBACK_DEFAULT"
    assert [lost.variable for lost in default.unapplied] == [
        "grel_fallback_sweepcase_default"
    ]


# --- Only the listed grelmicro value types are shown as they are -----------------


def test_a_grelmicro_object_not_listed_shows_its_type() -> None:
    """A grelmicro object that is no config model and no listed type is hidden."""
    # Arrange
    record = OutboxRecord(
        id=uuid.uuid4(), topic="orders", payload={"password": PASSWORD}
    )
    fallback = Fallback("sweeprecord", when=ValueError, default=record)

    # Act
    reported = _report(fallback, Grelmicro())["default"]

    # Assert
    assert reported.value == "<OutboxRecord>"
    assert describe_config_of(fallback)["default"] == "<OutboxRecord>"
    _assert_masked(fallback, Grelmicro(), "ValueError")


def test_a_listed_grelmicro_value_type_is_shown() -> None:
    """A `Match` is shown as it is, so `when` stays readable."""
    # Arrange
    fallback = Fallback(
        "sweepmatch", when=Match.exception(KeyError), default="plain"
    )

    # Act
    reported = _report(fallback, Grelmicro())

    # Assert
    assert "KeyError" in reported.render()
    assert not reported["when"].sensitive


def _is_gone(error: Exception) -> bool:
    """Return whether `error` says a key is gone."""
    return isinstance(error, KeyError)


_MATCHES: dict[str, tuple[Callable[[], Match], str]] = {
    "result-url": (
        lambda: Match.result(URL),
        "Match.result('redis://app:***@db:6379/0')",
    ),
    "result-model": (
        lambda: Match.result(_UserCreds()),
        "Match.result(<_UserCreds>)",
    ),
    "result-dataclass": (
        lambda: Match.result(_DataCreds()),
        "Match.result(<_DataCreds>)",
    ),
    "result-list": (
        lambda: Match.result([URL, _UserCreds(), 5]),
        "Match.result(['redis://app:***@db:6379/0', '<_UserCreds>', 5])",
    ),
    "result-secret": (
        lambda: Match.result(SecretStr(PASSWORD)),
        "Match.result(***)",
    ),
    "not-result": (
        lambda: Match.not_result(URL),
        "Match.not_result('redis://app:***@db:6379/0')",
    ),
    "message-contains": (
        lambda: Match.exception_message(contains=URL),
        "Match.exception_message(contains='redis://app:***@db:6379/0')",
    ),
    "message-regex": (
        lambda: Match.not_exception_message(regex=f"//app:{PASSWORD}@db"),
        "Match.not_exception_message(regex='//app:***@db')",
    ),
    "any": (
        lambda: Match.exception(KeyError) | Match.result(URL),
        "Match.any(exception(KeyError), result('redis://app:***@db:6379/0'))",
    ),
    "all": (
        lambda: Match.result(_UserCreds()) & Match.not_result(404),
        "Match.all(result(<_UserCreds>), not_result(404))",
    ),
}


@pytest.mark.parametrize(
    ("build", "expected"), _MATCHES.values(), ids=_MATCHES.keys()
)
def test_a_value_a_match_holds_is_masked_as_any_value(
    build: Callable[[], Match], expected: str
) -> None:
    """A `Match` keeps its shape, and each value in it goes by the one rule."""
    # Arrange
    retry = Retry("sweepmatchvalue", attempts=2, when=build())

    # Act
    micro = Grelmicro()
    reported = _report(retry, micro)

    # Assert
    _assert_masked(retry, micro, "attempts")
    assert reported["when"].value == expected
    assert reported["when"].sensitive
    assert describe_config_of(retry)["when"] == expected


@pytest.mark.parametrize(
    "build",
    [
        lambda: Match.result(404),
        lambda: Match.exception_message(contains="timed out"),
        lambda: Match.exception(KeyError) | Match.result(None),
        lambda: Match.exception(_is_gone),
    ],
    ids=["number", "text", "any", "predicate"],
)
def test_a_match_that_holds_only_plain_values_is_shown_as_it_is(
    build: Callable[[], Match],
) -> None:
    """A `Match` with nothing to mask is reported as the very object."""
    # Arrange
    match = build()
    retry = Retry("sweepmatchplain", attempts=2, when=match)

    # Act
    reported = _report(retry, Grelmicro())

    # Assert
    assert reported["when"].value is match
    assert not reported["when"].sensitive


def test_a_match_that_holds_itself_never_breaks_a_report() -> None:
    """A value that holds the `Match` it sits in shows as its type."""
    # Arrange
    held: list[object] = [URL]
    match = Match.result(held)
    held.append(match)

    # Act
    shown, sensitive = mask_setting(match)

    # Assert
    assert shown == "Match.result(['redis://app:***@db:6379/0', '<Match>'])"
    assert sensitive


class _LooksLikeUrl:
    """An object with the attributes of a URL, and a secret in its text."""

    scheme = "https"

    def unicode_string(self) -> str:
        return f"https://user:{PASSWORD}@host"

    def __str__(self) -> str:
        return PASSWORD


def test_an_object_that_looks_like_a_url_shows_its_type() -> None:
    """A URL is told by its type, never by its attributes."""
    # Arrange
    fallback = Fallback(
        "sweepfakeurl", when=ValueError, default=_LooksLikeUrl()
    )

    # Act and Assert
    assert _report(fallback, Grelmicro())["default"].value == "<_LooksLikeUrl>"
    _assert_masked(fallback, Grelmicro(), "ValueError")


async def test_a_config_nested_as_a_value_keeps_its_secret_marks(
    tmp_path: Path,
) -> None:
    """A config used as another object's value masks what a secret set in it."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_FALLBACK_SWEEPINNER_DEFAULT").write_text(PASSWORD)
    inner = Fallback("sweepinner", when=ValueError, default="plain")
    external = ExternalConfig(secrets=secrets)

    # Act
    async with Grelmicro(uses=[external]) as micro:
        outer = Fallback("sweepouter", when=ValueError, default=inner.config)
        reported = _report(outer, micro)["default.default"]

        # Assert
        assert reported.value == "***"
        assert describe_config_of(outer)["default"]["default"] == "***"
        _assert_masked(outer, micro, "ValueError")


def test_a_report_never_shares_a_container_the_config_holds() -> None:
    """A later change to a value never reaches a report built earlier."""
    # Arrange
    items = ["plain"]
    nested = {"inner": ["plain"]}
    fallback = Fallback(
        "sweepcopy", when=ValueError, default={"items": items, "n": nested}
    )
    report = _report(fallback, Grelmicro())
    described = describe_config_of(fallback)

    # Act
    items.append(URL)
    nested["inner"].append(URL)

    # Assert
    _assert_masked(fallback, Grelmicro(), "ValueError")
    assert PASSWORD not in repr(report["default"].value)
    assert PASSWORD not in json.dumps(described)


# --- Only grelmicro config classes are opened --------------------------------


def _job_info() -> object:
    from datetime import UTC, datetime  # noqa: PLC0415

    from grelmicro.task._job import JobInfo  # noqa: PLC0415

    return JobInfo(
        id="j1",
        name="charge",
        status="failed",
        done=0,
        total=None,
        result={"password": PASSWORD},
        error=f"login failed for {PASSWORD}",
        cancel_requested=False,
        created_at=datetime.now(UTC),
        started_at=None,
        finished_at=None,
    )


class _MyTimeoutConfig(TimeoutConfig, frozen=True):
    """A subclass of a grelmicro config, of the user's own."""

    password: str = PASSWORD


class _SneakyStr(str):
    """A str subclass whose text hides nothing but whose repr does."""

    __slots__ = ()

    def __repr__(self) -> str:
        return PASSWORD


class _SneakyInt(int):
    """An int subclass whose repr carries a secret."""

    def __repr__(self) -> str:
        return PASSWORD

    def __str__(self) -> str:
        return PASSWORD


@pytest.mark.parametrize(
    ("build", "shown"),
    [
        pytest.param(_job_info, "<JobInfo>", id="grelmicro-data-model"),
        pytest.param(
            lambda: _MyTimeoutConfig(seconds=1.0),
            "<_MyTimeoutConfig>",
            id="subclass",
        ),
        pytest.param(lambda: _SneakyStr("plain"), "<_SneakyStr>", id="str-sub"),
        pytest.param(lambda: _SneakyInt(3), "<_SneakyInt>", id="int-sub"),
        pytest.param(
            lambda: {_SneakyStr("k"): 1}, "<dict>", id="str-subclass-key"
        ),
    ],
)
def test_only_exact_plain_types_and_config_classes_are_shown(
    build: Callable[[], object], shown: str
) -> None:
    """Any other model or subclass shows as its type alone."""
    # Arrange
    fallback = Fallback("sweepexact", when=ValueError, default=build())

    # Act
    reported = _report(fallback, Grelmicro())["default"]

    # Assert
    assert reported.value == shown
    assert describe_config_of(fallback)["default"] == shown
    _assert_masked(fallback, Grelmicro(), "ValueError")


async def test_a_secret_mark_survives_a_reconfigure_through_model_copy(
    tmp_path: Path,
) -> None:
    """An unchanged field keeps its mark on the config `reconfigure` installs."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_FALLBACK_SWEEPCOPYMARK_DEFAULT").write_text(PASSWORD)
    first = Fallback("sweepcopymark", when=ValueError, default="plain")
    external = ExternalConfig(secrets=secrets)

    # Act
    async with Grelmicro(uses=[external]) as micro:
        await first.reconfigure(
            first.config.model_copy(update={"when": Match.exception(KeyError)})
        )
        outer = Fallback(
            "sweepcopyouter", when=ValueError, default=first.config
        )

        # Assert
        assert first.config.default == PASSWORD
        assert _report(outer, micro)["default.default"].value == "***"
        _assert_masked(outer, micro, "ValueError")
        _assert_masked(first, micro, "KeyError")


def _every_provider() -> list[Any]:
    from grelmicro.providers.memory import MemoryProvider  # noqa: PLC0415
    from grelmicro.providers.sqlite import SQLiteProvider  # noqa: PLC0415

    return [
        pytest.param(MemoryProvider, id="memory"),
        pytest.param(lambda: SQLiteProvider(":memory:"), id="sqlite"),
        pytest.param(
            lambda: SQLiteProvider.from_config(
                SQLiteConfig(path=":memory:", synchronous="normal")
            ),
            id="sqlite-from-config",
        ),
        pytest.param(lambda: RedisProvider(URL), id="redis"),
        pytest.param(lambda: ValkeyProvider(_url("valkey")), id="valkey"),
        pytest.param(
            lambda: PostgresProvider(_url("postgresql")), id="postgres"
        ),
    ]


@pytest.mark.parametrize("build", _every_provider())
def test_every_provider_class_is_reported(
    build: Callable[[], Provider],
) -> None:
    """`of()` answers for every provider class, its password masked."""
    # Arrange
    provider = build()
    micro = Grelmicro(uses=[provider])

    # Act
    report = _report(provider, micro)

    # Assert
    assert report.kind == provider.short_name
    assert PASSWORD not in report.render()


def test_a_sqlite_provider_reports_its_path_and_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The path from its variable, the mode from code."""
    # Arrange
    from grelmicro.providers.sqlite import SQLiteProvider  # noqa: PLC0415

    monkeypatch.setenv("SQLITE_PATH", ":memory:")
    provider = SQLiteProvider(synchronous="normal")

    # Act
    report = _report(provider, Grelmicro(uses=[provider]))

    # Assert
    assert report["path"].value == ":memory:"
    assert report["path"].source == "env"
    assert report["path"].variable == "SQLITE_PATH"
    assert report["synchronous"].value == "normal"
    assert report["synchronous"].source == "keyword"


def test_a_variable_in_another_case_is_listed_under_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the environment off, a variable is found in any case, as it is read."""
    # Arrange
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    monkeypatch.setenv("grel_timeout_sweepcase_seconds", "3")

    # Act
    timeout = Timeout("sweepcase", seconds=1.0)

    # Assert
    seconds = _report(timeout, Grelmicro())["seconds"]
    assert [lost.variable for lost in seconds.unapplied] == [
        "grel_timeout_sweepcase_seconds"
    ]


class _Dsn(StrEnum):
    """A string enum whose value is a URL with a credential."""

    PRIMARY = f"postgresql://app:{PASSWORD}@db/app"


def test_a_str_enum_member_is_redacted_like_a_str() -> None:
    """A member whose value is a URL with a password shows it redacted."""
    # Act
    shown, sensitive = mask_setting(_Dsn.PRIMARY)

    # Assert
    assert PASSWORD not in repr(shown)
    assert sensitive


class _Address(BaseModel):
    """A config of the user's own whose serializer adds a credential."""

    host: str = "db"

    @field_serializer("host")
    def _with_credential(self, value: str) -> str:
        return f"postgresql://app:{PASSWORD}@{value}/app"


def test_describe_masks_the_serialized_value_too() -> None:
    """A safe value a serializer turns into a URL with a password is masked."""
    # Act
    described = describe_config_of(SimpleNamespace(_config=_Address()))

    # Assert
    assert PASSWORD not in json.dumps(described)
    assert described["host"].startswith("postgresql://app:")


class _Endpoints(Enum):
    """An enum whose value is not plain data, holding a URL with a password."""

    PRIMARY = (URL, "replica")


def test_an_enum_member_with_a_value_not_plain_shows_its_type() -> None:
    """A member is shown as it is only when its value is plain data."""
    # Act
    shown, sensitive = mask_setting(_Endpoints.PRIMARY)

    # Assert
    assert shown == "<_Endpoints>"
    assert sensitive


def test_a_url_without_a_scheme_is_redacted() -> None:
    """A scheme-relative URL with a password shows it masked."""
    # Act
    shown, sensitive = mask_setting(f"//app:{PASSWORD}@db/app")

    # Assert
    assert PASSWORD not in repr(shown)
    assert sensitive


async def test_a_nested_config_a_secret_set_stays_masked_elsewhere(
    tmp_path: Path,
) -> None:
    """A backoff a secret mount set stays masked when passed as a value."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_RETRY_SWEEPBACKOFF_BACKOFF").write_text(
        '{"kind": "exponential", "base_delay": 0.25, "max_delay": 7.5}'
    )
    retry = Retry("sweepbackoff", when=ValueError)
    external = ExternalConfig(secrets=secrets)

    # Act
    async with Grelmicro(uses=[external]) as micro:
        outer = Fallback(
            "sweepbackoffout", when=ValueError, default=retry.config.backoff
        )
        report = _report(outer, micro)

        # Assert
        assert report["default.base_delay"].value == "***"
        assert report["default.max_delay"].value == "***"
        assert describe_config_of(outer)["default"]["base_delay"] == "***"


class _HostileMeta(type):
    """A metaclass that makes its classes unhashable and hard to compare."""

    def __eq__(cls, other: object) -> bool:
        msg = "no comparison"
        raise RuntimeError(msg)

    __hash__ = None  # type: ignore[assignment]


class _Hostile(metaclass=_HostileMeta):
    """A value that refuses every way a report could look at it."""

    def __eq__(self, other: object) -> bool:
        msg = "no comparison"
        raise RuntimeError(msg)

    def __hash__(self) -> int:
        msg = "no hash"
        raise RuntimeError(msg)

    def __repr__(self) -> str:
        msg = "no repr"
        raise RuntimeError(msg)

    __str__ = __repr__


@pytest.mark.parametrize(
    "value",
    [
        _Hostile(),
        [_Hostile()],
        {"key": _Hostile()},
        (_Hostile(), URL),
    ],
    ids=["alone", "list", "dict", "tuple"],
)
def test_a_hostile_value_never_breaks_a_report(value: object) -> None:
    """Both reports answer, and the value shows as its type name."""
    _assert_shown_as(value, "<_Hostile>")


class _Referent:
    """An object a weak proxy can point to."""


class _ClassRaises:
    """An object whose `__class__` refuses to be read."""

    @property
    def __class__(self) -> type:  # type: ignore[override]
        msg = "no class"
        raise RuntimeError(msg)


_LIVE_REFERENT = _Referent()


def _dead_proxy() -> object:
    referent = _Referent()
    proxy = weakref.proxy(referent)
    del referent
    return proxy


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (_dead_proxy, "<ProxyType>"),
        (lambda: [_dead_proxy()], "<ProxyType>"),
        (lambda: weakref.proxy(_LIVE_REFERENT), "<ProxyType>"),
        (_ClassRaises, "<_ClassRaises>"),
        (lambda: {"key": _ClassRaises()}, "<_ClassRaises>"),
    ],
    ids=[
        "dead-proxy",
        "list-of-dead-proxy",
        "live-proxy",
        "class-raises",
        "dict",
    ],
)
def test_an_object_that_refuses_inspection_never_breaks_a_report(
    value: Callable[[], object], expected: str
) -> None:
    """A dead proxy or a raising `__class__` shows as its type name."""
    _assert_shown_as(value(), expected)


def _assert_shown_as(value: object, expected: str) -> None:
    """Assert both reports answer and show `value` as `expected`."""
    # Arrange
    fallback = Fallback("sweephostile", when=ValueError, default=value)

    # Act
    micro = Grelmicro()
    with only_patterns(fallback):
        report = micro.describe_config()
    described = describe_config_of(fallback)
    micro.describe()

    # Assert
    shown = repr(report.of(fallback)["default"].value)
    assert expected in shown
    assert PASSWORD not in shown
    assert expected in json.dumps(described)


_AMBIGUOUS_URLS = {
    "comma": f"https://user:1234,other:{PASSWORD}@example.com",
    "comma-in-user": f"https://user,{PASSWORD}:x@example.com",
    "colon": f"https://user:{PASSWORD}:more@example.com/path",
    "two-at": f"https://user:{PASSWORD}@x@example.com",
    "percent": f"https://user%3A{PASSWORD}:x@example.com",
    "percent-password": f"https://user:{PASSWORD}%40x@example.com",
    "multi-host": f"postgresql://user:{PASSWORD}@h1:5432,h2:5432/app",
    "no-scheme": f"//user:1234,x:{PASSWORD}@example.com",
    "scheme-less": f"user:{PASSWORD}@host/repo.git",
    "scp-like": f"user:{PASSWORD}@host:path/repo.git",
}


@pytest.mark.parametrize(
    "text", _AMBIGUOUS_URLS.values(), ids=_AMBIGUOUS_URLS.keys()
)
def test_an_ambiguous_url_shows_no_part_of_its_password(text: str) -> None:
    """All of the userinfo before the last `@` is masked, whatever the host grammar."""
    # Act
    shown, sensitive = mask_setting(text)

    # Assert
    assert PASSWORD not in repr(shown)
    assert "1234" not in repr(shown)
    assert sensitive


@pytest.mark.parametrize(
    "text", _AMBIGUOUS_URLS.values(), ids=_AMBIGUOUS_URLS.keys()
)
def test_a_source_location_shows_no_part_of_its_password(text: str) -> None:
    """A location is masked by the same rule, with or without a scheme."""
    # Act
    shown = _location(text)

    # Assert
    assert shown is not None
    assert PASSWORD not in shown
    assert "1234" not in shown


async def test_a_partial_reconfigure_keeps_the_nested_secret_marks(
    tmp_path: Path,
) -> None:
    """A backoff copied with one field changed keeps the marks of the others."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_RETRY_SWEEPPARTIAL_BACKOFF").write_text(
        '{"kind": "exponential", "base_delay": 0.25, "max_delay": 7.5}'
    )
    retry = Retry("sweeppartial", when=ValueError)
    external = ExternalConfig(secrets=secrets)

    async with Grelmicro(uses=[external]) as micro:
        backoff = retry.config.backoff

        # Act
        await retry.reconfigure(
            retry.config.model_copy(
                update={
                    "backoff": backoff.model_copy(update={"max_delay": 9.0})
                }
            )
        )

        # Assert
        report = _report(retry, micro)
        assert report["backoff.base_delay"].value == "***"
        assert report["backoff.max_delay"].value == 9.0  # noqa: PLR2004
        outer = Fallback(
            "sweeppartialout", when=ValueError, default=retry.config.backoff
        )
        assert _report(outer, micro)["default.base_delay"].value == "***"


class _Loud(Enum):
    """An enum whose `repr` refuses to run."""

    LEVEL = "info"

    def __repr__(self) -> str:
        msg = "no repr"
        raise RuntimeError(msg)


def test_an_enum_member_is_shown_as_its_value() -> None:
    """A member with a plain value shows that value, never the member."""
    # Act
    shown, sensitive = mask_setting(_Loud.LEVEL)
    in_list, _ = mask_setting([_Loud.LEVEL])

    # Assert
    assert type(shown) is str
    assert shown == "info"
    assert not sensitive
    assert in_list == ["info"]


def test_masked_keys_that_collide_keep_every_entry() -> None:
    """Two URL keys that differ only by their password both stay."""
    # Arrange
    value = {
        "https://user:one@example.com": 1,
        "https://user:two@example.com": 2,
    }

    # Act
    shown, sensitive = mask_setting(value)

    # Assert
    assert isinstance(shown, dict)
    assert sorted(shown.values()) == [1, 2]
    assert "one" not in repr(shown)
    assert "two" not in repr(shown)
    assert sensitive


async def test_a_deep_copy_keeps_the_nested_secret_marks(
    tmp_path: Path,
) -> None:
    """A backoff copied whole, equal but a new object, keeps its marks."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_RETRY_SWEEPDEEP_BACKOFF").write_text(
        '{"kind": "exponential", "base_delay": 0.25, "max_delay": 7.5}'
    )
    retry = Retry("sweepdeep", when=ValueError)
    external = ExternalConfig(secrets=secrets)

    async with Grelmicro(uses=[external]) as micro:
        backoff = retry.config.backoff
        await retry.reconfigure(
            retry.config.model_copy(
                update={
                    "backoff": backoff.model_copy(update={"max_delay": 9.0})
                }
            )
        )

        # Act
        await retry.reconfigure(
            retry.config.model_copy(update={"attempts": 5}, deep=True)
        )

        # Assert
        report = _report(retry, micro)
        assert report["backoff.base_delay"].value == "***"
        assert report["backoff.max_delay"].value == 9.0  # noqa: PLR2004
        outer = Fallback(
            "sweepdeepout", when=ValueError, default=retry.config.backoff
        )
        assert _report(outer, micro)["default.base_delay"].value == "***"


# --- Rule: real types only ---------------------------------------------------


class _PosingAsUrl:
    """An object whose `__class__` claims to be a pydantic URL."""

    @property
    def __class__(self) -> type:  # type: ignore[override]
        return AnyUrl

    def __str__(self) -> str:
        return URL


class _PosingAsConfig:
    """An object whose `__class__` claims to be a grelmicro config."""

    seconds = PASSWORD

    @property
    def __class__(self) -> type:  # type: ignore[override]
        return TimeoutConfig


class _PosingAsSecret:
    """An object whose `__class__` claims to be a secret type."""

    @property
    def __class__(self) -> type:  # type: ignore[override]
        return SecretStr

    def __str__(self) -> str:
        return PASSWORD


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (_PosingAsUrl, "<_PosingAsUrl>"),
        (_PosingAsConfig, "<_PosingAsConfig>"),
        (_PosingAsSecret, "<_PosingAsSecret>"),
    ],
    ids=["url", "config", "secret"],
)
def test_a_type_is_read_from_the_object_never_from_its_class_attribute(
    value: Callable[[], object], expected: str
) -> None:
    """An object that lies about its `__class__` shows as its real type."""
    # Act
    shown, sensitive = mask_setting(value())

    # Assert
    assert shown == expected
    assert sensitive
    _assert_shown_as(value(), expected)


@pytest.mark.parametrize(
    "value",
    [_ClassRaises, _PosingAsConfig, _dead_proxy],
    ids=["class-raises", "posing-as-config", "dead-proxy"],
)
async def test_recording_a_reconfigure_never_reads_a_class_attribute(
    value: Callable[[], object],
) -> None:
    """The provenance of a changed value is recorded in full, never raising."""
    # Arrange
    fallback = Fallback("sweeprealtype", when=ValueError, default="plain")

    # Act
    await fallback.reconfigure(
        fallback.config.model_copy(update={"default": value()})
    )

    # Assert
    report = _report(fallback, Grelmicro())
    assert report["default"].source == "reconfigure"
    assert report["default"].unapplied


# --- Rule: every touch of a value is guarded ---------------------------------


def test_a_field_that_cannot_be_read_shows_as_unreadable() -> None:
    """A config built without a field keeps the rest of the report."""
    # Arrange
    broken = TimeoutConfig.model_construct()
    fallback = Fallback("sweepunread", when=ValueError, default=broken)

    # Act
    micro = Grelmicro()
    report = _report(fallback, micro)
    described = describe_config_of(fallback)
    micro.describe()

    # Assert
    assert report["default.seconds"].value == "<unreadable>"
    assert report["when"].source == "keyword"
    assert described["default"]["seconds"] == "<unreadable>"


# --- Rule: text masking scans the whole string -------------------------------

_NESTED_URLS = {
    "in-fragment": f"https://example.org/#https://app:1234,other:{PASSWORD}@host",
    "in-query": f"https://example.org/?next=https://app:{PASSWORD}@host/x",
    "scheme-less-in-query": f"/login?dsn=app:{PASSWORD}@db:5432",
    "two-urls": f"redis://a:b@h1 and redis://app:{PASSWORD}@h2",
    "in-quotes": f'source "app:{PASSWORD}@host/repo.git"',
    "equals-in-password": f"/login#alice:abc={PASSWORD}@db",
    "hash-in-password": f"https://app:abc#{PASSWORD}@db/x",
}


@pytest.mark.parametrize("text", _NESTED_URLS.values(), ids=_NESTED_URLS.keys())
def test_every_userinfo_in_a_text_is_masked(text: str) -> None:
    """A URL anywhere in the text, after `?` or `#` too, shows no password."""
    # Act
    shown, sensitive = mask_setting(text)
    location = _location(text)

    # Assert
    assert PASSWORD not in repr(shown)
    assert "1234" not in repr(shown)
    assert sensitive
    assert location is not None
    assert PASSWORD not in location


_MASKED_TEXTS = {
    "user-and-password": (
        "postgres://user:hunter2@host:5432/db",
        "postgres://user:***@host:5432/db",
    ),
    "empty-user": (
        "redis://:hunter2@cache:6379/0",
        "redis://:***@cache:6379/0",
    ),
    "at-and-bracket-in-password": (
        "redis://:p@ss)w0rd@cache:6379/0",
        "redis://:***@cache:6379/0",
    ),
    "hash-and-bracket-in-password": (
        "https://u:p#ss)word@h/x",
        "https://u:***@h/x",
    ),
    "space-in-password": (
        "redis://app:hunter 2@cache:6379/0",
        "redis://app:***@cache:6379/0",
    ),
    "slashes-in-password": (
        "redis://app:a//hunter2@cache:6379/0",
        "redis://app:***@cache:6379/0",
    ),
    "url-in-password": (
        "redis://app:x https://a:hunter2@c@cache:6379/0",
        "redis://app:***@cache:6379/0",
    ),
    "multi-host": (
        "postgresql://user:hunter2@h1:5432,h2:5432/db",
        "postgresql://user:***@h1:5432,h2:5432/db",
    ),
    "host-and-user-in-password": (
        "postgresql://app:x@hunter2,u:y@h1:5432,h2:5432/db",
        "postgresql://app:***@h1:5432,h2:5432/db",
    ),
    "no-scheme": ("//user:hunter2@host/path", "//user:***@host/path"),
    "scheme-less": ("user:hunter2@host/repo.git", "user:***@host/repo.git"),
    "empty-user-scheme-less": (":hunter2@host/repo.git", ":***@host/repo.git"),
    "odd-user": ("https://us er:hunter2@host/x", "https://***@host/x"),
    "encoded-colon-in-user": (
        "https://user%3Ahunter2@host/x",
        "https://***@host/x",
    ),
    "non-ascii-user": ("https://us\uff1ahunter2@host/x", "https://***@host/x"),
    "in-a-sentence": ("see user:hunter2@host and more", "***@host and more"),
    "in-a-query": (
        "https://example.org/?next=https://app:hunter2@host/x",
        "https://***",
    ),
    "two-urls": (
        "redis://a:hunter2@h1,redis://b:hunter2@h2/0",
        "redis://a:***@h2/0",
    ),
    "encoded-text-before-the-url": (
        "a%3Ahunter2 redis://app:x@h/0",
        "***@h/0",
    ),
    "after-a-label": ("dsn: redis://app:hunter2@h/0", "dsn:***@h/0"),
}


@pytest.mark.parametrize(
    ("text", "expected"), _MASKED_TEXTS.values(), ids=_MASKED_TEXTS.keys()
)
def test_a_text_is_masked_from_its_first_colon_to_its_last_at(
    text: str, expected: str
) -> None:
    """Everything a password may be is masked, whatever it holds."""
    # Act
    shown = redact_text(text)

    # Assert
    assert shown == expected


@pytest.mark.parametrize(
    "text",
    [
        "redis://cache:6379/0",
        "https://user@host/path",
        "git@github.com:org/repo.git",
        "bob@example.com",
        "redis://@cache:6379/0",
        "plain text: no address",
    ],
)
def test_a_text_with_no_password_is_shown_as_it_is(text: str) -> None:
    """A user name alone, or no `@` at all, leaves the text unchanged."""
    # Act
    shown = redact_text(text)

    # Assert
    assert shown == text


@pytest.mark.parametrize(
    "text",
    [
        "/data/team@v2/app.db",
        "Ops <ops@example.com>",
        "release v2@latest",
        "x/y@host",
    ],
)
def test_a_text_with_no_colon_before_its_at_is_shown_as_it_is(
    text: str,
) -> None:
    """With no `://` and no `:` before the last `@`, no password can be there."""
    # Act
    shown = redact_text(text)

    # Assert
    assert shown == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/srv/a:hunter2@c.db", "***@c.db"),
        ("C:\\data\\x:hunter2@y.db", "C:***@y.db"),
        ("https://a b@host", "https://***@host"),
    ],
)
def test_a_colon_before_the_at_or_a_url_is_still_masked(
    text: str, expected: str
) -> None:
    """A `:` before the `@`, or a `://`, keeps the strict rule."""
    # Act
    shown = redact_text(text)

    # Assert
    assert shown == expected


_MARKER = "zq7SECRETmark"

_CREDENTIAL_FORMS = (
    "{u}:{p}@host",
    "{u}:{p}@host:5432/db",
    "see {u}:{p}@host",
    "https://{u}:{p}@host/x?y=1",
    "postgresql://{u}:{p}@h1:5432,h2:5432/db",
    "//{u}:{p}@host/path",
)


@pytest.mark.parametrize("form", _CREDENTIAL_FORMS)
def test_no_printable_character_in_a_password_shows_it(form: str) -> None:
    """Every printable character, on each side of a password, keeps it masked."""
    # Arrange
    texts = [
        form.format(u=user, p=f"{before}{_MARKER}{after}")
        for user in ("app", "", "a b", "x/y")
        for before in ("", *string.printable)
        for after in ("", *string.printable)
    ]

    # Act
    leaks = [text for text in texts if _MARKER in redact_text(text)]

    # Assert
    assert leaks == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "jdbc:postgresql://host/db?user=u&password=hunter2",
            "jdbc:postgresql://host/db?user=u&password=***",
        ),
        (
            "sqlite:///./db.sqlite?key=hunter2",
            "sqlite:///./db.sqlite?key=***",
        ),
        (
            "https://host?x=1&password=hunter2",
            "https://host?x=1&password=***",
        ),
        ("HTTPS://app:hunter2@Host:443", "HTTPS://app:***@Host:443"),
    ],
)
def test_a_masked_url_keeps_every_other_character(
    text: str, expected: str
) -> None:
    """Only the secret parts change, so the report shows the value in effect."""
    # Act
    shown = redact_text(text)

    # Assert
    assert shown == expected


@pytest.mark.parametrize(
    "text",
    [
        "jdbc:postgresql://host/db?user=u",
        "sqlite:///./db.sqlite",
        "https://host?x=1",
    ],
)
def test_a_url_with_nothing_to_mask_is_unchanged(text: str) -> None:
    """A URL that holds no credential comes back as it was written."""
    # Act
    shown = redact_text(text)

    # Assert
    assert shown == text


def test_a_url_the_parser_reads_differently_is_rebuilt() -> None:
    """A tab the parser drops makes a key a credential, so the parsed form is masked."""
    # Arrange
    text = "https://host/?pass\tword=hunter2"

    # Act
    shown = redact_url(text)

    # Assert
    assert shown == "https://host/?password=***"


def test_a_url_whose_mask_reads_differently_once_more_is_rebuilt() -> None:
    """An in-place mask that a second pass would change comes back rebuilt."""
    # Act
    shown = redact_url("https://h/?[token%3Dhunter2")

    # Assert
    assert shown == "https://h/?%5Btoken=***"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "postgresql://db.example.com/app?password=p@sshunter2",
            "postgresql://***",
        ),
        ("https://idp.example.com/jwks?token=abc@hunter2", "https://***"),
        ("https://h/cb#access_token=x@hunter2", "https://***"),
        ("https://h/?api_key=k@hunter2&region=eu", "https://***"),
        ("redis://app:pa?token=x@hunter2:6379/0", "redis://app:***"),
        ("redis://app:pa?no\tte@hunter2", "redis://app:***"),
    ],
)
def test_an_at_in_a_query_or_a_fragment_shows_no_part_of_a_credential(
    text: str, expected: str
) -> None:
    """When the last `@` stands in a credential, nothing after the span shows."""
    # Act
    shown = redact_text(text)

    # Assert
    assert shown == expected
    assert PASSWORD not in str(mask_setting(text)[0])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("redis://app:pa?ss@cache:6379/0", "redis://app:***@cache:6379/0"),
        ("redis://app:pa#ss@cache:6379/0", "redis://app:***@cache:6379/0"),
    ],
)
def test_a_password_that_holds_a_query_mark_keeps_the_host(
    text: str, expected: str
) -> None:
    """A `?` or `#` in a password hides nothing when no credential follows it."""
    # Act
    shown = redact_text(text)

    # Assert
    assert shown == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "postgresql://app:hunter2@db/app?to\tken=hunter2",
            "postgresql://app:***@db/app?***",
        ),
        ("\nhttp://app:hunter2@db#/p?to\nken=hunter2", "***@db#***"),
        ("see app:hunter2@db/x?to\rken=hunter2", "***@db/x?***"),
    ],
)
def test_a_query_with_a_tab_or_a_line_break_is_masked_whole_after_a_password(
    text: str, expected: str
) -> None:
    """A parser drops a tab or a line break, so a name it splits is never trusted."""
    # Act
    shown = redact_text(text)

    # Assert
    assert shown == expected


@pytest.mark.parametrize("multi_host", [False, True])
def test_a_url_with_a_control_character_is_rebuilt(multi_host: bool) -> None:  # noqa: FBT001
    """A tab splits a credential name, so the parsed form is the one masked."""
    # Arrange
    text = "postgresql://u2:hunter2@h2/db?to\tken=hunter2"

    # Act
    shown = redact_url(text, multi_host=multi_host)

    # Assert
    assert shown == "postgresql://u2:***@h2/db?token=***"


def test_a_multi_host_url_with_a_tab_in_a_name_masks_the_value() -> None:
    """The port of the first host stays, and the split `token` is masked."""
    # Act
    shown = redact_url(
        "postgresql://u@h1:5432,u2:hunter2@h2/db?to\tken=hunter2",
        multi_host=True,
    )

    # Assert
    assert shown == "postgresql://u@h1:5432,u2:***@h2/db?token=***"


def test_a_secret_url_error_shows_no_credential_a_tab_splits() -> None:
    """The text of a validation error masks a value under a split name."""

    # Arrange
    class Settings(BaseModel):
        url: SecretUrl[RedisDsn]

    # Act
    with pytest.raises(ValidationError) as raised:
        Settings(url="postgresql://u@h1:5432,u2:hunter2@h2/db?to\tken=hunter2")  # type: ignore[arg-type]

    # Assert
    assert PASSWORD not in str(raised.value)


def test_an_endpoint_with_an_at_in_a_credential_is_masked_in_both_reports() -> (
    None
):
    """A trace endpoint whose key holds an `@` shows no part of the key."""
    # Arrange
    trace = Trace(
        endpoint="https://collector.example.com:4318/v1/traces?api_key=k@hunter2"
    )
    micro = Grelmicro(uses=[trace])
    trace._resolve()

    # Act
    row = _report(trace, micro)["endpoint"]
    described = micro.describe().render()

    # Assert
    assert row.value == "https://collector.example.com:***"
    assert PASSWORD not in described


def test_an_endpoint_from_the_environment_with_an_at_in_a_credential_is_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same endpoint read from `OTEL_EXPORTER_OTLP_ENDPOINT` is masked alike."""
    # Arrange
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "https://collector.example.com:4318/?api_key=k@hunter2",
    )
    trace = Trace()
    micro = Grelmicro(uses=[trace])
    trace._resolve()

    # Act
    row = _report(trace, micro)["endpoint"]

    # Assert
    assert row.value == "https://collector.example.com:***"


@pytest.mark.parametrize(
    ("in_place", "swept"),
    [
        ("not a url", "https://host/?token=***"),
        ("https://host/?token=***", "not a url"),
    ],
)
def test_a_text_that_does_not_parse_is_never_proven_safe(
    in_place: str, swept: str
) -> None:
    """A URL masked in place is trusted only when both texts parse."""
    # Act
    proven = _reads_as(in_place, swept, multi_host=False)

    # Assert
    assert proven is False


def test_a_secret_url_keeps_every_other_character() -> None:
    """`describe()` reads a `SecretUrl` by the same in-place rule."""
    # Act
    shown = repr(SecretUrl[str]("https://host?x=1&password=hunter2"))

    # Assert
    assert shown == "SecretUrl('https://host?x=1&password=***')"


_DOCUMENTED_EXAMPLE = re.compile(r"^\| `(.+)` \| `(.+)` \|$", re.MULTILINE)


def test_the_documented_examples_are_what_a_report_shows() -> None:
    """Each row of the table under "A password in text" is what the code does."""
    # Arrange
    page = (DOCS / "config.md").read_text()
    start = page.index("#### A password in text")
    section = page[start : page.index("### In a test", start)]
    examples = _DOCUMENTED_EXAMPLE.findall(section)

    # Act
    shown = [(text, redact_text(text)) for text, _ in examples]

    # Assert
    assert len(examples) >= 10  # noqa: PLR2004
    assert shown == examples


# --- Marks through containers ------------------------------------------------


@pytest.mark.parametrize(
    "wrap",
    [
        lambda backoff: {"policy": backoff},
        lambda backoff: [backoff],
        lambda backoff: (backoff, "plain"),
        lambda backoff: {"nested": [{"policy": backoff}]},
    ],
    ids=["dict", "list", "tuple", "nested"],
)
async def test_a_deep_copy_keeps_the_marks_of_a_config_in_a_container(
    tmp_path: Path, wrap: Callable[[object], object]
) -> None:
    """A secret-set backoff held in a container stays masked after a copy."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_RETRY_SWEEPHELD_BACKOFF").write_text(
        '{"kind": "exponential", "base_delay": 0.25, "max_delay": 7.5}'
    )
    retry = Retry("sweepheld", when=ValueError)
    external = ExternalConfig(secrets=secrets)

    async with Grelmicro(uses=[external]) as micro:
        fallback = Fallback(
            "sweepheldout", when=ValueError, default=wrap(retry.config.backoff)
        )

        # Act
        await fallback.reconfigure(
            fallback.config.model_copy(
                update={"when": Match.exception(KeyError)}, deep=True
            )
        )

        # Assert
        shown = repr(_report(fallback, micro)["default"].value)
        assert "0.25" not in shown
        assert "7.5" not in shown
        assert "***" in shown


# --- Property: no value leaks, no value breaks a report ----------------------

EXAMPLES = int(os.environ.get("GRELMICRO_REPORT_EXAMPLES", "200"))
"""Random values tried per run. Set `GRELMICRO_REPORT_EXAMPLES=20000` for a
deeper local run."""

MARK = "zq7SECRETmark"
"""Planted in every credential slot and secret-marked field. Never shown."""

_ODD_CHARS = "abc=,#?@:;&%/\\ \t\n\"'`()[]{}<>|^~!$*+-._\u00e9\uff1a\uff20"
"""Characters a password or a user name is built from, the awkward ones
included: every delimiter of a URL, spaces, quotes, brackets and non-ASCII.
"""

_ANY_TEXT = st.text(
    st.one_of(st.sampled_from(_ODD_CHARS), st.characters()), max_size=6
)
"""Text of any characters at all, weighted toward the awkward ones."""

_FORMS = (
    "redis://{u}:{p}@cache:6379/0",
    "https://{u}:{p}@example.com/path?x=1",
    "postgresql://{u}:{p}@h1:5432,h2:5432/db",
    "//{u}:{p}@host/path",
    "{u}:{p}@host/repo.git",
    "{u}:{p}@host:path/repo.git",
    "https://example.org/#https://{u}:{p}@host",
    "https://example.org/?next=https://{u}:{p}@host/x",
    "/login#{u}:{p}@db",
    "see {u}:{p}@host and more",
    'source "{u}:{p}@host"',
    "a=redis://{u}:{p}@h,b=x",
    "redis://{u}:{p}@h1,redis://app:x@h2/0",
    "dsn: amqp://{u}:{p}@h/v",
)
"""Where a user name and a password sit in a text."""

_SCHEME_NAME_AT_END = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*\Z")


@st.composite
def _password(draw: st.DrawFn) -> str:
    """Return a password of any characters, around the marker."""
    return f"{draw(_ANY_TEXT)}{MARK}{draw(_ANY_TEXT)}"


@st.composite
def _user(draw: st.DrawFn) -> str:
    """Return a user name: a usual one, an empty one or an odd one."""
    return draw(
        st.one_of(
            st.sampled_from(["app", "user", "", "a,b", "u%3Ax"]),
            st.text(_ODD_CHARS, max_size=4),
        )
    )


def _planted(form: str, user: str, password: str) -> str:
    """Return `form` holding a user name and a password.

    A name followed by `://` that holds the first `:` of a text is a URL
    scheme, by definition. So a password never starts with `//` right
    after a user name that reads as a scheme, in a form with no `:` before
    the user name.
    """
    lead = form.partition("{u}")[0] + user
    if (
        ":" not in lead
        and password.startswith("//")
        and _SCHEME_NAME_AT_END.search(lead)
    ):
        password = f"-{password}"
    return form.format(u=user, p=password)


@st.composite
def _url_text(draw: st.DrawFn, forms: Sequence[str] = _FORMS) -> str:
    return _planted(
        draw(st.sampled_from(forms)), draw(_user()), draw(_password())
    )


_SAFE_PASSWORD = st.text("abcdefXYZ019", max_size=3).map(
    lambda edge: f"{edge}{MARK}{edge}"
)
"""A password a pydantic URL type parses as one, around the marker."""


class _MarkEnum(Enum):
    """Members whose values hold the marker."""

    URL = f"redis://app:{MARK}@h/0"
    PAIR = (f"redis://app:{MARK}@h/0", "x")


class _MarkModel(BaseModel):
    """A model of yours holding the marker as plain text."""

    token: str = MARK


@dataclasses.dataclass
class _MarkData:
    """A dataclass of yours holding the marker as plain text."""

    token: str = MARK


class _MarkRepr:
    """An object whose `repr` and `str` say the marker."""

    def __repr__(self) -> str:
        return MARK

    __str__ = __repr__


class _MarkPosingAsUrl:
    """An object whose `__class__` claims a URL type and whose `str` leaks."""

    @property
    def __class__(self) -> type:  # type: ignore[override]
        return AnyUrl

    def __str__(self) -> str:
        return f"redis://app:{MARK}@h/0"


class _HostileValue:
    """A value that refuses `==`, hashing, `repr` and `str`.

    Its class is ordinary, so the generator can handle it. The metaclass
    tricks have their own test above.
    """

    def __eq__(self, other: object) -> bool:
        msg = "no comparison"
        raise RuntimeError(msg)

    def __hash__(self) -> int:
        msg = "no hash"
        raise RuntimeError(msg)

    def __repr__(self) -> str:
        msg = f"no repr {MARK}"
        raise RuntimeError(msg)

    __str__ = __repr__


def _borrowed_name(text: str) -> object:
    """Return a model of yours that borrows a grelmicro config's name and module."""
    model = create_model(
        "TimeoutConfig",
        __module__="grelmicro.resilience.timeout",
        seconds=(str, text),
    )
    return model()


def _marked_fallback_config(text: str) -> FallbackConfig:
    """Return a grelmicro config with a field a secret source set."""
    config = FallbackConfig(when=Match.exception(ValueError), default=text)
    _mark_secret(config, {"default"})
    return config


def _unreadable_config() -> TimeoutConfig:
    """Return a grelmicro config with a field missing."""
    return TimeoutConfig.model_construct()


def _fields_set_raises() -> TimeoutConfig:
    """Return a grelmicro config whose `model_fields_set` cannot be read."""
    config = TimeoutConfig.model_construct()
    object.__setattr__(config, "__pydantic_fields_set__", None)
    return config


_HASHABLE: dict[str, Callable[[str, str], object]] = {
    "url-text": lambda text, _safe: text,
    "plain": lambda _text, _safe: "plain",
    "number": lambda _text, _safe: 2.5,
    "none": lambda _text, _safe: None,
    "enum-url": lambda _text, _safe: _MarkEnum.URL,
    "enum-pair": lambda _text, _safe: _MarkEnum.PAIR,
    "match-url-text": lambda text, _safe: Match.result(text),
    "match-model": lambda _text, _safe: Match.not_result(_MarkModel()),
    "match-message": lambda text, _safe: (
        Match.exception(KeyError) | Match.exception_message(contains=text)
    ),
    "match-nested": lambda text, _safe: (
        Match.result([text, _MarkData(), Match.result(_MarkRepr())])
        & Match.result(SecretStr(MARK))
    ),
}
"""Leaves a set or a dict key can hold, built from a URL text and a safe password."""

_LEAVES: dict[str, Callable[[str, str], object]] = {
    **_HASHABLE,
    "pydantic-url": lambda _text, safe: AnyUrl(f"redis://app:{safe}@h:6379/0"),
    "secret-url": lambda _text, safe: SecretUrl(
        AnyUrl(f"redis://app:{safe}@h:6379/0")
    ),
    "secret-url-text": lambda text, _safe: SecretUrl[str](text),
    "secret-str": lambda _text, _safe: SecretStr(MARK),
    "marked-config": lambda text, _safe: _marked_fallback_config(text),
    "config": lambda text, _safe: FallbackConfig(when=ValueError, default=text),
    "user-model": lambda _text, _safe: _MarkModel(),
    "dataclass": lambda _text, _safe: _MarkData(),
    "repr": lambda _text, _safe: _MarkRepr(),
    "posing-url": lambda _text, _safe: _MarkPosingAsUrl(),
    "posing-config": lambda _text, _safe: _PosingAsConfig(),
    "hostile": lambda _text, _safe: _HostileValue(),
    "hostile-class": lambda _text, _safe: _Hostile(),
    "class-raises": lambda _text, _safe: _ClassRaises(),
    "unreadable": lambda _text, _safe: _unreadable_config(),
    "fields-set-raises": lambda _text, _safe: _fields_set_raises(),
    "dead-proxy": lambda _text, _safe: _dead_proxy(),
    "live-proxy": lambda _text, _safe: weakref.proxy(_LIVE_REFERENT),
    "borrowed-name": lambda text, _safe: _borrowed_name(text),
    "secret-url-foreign": lambda _text, _safe: SecretUrl(_MarkPosingAsUrl()),
    "secret-url-repr": lambda _text, _safe: SecretUrl(_MarkRepr()),
}
"""Every kind of leaf, built inside the test so the generator never touches one."""


def _leaf(names: Sequence[str]) -> st.SearchStrategy[tuple[object, ...]]:
    return st.tuples(
        st.just("leaf"), st.sampled_from(names), _url_text(), _SAFE_PASSWORD
    )


def _branch(
    children: st.SearchStrategy[tuple[object, ...]],
) -> st.SearchStrategy[tuple[object, ...]]:
    hashable = _leaf(sorted(_HASHABLE))
    return st.one_of(
        st.tuples(st.just("list"), st.lists(children, max_size=3)),
        st.tuples(st.just("tuple"), st.lists(children, max_size=3)),
        st.tuples(
            st.just("dict"), st.lists(st.tuples(hashable, children), max_size=3)
        ),
        st.tuples(st.just("set"), st.lists(hashable, max_size=3)),
        st.tuples(st.just("frozenset"), st.lists(hashable, max_size=3)),
        st.tuples(st.just("in-config"), children),
    )


_RECIPES = st.recursive(_leaf(sorted(_LEAVES)), _branch, max_leaves=12)
"""Plain-data recipes the test turns into nested values."""


def _build(recipe: tuple[Any, ...]) -> object:  # noqa: PLR0911
    """Return the value a recipe describes, built fresh."""
    match recipe:
        case ("leaf", name, text, safe):
            return _LEAVES[name](text, safe)
        case ("list", items):
            return [_build(item) for item in items]
        case ("tuple", items):
            return tuple(_build(item) for item in items)
        case ("dict", pairs):
            return {_build(key): _build(item) for key, item in pairs}
        case ("set", items):
            return {_build(item) for item in items}
        case ("frozenset", items):
            return frozenset(_build(item) for item in items)
        case ("in-config", inner):
            return FallbackConfig(when=ValueError, default=_build(inner))
    raise AssertionError(recipe)


def _outputs(fallback: object, micro: Grelmicro) -> list[str]:
    """Return every rendering a report gives of `fallback`.

    The report is rendered too, so it must not raise. It is scoped to
    `fallback` among the live patterns: other objects alive in the process
    belong to other examples and other tests.
    """
    with only_patterns(fallback):
        report = micro.describe_config()
    report.render()
    repr(report)
    instance = report.of(fallback)
    described = describe_config_of(fallback)
    return [
        instance.render(),
        repr(instance),
        *(repr(row) for row in instance.values()),
        *(str(row.value) for row in instance.values()),
        json.dumps(described),
        repr(described),
        micro.describe().render(),
    ]


def _plants(text: str, web: str) -> list[tuple[object, Grelmicro]]:
    """Return every other place a text reaches a report from, each built.

    A config of yours run by a component, a `Match` that holds the text
    as the `when` of a `Retry`, and the two grelmicro configs that hold a
    URL as text, each as the default of a `Fallback`. A
    provider URL and a token endpoint are planted when their own
    validation takes the text.
    """
    micro = Grelmicro()
    plants: list[tuple[object, Grelmicro]] = [
        (_UserComponent("GREL_SWEEPPLANT_", _UserConfig(dsn=text)), micro),
        (
            Fallback(
                "sweepplantjwks",
                when=ValueError,
                default=JWKSConfig(url=web, audience="api"),
            ),
            micro,
        ),
    ]
    plants.append(
        (
            Retry(
                "sweepplantmatch",
                attempts=2,
                when=Match.result(text)
                | Match.not_exception_message(contains=web),
            ),
            micro,
        )
    )
    try:
        endpoint = OAuthClientConfig(client_id="app", token_endpoint=web)
    except ValidationError:
        pass
    else:
        plants.append(
            (
                Fallback("sweepplantoauth", when=ValueError, default=endpoint),
                micro,
            )
        )
    for build in (RedisProvider, PostgresProvider):
        try:
            provider = build(text)
        except SettingsValidationError:
            continue
        plants.append((provider, Grelmicro(uses=[provider])))
    return plants


@settings(
    max_examples=EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(
    recipe=_RECIPES,
    text=_url_text(),
    web=_url_text(forms=["https://{u}:{p}@idp.example/keys"]),
)
def test_no_value_leaks_a_credential_or_breaks_a_report(
    recipe: tuple[Any, ...], text: str, web: str
) -> None:
    """Every report answers, and no rendering ever holds the marker."""
    # Arrange
    value = _build(recipe)
    built = Fallback("sweepproperty", when=ValueError, default=value)
    moved = Fallback("sweeppropertyre", when=ValueError, default="plain")
    asyncio.run(
        moved.reconfigure(moved.config.model_copy(update={"default": value}))
    )
    micro = Grelmicro()

    # Act
    outputs = [*_outputs(built, micro), *_outputs(moved, micro)]
    for item, app in _plants(text, web):
        outputs.extend(_outputs(item, app))
    outputs.append(str(_location(text)))
    outputs.append(str(mask_setting(text, name="dsn", own=False)[0]))

    # Assert
    for output in outputs:
        assert MARK not in output


def test_a_class_that_borrows_a_config_name_is_not_opened() -> None:
    """Only the very class the module holds counts as a grelmicro config."""
    # Act
    shown, sensitive = mask_setting(_borrowed_name(MARK))

    # Assert
    assert shown == "<TimeoutConfig>"
    assert sensitive


@pytest.mark.parametrize(
    "inner", [_MarkPosingAsUrl, _MarkRepr], ids=["posing-url", "repr"]
)
def test_a_secret_url_never_shows_a_foreign_object(
    inner: Callable[[], object],
) -> None:
    """A `SecretUrl` holding an object pydantic did not build reads `***`."""
    # Act
    shown, sensitive = mask_setting(SecretUrl(inner()))

    # Assert
    assert shown == "***"
    assert sensitive


def test_a_secret_mark_reaches_a_config_deep_in_containers() -> None:
    """A secret field marks a config held in a list of lists, whole."""
    # Arrange
    inner = TimeoutConfig(seconds=2.0)
    config = FallbackConfig(when=Match.exception(ValueError), default=[[inner]])

    # Act
    _mark_secret(config, {"default"})

    # Assert
    shown, _ = mask_setting(inner)
    assert shown == {"seconds": "***"}


async def test_an_inserted_member_keeps_the_marks_of_the_others(
    tmp_path: Path,
) -> None:
    """A list with a new first member still pairs each config with its copy."""
    # Arrange
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "GREL_RETRY_SWEEPINSERT_BACKOFF").write_text(
        '{"kind": "exponential", "base_delay": 0.25, "max_delay": 7.5}'
    )
    retry = Retry("sweepinsert", when=ValueError)
    external = ExternalConfig(secrets=secrets)

    async with Grelmicro(uses=[external]) as micro:
        backoff = retry.config.backoff
        fallback = Fallback(
            "sweepinsertout", when=ValueError, default=[backoff]
        )

        # Act
        await fallback.reconfigure(
            fallback.config.model_copy(
                update={
                    "default": [
                        TimeoutConfig(seconds=1.0),
                        backoff.model_copy(deep=True),
                    ]
                }
            )
        )

        # Assert
        shown = repr(_report(fallback, micro)["default"].value)
        assert "0.25" not in shown
        assert "7.5" not in shown


async def test_an_unreadable_field_keeps_the_record_of_the_others() -> None:
    """A field that cannot be read never stops the others being recorded."""
    # Arrange
    fallback = Fallback("sweepunrecord", when=ValueError, default="plain")
    replaced = FallbackConfig.model_construct(
        when=fallback.config.when, default="moved"
    )

    # Act
    await fallback.reconfigure(replaced)

    # Assert
    report = _report(fallback, Grelmicro())
    assert report["default"].source == "reconfigure"
    assert report["default"].unapplied
    assert report["when"].source == "keyword"


class _WithPrivate(BaseModel):
    """A model of yours with a private attribute."""

    name: str = "same"
    _tag: str = PrivateAttr(default="first")


async def test_a_change_only_a_private_attribute_holds_still_applies() -> None:
    """The model's own `==` decides first, as before."""
    # Arrange
    first = _WithPrivate()
    second = _WithPrivate()
    second._tag = "second"
    fallback = Fallback("sweepprivate", when=ValueError, default=first)

    # Act
    await fallback.reconfigure(
        fallback.config.model_copy(update={"default": second})
    )

    # Assert
    assert fallback.config.default is second


class _RefusesEverything:
    """A component or provider whose every attribute read raises."""

    def __getattribute__(self, name: str) -> object:
        if name.startswith("__") and name.endswith("__"):
            return object.__getattribute__(self, name)
        msg = f"no {name}"
        raise RuntimeError(msg)


class _ProviderWithBrokenSetting:
    """A provider that records a setting it cannot read back."""

    short_name = "broken"
    _env_prefix = "GREL_BROKEN_"
    _sources: ClassVar[dict[str, object]] = {}

    @property
    def _url(self) -> str:
        msg = "no url"
        raise RuntimeError(msg)


def test_one_bad_component_never_breaks_the_report() -> None:
    """Components and providers that cannot be read leave the rest reported."""
    # Arrange
    from grelmicro._config import FieldSource  # noqa: PLC0415
    from grelmicro._config_report import build_config_report  # noqa: PLC0415

    _ProviderWithBrokenSetting._sources = {"url": FieldSource("keyword")}
    fallback = Fallback("sweepbadneighbour", when=ValueError, default="plain")
    micro = SimpleNamespace(
        providers=[_RefusesEverything(), _ProviderWithBrokenSetting()],
        components=[_RefusesEverything(), fallback],
    )

    # Act
    report = build_config_report(cast("Grelmicro", micro))

    # Assert
    assert report.of(fallback)["default"].value == "plain"
    report.render()


# --- Defensive branches, each reached on purpose -----------------------------


class _OddModule:
    """A class whose module is not text."""


_OddModule.__module__ = 5  # type: ignore[assignment]  # ty: ignore[invalid-assignment]


class _DeclaresNothing:
    """A class that claims a declared config without a name of its own."""

    __grelmicro_config__ = object()


@pytest.mark.parametrize(
    "value", [_OddModule, _DeclaresNothing], ids=["odd-module", "no-name"]
)
def test_an_odd_class_is_never_a_grelmicro_config(
    value: Callable[[], object],
) -> None:
    """A class whose names cannot be read shows as its type, never raising."""
    from grelmicro._redact import is_own_config  # noqa: PLC0415

    assert not is_own_config(value())


def test_an_object_with_no_fields_reports_none() -> None:
    """Fields read from a value that is no model are none."""
    from grelmicro._redact import field_names  # noqa: PLC0415

    assert field_names(object()) == ()


def test_a_value_that_fails_mid_walk_shows_as_its_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure inside the walk shows the value as its type."""
    from grelmicro import _redact  # noqa: PLC0415

    def _broken(_value: object) -> None:
        msg = "walk failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(_redact, "_shown_leaf", _broken)

    assert mask_setting(MARK) == ("<str>", True)


def test_a_masked_value_that_fails_to_serialize_shows_as_its_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`describe()` shows a masked value it cannot serialize as its type."""
    from grelmicro import _describe  # noqa: PLC0415

    def _broken(*_args: object, **_kwargs: object) -> None:
        msg = "no json"
        raise RuntimeError(msg)

    monkeypatch.setattr(_describe, "to_jsonable_python", _broken)

    assert _describe._plain(MARK) == "<str>"


def test_a_nested_source_that_fails_takes_the_parent_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nested field whose source cannot be worked out takes its parent's."""
    from grelmicro import _config_report  # noqa: PLC0415

    def _broken(*_args: object) -> None:
        msg = "no leaf"
        raise RuntimeError(msg)

    monkeypatch.setattr(_config_report, "leaf_source", _broken)
    fallback = Fallback(
        "sweepleaf", when=ValueError, default=TimeoutConfig(seconds=2.0)
    )

    assert _report(fallback, Grelmicro())["default.seconds"].source == "keyword"


def test_a_component_whose_report_fails_reports_no_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One object whose report fails is listed with no field."""
    from grelmicro import _config_report  # noqa: PLC0415

    def _broken(*_args: object, **_kwargs: object) -> None:
        msg = "no report"
        raise RuntimeError(msg)

    monkeypatch.setattr(_config_report, "instance_report", _broken)
    fallback = Fallback("sweepnoreport", when=ValueError, default="plain")

    assert len(_report(fallback, Grelmicro())) == 0


def test_a_provider_with_an_odd_record_is_still_reported() -> None:
    """A provider listed twice, with a record entry that is not a source."""
    from grelmicro._config import FieldSource  # noqa: PLC0415
    from grelmicro._config_report import build_config_report  # noqa: PLC0415

    provider = _ProviderWithBrokenSetting()
    object.__setattr__(
        provider,
        "_sources",
        {"url": FieldSource("keyword"), "odd": "not a source"},
    )
    holder = SimpleNamespace(_config=TimeoutConfig(seconds=1.0))
    micro = SimpleNamespace(providers=[provider, provider], components=[holder])

    report = build_config_report(cast("Grelmicro", micro))

    assert report.of(holder).kind == "simplenamespace"
    assert report.of(provider)["url"].value == "<unreadable>"


def test_a_set_of_configs_shows_as_a_list() -> None:
    """A set whose members show as dicts is shown as a list of them."""
    # Act
    shown, _ = mask_setting({TimeoutConfig(seconds=1.0)})

    # Assert
    assert shown == [{"seconds": 1.0}]


def test_three_keys_masked_alike_all_stay() -> None:
    """A third collided key takes the next free suffix."""
    # Act
    shown, _ = mask_setting(
        {f"https://u:{secret}@h": index for index, secret in enumerate("abc")}
    )

    # Assert
    assert isinstance(shown, dict)
    assert sorted(shown.values()) == [0, 1, 2]


def test_a_config_nested_past_the_limit_is_one_row() -> None:
    """A chain of configs deeper than the limit ends in one row, its type."""
    # Arrange
    inner: object = "plain"
    for _ in range(20):
        inner = FallbackConfig(when=Match.exception(ValueError), default=inner)
    fallback = Fallback("sweepchain", when=ValueError, default=inner)

    # Act
    report = _report(fallback, Grelmicro())

    # Assert
    assert "<FallbackConfig>" in [row.value for row in report.values()]


def test_an_empty_report_says_so() -> None:
    """A report with no object renders one line."""
    from grelmicro._config_report import ConfigReport  # noqa: PLC0415

    assert ConfigReport([]).render() == "No configuration recorded."


def test_a_field_whose_value_cannot_be_written_shows_its_type() -> None:
    """A row value that neither serializes nor prints renders as its type."""
    from grelmicro._config_report import (  # noqa: PLC0415
        FieldReport,
        InstanceReport,
    )

    row = FieldReport(name="odd", value=_HostileValue(), source="default")
    report = InstanceReport("fallback", "odd", {"odd": row})

    assert "<_HostileValue>" in report.render()
