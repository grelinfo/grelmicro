"""A Shield with a cache on a method warns without a key, until 0.47.0 refuses it."""

from __future__ import annotations

import asyncio
import inspect
import re
import warnings
from collections.abc import Callable
from typing import Any

import pytest

from grelmicro._deprecation import SHIELD_METHOD_KEY, shield_method_key
from grelmicro.errors import Grelmicro047Warning, GrelmicroFutureWarning
from grelmicro.resilience import Shield, shield
from grelmicro.resilience.shield._key import default_cache_key
from tests._future import assert_future_warning
from tests._warnings import first_warning, without_resource_warnings

_MESSAGE = (
    "`Shield` on the method `_Accounts.load` with a cache and no "
    "`cache_key=` or `key_template=` raises `TypeError` from 0.47.0. "
    "Until then its default key holds `self`, so it depends on the "
    'object\'s identity. Pass `key_template="load:{account_id}:{region}"` '
    "instead. Add an attribute such as `{self.tenant}` when the result "
    "depends on the object."
)
"""The warning for `_Accounts.load`, word for word."""


class _SignalError(Exception):
    """Test-only retryable error."""


class _SpyCache:
    """In-memory cache recording what it stores."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str) -> Any:  # noqa: ANN401
        return self.data.get(key)

    async def set(self, key: str, value: Any) -> None:  # noqa: ANN401
        self.data[key] = value


class _Accounts:
    """A client whose method a test wraps."""

    async def load(self, account_id: int, region: str = "eu") -> str:
        return f"{account_id}-{region}"


def _guard(**options: Any) -> Shield:  # noqa: ANN401
    """Build a Shield with a cache, plus `options`."""
    return Shield.api(
        "accounts", when=_SignalError, cache=_SpyCache(), **options
    )


def _future_warnings(build: Callable[[], object]) -> list[str]:
    """Return the message of each future warning `build` emits."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        build()
    return [
        str(warning.message)
        for warning in without_resource_warnings(caught)
        if issubclass(warning.category, GrelmicroFutureWarning)
    ]


def test_message_names_the_method_the_release_and_the_key_to_pass() -> None:
    """The message names the method, 0.47.0 and a template to write instead."""
    entry = shield_method_key(
        method="_Accounts.load", template="load:{account_id}:{region}"
    )
    assert entry.message == _MESSAGE
    assert entry.category is Grelmicro047Warning
    assert SHIELD_METHOD_KEY.category is Grelmicro047Warning


def test_a_method_without_a_key_warns_but_a_template_does_not() -> None:
    """Only the method left on the default key warns."""
    assert_future_warning(
        shield_method_key(
            method="_Accounts.load", template="load:{account_id}:{region}"
        ),
        default=lambda: _guard()(_Accounts.load),
        explicit=lambda: _guard(key_template="account:{account_id}")(
            _Accounts.load
        ),
    )


def test_a_method_with_a_cache_key_function_warns_nothing() -> None:
    """A `cache_key=` function names the key, so nothing warns."""
    guard = _guard(cache_key=lambda _self, account_id, **_: f"a:{account_id}")
    assert _future_warnings(lambda: guard(_Accounts.load)) == []


def test_a_plain_function_warns_nothing() -> None:
    """A function that takes no instance keeps the default key quietly."""

    async def load(account_id: int) -> int:
        return account_id

    assert _future_warnings(lambda: _guard()(load)) == []


def test_a_method_without_a_cache_warns_nothing() -> None:
    """With no cache, no key is ever built, so nothing warns."""
    guard = Shield.api("accounts", when=_SignalError)
    assert _future_warnings(lambda: guard(_Accounts.load)) == []


def test_one_decoration_warns_once() -> None:
    """Decorating once warns once, and calling the method warns nothing more."""
    guard = _guard()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        load = guard(_Accounts.load)
        asyncio.run(load(_Accounts(), 1))
    assert [type(w.message) for w in without_resource_warnings(caught)] == [
        Grelmicro047Warning
    ]


def test_the_warning_reports_the_decorated_line() -> None:
    """The warning points at the line that applies the Shield decorator."""
    guard = _guard()
    frame = inspect.currentframe()
    assert frame is not None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        decorated_at = frame.f_lineno + 3

        class _Client:
            @guard
            async def load(self, account_id: int) -> str:
                return str(account_id)

    assert [type(w.message) for w in without_resource_warnings(caught)] == [
        Grelmicro047Warning
    ]
    assert first_warning(caught, Grelmicro047Warning).filename == __file__
    assert first_warning(caught, Grelmicro047Warning).lineno == decorated_at
    assert "._Client.load` with a cache" in str(
        first_warning(caught, Grelmicro047Warning).message
    )


def test_the_profile_decorator_reports_the_decorated_line() -> None:
    """`@shield.api(...)` on a method warns at the user's line too."""
    frame = inspect.currentframe()
    assert frame is not None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        decorated_at = frame.f_lineno + 3

        class _Client:
            @shield.api(when=_SignalError, cache=_SpyCache())
            async def get(self, key: str) -> str:
                return key

    assert [type(w.message) for w in without_resource_warnings(caught)] == [
        Grelmicro047Warning
    ]
    assert '`key_template="get:{key}"`' in str(
        first_warning(caught, Grelmicro047Warning).message
    )
    assert first_warning(caught, Grelmicro047Warning).filename == __file__
    assert first_warning(caught, Grelmicro047Warning).lineno == decorated_at


def test_a_method_without_other_parameters_suggests_its_name() -> None:
    """A method that takes only `self` is offered its own name as the key."""

    class _Client:
        async def ping(self, *args: object, **kwargs: object) -> str:
            return f"pong {args} {kwargs}"

    with pytest.warns(
        Grelmicro047Warning, match=re.escape('`key_template="ping"`')
    ):
        _guard()(_Client.ping)


async def test_the_default_key_is_unchanged() -> None:
    """The warned method still keys its copy on the default key, `self` included."""
    # Arrange
    cache = _SpyCache()
    guard = Shield.api("accounts", when=_SignalError, cache=cache)
    with pytest.warns(Grelmicro047Warning):
        load = guard(_Accounts.load)
    accounts = _Accounts()

    # Act
    await load(accounts, 7)
    pending = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task() and not task.done()
    ]
    await asyncio.gather(*pending)

    # Assert
    key = default_cache_key("accounts", _Accounts.load, (accounts, 7), {})
    assert cache.data == {key: "7-eu"}


async def test_a_cache_added_by_reconfigure_warns_at_the_reconfigure() -> None:
    """A method decorated without a cache warns once a reconfigure adds one."""
    # Arrange
    guard = Shield.api("accounts", when=_SignalError)
    load = guard(_Accounts.load)
    cached = guard.config.model_copy(update={"cache": _SpyCache()})
    frame = inspect.currentframe()
    assert frame is not None

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        reconfigured_at = frame.f_lineno + 1
        await guard.reconfigure(cached)

    # Assert
    assert [type(w.message) for w in without_resource_warnings(caught)] == [
        Grelmicro047Warning
    ]
    assert first_warning(caught, Grelmicro047Warning).filename == __file__
    assert first_warning(caught, Grelmicro047Warning).lineno == reconfigured_at
    assert "`_Accounts.load` with a cache" in str(
        first_warning(caught, Grelmicro047Warning).message
    )
    assert await load(_Accounts(), 1) == "1-eu"


async def test_a_second_reconfigure_warns_nothing_more() -> None:
    """Each method warns once, however often the cache is set again."""
    # Arrange
    guard = Shield.api("accounts", when=_SignalError)
    guard(_Accounts.load)
    first = guard.config.model_copy(update={"cache": _SpyCache()})
    second = guard.config.model_copy(update={"cache": _SpyCache()})
    with pytest.warns(Grelmicro047Warning):
        await guard.reconfigure(first)

    # Act
    messages = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await guard.reconfigure(second)
        messages = [str(w.message) for w in without_resource_warnings(caught)]

    # Assert
    assert messages == []


async def test_a_reconfigure_with_a_cache_key_warns_nothing() -> None:
    """A reconfigure that adds a cache and a `cache_key=` names the key."""
    # Arrange
    guard = Shield.api("accounts", when=_SignalError)
    guard(_Accounts.load)
    keyed = guard.config.model_copy(
        update={"cache": _SpyCache(), "cache_key": lambda *_a, **_k: "a"}
    )

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await guard.reconfigure(keyed)

    # Assert
    assert [str(w.message) for w in without_resource_warnings(caught)] == []


async def test_a_template_shield_given_a_cache_warns_nothing() -> None:
    """A Shield with `key_template=` keys the method on it, cache or not."""
    # Arrange
    guard = Shield.api(
        "accounts", when=_SignalError, key_template="account:{account_id}"
    )
    guard(_Accounts.load)
    cached = guard.config.model_copy(update={"cache": _SpyCache()})

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await guard.reconfigure(cached)

    # Assert
    assert [str(w.message) for w in without_resource_warnings(caught)] == []


async def test_a_reconfigure_without_a_cache_warns_nothing() -> None:
    """A method on a Shield that never gets a cache never warns."""
    # Arrange
    guard = Shield.api("accounts", when=_SignalError)
    guard(_Accounts.load)
    paced = guard.config.model_copy(update={"max_rate": 5.0})

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await guard.reconfigure(paced)

    # Assert
    assert [str(w.message) for w in without_resource_warnings(caught)] == []
