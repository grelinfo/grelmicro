"""A decorator accepts a function whose hints name a class defined later.

Python 3.14 evaluates annotations when they are read. These modules are
compiled without postponed annotations, as a user module is by default.
"""

from __future__ import annotations

import textwrap
from typing import Any

import pytest

from grelmicro.errors import Grelmicro047Warning
from tests.resilience.shield.test_method_key import _SpyCache

pytestmark = [pytest.mark.timeout(10)]


def _module(source: str, **names: Any) -> dict[str, Any]:  # noqa: ANN401
    """Run `source` as a module of its own, without postponed annotations.

    `names` are set in the module before it runs.
    """
    namespace: dict[str, Any] = {"__name__": "late_hints", **names}
    code = compile(
        textwrap.dedent(source), "<late_hints>", "exec", dont_inherit=True
    )
    exec(code, namespace)  # noqa: S102
    return namespace


async def test_cached_reads_a_return_type_defined_later() -> None:
    """`@cached` decorates before the return type exists, then caches."""
    module = _module(
        """
        from grelmicro.cache import cached

        calls = []

        @cached(ttl=60)
        async def load(key: str) -> Later:
            calls.append(key)
            return key.upper()

        class Later:
            pass
        """
    )

    first = await module["load"]("a")
    again = await module["load"]("a")

    assert first == again == "A"
    assert module["calls"] == ["a"]


async def test_cached_reads_a_hint_that_never_resolves() -> None:
    """A hint `@cached` never needs is never resolved, at import or call."""
    module = _module(
        """
        from grelmicro.cache import cached

        @cached(ttl=60, key_template="user:{key}", tags=["user:{key}"])
        async def load(key: Missing) -> Missing:
            return key
        """
    )

    assert await module["load"]("a") == "a"


def test_idempotent_reads_a_hint_defined_later() -> None:
    """`@idempotent` checks its key template before the hint exists."""
    _module(
        """
        from grelmicro.idempotency import Idempotency, idempotent

        @idempotent(Idempotency("charge"), key_template="charge:{order}")
        async def charge(order: Later) -> Later:
            return order

        class Later:
            pass
        """
    )


def test_instrument_reads_a_hint_defined_later() -> None:
    """`@instrument` reads the argument names before the hint exists."""
    _module(
        """
        from grelmicro.trace import instrument

        @instrument
        async def load(key: Later) -> Later:
            return key

        class Later:
            pass
        """
    )


def test_starlette_authenticated_reads_a_hint_defined_later() -> None:
    """`Authenticated()` finds the request argument before the hint exists."""
    pytest.importorskip("starlette")
    _module(
        """
        from grelmicro.integrations.starlette import Authenticated

        @Authenticated(scopes=["orders:write"])
        async def cancel(request: Later) -> Later:
            return request

        class Later:
            pass
        """
    )


def test_a_bare_class_reads_a_hint_defined_later() -> None:
    """A bare class passed to `uses=` is checked before its hint exists."""
    module = _module(
        """
        from grelmicro import Grelmicro

        class Recorder:
            kind = "rec"
            name = "default"

            def __init__(self, later: Later | None = None) -> None:
                self.later = later

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

        micro = Grelmicro(uses=[Recorder])

        class Later:
            pass
        """
    )

    assert module["micro"].components


def test_shield_on_a_method_reads_a_hint_defined_later() -> None:
    """A cached `Shield` method on the default key warns before the hint exists."""
    with pytest.warns(Grelmicro047Warning, match="Accounts.load"):
        _module(
            """
            from grelmicro.resilience import Shield

            guard = Shield.api("accounts", when=ValueError, cache=cache)

            class Accounts:
                @guard
                async def load(self, account_id: Later) -> Later:
                    return account_id

            class Later:
                pass
            """,
            cache=_SpyCache(),
        )
