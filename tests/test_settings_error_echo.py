"""A settings error message that repeats part of a rejected value is withheld."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from pydantic import BaseModel, ValidationError, field_validator

from grelmicro.errors import settings_error

if TYPE_CHECKING:
    from collections.abc import Callable

_SECRET = "hunter2SECRET"
_PIECE = "unter2SEC"


def _message(echo: Callable[[str], str], value: str) -> str:
    class Inner(BaseModel):
        value: str

        @field_validator("value")
        @classmethod
        def _check(cls, given: str) -> str:
            raise ValueError(echo(given))

    class Outer(BaseModel):
        db: Inner

    with pytest.raises(ValidationError) as caught:
        Outer.model_validate({"db": {"value": value}})
    return str(settings_error(caught.value, Outer))


@pytest.mark.parametrize(
    ("echo", "value"),
    [
        (lambda given: f"bad: {given[1:]}", f"x{_SECRET}"),
        (lambda given: f"bad {given!r}", f"a\\b{_SECRET}"),
        (
            lambda given: f"bad {quote(given, safe='')}",
            f"redis://a:{_SECRET}@h",
        ),
        (lambda given: f"bad {given[2:].upper()}", f"ab{_SECRET}"),
        (
            lambda given: f"bad {given.encode('unicode_escape').decode()}",
            f"\u00e9\n{_SECRET}",
        ),
        (lambda given: f"bad: {given[1:]}", f"xhunter2 seconds{_SECRET}"),
        (
            lambda given: (
                f"value must be whole seconds or an ISO 8601 duration {given[1:]}"
            ),
            f"x{_SECRET}",
        ),
        (
            lambda given: (
                f"must be whole seconds {given!r} or an ISO 8601 duration"
            ),
            f"a\\b{_SECRET} seconds",
        ),
    ],
    ids=[
        "slice",
        "repr",
        "percent-encoded",
        "upper-slice",
        "unicode-escaped",
        "secret-holds-our-word",
        "slice-in-our-text",
        "repr-in-our-text",
    ],
)
def test_a_message_that_repeats_part_of_the_value_is_withheld(
    echo: Callable[[str], str], value: str
) -> None:
    """A copy of eight characters or more, in any common form, withholds it."""
    message = _message(echo, value)

    assert _PIECE.casefold() not in message.casefold()
    assert "db.value" in message


def test_a_message_that_names_no_part_of_the_value_is_kept() -> None:
    """A reason that repeats nothing of the value shows as written."""
    message = _message(lambda _: "must start with https", "ftp://host/x")

    assert "must start with https" in message
