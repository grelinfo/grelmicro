"""Every Postgres function that takes an advisory lock reads the time after it.

A call that queues for the lock runs later than its transaction started.
`NOW()` and a time read in `DECLARE` keep that start, so the call would
judge expiry and set leases from a stale time.

A function an earlier release installs keeps its body, so a replica of
that release never replaces it with another. Such a body may read the
time first when every function that calls it takes the lock before the
call, as the circuit breaker's `_v3` functions do for their `_v2` ones.
"""

import re
from pathlib import Path

import pytest

import grelmicro

_PACKAGE = Path(grelmicro.__file__).parent

_FUNCTION = re.compile(
    r"CREATE OR REPLACE FUNCTION\s+(?P<name>[^\s(]+)(?P<body>.*?)"
    r"\$\$\s*LANGUAGE\s+plpgsql",
    re.DOTALL | re.IGNORECASE,
)
_TIME_READ = re.compile(
    r"\bnow\(\)|\bclock_timestamp\(\)|\bcurrent_timestamp\b"
    r"|\btransaction_timestamp\(\)|\bstatement_timestamp\(\)"
    r"|\blocaltimestamp\b|\{now_us\}",
    re.IGNORECASE,
)
_LOCK = "pg_advisory_xact_lock"


def _locking_functions() -> list[tuple[str, str, str]]:
    """Return each function that takes an advisory lock, its name and body."""
    found = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for match in _FUNCTION.finditer(source):
            body = match["body"]
            if _LOCK in body:
                where = f"{path.relative_to(_PACKAGE)}:{match['name']}"
                found.append((where, match["name"], body))
    return found


_FUNCTIONS = _locking_functions()


def _called_only_under_its_lock(name: str) -> bool:
    """Return whether locking functions call `name`, each after its lock."""
    calls = [body for _, _, body in _FUNCTIONS if f"{name}(" in body]
    return bool(calls) and all(
        body.index(_LOCK) < body.index(f"{name}(") for body in calls
    )


def test_the_scan_finds_the_locking_functions() -> None:
    """The scan reads the functions, so an empty one cannot pass silently."""
    assert len(_FUNCTIONS) >= 10  # noqa: PLR2004


@pytest.mark.parametrize(
    ("name", "body"),
    [(name, body) for _, name, body in _FUNCTIONS],
    ids=[where for where, _, _ in _FUNCTIONS],
)
def test_function_reads_the_time_after_its_advisory_lock(
    name: str, body: str
) -> None:
    """No time is read before the lock, and none with `NOW()` at all."""
    before = body[: body.index(_LOCK)]
    if not _called_only_under_its_lock(name):
        assert _TIME_READ.findall(before) == []
    assert re.findall(r"\bnow\(\)", body, re.IGNORECASE) == []


def test_a_kept_body_counts_only_when_its_callers_lock_first() -> None:
    """The exemption needs a caller, and every caller to lock first."""
    assert not _called_only_under_its_lock("{table_name}_no_such_function")
    assert not _called_only_under_its_lock("{table_name}_acquire_read_v3")
