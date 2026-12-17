"""Masking never shows what the 0.45.8 URL masking hid (#664).

A bounded sweep with a fixed seed builds URLs and URL-like texts from
parts, plants a marker in every secret, and compares each output with
`tests/_frozen_redact.py`, a frozen copy of the 0.45.8 masking.
"""

from __future__ import annotations

import random
from functools import cache

from grelmicro._redact import redact_text, redact_url
from tests import _frozen_redact

MARK = "Zq9"
"""Planted in every secret. No other part of an input holds it."""

SEED = 664
INPUTS = 20_000

_SCHEMES = [
    "http://",
    "https://",
    "redis://",
    "postgresql://",
    "foo://",
    "",
    "//",
    "http:",
    "http:/",
    "http:\\\\",
    "mailto:",
    "see ",
]
_USERS = [
    "",
    "u",
    "u:Zq9",
    ":Zq9",
    "u:Zq9/x",
    "u:Zq9:y",
    "u:Zq9@",
    "u:Zq9 x",
    "u:a?Zq9",
    "u:a#Zq9",
    "u:Zq9%40x",
    "u:Zq9\té",
    "u:é@Zq9",
    "Zq9",
    "u:Zq9,h2:Zq9",
    "u:1",
    "u:1,v:2",
    "ü:Zq9",
]
_HOSTS = [
    "h",
    "h:5432",
    "[::1]",
    "[::1]:80",
    "h1,h2",
    "h1:1,u2:Zq9@h2",
    "h:1,h:2",
    "",
    "127.0.0.1",
    "db.example.com",
    "hé.example",
]
_PATHS = ["", "/", "/p", "/a@b", "//u:Zq9@x", "/a:b@c", "/x,y:1@z", "/é"]
_QUERIES = [
    "",
    "?a=1",
    "?token=Zq9",
    "?a=1&password=Zq9",
    "?password=p@Zq9",
    "?token=a:Zq9@Zq9",
    "?api_key=k@Zq9&region=eu",
    "?token=Zq9?Zq9",
    "?token=a/Zq9",
    "?token=%5A@Zq9",
    "?token=é@Zq9",
    "?to\tken=Zq9",
    "?pass\rword=Zq9&x=1",
    "?ssl\npassword=Zq9",
    "?x=http://u:Zq9@h",
    "?token",
    "?a=b;token=Zq9",
    "?api_key=Zq9&a=b",
    "?a=u:1@h",
    "?sslpassword=Zq9",
    "?a@b=1",
]
_FRAGMENTS = [
    "",
    "#a",
    "#token=Zq9",
    "#access_token=x@Zq9",
    "#/p?token=Zq9",
    "#/p?token=a#Zq9",
    "#x=u:Zq9@h",
    "#u:1@h",
    "#to\nken=Zq9",
]
_INSERTED = ["\t", "\n", "\r", " ", "@", ":", "?", "#", "/", "%", "%09", "é"]


@cache
def _inputs() -> tuple[str, ...]:
    """Return the inputs of the sweep, each once, in a fixed order."""
    rng = random.Random(SEED)  # noqa: S311
    inputs: dict[str, None] = {}
    for _ in range(INPUTS):
        user = rng.choice(_USERS)
        text = "".join(
            (
                rng.choice(_SCHEMES),
                f"{user}@" if user else "",
                rng.choice(_HOSTS),
                rng.choice(_PATHS),
                rng.choice(_QUERIES),
                rng.choice(_FRAGMENTS),
            )
        )
        for _ in range(rng.choice((0, 0, 1, 2))):
            at = rng.randrange(len(text) + 1)
            inserted = f"{text[:at]}{rng.choice(_INSERTED)}{text[at:]}"
            # A character put inside a marker would hide it from the count.
            if inserted.count(MARK) == text.count(MARK):
                text = inserted
        inputs[text] = None
    return tuple(inputs)


def _flagged(inputs: tuple[str, ...]) -> list[tuple[bool, str]]:
    """Return each input with a `multi_host` flag, one flag after the other."""
    return [(index % 2 == 1, text) for index, text in enumerate(inputs)]


def _marks(text: str) -> int:
    return text.lower().count(MARK.lower())


def test_a_url_never_shows_more_of_a_secret_than_0_45_8_did() -> None:
    """`redact_url` shows no marker the frozen masking hides, with either flag."""
    # Arrange
    inputs = _inputs()

    # Act
    shown = [
        (text, multi_host, redact_url(text, multi_host=multi_host))
        for multi_host, text in _flagged(inputs)
    ]

    # Assert
    leaks = [
        (text, multi_host, output)
        for text, multi_host, output in shown
        if _marks(output)
        > _marks(_frozen_redact.redact_url(text, multi_host=multi_host))
    ]
    assert not leaks, leaks[:5]


def test_a_text_never_shows_more_of_a_secret_than_0_45_8_did() -> None:
    """`redact_text` shows no marker the frozen masking of a DSN hides."""
    # Arrange
    inputs = _inputs()

    # Act
    shown = [(text, redact_text(text)) for text in inputs]

    # Assert
    leaks = [
        (text, output)
        for text, output in shown
        if _marks(output)
        > _marks(_frozen_redact.redact_url(text, multi_host=True))
    ]
    assert not leaks, leaks[:5]


def test_the_sweep_holds_every_odd_character_in_a_secret_and_around_it() -> (
    None
):
    """The inputs put each odd character in the text, and many hold a marker."""
    # Act
    inputs = _inputs()

    # Assert
    joined = "".join(inputs)
    assert all(character in joined for character in "@:?#/%\t\r\né")
    assert sum(MARK in text for text in inputs) > INPUTS // 2
