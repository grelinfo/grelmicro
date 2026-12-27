"""Tests for the form of a key that Postgres text stores."""

import warnings

from grelmicro.providers.postgres import _storable_key


def test_key_without_a_nul_is_stored_as_it_is() -> None:
    """A key Postgres takes keeps its form, so no stored row moves."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _storable_key("user:42") == "user:42"
        assert _storable_key("\x1f\x1dabc") == "\x1f\x1dabc"


def test_key_with_a_nul_is_stored_without_it() -> None:
    """A key with a NUL gets a form with none, its own."""
    stored = _storable_key("a\x00b")
    assert "\x00" not in stored
    assert stored != _storable_key("a\x00c")
    assert stored == _storable_key("a\x00b")


def test_stored_form_of_a_key_with_a_nul_is_fixed() -> None:
    """The stored form is the one later releases give, so a row is kept."""
    assert _storable_key("a\x00b") == (
        "\x1f\x1d59b271ae1bbcb1d31d41929817f4b16fb439eb4f31520b5ad1d5ce98920a7138"
    )
