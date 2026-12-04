"""Cache key helpers tests."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest
from pydantic import BaseModel, Secret, SecretBytes, SecretStr

from grelmicro.resilience.shield._key import default_cache_key, stable_hash


class _Credentials(BaseModel):
    token: SecretStr


def test_stable_hash_returns_16_hex_chars() -> None:
    """`stable_hash` returns a 16-character hex digest."""
    key = stable_hash((1, 2), {"a": 1})
    assert len(key) == 16  # noqa: PLR2004
    int(key, 16)


def test_stable_hash_is_deterministic() -> None:
    """Same inputs produce the same digest."""
    a = stable_hash((1, "x"), {"k": 2})
    b = stable_hash((1, "x"), {"k": 2})
    assert a == b


def test_kwargs_are_sorted() -> None:
    """Different kwarg insertion orders produce the same digest."""
    a = stable_hash((), {"a": 1, "b": 2})
    b = stable_hash((), {"b": 2, "a": 1})
    assert a == b


def test_different_args_produce_different_digests() -> None:
    """Distinct call signatures hash to distinct keys."""
    a = stable_hash((1,), {})
    b = stable_hash((2,), {})
    assert a != b


def test_default_cache_key_format() -> None:
    r"""The default key is `f"{name}:{module}.{qualname}:{digest}"`."""

    async def list_repos() -> None: ...

    key = default_cache_key("github", list_repos, (1,), {"x": 2})
    name, target, digest = key.split(":")
    assert name == "github"
    assert target == f"{__name__}.test_default_cache_key_format.list_repos"
    assert len(digest) == 16  # noqa: PLR2004


def test_default_cache_key_tells_functions_apart() -> None:
    """Two functions called with equal arguments get different keys."""

    async def first() -> None: ...

    async def second() -> None: ...

    assert default_cache_key("s", first, (), {}) != default_cache_key(
        "s", second, (), {}
    )


def test_handles_non_hashable_args() -> None:
    """Lists and dicts hash through their `repr`."""
    key = stable_hash(([1, 2, 3],), {"meta": {"k": "v"}})
    assert len(key) == 16  # noqa: PLR2004


@pytest.mark.parametrize(
    ("left", "right"),
    [
        pytest.param(SecretStr("alice"), SecretStr("bob"), id="secret-str"),
        pytest.param(SecretBytes(b"alice"), SecretBytes(b"bob"), id="bytes"),
        pytest.param(Secret[int](1), Secret[int](2), id="secret"),
        pytest.param([SecretStr("alice")], [SecretStr("bob")], id="in-list"),
        pytest.param(
            {"t": SecretStr("alice")}, {"t": SecretStr("bob")}, id="in-dict"
        ),
        pytest.param(
            _Credentials(token=SecretStr("alice")),
            _Credentials(token=SecretStr("bob")),
            id="in-model",
        ),
    ],
)
def test_stable_hash_tells_secret_values_apart(
    left: Any,  # noqa: ANN401
    right: Any,  # noqa: ANN401
) -> None:
    """Arguments whose `repr` hides a secret still hash by that secret."""
    assert stable_hash((left,), {}) != stable_hash((right,), {})
    assert stable_hash((), {"a": left}) != stable_hash((), {"a": right})


def test_stable_hash_keeps_plain_arguments_unchanged() -> None:
    """Arguments without a secret hash as their `repr`, as before."""
    payload = repr((1, [2])) + repr([("k", {"x": 3})])
    expected = hashlib.sha256(payload.encode()).hexdigest()[:16]
    assert stable_hash((1, [2]), {"k": {"x": 3}}) == expected


class _Plain(BaseModel):
    count: int


def test_stable_hash_keeps_a_model_without_secrets_unchanged() -> None:
    """A Pydantic model that holds no secret hashes as its `repr`."""
    model = _Plain(count=1)
    payload = repr((model,)) + repr([])
    expected = hashlib.sha256(payload.encode()).hexdigest()[:16]
    assert stable_hash((model,), {}) == expected
