"""Validation-boundary tests for the `@cached` decorator.

The broader suite checks the common decorator paths. These pin the `early` and
`stale_ttl` validation boundaries, so a flipped comparison (`0 <= early` to
`0 < early`, `stale_ttl <= 0` to `<= 1`) is caught at decoration time.
"""

from __future__ import annotations

import pytest

from grelmicro.cache.cached import cached
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.cache.serializers import JsonSerializer
from grelmicro.cache.ttl import TTLCache

_TTL = 60


def test_early_zero_is_accepted() -> None:
    """`early=0.0` is a valid lower bound (the guard allows `0 <= early`)."""

    @cached(ttl=_TTL, early=0.0)
    async def fn() -> int:
        return 1

    assert fn is not None


def test_stale_ttl_of_one_is_accepted() -> None:
    """`stale_ttl=1` is valid (the guard rejects `<= 0`, not `<= 1`)."""

    @cached(ttl=_TTL, stale_ttl=1)
    async def fn() -> int:
        return 1

    assert fn is not None


def test_method_without_an_explicit_key_is_refused() -> None:
    """A method needs a key, because the default one embeds `repr(self)`.

    Without this guard two instances whose repr matches silently share one
    entry, and a default repr carries a memory address, so the key changes
    on every restart.
    """
    with pytest.raises(TypeError, match="needs an explicit key="):

        class Repo:
            @cached(ttl=_TTL)
            async def load(self, key: str) -> str:
                return key


def test_method_with_an_explicit_key_is_accepted() -> None:
    """Naming what identifies the entry is what the guard asks for."""

    class Repo:
        @cached(ttl=_TTL, key_template="repo:{key}")
        async def load(self, key: str) -> str:
            return key

    assert Repo.load is not None


def test_cached_method_with_a_key_function_is_accepted() -> None:
    """A `key` function names the entry just as explicitly as `key_template`."""

    class Repo:
        @cached(ttl=_TTL, key=lambda func, args, kwargs: "repo")  # noqa: ARG005
        async def load(self, key: str) -> str:
            return key

    assert Repo.load is not None


def test_a_staticmethod_is_accepted() -> None:
    """A `staticmethod` carries no instance, so nothing unstable reaches the key."""

    class Repo:
        @staticmethod
        @cached(ttl=_TTL)
        async def pure(key: str) -> str:
            return key

    assert Repo.pure is not None


def test_a_classmethod_is_accepted() -> None:
    """A `classmethod` receives a class, whose `repr()` is stable."""

    class Repo:
        @classmethod
        @cached(ttl=_TTL)
        async def make(cls, key: str) -> str:
            return key

    assert Repo.make is not None


def test_a_function_nested_in_a_function_is_not_a_method() -> None:
    """`<locals>` in the qualname means a closure, which keys on its own args."""

    def outer() -> object:
        @cached(ttl=_TTL)
        async def inner(key: str) -> str:
            return key

        return inner

    assert outer() is not None


@pytest.mark.parametrize(
    "template", ["user:{}", "user:{0}"], ids=["auto", "index"]
)
@pytest.mark.parametrize("where", ["key_template", "tags"])
def test_a_positional_template_field_is_refused(
    template: str, where: str
) -> None:
    """A positional field names no parameter, so every call would fail."""
    key_template = template if where == "key_template" else None
    tags = [template] if where == "tags" else ()

    with pytest.raises(ValueError, match="positional field"):

        @cached(ttl=_TTL, key_template=key_template, tags=tags)
        async def fn(user_id: int) -> int:
            return user_id


@pytest.mark.parametrize("where", ["key_template", "tags"])
def test_an_unknown_conversion_is_refused(where: str) -> None:
    """`{user_id!z}` fails on every call, so decorating it raises."""
    template = "user:{user_id!z}"
    key_template = template if where == "key_template" else None
    tags = [template] if where == "tags" else ()

    with pytest.raises(ValueError, match="converts") as caught:

        @cached(ttl=_TTL, key_template=key_template, tags=tags)
        async def fn(user_id: int) -> int:
            return user_id

    message = str(caught.value)
    assert "'user:{user_id!z}' converts user_id with !z" in message
    assert "Use !r, !s or !a." in message


@pytest.mark.parametrize("conversion", ["r", "s", "a"])
def test_a_known_conversion_is_taken(conversion: str) -> None:
    """`!r`, `!s` and `!a` render, so they pass."""

    @cached(ttl=_TTL, key_template=f"user:{{user_id!{conversion}}}")
    async def fn(user_id: int) -> int:
        return user_id

    assert fn is not None


def test_a_nested_positional_field_quotes_the_whole_template() -> None:
    """The message quotes the template written, not the spec it nests in."""
    with pytest.raises(ValueError, match="positional field") as caught:

        @cached(ttl=_TTL, key_template="u:{user_id:{0}}")
        async def fn(user_id: int) -> int:
            return user_id

    assert "'u:{user_id:{0}}' reads a positional field" in str(caught.value)


@pytest.mark.parametrize("where", ["key_template", "tags"])
def test_a_template_naming_an_unknown_parameter_is_refused(where: str) -> None:
    """The template is checked against the function it decorates."""
    template = "user:{nope}"
    key_template = template if where == "key_template" else None
    tags = [template] if where == "tags" else ()

    with pytest.raises(
        ValueError, match=r"names nope, which .*fn does not take"
    ):

        @cached(ttl=_TTL, key_template=key_template, tags=tags)
        async def fn(user_id: int) -> int:
            return user_id


def test_a_template_that_cannot_be_read_is_refused() -> None:
    """An unclosed brace fails every render, so it is refused early."""
    with pytest.raises(ValueError, match="cannot be read"):

        @cached(ttl=_TTL, key_template="user:{user_id")
        async def fn(user_id: int) -> int:
            return user_id


def test_a_tag_with_a_lone_closing_brace_is_refused() -> None:
    """Every tag is rendered, so one that cannot be read is refused early."""
    with pytest.raises(ValueError, match="cannot be read"):

        @cached(ttl=_TTL, tags=["users}"])
        async def fn(user_id: int) -> int:
            return user_id


async def test_templates_that_render_are_unchanged() -> None:
    """Named, nested, escaped and literal templates still decorate and run."""
    cache = TTLCache(
        ttl=_TTL, backend=MemoryCacheAdapter(), serializer=JsonSerializer()
    )

    @cached(
        cache,
        key_template="user:{user.id}:{kwargs[x]:>{width}}:{{raw}}",
        tags=["users", "user:{user.id}", "w:{width}"],
    )
    async def fn(user: _User, width: int = 3, **kwargs: int) -> str:
        return f"{user.id}:{width}:{kwargs}"

    await fn(_User(7), x=1)

    assert await cache.get("user:7:  1:{raw}") == "7:3:{'x': 1}"


def test_a_literal_key_template_is_not_parsed() -> None:
    """A key template with no opening brace is the key as written."""

    @cached(ttl=_TTL, key_template="all}")
    async def fn() -> int:
        return 1

    assert fn is not None


class _User:
    """A value whose attribute a template reads."""

    def __init__(self, id_: int) -> None:
        """Hold the id."""
        self.id = id_
