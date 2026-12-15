"""Tests for `key_template=` on Shield."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from grelmicro._config import reconfigure_all
from grelmicro.errors import SettingsValidationError
from grelmicro.resilience import ApiShieldConfig, Shield, shield


class _SignalError(Exception):
    """Test-only retryable error."""


class _SpyCache:
    """In-memory cache recording the keys it is asked for."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.get_calls: list[str] = []

    async def get(self, key: str) -> Any:  # noqa: ANN401
        self.get_calls.append(key)
        return self.data.get(key)

    async def set(self, key: str, value: Any) -> None:  # noqa: ANN401
        self.data[key] = value


async def _flush_pending_tasks() -> None:
    """Let the fire-and-forget cache writes finish."""
    pending = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task() and not task.done()
    ]
    await asyncio.gather(*pending, return_exceptions=True)


async def test_a_key_template_keys_the_cache_write() -> None:
    """A decorated call writes its result under the rendered key."""
    # Arrange
    cache = _SpyCache()
    guard = Shield.api(
        "users", when=_SignalError, cache=cache, key_template="user:{user_id}"
    )

    @guard
    async def load(user_id: int, verbose: bool = False) -> str:  # noqa: FBT001, FBT002
        return f"user-{user_id}-{verbose}"

    # Act
    await load(7)
    await load(user_id=8, verbose=True)
    await _flush_pending_tasks()

    # Assert
    assert cache.data == {"user:7": "user-7-False", "user:8": "user-8-True"}


async def test_a_give_up_reads_the_rendered_key() -> None:
    """The give-up looks the copy up under the same rendered key."""
    # Arrange
    cache = _SpyCache()
    cache.data["user:7"] = "from-cache"
    guard = Shield.api(
        "users", when=_SignalError, cache=cache, key_template="user:{user_id}"
    )

    async def load(user_id: int) -> str:
        raise _SignalError(user_id)

    # Act
    result = await guard.run(load, 7)

    # Assert
    assert result == "from-cache"
    assert cache.get_calls == ["user:7"]


async def test_a_literal_key_template_is_the_key() -> None:
    """A template with no placeholder keys every call the same."""
    # Arrange
    cache = _SpyCache()
    guard = Shield.api(
        "rates", when=_SignalError, cache=cache, key_template="rates}"
    )

    async def rates(day: str) -> str:
        return day

    # Act
    await guard.run(rates, "mon")
    await _flush_pending_tasks()

    # Assert
    assert cache.data == {"rates}": "mon"}


async def test_the_module_decorator_takes_a_key_template() -> None:
    """`@shield.api(key_template=...)` keys the cache the same way."""
    # Arrange
    cache = _SpyCache()

    @shield.api(when=_SignalError, cache=cache, key_template="repo:{name}")
    async def repo(name: str) -> str:
        return name.upper()

    # Act
    await repo("grelmicro")
    await _flush_pending_tasks()

    # Assert
    assert cache.data == {"repo:grelmicro": "GRELMICRO"}


async def test_from_config_takes_a_key_template() -> None:
    """A config carrying `key_template` keys the cache the same way."""
    # Arrange
    cache = _SpyCache()
    config = ApiShieldConfig(
        when=_SignalError, cache=cache, key_template="repo:{name}"
    )
    guard = Shield.from_config("repos", config)

    async def repo(name: str) -> str:
        return name.upper()

    # Act
    await guard.run(repo, "grelmicro")
    await _flush_pending_tasks()

    # Assert
    assert cache.data == {"repo:grelmicro": "GRELMICRO"}


@pytest.mark.parametrize("env_load", ["0", "1"])
def test_every_factory_keeps_the_key_template(
    monkeypatch: pytest.MonkeyPatch, env_load: str
) -> None:
    """The template reaches the config with the gate on or off."""
    monkeypatch.setenv("GREL_ENV_LOAD", env_load)

    built = [
        Shield("plain", when=_SignalError, key_template="{x}"),
        Shield.internal("internal", when=_SignalError, key_template="{x}"),
        Shield.api("api", when=_SignalError, key_template="{x}"),
        Shield.slow("slow", when=_SignalError, key_template="{x}"),
    ]

    assert [s.config.key_template for s in built] == ["{x}"] * 4


def test_the_environment_never_sets_the_key_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key names stored data, so it stays in code."""
    monkeypatch.setenv("GREL_ENV_LOAD", "1")
    monkeypatch.setenv("GREL_SHIELD_ENVKEY_KEY_TEMPLATE", "{x}")

    built = Shield.api("envkey", when=_SignalError)

    assert built.config.key_template is None


async def test_a_reload_never_changes_the_key_template(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A mounted config cannot move the keys of every stored copy."""
    # Arrange
    built = Shield.api("reloadkey", when=_SignalError, key_template="{x}")

    # Act
    with caplog.at_level(logging.WARNING, logger="grelmicro"):
        await reconfigure_all(
            {
                "GREL_SHIELD_RELOADKEY_KEY_TEMPLATE": "{y}",
                "GREL_SHIELD_RELOADKEY_MAX_RATE": "9",
            }
        )

    # Assert
    assert built.config.key_template == "{x}"
    assert built.config.max_rate == 9.0  # noqa: PLR2004


def test_cache_key_and_key_template_together_are_refused() -> None:
    """Passing both is refused, as on `@cached`."""
    with pytest.raises(TypeError, match="not both"):
        Shield.api(
            "both",
            when=_SignalError,
            cache_key=lambda *_a, **_k: "k",
            key_template="{x}",
        )


def test_a_config_with_both_keys_is_refused() -> None:
    """A config built directly refuses both keys the same way."""
    with pytest.raises(TypeError, match="not both"):
        ApiShieldConfig(
            when=_SignalError,
            cache_key=lambda *_a, **_k: "k",
            key_template="{x}",
        )


@pytest.mark.parametrize("template", ["{}", "{0}"], ids=["auto", "index"])
def test_a_positional_template_field_is_refused(template: str) -> None:
    """A positional field names no parameter, so every call would fail."""
    with pytest.raises(ValueError, match="positional field"):
        Shield.api("positional", when=_SignalError, key_template=template)


def test_a_template_that_cannot_be_read_is_refused() -> None:
    """An unclosed brace fails every render, so it is refused early."""
    with pytest.raises(ValueError, match="cannot be read"):
        Shield.api("unread", when=_SignalError, key_template="{user_id")


def test_a_template_naming_an_unknown_parameter_is_refused() -> None:
    """The template is checked against the function it decorates."""
    guard = Shield.api("unknown", when=_SignalError, key_template="{nope}")

    async def load(user_id: int) -> int:
        return user_id

    with pytest.raises(
        ValueError,
        match=r"Shield key template '\{nope\}' names nope, "
        r"which .*load does not take",
    ):
        guard(load)


async def test_run_refuses_an_unknown_parameter_before_the_call() -> None:
    """`run` checks the template before the function runs."""
    # Arrange
    guard = Shield.api(
        "unknownrun",
        when=_SignalError,
        cache=_SpyCache(),
        key_template="{nope}",
    )
    calls = 0

    async def load(user_id: int) -> int:
        nonlocal calls
        calls += 1
        return user_id

    # Act
    with pytest.raises(ValueError, match="names nope"):
        await guard.run(load, 1)

    # Assert
    assert calls == 0


async def test_a_template_on_a_method_renders_per_instance() -> None:
    """A method reads the instance through the template, not its repr."""
    # Arrange
    cache = _SpyCache()
    guard = Shield.api(
        "accounts",
        when=_SignalError,
        cache=cache,
        key_template="account:{self.tenant}:{account_id}",
    )

    class Accounts:
        def __init__(self, tenant: str) -> None:
            self.tenant = tenant

        @guard
        async def load(self, account_id: int) -> str:
            return f"{self.tenant}-{account_id}"

    # Act
    await Accounts("a").load(1)
    await Accounts("b").load(2)
    await _flush_pending_tasks()

    # Assert
    assert cache.data == {"account:a:1": "a-1", "account:b:2": "b-2"}


async def test_reconfigure_refuses_a_new_key_template() -> None:
    """Every decorated function was checked against the template it has."""
    # Arrange
    built = Shield.api("pinnedkey", when=_SignalError, key_template="{x}")
    moved = built.config.model_copy(update={"key_template": "{y}"})

    # Act
    with pytest.raises(
        SettingsValidationError, match="key_template is immutable"
    ):
        await built.reconfigure(moved)

    # Assert
    assert built.config.key_template == "{x}"


async def test_reconfigure_keeps_the_key_template() -> None:
    """A reconfigure that keeps the template applies."""
    # Arrange
    built = Shield.api("keptkey", when=_SignalError, key_template="{x}")
    tuned = built.config.model_copy(update={"max_rate": 9.0})

    # Act
    await built.reconfigure(tuned)

    # Assert
    assert built.config.max_rate == 9.0  # noqa: PLR2004
    assert built.config.key_template == "{x}"
