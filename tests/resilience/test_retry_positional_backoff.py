"""A `Retry` given `backoff` by position, and the 0.47.0 keyword-only switch.

Every other pattern takes only its name by position. From 0.47.0 `Retry`
does too, so a `backoff` passed by position raises `TypeError`. Until then it
warns once per call, at the line that built the policy.
"""

import inspect
import warnings
from typing import Any

import pytest

from grelmicro.errors import Grelmicro047Warning
from grelmicro.resilience import ConstantBackoff, Retry
from tests._warnings import first_warning, without_resource_warnings

pytestmark = [pytest.mark.timeout(10)]

BACKOFF = ConstantBackoff(delay=1.0)
"""A backoff to pass by position or by keyword."""


def test_a_positional_backoff_warns_at_the_caller() -> None:
    """`Retry(name, backoff)` warns and still uses the backoff."""
    with pytest.warns(Grelmicro047Warning) as caught:
        retry = Retry("payments", BACKOFF, when=ValueError, env_load=False)

    assert retry.config.backoff == BACKOFF
    assert len(without_resource_warnings(caught)) == 1
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert "`Retry` takes `backoff` by keyword only" in message
    assert "from 0.47.0" in message
    assert "Pass `backoff=` now." in message
    assert first_warning(caught, Grelmicro047Warning).filename == __file__


def test_keywords_and_factories_are_silent() -> None:
    """A keyword `backoff`, a name alone and the factories warn nothing."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        Retry("payments", backoff=BACKOFF, when=ValueError, env_load=False)
        Retry(name="payments", when=ValueError, env_load=False)
        Retry("payments", when=ValueError, env_load=False)
        Retry.constant("payments", delay=1.0, when=ValueError, env_load=False)
        Retry.exponential("payments", when=ValueError, env_load=False)


def test_the_signature_reads_unchanged() -> None:
    """The wrapper keeps the parameters the docs and type checkers read."""
    parameters = inspect.signature(Retry).parameters

    assert list(parameters)[:3] == ["name", "backoff", "when"]
    assert parameters["backoff"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD


def test_a_refused_call_warns_nothing() -> None:
    """A positional call `Retry` refuses raises, and warns nothing."""
    build: Any = Retry
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        with pytest.raises(TypeError):
            build("payments", BACKOFF, "extra", when=ValueError)
