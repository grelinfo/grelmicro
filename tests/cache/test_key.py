"""Tests for cache key generation order-independence and typing."""

from __future__ import annotations

import functools
import hashlib

from pydantic import Secret, SecretBytes, SecretStr

from grelmicro.cache._key import make_cache_key


def _func() -> None:
    """Stand-in function whose identity seeds the key."""


def test_kwarg_order_does_not_change_key() -> None:
    """Keyword arguments are sorted, so their order does not matter."""
    first = make_cache_key(_func, (), {"a": 1, "b": 2})
    second = make_cache_key(_func, (), {"b": 2, "a": 1})
    assert first == second


def test_typed_changes_the_key() -> None:
    """`typed=True` folds argument types into the key, changing it."""
    untyped = make_cache_key(_func, (3,), {}, typed=False)
    typed = make_cache_key(_func, (3,), {}, typed=True)
    assert typed != untyped


def test_untyped_key_has_exact_module_qualname_digest_format() -> None:
    """The key is `{module}.{qualname}:{sha256(repr((args, kwargs)))}`."""
    args = (7, "x")
    kwargs = {"b": 2, "a": 1}
    raw = repr((args, sorted(kwargs.items())))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    expected = f"{_func.__module__}.{_func.__qualname__}:{digest}"
    assert make_cache_key(_func, args, kwargs) == expected


def test_typed_key_has_exact_format_with_types_appended() -> None:
    """`typed=True` appends `repr((arg_types, kwarg_types))` to the digest."""
    args = (7, "x")
    kwargs = {"b": 2, "a": 1}
    raw = repr((args, sorted(kwargs.items())))
    arg_types = tuple(type(value) for value in args)
    kwarg_types = tuple(type(value) for _, value in sorted(kwargs.items()))
    raw += repr((arg_types, kwarg_types))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    expected = f"{_func.__module__}.{_func.__qualname__}:{digest}"
    assert make_cache_key(_func, args, kwargs, typed=True) == expected


def test_typed_default_is_false() -> None:
    """No `typed` argument means untyped, so the key matches `typed=False`."""
    assert make_cache_key(_func, (3,), {}) == make_cache_key(
        _func, (3,), {}, typed=False
    )


def test_typed_keeps_argument_values_in_the_digest() -> None:
    """Same types, different values still give different typed keys.

    Guards against the digest dropping `repr((args, kwargs))` and hashing
    only the type tuples (`raw =` instead of `raw +=`).
    """
    first = make_cache_key(_func, (7,), {}, typed=True)
    second = make_cache_key(_func, (8,), {}, typed=True)
    assert first != second


def test_typed_distinguishes_kwarg_value_types() -> None:
    """A kwarg of `3` and `3.0` produce different typed keys.

    Guards against the kwarg type tuple being dropped or fixed to one type.
    """
    as_int = make_cache_key(_func, (), {"n": 3}, typed=True)
    as_float = make_cache_key(_func, (), {"n": 3.0}, typed=True)
    assert as_int != as_float


def test_a_partial_keys_on_the_function_it_wraps() -> None:
    """A cache key never carries a memory address.

    A `repr` of a `functools.partial` holds the address of the function
    it wraps, so an entry written under it would be unreachable after a
    restart and from every other replica: a permanent miss and a
    keyspace that only grows.
    """
    key = make_cache_key(functools.partial(_sample, "p"), (1,), {})

    assert "0x" not in key
    assert key.startswith(f"{__name__}._sample:")


def test_a_partial_keys_on_the_arguments_it_binds() -> None:
    """Partials that bind different arguments give different keys."""
    for_a = make_cache_key(functools.partial(_sample, "a"), (1,), {})
    for_b = make_cache_key(functools.partial(_sample, "b"), (1,), {})

    assert for_a != for_b


def test_a_partial_keys_like_the_direct_call_it_makes() -> None:
    """A partial and the call it stands for compute the same result."""
    nested = functools.partial(functools.partial(_sample, "p"), value=1)

    assert make_cache_key(nested, (), {}) == make_cache_key(
        _sample, ("p",), {"value": 1}
    )


async def _sample(prefix: str, value: int) -> str:
    """Module-level sample for the key naming test."""
    return f"{prefix}{value}"


def test_different_secret_strings_get_different_keys() -> None:
    """Two `SecretStr` values with different contents never share a key."""
    first = make_cache_key(_func, (SecretStr("alpha"),), {})
    second = make_cache_key(_func, (SecretStr("beta"),), {})
    assert first != second


def test_different_secret_numbers_get_different_keys() -> None:
    """Two `Secret[int]` values with different contents never share a key."""
    first = make_cache_key(_func, (Secret[int](1),), {})
    second = make_cache_key(_func, (Secret[int](2),), {})
    assert first != second


def test_equal_secret_strings_share_a_key() -> None:
    """Two `SecretStr` values with the same contents share one key."""
    first = make_cache_key(_func, (), {"token": SecretStr("alpha")})
    second = make_cache_key(_func, (), {"token": SecretStr("alpha")})
    assert first == second


def test_different_secret_bytes_nested_in_a_list_get_different_keys() -> None:
    """A `SecretBytes` inside a list is keyed on its value too."""
    first = make_cache_key(_func, ([SecretBytes(b"a")],), {})
    second = make_cache_key(_func, ([SecretBytes(b"b")],), {})
    assert first != second


def test_a_key_with_no_secret_keeps_its_digest() -> None:
    """Arguments with no secret in them keep the same key as before."""
    args = ([1, (2, "x")], {"a": [3]})
    raw = repr((args, sorted({"k": (4,)}.items())))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    expected = f"{_func.__module__}.{_func.__qualname__}:{digest}"
    assert make_cache_key(_func, args, {"k": (4,)}) == expected
