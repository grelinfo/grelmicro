"""Tests for the form of a key that Postgres text stores."""

import warnings

import pytest

from grelmicro._deprecation import PENDING, POSTGRES_RESERVED_KEY
from grelmicro.errors import Grelmicro047Warning
from grelmicro.providers.postgres import _storable_key


def test_key_without_a_nul_is_stored_as_it_is() -> None:
    """A key Postgres takes keeps its form, and warns nothing."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _storable_key("user:42") == "user:42"


def test_key_with_a_nul_is_stored_without_it() -> None:
    """A key with a NUL gets a form with none, its own."""
    stored = _storable_key("a\x00b")
    assert "\x00" not in stored
    assert stored != _storable_key("a\x00c")
    assert stored == _storable_key("a\x00b")


def test_key_shaped_like_a_stored_form_warns_and_keeps_its_form() -> None:
    """Until 0.47.0, a key that starts with the mark keeps its form and warns."""
    stored = _storable_key("a\x00b")
    with pytest.warns(Grelmicro047Warning, match="U\\+001F U\\+001D"):
        assert _storable_key(stored) == stored


def test_reserved_key_change_is_pending_for_0_47() -> None:
    """The change is declared, and switches in 0.47.0."""
    assert POSTGRES_RESERVED_KEY in PENDING
    assert POSTGRES_RESERVED_KEY.category is Grelmicro047Warning
