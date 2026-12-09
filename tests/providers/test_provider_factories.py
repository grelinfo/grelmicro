"""A provider method returns a backend and ends in `_backend`.

A component method returns the pattern: `coordination.lock("cart")` is a
`Lock`, `redis.lock_backend()` is the backend it runs on.
"""

from __future__ import annotations

import copy
import pickle
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.coordination import Coordination
from grelmicro.providers import Provider
from grelmicro.providers.memory import MemoryProvider
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.providers.valkey import ValkeyProvider

PATTERNS = (
    "lock",
    "readwritelock",
    "leaderelection",
    "schedule",
    "job",
    "cache",
    "outbox",
    "ratelimiter",
    "circuitbreaker",
)
"""Every pattern a provider builds a backend for."""

PROVIDERS = (
    Provider,
    MemoryProvider,
    PostgresProvider,
    RedisProvider,
    SQLiteProvider,
    ValkeyProvider,
)
"""The base class and every shipped provider."""

REMOVED_IN_0_42 = (
    "lock",
    "readwritelock",
    "leaderelection",
    "schedule",
    "cache",
    "outbox",
    "ratelimiter",
    "circuitbreaker",
)
"""Every provider method 0.42 renamed to `<name>_backend()`."""

MIGRATION_URL = "https://grelmicro.grel.info/migration/#0-42-backend-names"
"""Migration guide section on the 0.42 backend names."""


class _CustomProvider(Provider):
    """A custom provider with nothing of its own."""

    async def __aexit__(self, *args: object) -> None: ...


INSTANCES: dict[str, Callable[[], Provider]] = {
    "MemoryProvider": MemoryProvider,
    "PostgresProvider": lambda: PostgresProvider(
        "postgresql://test:test@localhost:5432/test"
    ),
    "RedisProvider": lambda: RedisProvider("redis://localhost:6379/0"),
    "SQLiteProvider": lambda: SQLiteProvider(":memory:"),
    "ValkeyProvider": lambda: ValkeyProvider("valkey://localhost:6379/0"),
    "_CustomProvider": _CustomProvider,
}
"""Builds an instance of every shipped provider and of a custom one."""


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda cls: cls.__name__)
@pytest.mark.parametrize("pattern", PATTERNS)
def test_provider_factory_ends_in_backend(
    provider: type[Provider], pattern: str
) -> None:
    """Each provider builds a pattern's backend with `<pattern>_backend()`."""
    assert callable(getattr(provider, f"{pattern}_backend", None))


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda cls: cls.__name__)
@pytest.mark.parametrize("pattern", PATTERNS)
def test_provider_bare_pattern_name_raises_attribute_error(
    provider: type[Provider], pattern: str
) -> None:
    """The bare pattern name is not a provider method."""
    with pytest.raises(AttributeError):
        getattr(provider, pattern)


@pytest.mark.parametrize("build", INSTANCES.values(), ids=INSTANCES.keys())
@pytest.mark.parametrize("name", REMOVED_IN_0_42)
def test_provider_removed_name_names_its_replacement(
    build: Callable[[], Provider], name: str
) -> None:
    """Reading a name removed in 0.42 names the `_backend()` method and the guide."""
    provider = build()
    cls = type(provider).__name__

    with pytest.raises(AttributeError) as caught:
        getattr(provider, name)

    assert str(caught.value) == (
        f"'{cls}' object has no attribute '{name}'. "
        f"0.42 renamed it {name}_backend(). See {MIGRATION_URL}"
    )
    assert caught.value.name == name
    assert caught.value.obj is provider


@pytest.mark.parametrize("build", INSTANCES.values(), ids=INSTANCES.keys())
@pytest.mark.parametrize("name", REMOVED_IN_0_42)
def test_provider_removed_name_call_names_its_replacement(
    build: Callable[[], Provider], name: str
) -> None:
    """Calling a name removed in 0.42 raises before the call, naming the new method."""
    provider: Any = build()

    with pytest.raises(AttributeError, match=re.escape(f"{name}_backend()")):
        getattr(provider, name)()


@pytest.mark.parametrize("build", INSTANCES.values(), ids=INSTANCES.keys())
@pytest.mark.parametrize("name", REMOVED_IN_0_42)
def test_provider_removed_name_is_not_an_attribute(
    build: Callable[[], Provider], name: str
) -> None:
    """`hasattr` stays `False` and `getattr` with a default returns the default."""
    provider = build()

    assert not hasattr(provider, name)
    assert getattr(provider, name, None) is None


@pytest.mark.parametrize("build", INSTANCES.values(), ids=INSTANCES.keys())
@pytest.mark.parametrize("name", ["job", "nope", "__copy__"])
def test_provider_other_missing_name_keeps_the_plain_error(
    build: Callable[[], Provider], name: str
) -> None:
    """A name 0.42 did not remove raises the plain `AttributeError`."""
    provider = build()
    cls = type(provider).__name__

    with pytest.raises(AttributeError) as caught:
        getattr(provider, name)

    assert str(caught.value) == f"'{cls}' object has no attribute '{name}'"
    assert caught.value.name == name
    assert caught.value.obj is provider


def test_provider_property_keeps_its_own_attribute_error() -> None:
    """A property raising `AttributeError` keeps its own message."""

    class Custom(_CustomProvider):
        @property
        def broken(self) -> None:
            msg = "broken on purpose"
            raise AttributeError(msg)

    with pytest.raises(AttributeError, match=r"^broken on purpose$"):
        _ = Custom().broken


def test_provider_later_getattr_answers_other_names() -> None:
    """A `__getattr__` later in the MRO still answers the names it serves."""

    class Fallback:
        def __getattr__(self, name: str) -> str:
            return f"fallback {name}"

    class Custom(_CustomProvider, Fallback):
        pass

    provider: Any = Custom()

    assert provider.nope == "fallback nope"
    with pytest.raises(AttributeError, match=re.escape("lock_backend()")):
        _ = provider.lock


def test_provider_removed_name_links_an_existing_guide_section() -> None:
    """The linked anchor is a section of the migration guide."""
    anchor = MIGRATION_URL.rsplit("#", 1)[1]
    guide = (Path(__file__).parents[2] / "docs" / "migration.md").read_text()

    assert f"{{#{anchor}}}" in guide


def test_provider_existing_attribute_is_unchanged() -> None:
    """A subclass attribute named after a removed method is read as is."""

    class Custom(MemoryProvider):
        def lock(self) -> str:
            return "helper"

    assert Custom().lock() == "helper"


@pytest.mark.parametrize(
    "build",
    [INSTANCES["MemoryProvider"], INSTANCES["PostgresProvider"]],
    ids=["MemoryProvider", "PostgresProvider"],
)
def test_provider_copies_and_pickles(build: Callable[[], Provider]) -> None:
    """A provider still copies, deep copies and pickles."""
    provider = build()

    for clone in (
        copy.copy(provider),
        copy.deepcopy(provider),
        pickle.loads(pickle.dumps(provider)),  # noqa: S301
    ):
        assert type(clone) is type(provider)
        assert not hasattr(clone, "lock")


@pytest.mark.parametrize(
    "name",
    [
        "lock_backend",
        "readwritelock_backend",
        "leaderelection_backend",
        "schedule_backend",
    ],
)
def test_coordination_backend_property_matches_provider_name(
    name: str,
) -> None:
    """`Coordination` exposes each backend under the provider's method name."""
    coordination = Coordination(MemoryProvider())

    assert getattr(coordination, name) is not None


@pytest.mark.parametrize(
    ("name", "renamed"),
    [
        ("rwlock_backend", "readwritelock_backend"),
        ("election_backend", "leaderelection_backend"),
    ],
)
def test_coordination_short_backend_name_names_its_replacement(
    name: str, renamed: str
) -> None:
    """The short property names are gone, and the error names the new one."""
    coordination = Coordination(MemoryProvider())

    with pytest.raises(AttributeError) as caught:
        getattr(coordination, name)

    assert str(caught.value) == (
        f"'Coordination' object has no attribute '{name}'. "
        f"0.42 renamed it {renamed}. See {MIGRATION_URL}"
    )
    assert caught.value.name == name
    assert caught.value.obj is coordination


@pytest.mark.parametrize("name", ["rwlock_backend", "election_backend"])
def test_coordination_short_backend_name_is_not_an_attribute(
    name: str,
) -> None:
    """`hasattr` stays `False` and `getattr` with a default returns the default."""
    coordination = Coordination(MemoryProvider())

    assert not hasattr(coordination, name)
    assert getattr(coordination, name, None) is None


@pytest.mark.parametrize("name", ["job", "nope"])
def test_coordination_other_missing_name_keeps_the_plain_error(
    name: str,
) -> None:
    """A name 0.42 did not remove raises the plain `AttributeError`."""
    coordination = Coordination(MemoryProvider())

    with pytest.raises(AttributeError) as caught:
        getattr(coordination, name)

    assert str(caught.value) == (
        f"'Coordination' object has no attribute '{name}'"
    )


def test_coordination_copies_and_pickles() -> None:
    """A `Coordination` still copies, deep copies and pickles."""
    coordination = Coordination(MemoryProvider())

    for clone in (
        copy.copy(coordination),
        copy.deepcopy(coordination),
        pickle.loads(pickle.dumps(coordination)),  # noqa: S301
    ):
        assert type(clone) is Coordination
        assert not hasattr(clone, "rwlock_backend")


@pytest.mark.parametrize(
    ("pattern", "build"),
    [
        ("lock", lambda p: Coordination(lock=p)),
        ("readwritelock", lambda p: Coordination(readwritelock=p)),
        ("leaderelection", lambda p: Coordination(leaderelection=p)),
        ("schedule", lambda p: Coordination(schedule=p)),
    ],
)
def test_coordination_keyword_matches_pattern_name(
    pattern: str, build: Callable[[Provider], Coordination]
) -> None:
    """Each `Coordination` keyword is the pattern name its backend serves."""
    coordination = build(MemoryProvider())

    assert getattr(coordination, f"{pattern}_backend") is not None


@pytest.mark.parametrize("keyword", ["rwlock", "election"])
def test_coordination_short_keyword_raises_type_error(keyword: str) -> None:
    """The short keywords are gone."""
    build = cast("Callable[..., Coordination]", Coordination)

    with pytest.raises(TypeError, match=keyword):
        build(**{keyword: MemoryProvider()})


@pytest.mark.parametrize("pattern", PATTERNS)
def test_provider_subclass_with_bare_pattern_name_raises_type_error(
    pattern: str,
) -> None:
    """A subclass defining `<pattern>()` without `<pattern>_backend()` is refused."""

    def factory(self: Provider) -> None: ...

    with pytest.raises(
        TypeError,
        match=rf"Custom\.{pattern}\(\) to {pattern}_backend\(\)",
    ):
        type("Custom", (Provider,), {pattern: factory})


def test_provider_subclass_with_bare_name_beside_backend_factory_is_accepted() -> (
    None
):
    """A bare-named helper is fine once the subclass builds the backend."""

    class Custom(Provider):
        def cache(self) -> None: ...

        def cache_backend(self, **kwargs: Any) -> MemoryCacheAdapter:  # noqa: ANN401
            return MemoryCacheAdapter(**kwargs)

    assert Custom.cache_backend is not Provider.cache_backend


def test_provider_subclass_inherits_backend_factory_for_bare_helper() -> None:
    """A helper on a subclass of a shipped provider is judged on the inherited factory."""

    class Custom(MemoryProvider):
        def lock(self) -> None: ...

    assert Custom.lock_backend is MemoryProvider.lock_backend


def test_provider_subclass_with_bare_name_from_mixin_raises_type_error() -> (
    None
):
    """A bare pattern method inherited from a mixin is refused too."""

    class Mixin:
        def lock(self) -> None: ...

    with pytest.raises(
        TypeError, match=r"Custom\.lock\(\) to lock_backend\(\)"
    ):

        class Custom(Mixin, Provider):
            pass


def test_provider_subclass_with_bare_name_attribute_is_accepted() -> None:
    """A plain attribute named after a pattern is not a factory."""

    class Custom(Provider):
        cache = None

    assert Custom.cache is None
