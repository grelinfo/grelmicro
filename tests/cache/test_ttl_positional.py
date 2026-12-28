"""`TTLCache` warns when `maxsize` or `ttl` is passed by position.

From 0.47.0 `TTLCache` takes only its name by position, like every other
pattern, so `TTLCache(128, 60)` raises `TypeError` there.
"""

from __future__ import annotations

import functools
import inspect
import warnings
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import BaseModel

from grelmicro import Grelmicro047Warning
from grelmicro._deprecation import PENDING, POSITIONAL_CACHE_SIZE
from grelmicro.cache import TTLCache, TTLCacheConfig
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.errors import SettingsValidationError
from tests._warnings import without_resource_warnings

if TYPE_CHECKING:
    from collections.abc import Callable


class _User(BaseModel):
    name: str


def _built_at(
    code: str, namespace: dict[str, Any]
) -> list[warnings.WarningMessage]:
    """Run `code` as the file `app.py` and return the warnings it gave."""
    namespace.setdefault("TTLCache", TTLCache)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        exec(compile(code, "app.py", "exec"), namespace)  # noqa: S102
    return without_resource_warnings(caught)


def test_positional_maxsize_and_ttl_warn_at_the_line_that_built_the_cache() -> (
    None
):
    """The warning names the call, what each value is, and the keywords."""
    namespace: dict[str, Any] = {}
    caught = _built_at("\ncache = TTLCache(128, 60)\n", namespace)
    assert [(w.category, w.filename, w.lineno) for w in caught] == [
        (Grelmicro047Warning, "app.py", 2)
    ]
    assert str(caught[0].message) == (
        "`TTLCache(128, 60)` raises `TypeError` from 0.47.0. From then only "
        "the cache name goes by position. Until then 128 is `maxsize` and 60 "
        "is `ttl`. Pass `maxsize=128, ttl=60` by keyword to keep this cache "
        "as it is."
    )
    cache = namespace["cache"]
    assert (cache._maxsize, cache._ttl) == (128, timedelta(seconds=60))


def test_positional_maxsize_alone_names_maxsize_only() -> None:
    """A single positional argument is `maxsize`, and the warning says so."""
    caught = _built_at("TTLCache(16, name='sessions')", {})
    assert [str(w.message) for w in caught] == [
        (
            "`TTLCache(16)` raises `TypeError` from 0.47.0. From then only "
            "the cache name goes by position. Until then 16 is `maxsize`. "
            "Pass `maxsize=16` by keyword to keep this cache as it is."
        )
    ]


def test_typed_cache_warns_at_the_caller_and_not_in_typing() -> None:
    """`TTLCache[User](...)` runs through `typing`, which the warning skips."""
    caught = _built_at(
        "\n\nTTLCache[_User](5, timedelta(seconds=9))\n",
        {"_User": _User, "timedelta": timedelta},
    )
    assert [(w.filename, w.lineno) for w in caught] == [("app.py", 3)]
    assert "ttl=datetime.timedelta(seconds=9)" in str(caught[0].message)


def test_subclass_passing_them_by_position_warns_at_its_own_line() -> None:
    """A subclass of the user's that calls `super().__init__` positionally."""
    code = (
        "class Sessions(TTLCache):\n"
        "    def __init__(self):\n"
        "        super().__init__(10)\n"
        "Sessions()\n"
    )
    caught = _built_at(code, {})
    assert [(w.filename, w.lineno) for w in caught] == [("app.py", 3)]


_KEYWORD_BUILDS: dict[str, Callable[[], object]] = {
    "no-arguments": TTLCache,
    "keywords": functools.partial(TTLCache, maxsize=128, ttl=60),
    "ttl-and-name": functools.partial(
        TTLCache, ttl=timedelta(minutes=1), name="sessions"
    ),
    "typed": functools.partial(TTLCache[_User], maxsize=5, ttl=9),
    "config": functools.partial(
        TTLCache.from_config, TTLCacheConfig(maxsize=3, ttl=4)
    ),
    "backend": functools.partial(TTLCache, backend=MemoryCacheAdapter()),
}


@pytest.mark.parametrize("build", _KEYWORD_BUILDS.values(), ids=_KEYWORD_BUILDS)
def test_keywords_warn_nothing(build: Callable[[], object]) -> None:
    """Only a positional argument changes meaning in 0.47.0."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        build()


def test_refused_positional_value_raises_and_warns_nothing() -> None:
    """`TTLCache("sessions")` already fails, so it gets no warning on top."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(SettingsValidationError):
            TTLCache("sessions")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


def test_signature_stays_the_one_of_init() -> None:
    """The wrapper keeps the signature the docs and the API snapshot read."""
    parameters = inspect.signature(TTLCache).parameters
    assert list(parameters)[:3] == ["maxsize", "ttl", "name"]
    assert parameters["name"].kind is inspect.Parameter.KEYWORD_ONLY


def test_change_is_pending_until_0_47() -> None:
    """The release audit finds the change, due in 0.47.0."""
    assert POSITIONAL_CACHE_SIZE in PENDING
    assert POSITIONAL_CACHE_SIZE.category is Grelmicro047Warning
