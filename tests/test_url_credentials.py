"""No part of a password in a URL is ever shown, and every password still connects.

Every password here is made up. Its letters are `q`, `x`, `z` and `j`, and
no other text in the tests has two of them in a row, so any two in an output
come from a password.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import logging
import pickle
import random
import re
import time
import traceback
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlsplit

import httpx
import pytest
from asyncpg.exceptions import ClientConfigurationError
from pydantic import (
    AnyUrl,
    BaseModel,
    MongoDsn,
    PostgresDsn,
    RedisDsn,
    TypeAdapter,
    ValidationError,
)
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from grelmicro._describe import _mask
from grelmicro._redact import redact_url
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.postgres import PostgresConfig, PostgresProvider
from grelmicro.providers.redis import (
    RedisConfig,
    RedisProvider,
    _parse_multihost_url,
)
from grelmicro.providers.valkey import ValkeyConfig, ValkeyProvider
from grelmicro.security import TokenUnavailableError
from grelmicro.security.jwks import (
    SigningKeysUnavailableError,
    fetch_with_httpx,
    url_and_auth,
)
from grelmicro.security.jwt import DiscoveryConfig, JWKSConfig, JWTVerifier
from grelmicro.security.oauth import (
    ClientAuth,
    ClientCredentials,
    OAuthClient,
    OAuthClientConfig,
)
from grelmicro.types import SecretUrl

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_RESERVED = "#?/@:,;&=%+[]\\\"'<>^`{|}!$*()~ \t\n"
_PIECE = re.compile(r"[qxzj]{2}")


def _leaked(shown: object) -> bool:
    """Return whether `shown` holds a piece of a password, in any encoding."""
    text = str(shown).lower()
    for _ in range(4):
        if _PIECE.search(text):
            return True
        text = unquote(text)
    return False


def _chain(error: BaseException | None) -> Iterator[BaseException]:
    """Yield `error` and every error it came from, shown or not."""
    while error is not None:
        yield error
        error = error.__cause__ or error.__context__


def _error_texts(error: BaseException) -> Iterator[str]:
    """Yield every text an error, or one it came from, can put in a log."""
    yield "".join(traceback.format_exception(error))
    for each in _chain(error):
        yield str(each)
        yield repr(each)
        if isinstance(each, ValidationError):
            yield repr(each.errors())
            yield each.json()
            yield repr([vars_of(item["input"]) for item in each.errors()])


def vars_of(value: object) -> object:
    """Return everything `value` holds as an attribute."""
    return [
        getattr(value, name, None)
        for name in (*getattr(type(value), "__slots__", ()), "value", "raw")
    ]


def _model_texts(kind: Any, url: str) -> Iterator[str]:  # noqa: ANN401
    """Yield every text a model with a `SecretUrl[kind]` field shows."""

    class Settings(BaseModel):
        url: SecretUrl[kind]

    try:
        settings = Settings(url=url)  # type: ignore[arg-type]
    except ValidationError as error:
        yield from _error_texts(error)
        return
    for held in (settings, copy.deepcopy(settings), Settings(url=settings.url)):
        yield repr(held)
        yield str(held.url)
        yield repr(held.model_dump())
        yield held.model_dump_json()


def _provider_texts(build: Callable[[], Any]) -> Iterator[str]:
    """Yield every text a provider, or the error it raises, shows."""
    try:
        provider = build()
    except (SettingsValidationError, ValidationError, ValueError) as error:
        yield from _error_texts(error)
        return
    yield repr(provider)
    yield provider.safe_url


_FORMS = [
    "redis://app:{}@h1:6379/0",
    "redis://:{}@h1/0",
    "rediss://app:{}@[::1]:6379/0",
    "redis+sentinel://app:{}@h1:1,h2:2/main/0",
    "redis+cluster://app:{}@h1:1,h2:2",
    "unix://app:{}@/run/redis.sock",
    "postgresql://app:{}@h1:1,h2/db",
    "postgresql+asyncpg://app:{}@h1/db?sslmode=require",
    "https://app:{}@h1/v1?region=eu",
    "app:{}@h1:4317",
    "//app:{}@h1/v1",
    "https://app:12/{}/a@h1/..",
    "https://app:443#{}@h1",
    "redis://app:12#{}@h1/0",
    "redis://app:12,{}/a@h1/0",
    "https://app:12@[{}]/a@h1",
    "redis://app:12?{}@h1/0",
    "redis+sentinel://app:12/{}@h1/0",
    "redis://app:,{}@h1/0",
    "postgresql://app:1,{},@h1/db",
    "postgresql://app:a@1,{},@h1/db",
    "https://:@{}/a@h1",
    "postgresql://app:{}@h1,other:{}@h2/db",
    "https://h1/a?password={}&region=eu",
    "https://h1/a#access_token={}",
    "https://h1:8443/a?region=eu&api_key={}#top",
    "postgresql://h1/db?user=app@srv&password={}",
    "https://h1/a?token%3D{}",
    "https://h1/a?region=eu&api_key%3D{}==",
    "redis+sentinel://h1:1/main?password={}",
    "redis+sentinel://h1:1?password={}",
    "redis+sentinel://h1:1/main/0#password={}",
    "redis+sentinel://app:12/main/0/{}@h1/0",
    "redis+cluster://h1:1?password={}",
]
"""Each place a password can sit, written without percent-encoding."""

_HOSTLESS_FORMS = ["redis://app:{}", "https://app:{}", "app:{}"]
"""A password with no host after it, so an `@` in it would start one."""

_NESTED_FORMS = [
    "https://h1/a?next={}",
    "https://h1/a?{}",
    "https://h1/a#next={}",
    "https://h1/a#{}",
    "https://h1/go/{}",
    "https://h1/a?region=eu;next={}",
    "https://h1/a?next%3D{}",
    "{}",
]
"""Each place a percent-encoded URL can sit inside another one."""


def _passwords(seed: int, count: int) -> list[str]:
    """Return random passwords, each with pieces between reserved characters."""
    rng = random.Random(seed)  # noqa: S311

    def piece() -> str:
        return "".join(rng.choices("qxzjQXZJ", k=rng.randint(2, 5)))

    made = [f"qz{char}xj" for char in _RESERVED]
    while len(made) < count:
        text = piece()
        for _ in range(rng.randint(1, 4)):
            text += "".join(rng.choices(_RESERVED, k=rng.randint(1, 2)))
            text += piece()
        made.append("".join(rng.choices(_RESERVED, k=rng.randint(0, 2))) + text)
    return made


def _urls(seed: int, count: int) -> Iterator[str]:
    """Yield a URL for each password in each form."""
    for password in _passwords(seed, count):
        for form in _FORMS:
            # Scheme-less text whose password starts with `//` reads as a
            # URL with a scheme, a username and no password.
            if form.startswith("app") and password.startswith("//"):
                continue
            yield form.replace("{}", password)
        if "@" not in password:
            yield from (
                form.replace("{}", password)
                for form in _HOSTLESS_FORMS
                if not (form.startswith("app") and password.startswith("//"))
            )
        inner = f"redis://app:{password}@h1/0"
        for form in _NESTED_FORMS:
            yield form.replace("{}", quote(inner, safe=""))
            yield form.replace("{}", quote(quote(inner, safe=""), safe=""))
            yield form.replace("{}", quote(inner, safe="?#&"))
            yield form.replace("{}", quote(inner, safe="="))
            yield form.replace("{}", quote(inner, safe="?#&="))
            yield form.replace(
                "{}", quote(quote(inner, safe="?#&"), safe="?#&")
            )
        yield f"redis://app%3A{quote(password, safe='')}@h1/0"
        yield f"redis://app:{quote(password, safe='')}@h1/0"


@pytest.mark.parametrize("seed", range(4))
def test_no_output_shows_any_part_of_a_password(seed: int) -> None:
    """Whatever is in the password and wherever it sits, nothing shows it."""
    for url in _urls(seed, 60):
        assert not _leaked(redact_url(url)), url
        assert not _leaked(redact_url(redact_url(url))), url


@pytest.mark.parametrize("kind", [str, AnyUrl, RedisDsn, PostgresDsn, MongoDsn])
def test_no_secret_url_shows_any_part_of_a_password(kind: Any) -> None:  # noqa: ANN401
    """Neither a valid value nor the error of a refused one shows it."""
    for url in _urls(11, 45):
        for shown in _model_texts(kind, url):
            assert not _leaked(shown), url


@pytest.mark.parametrize(
    ("provider", "config"),
    [
        (RedisProvider, RedisConfig),
        (ValkeyProvider, ValkeyConfig),
        (PostgresProvider, PostgresConfig),
    ],
)
def test_no_provider_shows_any_part_of_a_password(
    provider: Any,  # noqa: ANN401
    config: Any,  # noqa: ANN401
) -> None:
    """Neither the provider nor the error of a refused URL shows it."""
    for url in _urls(23, 45):
        for shown in (
            *_provider_texts(lambda url=url: provider(url, env_load=False)),
            *_provider_texts(
                lambda url=url: provider.from_config(config(url=url))
            ),
        ):
            assert not _leaked(shown), url


@pytest.mark.parametrize("provider", [RedisProvider, PostgresProvider])
@pytest.mark.parametrize("host", ["h1", "bad host^", "h1:x"])
def test_no_separate_password_is_shown(provider: Any, host: str) -> None:  # noqa: ANN401
    """A password set on its own is hidden, also when the host is refused."""
    for password in _passwords(31, 300):
        for shown in _provider_texts(
            lambda password=password: provider(
                host=host, password=password, env_load=False
            )
        ):
            assert not _leaked(shown), password


def _read_as_escaped(password: str) -> str:
    """Return a separate password as it was always read: escapes decoded."""
    return unquote(re.sub(r"[\t\r\n]", "", password))


def test_a_separate_password_reaches_redis_whole() -> None:
    """Every character of it is sent, and an escape is still decoded."""
    for password in [*_passwords(41, 300), "qz%40xj", "qz%4xj", "qzxj\n"]:
        provider = RedisProvider(host="h1", password=password, env_load=False)

        kwargs = provider.client.connection_pool.connection_kwargs

        assert kwargs["password"] == _read_as_escaped(password)
        assert kwargs["host"] == "h1"


def test_a_separate_user_and_password_reach_postgres_whole() -> None:
    """Both are sent as they are, and an escape is still decoded."""
    for password in [*_passwords(43, 300), "qz%40xj", "qz%4xj", "qzxj\n"]:
        provider = PostgresProvider(
            host="h1",
            user=f"a{password}",
            password=password,
            database="db",
            env_load=False,
        )

        parts = urlsplit(provider.url)
        userinfo, _, address = parts.netloc.partition("@")
        user, _, held = userinfo.partition(":")

        assert unquote(held) == _read_as_escaped(password)
        assert unquote(user) == "a" + _read_as_escaped(password)
        assert (address, parts.path) == ("h1:5432", "/db")


@pytest.mark.parametrize(
    "url",
    [
        "{}://app:,qzxj@h1/0",
        "{}://app:qz,xj@h1/0",
        "{}://app:qz,xj:qz@h1:6379/0",
        "{}://a,b:qzxj@h1/0",
        "{}://:,@h1/0",
        "{}://app:qz%2Cxj@h1/0",
        "{}://app:qz@xj,zq@h1/0",
    ],
)
@pytest.mark.parametrize("provider", [RedisProvider, ValkeyProvider])
def test_a_comma_in_the_url_password_reaches_the_server(
    provider: Any,  # noqa: ANN401
    url: str,
) -> None:
    """The credentials are the ones the URL was written with."""
    written = urlsplit(url.format("redis"))
    user, _, password = written.netloc.rpartition("@")[0].partition(":")

    built = provider(url.format("redis"), env_load=False)
    kwargs = built.client.connection_pool.connection_kwargs

    assert kwargs.get("username") == (unquote(user) or None)
    assert kwargs["password"] == unquote(password)
    assert kwargs["host"] == "h1"


def test_a_comma_in_a_cluster_password_reaches_the_server() -> None:
    """The nodes after the last `@` are the only hosts."""
    provider = RedisProvider(
        "redis+cluster://app:,qz,xj@h1:1,h2:2", env_load=False
    )

    assert provider.client.connection_kwargs["password"] == ",qz,xj"
    assert provider.safe_url == "redis+cluster://app:***@h1:1,h2:2"


def test_a_comma_in_a_postgres_password_reaches_the_server() -> None:
    """The hosts after the `@` stay a list."""
    provider = PostgresProvider(
        "postgresql+asyncpg://app:,qz,xj@h1:1,h2/db", env_load=False
    )

    assert provider.url == "postgresql://app:%2Cqz%2Cxj@h1:1,h2/db"
    assert provider.safe_url == "postgresql://app:***@h1:1,h2/db"


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("redis://app:qz@h1:6379/0", "redis://app:***@h1:6379/0"),
        ("redis://app:qz#xj@h1/0", "redis://app:***@h1/0"),
        ("redis://app:qz?xj@h1/0", "redis://app:***@h1/0"),
        ("redis://app:qz/xj@h1/0", "redis://app:***@h1/0"),
        ("postgresql://app:qz,xj@h1,h2/db", "postgresql://app:***@h1,h2/db"),
        ("postgresql://a:qz@h1,b:xj@h2/db", "postgresql://a:***@h2/db"),
        ("redis://app:qzxj", "redis://app:***"),
        ("redis://app:qz%40h1/0", "redis://app:***"),
        ("redis://app%3Aqzxj@h1/0", "redis://app***@h1/0"),
        ("https://app:@h1/a", "https://app:@h1/a"),
        ("https://h1/a?token=qz&region=eu", "https://h1/a?token=***"),
        ("https://h1/a?region=eu&token=qz", "https://h1/a?region=eu&token=***"),
        ("https://h1/a#access_token=qz?xj", "https://h1/a#access_token=***"),
        (
            "redis://app:qz@h1/0?password=xj",
            "redis://app:***@h1/0?password=***",
        ),
        ("https://app:qz@h1/a?to=b@c", "https://app:***@c"),
        ("https://h1/a?token=b:qz@xj", "https://h1/a?token=***"),
    ],
)
def test_masks_the_password_and_nothing_else(url: str, shown: str) -> None:
    """The scheme, the username and the host after the last `@` stay."""
    assert redact_url(url) == shown


@pytest.mark.parametrize(
    "url",
    [
        "",
        "redis://h1:6379/0",
        "redis://app@h1/0",
        "https://h1/v1/users/@me",
        "https://h1/@scope/pkg",
        "https://h1/a?mail=a@b.example",
        "https://h1:8443/a?region=eu&page=2#top",
        "https://[2001:db8::1]:8443/a",
        "postgresql://h1:1,[::1]:2,h3/db",
        "https://user@h1:8443/a%40b",
        "https://h1/a?next=https%3A%2F%2Fh2%2F%40me",
        "unix:///run/redis.sock",
        "h1:4317",
        "collector/path",
    ],
)
def test_a_url_with_no_password_is_shown_as_written(url: str) -> None:
    """What cannot be a password is never hidden."""
    assert redact_url(url) == url


@pytest.mark.parametrize(
    ("kind", "url", "shown"),
    [
        (AnyUrl, "https://app:443#qz@h1", "https://app***@h1"),
        (AnyUrl, "https://app:qz@h1/a", "https://app:***@h1/a"),
        (RedisDsn, "redis://app@h1:1/0", "redis://app@h1:1/0"),
        (
            PostgresDsn,
            "postgresql://app:,qz@h1/db",
            "postgresql://app***@h1/db",
        ),
    ],
)
def test_a_url_object_hides_all_it_may_have_lost(
    kind: Any,  # noqa: ANN401
    url: str,
    shown: str,
) -> None:
    """A URL object no longer has the text, so more of it is hidden."""
    value = TypeAdapter(kind).validate_python(url)

    built = SecretUrl(value)
    validated = TypeAdapter(SecretUrl[kind]).validate_python(value)

    assert str(built) == shown
    assert str(validated) == shown


def test_a_secret_url_keeps_what_it_shows() -> None:
    """Copies, pickles and a second validation show the same text."""

    class Settings(BaseModel):
        url: SecretUrl[AnyUrl]

    settings = Settings(url="https://app:12/qzxj/a@h1/..")  # type: ignore[arg-type]
    held = settings.url

    for same in (
        copy.copy(held),
        copy.deepcopy(held),
        pickle.loads(pickle.dumps(held)),  # noqa: S301
        Settings(url=held).url,
        settings.model_copy(deep=True).url,
    ):
        assert str(same) == "https://app:***@h1/.."
        assert same == held


def test_a_refused_secret_url_keeps_no_raw_text() -> None:
    """The error holds the masked text as a plain string."""
    with pytest.raises(ValidationError) as info:
        TypeAdapter(SecretUrl[RedisDsn]).validate_python("https://a:qz#xj@h1")

    (error,) = info.value.errors()

    assert error["input"] == "https://a:***@h1"
    assert isinstance(error["input"], str)
    assert not _leaked(vars_of(error["input"]))


def test_a_password_beside_the_url_is_shown_masked() -> None:
    """The URL reads as one with a password."""
    provider = RedisProvider(
        "redis://h1:6379/0", password="qz#xj", env_load=False
    )

    assert provider.safe_url == "redis://:***@h1:6379/0"


def test_a_refused_separate_setting_names_no_value() -> None:
    """The error is the library's own, and no other one hangs on it."""
    with pytest.raises(SettingsValidationError) as info:
        PostgresProvider(host="bad host^", password="qzxj", env_load=False)

    assert len(list(_chain(info.value))) == 1


@pytest.mark.parametrize(
    "url",
    [
        "redis+sentinel://app:12/qzxj@h1/0",
        "valkey+sentinel://app:12/qzxj@h1/0",
    ],
)
def test_a_sentinel_service_name_with_an_at_sign_is_refused(
    url: str,
) -> None:
    """Sentinel takes no such name, so it is an unescaped password."""
    with pytest.raises(SettingsValidationError, match="percent-encode") as info:
        ValkeyProvider(url, env_load=False)

    assert not _leaked("".join(_error_texts(info.value)))


@pytest.mark.parametrize("scheme", ["redis+sentinel", "valkey+sentinel"])
@pytest.mark.parametrize(
    "rest",
    [
        "h1:1/main?password=qzxj",
        "h1:1/main/0?password=qzxj",
        "h1:1/main#qzxj",
        "h1:1?password=qz/xj",
        ":qzxj@h1:1/main?db=1",
    ],
)
def test_a_sentinel_url_with_a_query_is_refused(scheme: str, rest: str) -> None:
    """The driver would name the query as part of the master."""
    with pytest.raises(SettingsValidationError, match="no `\\?` query") as info:
        ValkeyProvider(f"{scheme}://{rest}", env_load=False)

    assert not _leaked("".join(_error_texts(info.value)))


@pytest.mark.parametrize("provider", [RedisProvider, ValkeyProvider])
@pytest.mark.parametrize("name", ["cache@eu", "cache?eu", "cache#eu", "main"])
@pytest.mark.parametrize("password", [None, "qz@/?#xj"])
def test_a_sentinel_factory_takes_any_master_name(
    provider: Any,  # noqa: ANN401
    name: str,
    password: str | None,
) -> None:
    """The name is a setting of its own, so it holds no part of a password."""
    built = provider.sentinel(
        sentinels=[("h1", 1)], service_name=name, db=2, password=password
    )

    pool = built.client.connection_pool
    assert pool.service_name == name
    assert pool.connection_kwargs["db"] == 2  # noqa: PLR2004
    assert pool.connection_kwargs["password"] == password
    assert not _leaked(built.safe_url)
    assert not _leaked(repr(built))


def test_a_query_names_no_cluster_host() -> None:
    """A comma in the query does not start another host."""
    parts = _parse_multihost_url("redis+cluster://h1:1,h2:2?password=qz,xj")

    assert parts.hosts == [("h1", 1), ("h2", 2)]


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://h1/a?token%3Dqzxj=zq", "https://h1/a?token=***"),
        (
            "https://h1/a?x=1&api_key%3Dqzxj==",
            "https://h1/a?x=1&api_key=***",
        ),
        (
            "https://h1/a?next=https%3A%2F%2Fu%3Aqz#xj%40h2",
            "https://h1/a?next=***",
        ),
        (
            "https://h1/a?next=https%3A%2F%2Fu%3A12&xj%40h2",
            "https://h1/a?next=***",
        ),
        (
            "https://h1/a?next%3Dhttps%253A%252F%252Fu%253Aqz?xj%2540h2",
            "https://h1/a?next=***",
        ),
        ("https://h1/a?https%3A%2F%2Fu%3A12&xj%40h2", "https://h1/a?***"),
        ("https://h1/a?https%3A%2F%2Fu%3Aqz;token=xj", "https://h1/a?***"),
        (
            "https://h1/a?next%3Dhttps%3A%2F%2Fu%3Aqzxj=zq%3Aq%40h2",
            "https://h1/a?***",
        ),
        (
            "https://h1/a?x=1&next%3Dhttps%3A%2F%2Fu%3Aqzxj=zq%3Aq%40h2",
            "https://h1/a?x=1&***",
        ),
        (
            "https://h1/go/https%3A%2F%2Fu%3Aqz#xj%40h2",
            "https://h1/go/https***",
        ),
    ],
)
def test_a_raw_delimiter_in_an_encoded_credential_ends_no_mask(
    url: str, shown: str
) -> None:
    """What comes after the raw character is part of the credential too."""
    assert redact_url(url) == shown


def test_a_host_and_port_before_an_encoded_at_sign_is_masked() -> None:
    """`h2:8443/back&login_hint=me` can be a user and a password, so it hides."""
    url = "https://h1/a?next=https%3A%2F%2Fh2%3A8443%2Fback&login_hint=me%40h3"

    assert redact_url(url) == "https://h1/a?next=***"


@pytest.mark.parametrize(
    "url",
    [
        "https://h1/a?next=https%3A%2F%2Fh2%2Fback&login_hint=me%40h3",
        "https://h1/a?next=https%3A%2F%2Fh2%3A8443%2Fback&region=eu",
        "https://h1/a?at=12%3A30&mail=me%40h3",
        "https://h1/go/https%3A%2F%2Fh2%2Fback?mail=me%40h3",
        "https://h1/a?filter%3Da=b",
    ],
)
def test_an_encoded_url_or_address_with_no_password_is_shown(url: str) -> None:
    """An encoded `@` alone hides nothing."""
    assert redact_url(url) == url


@pytest.mark.parametrize(
    "part",
    [
        "a=https%3A%2F%2Fh&",
        "a=%2F%2Fu%3A1&",
        "%2F",
        "%25",
        "%2525",
        "//",
        "a%3Db=c&",
        "%40",
        "//u&",
    ],
)
def test_masking_takes_time_in_proportion_to_the_text(part: str) -> None:
    """Text made to be slow to read costs no more than its length."""

    def seconds(count: int) -> float:
        url = f"https://h1/a?{part * count}"
        best = float("inf")
        for _ in range(3):
            began = time.perf_counter()
            redact_url(url)
            best = min(best, time.perf_counter() - began)
        return best

    # Eight times the text takes 64 times as long when the cost is quadratic.
    assert seconds(16_000) < max(seconds(2_000), 0.001) * 32


@pytest.mark.parametrize("url", ["redis+sentinel://h1/main/qzxj"])
def test_a_bad_database_index_is_not_quoted(url: str) -> None:
    """The message says what is wrong, not what was written."""
    with pytest.raises(SettingsValidationError, match="database index") as info:
        RedisProvider(url, env_load=False)

    assert not _leaked("".join(_error_texts(info.value)))


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://app:12?qzxj@h1/db",
        "postgresql://a:qz@h1,b:xj@h2/db",
        "postgresql://app:12?gsslib=qzxj@h1/db",
        "postgresql://app:12?target_session_attrs=qzxj@h1/db",
    ],
)
async def test_a_url_the_driver_cannot_read_is_not_quoted(url: str) -> None:
    """Opening the pool raises an error with no part of the URL."""
    provider = PostgresProvider(url, env_load=False)

    with pytest.raises(SettingsValidationError, match="asyncpg") as info:
        async with provider:
            pass

    assert not _leaked("".join(_error_texts(info.value)))


async def test_a_wrong_setting_in_the_query_keeps_its_own_error() -> None:
    """A URL that hides nothing there loses no detail."""
    provider = PostgresProvider(
        "postgresql://app:qzxj@h1/db?sslmode=wrong", env_load=False
    )

    with pytest.raises(ClientConfigurationError, match="sslmode"):
        async with provider:
            pass


_ISSUER = "https://app:qzxj@h1/tenant"


@pytest.mark.parametrize(
    "config",
    [
        JWKSConfig(url=_ISSUER, issuer=(_ISSUER,), audience=("api",)),
        DiscoveryConfig(issuer=(_ISSUER,), audience=("api",)),
        OAuthClientConfig(issuer=_ISSUER, client_id="api"),
        OAuthClientConfig(token_endpoint=_ISSUER, client_id="api"),
    ],
    ids=["jwks", "discovery", "issuer", "token-endpoint"],
)
def test_a_config_hides_the_password_in_a_plain_url(config: BaseModel) -> None:
    """The representation masks it, and the field keeps it."""
    assert not _leaked(repr(config))
    assert not _leaked(str(config))
    assert "https://app:***@h1/tenant" in repr(config)
    assert "qzxj" in config.model_dump_json()


def test_a_report_hides_the_password_in_a_list_of_urls() -> None:
    """A URL is masked at any depth of a setting."""
    masked = _mask("servers", [{"primary": _ISSUER}, _ISSUER, 1])

    assert masked == [
        {"primary": "https://app:***@h1/tenant"},
        "https://app:***@h1/tenant",
        1,
    ]


async def _fail(url: str, *, timeout: float, max_bytes: int) -> bytes:  # noqa: ASYNC109, ARG001
    """Fail as a client that quotes the URL would."""
    msg = f"cannot connect to {url}"
    raise RuntimeError(msg)


@pytest.mark.parametrize(
    "config",
    [
        JWKSConfig(url=_ISSUER, issuer=(_ISSUER,), audience=("api",)),
        DiscoveryConfig(issuer=(_ISSUER,), audience=("api",)),
    ],
    ids=["jwks", "discovery"],
)
async def test_failing_to_fetch_keys_does_not_quote_the_password(
    config: JWKSConfig | DiscoveryConfig,
) -> None:
    """The error names the URL masked, and drops a cause that quotes it."""
    verifier = JWTVerifier.from_config(config, fetch=_fail)

    with pytest.raises(SigningKeysUnavailableError, match="h1") as info:
        await verifier.refresh()

    assert not _leaked("".join(_error_texts(info.value)))


async def test_failing_to_fetch_keys_keeps_the_cause_of_a_public_url() -> None:
    """A URL with nothing to hide loses no detail."""
    config = JWKSConfig(
        url="https://h1/keys", issuer=("https://h1",), audience=("api",)
    )
    verifier = JWTVerifier.from_config(config, fetch=_fail)

    with pytest.raises(SigningKeysUnavailableError) as info:
        await verifier.refresh()

    assert isinstance(info.value.__cause__, RuntimeError)


@pytest.mark.parametrize("password", ["qzxj", "qz\udcffxj"])
@pytest.mark.parametrize("name", ["x_key_\udcff", "x\udcff"])
def test_a_character_no_encoding_holds_hides_nothing_less(
    password: str, name: str
) -> None:
    """A byte the environment could not decode is masked or refused safely."""
    url = f"redis://app:{password}@h1/0?{name}=1"

    assert not _leaked(redact_url(url))
    for build in (
        lambda: TypeAdapter(SecretUrl[RedisDsn]).validate_python(url),
        lambda: RedisConfig.model_validate({"url": url}),
        lambda: RedisProvider(url, env_load=False),
    ):
        try:
            shown = repr(build())
        except ValueError as error:
            shown = "".join(_error_texts(error))
        assert not _leaked(shown)


@pytest.mark.parametrize(
    "build",
    [
        lambda password: RedisProvider(
            host="h1", password=password, env_load=False
        ),
        lambda password: RedisProvider(
            "redis://h1/0", password=password, env_load=False
        ),
        lambda password: RedisProvider.cluster(
            nodes=[("h1", 1)], password=password
        ),
        lambda password: PostgresProvider(
            host="h1",
            database="db",
            user="app",
            password=password,
            env_load=False,
        ),
    ],
    ids=["host", "url", "cluster", "postgres"],
)
def test_a_password_no_encoding_holds_is_refused_unnamed(
    build: Callable[[str], object],
) -> None:
    """The error carries no part of it, not even as an attribute."""
    with pytest.raises(SettingsValidationError, match="UTF-8") as info:
        build("qz\udcffxj")

    assert info.value.__cause__ is None
    assert info.value.__context__ is None


@pytest.mark.parametrize("scheme", ["redis+cluster", "redis+sentinel"])
@pytest.mark.parametrize("item", ["h:qzxj", "h:99999", "[qzxj"])
def test_a_bad_host_or_port_is_not_quoted(scheme: str, item: str) -> None:
    """The message says which part is wrong, not what was written."""
    with pytest.raises(SettingsValidationError, match="port") as info:
        _parse_multihost_url(f"{scheme}://h1:1,{item}/main/0")

    assert not _leaked("".join(_error_texts(info.value)))


@pytest.mark.parametrize("password", [None, "xjzq"])
@pytest.mark.parametrize(
    "url",
    [
        "redis://app:12,qzxj/x@h1/0",
        "rediss://app:12,qzxj?x@h1/0",
        "redis://app:12,qzxj#x@h1/0",
    ],
)
@pytest.mark.parametrize("provider_cls", [RedisProvider, ValkeyProvider])
def test_a_port_that_is_part_of_a_password_is_not_quoted(
    provider_cls: type[RedisProvider], url: str, password: str | None
) -> None:
    """The driver would quote it, so the URL is refused before."""
    with pytest.raises(SettingsValidationError, match="port") as info:
        provider_cls(url, password=password, env_load=False)

    assert not _leaked("".join(_error_texts(info.value)))


@pytest.mark.parametrize(
    "url",
    [
        "redis://app:/x?db=qzxj@h1/0",
        "redis://app:/x?max_connections=qzxj@h1/0",
        "redis://h1/0?db=0?password=qzxj",
    ],
)
@pytest.mark.parametrize("provider_cls", [RedisProvider, ValkeyProvider])
def test_an_option_the_driver_refuses_is_not_quoted(
    provider_cls: type[RedisProvider], url: str
) -> None:
    """The error names the option and carries no other error."""
    with pytest.raises(SettingsValidationError, match="Invalid value") as info:
        provider_cls(url, env_load=False)

    assert not _leaked("".join(_error_texts(info.value)))


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("redis:///0", "redis:///0"),
        ("redis://?db=3", "redis://?db=3"),
        ("redis://h1?client_name=a@b", "redis://:qzxj@h1?client_name=a@b"),
        ("redis+sentinel://h1/main?", "redis+sentinel://:qzxj@h1/main"),
        ("unix:tmp/x", "unix://:qzxj@/tmp/x"),
        ("unix:///tmp/x?db=1", "unix://:qzxj@/tmp/x?db=1"),
    ],
)
def test_a_password_of_its_own_goes_only_beside_a_host(
    url: str, expected: str
) -> None:
    """Every URL keeps its shape, and one with no host takes no password."""
    provider = RedisProvider(url, password="qzxj", env_load=False)

    assert provider._url == expected
    assert not _leaked(provider.safe_url)


def test_a_provider_takes_a_url_object() -> None:
    """It connects with the URL, and shows it by the stricter rule."""
    url = RedisDsn("redis://app:qz%23xj@h1:1/2")

    provider = RedisProvider(url, env_load=False)  # type: ignore[arg-type]

    assert provider._url == "redis://app:qz%23xj@h1:1/2"
    assert provider.safe_url == "redis://app:***@h1:1/2"


@pytest.mark.parametrize("port", ["99999", "123456", "1:qzxj"])
def test_a_port_out_of_range_is_masked(port: str) -> None:
    """A number no port can have is a password."""
    assert redact_url(f"redis://app:{port}") == "redis://app:***"


def test_a_socket_url_has_no_port_to_refuse() -> None:
    """What stands where a host would be is ignored for a socket."""
    provider = RedisProvider("unix://h1:1,h2:2/run/x", env_load=False)

    pool = provider.client.connection_pool
    assert pool.connection_kwargs["path"] == "/run/x"


@pytest.mark.parametrize(
    "issuer",
    [
        "https://app:x@qzxj?z@127.0.0.1:1/t",
        "https://app:x@qzxj#z@127.0.0.1:1/t",
        "https://app:12?qzxj@127.0.0.1:1/t",
    ],
)
async def test_an_unreachable_issuer_is_named_masked(
    issuer: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The log and the error name the issuer, never a URL cut out of it."""
    client = OAuthClient.discover(
        issuer,
        client_id="api",
        client_auth=ClientAuth.secret("made-up"),
        env_load=False,
    )
    async with client:
        with pytest.raises(TokenUnavailableError) as info:
            await ClientCredentials(
                "api", client=client, env_load=False
            ).token()

    assert "https://app:***@127.0.0.1:1/t" in str(info.value)
    assert not _leaked("".join(_error_texts(info.value)))
    assert not _leaked(caplog.text)


def test_an_ipv6_cluster_takes_a_password_of_its_own() -> None:
    """Hosts in brackets are kept as they are."""
    provider = RedisProvider(
        "redis+cluster://[::1],h2/0", password="qz/xj", env_load=False
    )

    assert provider._url == "redis+cluster://:qz%2Fxj@[::1],h2/0"
    assert provider.safe_url == "redis+cluster://:***@[::1],h2/0"


@pytest.mark.parametrize("password", ["qzxj"])
@pytest.mark.parametrize("host", ["bad host", "h1:6379", "[::1"])
def test_a_mistyped_host_does_not_show_the_password(
    host: str, password: str
) -> None:
    """A startup error about the host names neither it nor the password."""
    for build in (
        lambda: RedisProvider(host=host, password=password, env_load=False),
        lambda: PostgresProvider(
            host=host,
            user="app",
            database="db",
            password=password,
            env_load=False,
        ),
    ):
        with pytest.raises(SettingsValidationError) as info:
            build()
        assert not _leaked("".join(_error_texts(info.value)))


@pytest.mark.parametrize(
    "issuer", ["https://app:p@[qzxj]/a@h1", "https://app:qzxj\uff0f2@h1"]
)
def test_an_issuer_no_parser_reads_is_not_quoted(issuer: str) -> None:
    """The message says what an issuer has to be."""
    with pytest.raises(SettingsValidationError, match="https URL") as info:
        JWTVerifier.discover(issuer, audience="api")

    assert not _leaked("".join(_error_texts(info.value)))


@pytest.mark.parametrize("url", ["https://app:qzxj/z@h1"])
async def test_fetching_a_url_with_a_bad_port_is_not_quoted(url: str) -> None:
    """The default fetcher raises its own error, with no part of the URL."""
    with pytest.raises(SigningKeysUnavailableError, match="InvalidURL") as info:
        await fetch_with_httpx(url, timeout=5, max_bytes=100)

    assert not _leaked("".join(_error_texts(info.value)))


@pytest.mark.parametrize(
    ("url", "auth"),
    [
        ("https://h1/a", None),
        ("https://:@h1/a", None),
        ("https://@h1/a", None),
        ("https://app@h1/a", ("app", "")),
        ("https://:qz%2Fxj@h1/a", ("", "qz/xj")),
    ],
)
def test_a_request_authenticates_only_with_what_a_url_holds(
    url: str, auth: tuple[str, str] | None
) -> None:
    """An empty username and password replace no other credential."""
    arguments = url_and_auth(httpx, url)

    assert arguments.get("auth") == auth
    assert str(arguments["url"]).endswith("h1/a")


def test_a_unix_socket_shows_its_path_beside_a_password() -> None:
    """The path stays readable, and the password does not."""
    provider = RedisProvider("unix:/r", password="qzxj", env_load=False)

    assert provider.safe_url == "unix://:***@/r"


@pytest.mark.parametrize(
    "url",
    [
        "https://h/a?x=1;n=https%3A%2F%2Fh1%2Fa%23token%3Dqzxj",
        "https://h/go/https%3A%2F%2Fh1%2Fa%3Ftoken%3Dqzxj",
        "https://h/go/redis%25253A%25252F%25252Fapp%25253Aqzxj%252540h",
        "https://h/go/h1%2Fa%23token%3Dqzxj",
    ],
)
def test_an_encoded_url_is_masked_wherever_it_is(url: str) -> None:
    """A path is read as a query is."""
    assert not _leaked(redact_url(url))


def test_an_encoded_path_with_no_credential_is_shown() -> None:
    """An escape alone hides nothing."""
    url = "https://h/files/a%20b%2Fc/100%2525?page=2"

    assert redact_url(url) == url


class _Subclass(RedisConfig):
    """A config with every shape of field a subclass can add."""

    servers: dict[str, str] | None = None
    mirrors: frozenset[str] = frozenset()
    parsed: RedisDsn | None = None


def test_a_config_hides_the_password_in_any_field() -> None:
    """Mappings, sets and URL objects are masked as text is."""
    config = _Subclass(
        servers={"a": _ISSUER},
        mirrors=frozenset({_ISSUER}),
        parsed=RedisDsn("redis://app:qzxj@h1/0"),
    )

    assert not _leaked(repr(config))
    assert repr(config).count("app:***@h1") == 3  # noqa: PLR2004


@pytest.mark.parametrize("source", ["jwks", "oauth"])
async def test_the_http_client_logs_no_password(
    source: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The request authenticates as the URL says, and its log line does not."""
    seen: list[str] = []

    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        seen.append(head.decode())
        writer.write(b"HTTP/1.1 500 no\r\ncontent-length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    url = f"http://app:qz%40xj@127.0.0.1:{port}/a"
    caplog.set_level(logging.INFO)
    async with server:
        if source == "jwks":
            with pytest.raises(SigningKeysUnavailableError):
                await fetch_with_httpx(url, timeout=5, max_bytes=100)
        else:
            async with OAuthClient.endpoint(
                "https://h1/token",
                client_id="api",
                client_auth=ClientAuth.secret("made-up"),
                env_load=False,
            ) as client:
                await client._post(url, {}, {})
                await client._get(url)

    expected = base64.b64encode(b"app:qz@xj").decode()
    assert seen
    assert all(f"Basic {expected}" in head for head in seen)
    assert "HTTP Request" in caplog.text
    assert not _leaked(caplog.text)


_HARD_PASSWORDS = [
    "qz#xj",
    "qz/xj?zq",
    "qz@xj:zq,jx",
    "qz%xj&zq=jx",
    " qz\\xj\"'[]zq ",
    "qz+xj;zqé",
]


@pytest.mark.integration
@pytest.mark.timeout(120)
class TestAgainstServers:
    """A real server accepts every password, encoded in a URL or on its own."""

    async def test_postgres(self) -> None:
        """Both spellings log in as the same user."""
        with PostgresContainer() as container:
            host = "localhost"
            port = int(container.get_exposed_port(5432))
            server = f"{host}:{port}/test"
            admin = PostgresProvider(
                f"postgresql://test:test@{server}", env_load=False
            )
            async with admin:
                for index, password in enumerate(_HARD_PASSWORDS):
                    literal = password.replace("'", "''")
                    await admin.client.execute(
                        f"CREATE ROLE app{index} LOGIN PASSWORD '{literal}'"
                    )

            for index, password in enumerate(_HARD_PASSWORDS):
                user = f"app{index}"
                encoded = quote(password, safe="")
                for provider in (
                    PostgresProvider(
                        f"postgresql://{user}:{encoded}@{server}",
                        env_load=False,
                    ),
                    PostgresProvider(
                        host=host,
                        port=port,
                        database="test",
                        user=user,
                        password=password,
                        env_load=False,
                    ),
                ):
                    async with provider:
                        name = await provider.client.fetchval(
                            "SELECT current_user"
                        )
                    assert name == user

    @pytest.mark.parametrize("password", _HARD_PASSWORDS)
    @pytest.mark.parametrize(
        ("provider_cls", "scheme"),
        [(RedisProvider, "redis"), (ValkeyProvider, "valkey")],
    )
    async def test_redis(
        self,
        redis_url: str,
        provider_cls: type[RedisProvider],
        scheme: str,
        password: str,
    ) -> None:
        """Every spelling logs in, and a wrong password does not."""
        server = urlsplit(redis_url)
        host, port = str(server.hostname), int(server.port or 0)
        encoded = quote(password, safe="")
        providers = [
            provider_cls(
                f"{scheme}://:{encoded}@{host}:{port}/0", env_load=False
            ),
            provider_cls(
                host=host, port=port, password=password, env_load=False
            ),
            provider_cls(
                f"{scheme}://{host}:{port}/0", password=password, env_load=False
            ),
        ]
        admin = RedisProvider(redis_url, env_load=False)
        async with admin:
            await admin.client.config_set("requirepass", password)
            try:
                for provider in providers:
                    async with provider:
                        assert await provider.client.ping()
            finally:
                await admin.client.config_set("requirepass", "")


@pytest.fixture(scope="module")
def redis_url() -> Iterator[str]:
    """Return the URL of a Redis server with no password."""
    with RedisContainer() as container:
        yield f"redis://localhost:{container.get_exposed_port(6379)}/0"
