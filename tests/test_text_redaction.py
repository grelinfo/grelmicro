"""How `redact_text` reads URLs and long text."""

from __future__ import annotations

import time

import pytest

from grelmicro._redact import redact_text

_SECRET = "hunter2SECRET"
_PLAIN = "Xk9mQ2vL"
_LONG = 100_000
_LONG_TEXT_SECONDS = 2.0


@pytest.mark.parametrize(
    "text",
    [
        "a" * _LONG,
        "a=" * (_LONG // 2),
        "?a=" * (_LONG // 3),
        "a:" * (_LONG // 2),
        "'\"" * (_LONG // 2),
        "a://" * (_LONG // 4),
        "a" + " " * _LONG + "=",
        "password" + "=" * _LONG,
        "mysql " * (_LONG // 6),
        "htpasswd -b " * (_LONG // 12),
        "--a " * (_LONG // 4),
        "u:p@" * (_LONG // 4),
        "hooks.slack.com/" * (_LONG // 16),
        "b@x " * (_LONG // 4),
        "a:b c@d " * (_LONG // 8),
    ],
    ids=[
        "one-token",
        "equals",
        "query-pairs",
        "colons",
        "quotes",
        "schemes",
        "spaces",
        "equals-after-a-name",
        "command-words",
        "htpasswd-flags",
        "flags",
        "userinfo",
        "webhook-hosts",
        "addresses",
        "spaced-passwords",
    ],
)
def test_long_text_is_read_in_linear_time(text: str) -> None:
    """Long text of any shape is read in time that grows with its length."""
    started = time.perf_counter()
    redact_text(text)

    assert time.perf_counter() - started < _LONG_TEXT_SECONDS


@pytest.mark.parametrize(
    "text",
    [
        "see https://example.com/a for the setup",
        "docs at https://example.com/a?page=2 and more",
        "check http://localhost:8000/health first",
        "links https://a.example/x and https://b.example/y",
        "(see https://example.com/a)",
    ],
)
def test_a_plain_url_in_text_shows_as_written(text: str) -> None:
    """A URL with nothing to mask shows as written, in any sentence."""
    assert redact_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        f"see https://app:{_SECRET}@db.example/a for the setup",
        f"see https://h.example/cb?token={_SECRET} now",
        f"see https://h.example/cb?next=1&api_key={_SECRET}",
        f"go https://app:{_SECRET} x@db.example/a now",
        f"see https://hooks.slack.com/services/T0/B0/{_SECRET} now",
        f"see https://h.example/?u=https%3A%2F%2Fapp%3A{_SECRET}%40db",
        f"https://a.example/x, https://hooks.slack.com/services/T0/B0/{_SECRET}",
        f"https://proxy.example/?target=https://hooks.slack.com/services/T0/B0/{_SECRET}",
        f"notify https://discord.com/api/webhooks/1/{_SECRET} on failure",
        f"targets: [hooks.slack.com/services/T0/B0/{_SECRET}]",
        f"hook=hooks.slack.com/services/T0/B0/{_SECRET}",
        f"https://app:{_SECRET}https://{_SECRET}@db.example/a",
        f"https://app:{_PLAIN}=https://{_SECRET}@db.example/a",
        f"see ://app:{_SECRET}@db.example",
    ],
    ids=[
        "password",
        "query",
        "second-parameter",
        "password-with-a-space",
        "webhook",
        "encoded-url",
        "after-a-url",
        "in-a-query",
        "in-a-sentence",
        "in-a-list",
        "assigned",
        "password-running-into-a-url",
        "password-before-a-url",
        "no-scheme-name",
    ],
)
def test_a_url_in_text_masks_its_credential(text: str) -> None:
    """A URL inside text masks its password, credential values and webhook path."""
    assert _SECRET not in redact_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "mail bob@example.com now",
        "contact: bob@example.com",
        "write to bob@example.com, alice@example.com",
        "ping @bob at 10:30",
        "a@b c@d",
        "ssh deploy@host:22",
    ],
)
def test_an_email_in_text_shows_as_written(text: str) -> None:
    """An address with no password part shows as written."""
    assert redact_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        f"bob:{_SECRET}@host",
        f"postgres://u:{_SECRET} {_SECRET}@h",
        f"app:{_SECRET} {_SECRET}@db",
        f"see app:{_SECRET}@db:5432/x",
        f"mail bob@example.com and app:{_SECRET}@db",
        f"john@example.com:abcd {_SECRET} mnop@smtp.example.com:587",
        f"john@example.com:my {_SECRET}@smtp.example.com",
        f"app:p@ss {_SECRET}@db",
        f"u@h:p {_SECRET}@db",
        f"1postgres://u:{_SECRET}://x@db/app",
    ],
    ids=[
        "plain",
        "url-with-a-space",
        "with-a-space",
        "with-a-port",
        "after-an-email",
        "email-user-with-spaces",
        "email-user",
        "at-and-space",
        "colon-after-an-at",
        "scheme-after-a-digit",
    ],
)
def test_a_password_before_an_at_is_masked(text: str) -> None:
    """A password written as `user:password@host` is masked, spaces and all."""
    assert _SECRET not in redact_text(text)


def test_the_words_before_a_password_show() -> None:
    """Only the password is masked, not the words before its user."""
    text = f"my db pass word is bob:{_SECRET}@host"

    assert redact_text(text) == "my db pass word is bob:***@host"


def test_a_colon_that_can_start_a_password_hides_up_to_the_at() -> None:
    """A `:` between two words before an `@` may start a password with spaces."""
    assert redact_text("time 10:30 mail bob@example.com") == (
        "time 10:***@example.com"
    )


_SNIPPETS = (
    f"postgres://user:{_SECRET}@db:5432/app",
    f"redis://:{_SECRET}@cache:6379/0",
    f"postgres://u:pa ss {_SECRET}@db/app",
    f"postgres://u:p@{_SECRET}@db/app",
    f"postgres://u:{_SECRET}://x@db/app",
    f"app:{_SECRET}@db:5432",
    f"app:my {_SECRET}@db",
    f"john@example.com:my {_SECRET}@smtp.example.com",
    f"https://hooks.slack.com/services/T0/B0/{_SECRET}",
    f"hooks.slack.com/services/T0/B0/{_SECRET}",
    f"https://discord.com/api/webhooks/1/{_SECRET}",
    f"https://api.example/cb?code={_SECRET}&state=x",
    f"https://h/?redirect=https://u:{_SECRET}@inner/x",
    f"password={_SECRET}",
    f"password: {_SECRET}",
    f'{{"api_key": "{_SECRET}"}}',
    f"Authorization: Bearer {_SECRET}",
    f"--password {_SECRET}",
    f"mysql -p{_SECRET}",
    f"a=1;token={_SECRET}",
)

_WRAPPERS = (
    "{}",
    "see https://docs.example/guide then {}",
    "{} and https://ok.example/x",
    "https://ok.example/x,{}",
    "https://ok.example/?next={}",
    "url={}",
    "'{}'",
    "[{}]",
    "({})",
    "x\n{}",
    "{}\nnext line",
    "Note: {} .",
    "user@example.com {}",
    "{} user@example.com",
    "mail bob@example.com, then {}",
)


@pytest.mark.parametrize("wrapper", _WRAPPERS)
@pytest.mark.parametrize("snippet", _SNIPPETS)
def test_a_credential_in_any_text_is_masked(snippet: str, wrapper: str) -> None:
    """A credential stays masked whatever text is around it."""
    assert _SECRET not in redact_text(wrapper.format(snippet))


_UNITS = (
    "a",
    "a:",
    "a=",
    "a@",
    "u:p@",
    "a://",
    "'",
    '"a=',
    "mysql ",
    "@ ",
    "b@x ",
)
_TAILS = ("", " @", "@", ":", "://", "=")


@pytest.mark.parametrize("tail", _TAILS)
@pytest.mark.parametrize("unit", _UNITS)
def test_long_text_of_a_repeated_unit_is_read_in_linear_time(
    unit: str, tail: str
) -> None:
    """Long text of one repeated unit and a tail is read in linear time."""
    text = unit * (_LONG // len(unit)) + tail
    started = time.perf_counter()
    redact_text(text)

    assert time.perf_counter() - started < _LONG_TEXT_SECONDS
