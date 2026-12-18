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
import uuid
from collections import OrderedDict, deque
from collections.abc import Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple, cast, overload

import pytest
from pydantic import AnyUrl, BaseModel, SecretStr
from redis.asyncio import Redis

from grelmicro import Grelmicro
from grelmicro._config import Reconfigurable, reconfigure_all
from grelmicro._describe import _config_of as describe_config_of
from grelmicro.config import ExternalConfig
from grelmicro.outbox._message import OutboxRecord
from grelmicro.providers.postgres import PostgresConfig, PostgresProvider
from grelmicro.providers.redis import RedisConfig, RedisProvider
from grelmicro.providers.valkey import ValkeyConfig, ValkeyProvider
from grelmicro.resilience import Fallback, Match
from grelmicro.resilience.fallback import FallbackConfig
from grelmicro.types import SecretUrl

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from asyncpg import Pool

    from grelmicro.describe import InstanceReport
    from grelmicro.providers._base import Provider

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
    """In any case, the variable reported is the one the value came from."""
    # Arrange
    monkeypatch.setenv("grel_fallback_sweepcase_default", '"instance"')
    monkeypatch.setenv("GREL_FALLBACK_DEFAULT", '"kind"')

    # Act
    fallback = Fallback("sweepcase", when=ValueError)

    # Assert
    default = _report(fallback, Grelmicro())["default"]
    assert fallback.config.default == "instance"
    assert default.variable == "GREL_FALLBACK_SWEEPCASE_DEFAULT"
    assert [lost.variable for lost in default.unapplied] == [
        "GREL_FALLBACK_DEFAULT"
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
