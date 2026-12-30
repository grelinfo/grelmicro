"""A log field whose name names a credential is masked on every backend, once turned on.

Masking is off by default, so most tests here turn it on.
"""

import re
from collections.abc import Callable

import pytest

from grelmicro.log import configure
from tests.logging.conftest import (
    BACKENDS,
    log_message,
    parse_json_log,
    parse_json_logs,
)

pytestmark = pytest.mark.usefixtures("reset_backend")

FORMATS = ["json", "logfmt", "text", "pretty"]

SAMPLE = "sample-value-42"
"""A value logged under a credential name, which no masked line may show."""

_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)


def _configure(
    backend: str,
    log_format: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    masking: bool | None = True,
) -> None:
    """Configure `backend` to write `log_format` lines, masking on unless told.

    `masking=None` leaves it to the default and the environment.
    """
    monkeypatch.setenv("GREL_LOG_OTEL_ENABLED", "false")
    monkeypatch.setenv("GREL_LOG_BACKEND", backend)
    monkeypatch.setenv("GREL_LOG_FORMAT", log_format)
    monkeypatch.setenv("GREL_LOG_LEVEL", "INFO")
    if masking is None:
        configure()
    else:
        configure(credential_masking_enabled=masking)


def _written(capsys: pytest.CaptureFixture[str]) -> str:
    """Return what was written, on either stream."""
    out = capsys.readouterr()
    return out.out + out.err


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("log_format", FORMATS)
@pytest.mark.parametrize(
    "key",
    [
        "password",
        "token",
        "api_key",
        "authorization",
        "clientSecret",
        "session_id",
        "pin",
    ],
)
def test_a_credential_field_is_masked(
    backend: str,
    log_format: str,
    key: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The value under a credential name never reaches the line."""
    _configure(backend, log_format, monkeypatch)
    log_message(backend, "login", **{key: SAMPLE, "user": "ada"})
    line = _written(capsys)
    assert SAMPLE not in line
    assert "ada" in line
    assert key in line


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "value", [SAMPLE, SAMPLE.encode(), {"value": SAMPLE}, [SAMPLE], 1234]
)
def test_the_field_stays_and_holds_the_mask(
    backend: str,
    value: object,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The masked field keeps its key, so a reader sees it was set."""
    _configure(backend, "json", monkeypatch)
    log_message(backend, "login", pin=value)
    line = _written(capsys)
    assert parse_json_log(line)["pin"] == "***"
    assert SAMPLE not in line


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_count_a_flag_or_none_is_kept(
    backend: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count such as `max_tokens`, a flag and None hold no credential."""
    _configure(backend, "json", monkeypatch)
    log_message(
        backend,
        "usage",
        max_tokens=512,
        token_ttl=60,
        authenticated=True,
        session=False,
        token=None,
    )
    record = parse_json_log(_written(capsys))
    assert (
        record["max_tokens"],
        record["token_ttl"],
        record["authenticated"],
        record["session"],
        record["token"],
    ) == (512, 60, True, False, None)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("log_format", FORMATS)
def test_a_line_without_a_credential_is_written_byte_for_byte(
    backend: str,
    log_format: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A line no rule masks is the line masking off writes, byte for byte."""
    fields: dict[str, object] = {
        "order_id": "o-1",
        "user": "ada",
        "total": 3,
        "max_tokens": 5,
        "flag": True,
        "nested": {"a": 1, "b": [1, "x"]},
        "author": "kay",
    }
    lines = []
    for masking in (False, True):
        _configure(backend, log_format, monkeypatch, masking=masking)
        log_message(backend, "order", **fields)
        lines.append(_TIME.sub("TIME", _written(capsys)))
    assert lines[0] == lines[1]
    assert "o-1" in lines[1]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("log_format", FORMATS)
def test_masking_turned_off_writes_the_value(
    backend: str,
    log_format: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`credential_masking_enabled=False` writes every field as given."""
    _configure(backend, log_format, monkeypatch, masking=False)
    log_message(backend, "login", password=SAMPLE)
    assert SAMPLE in _written(capsys)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("log_format", FORMATS)
def test_masking_is_off_by_default(
    backend: str,
    log_format: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With nothing set, a field named after a credential is written as given."""
    monkeypatch.delenv("GREL_LOG_CREDENTIAL_MASKING_ENABLED", raising=False)
    _configure(backend, log_format, monkeypatch, masking=None)
    log_message(backend, "login", password=SAMPLE, api_key=SAMPLE, code="c-1")
    written = _written(capsys)
    assert written.count(SAMPLE) == 2  # noqa: PLR2004
    assert "c-1" in written
    assert "***" not in written


@pytest.mark.parametrize("backend", BACKENDS)
def test_masking_turned_on_from_the_environment(
    backend: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GREL_LOG_CREDENTIAL_MASKING_ENABLED=true` turns masking on."""
    monkeypatch.setenv("GREL_LOG_CREDENTIAL_MASKING_ENABLED", "true")
    _configure(backend, "json", monkeypatch, masking=None)
    log_message(backend, "login", password=SAMPLE, user="ada")
    line = parse_json_log(_written(capsys))
    assert (line["password"], line["user"]) == ("***", "ada")


@pytest.mark.parametrize("backend", BACKENDS)
def test_masking_turned_off_from_the_environment(
    backend: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GREL_LOG_CREDENTIAL_MASKING_ENABLED=false` keeps masking off."""
    monkeypatch.setenv("GREL_LOG_CREDENTIAL_MASKING_ENABLED", "false")
    _configure(backend, "json", monkeypatch, masking=None)
    log_message(backend, "login", password=SAMPLE)
    assert parse_json_log(_written(capsys))["password"] == SAMPLE


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "name", ["api_tokens", "access_tokens", "refresh_tokens"]
)
def test_a_number_under_a_plural_of_tokens_stays_visible(
    backend: str,
    name: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Masking on, a number under such a name is a count, and text under it is masked."""
    _configure(backend, "json", monkeypatch)
    log_message(backend, "issued", **{name: 3})
    log_message(backend, "issued", **{name: SAMPLE})
    lines = parse_json_logs(_written(capsys))
    assert [line[name] for line in lines] == [3, "***"]


def _raise(*_args: object, **_kwargs: object) -> bool:
    raise RuntimeError


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("log_format", FORMATS)
def test_a_rule_that_fails_masks_and_still_writes_the_line(
    backend: str,
    log_format: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rule that raises masks the field, and the line is still written."""
    import grelmicro.log._shared as shared  # noqa: PLC0415

    _configure(backend, log_format, monkeypatch)
    rule: Callable[..., bool] = _raise
    monkeypatch.setattr(shared, "is_credential_name", rule)
    monkeypatch.setattr(shared, "_known_names", {})
    log_message(backend, "order", order_ref=SAMPLE)
    line = _written(capsys)
    assert "order" in line
    assert SAMPLE not in line


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_long_field_name_is_read_whole(
    backend: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name past the length kept in memory is still read, end included."""
    _configure(backend, "json", monkeypatch)
    log_message(
        backend,
        "login",
        **{"x" * 300 + "_password": SAMPLE, "x" * 300 + "_name": "ada"},
    )
    record = parse_json_log(_written(capsys))
    assert record["x" * 300 + "_password"] == "***"
    assert record["x" * 300 + "_name"] == "ada"


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_names_kept_in_memory_stay_bounded(
    backend: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Field names that never repeat keep at most the limit in memory."""
    import grelmicro.log._shared as shared  # noqa: PLC0415

    _configure(backend, "json", monkeypatch)
    monkeypatch.setattr(shared, "_known_names", {})
    limit = 2
    monkeypatch.setattr(shared, "_KNOWN_NAMES_LIMIT", limit)
    for index in range(5):
        log_message(backend, "order", **{f"field_{index}": "o-1"})
    assert len(shared._known_names) <= limit
    assert "field_4" in _written(capsys)


KEPT_FIELDS: dict[str, object] = {
    "lock_key": "orders-lock-1",
    "cache_key": "orders-cache-1",
    "token_type": "orders-bearer-1",
    "auth_method": "orders-basic-1",
    "prompt_tokens": 1201,
    "completion_tokens": 3.5,
    "total_tokens": 1204,
    "tokens": 77,
}
"""Names a lock, cache, OAuth or LLM line uses that hold no credential."""


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("log_format", FORMATS)
@pytest.mark.parametrize("key", list(KEPT_FIELDS))
def test_a_field_that_holds_no_credential_keeps_its_value(
    backend: str,
    log_format: str,
    key: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock or cache key, a token type, an auth method and a token count show."""
    _configure(backend, log_format, monkeypatch)
    log_message(backend, "order", **{key: KEPT_FIELDS[key]})
    line = _written(capsys)
    assert str(KEPT_FIELDS[key]) in line
    assert "***" not in line


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("log_format", FORMATS)
@pytest.mark.parametrize(
    "key",
    [
        "key",
        "idempotency_key",
        "api_lock_key",
        "prompt_tokens",
        "tokens",
        "Lock_Key",
        "token_types",
    ],
)
def test_a_name_close_to_a_kept_one_is_still_masked(
    backend: str,
    log_format: str,
    key: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`key`, `idempotency_key`, a longer name and text under `tokens` are masked."""
    _configure(backend, log_format, monkeypatch)
    log_message(backend, "order", **{key: SAMPLE})
    line = _written(capsys)
    assert SAMPLE not in line
    assert "***" in line


COUNT = 918273645
"""A number no timestamp or other field of the line holds."""


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("log_format", FORMATS)
@pytest.mark.parametrize(
    "key",
    ["prompt_tokens", "promptTokens", "completion_tokens", "input_tokens"],
)
def test_a_count_of_tokens_keeps_its_value(
    backend: str,
    log_format: str,
    key: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A number under a name such as `prompt_tokens` counts tokens."""
    _configure(backend, log_format, monkeypatch)
    log_message(backend, "usage", **{key: COUNT})
    line = _written(capsys)
    assert str(COUNT) in line
    assert "***" not in line


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("log_format", FORMATS)
@pytest.mark.parametrize(
    "key",
    [
        "secret_tokens",
        "password_tokens",
        "api_key_tokens",
        "session_tokens",
        "authTokens",
        "webhook_tokens",
    ],
)
def test_a_number_under_tokens_after_a_credential_word_is_masked(
    backend: str,
    log_format: str,
    key: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`secret_tokens` names secret tokens, not a count of tokens."""
    _configure(backend, log_format, monkeypatch)
    log_message(backend, "usage", **{key: COUNT})
    line = _written(capsys)
    assert str(COUNT) not in line
    assert "***" in line
