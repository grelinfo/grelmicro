"""Shared helpers for tests of a pending behavior change, rename or removal.

Each `FutureChange` gets one test that calls it both ways:

```python
from tests._future import assert_future_warning

def test_cron_gate_default_warns() -> None:
    assert_future_warning(
        CRON_GATE,
        default=lambda: Cron("* * * * *"),
        explicit=lambda: Cron("* * * * *", gate=None),
    )
```
"""

import re
import warnings
from collections.abc import Callable, Iterable

import pytest

from grelmicro._deprecation import FutureChange, Moved, Removal, Rename
from grelmicro.errors import GrelmicroFutureWarning
from tests._warnings import recorded_warnings
from tools import changelog

_RELEASE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def assert_future_warning(
    entry: FutureChange | Rename | Removal,
    *,
    default: Callable[[], object],
    explicit: Callable[[], object],
) -> None:
    """Assert `default` warns with the message of `entry` and `explicit` warns nothing.

    `default` leaves the argument at its default, or uses the old name, and
    warns under the category of `entry`. `explicit` passes the argument, or
    uses the new name.
    """
    with pytest.warns(entry.category, match=re.escape(entry.message)):
        default()
    with recorded_warnings() as caught:
        warnings.simplefilter("always")
        explicit()
    leaked = [
        str(warning.message)
        for warning in caught
        if issubclass(warning.category, GrelmicroFutureWarning)
    ]
    assert not leaked, leaked


def _release(version: str) -> tuple[int, int, int]:
    """Return `version` as a comparable `(major, minor, patch)`."""
    match = _RELEASE.match(version)
    assert match, f"{version!r} is not a MAJOR.MINOR.PATCH release"
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def latest_release(text: str) -> str:
    """Return the newest dated version in the changelog `text`.

    `just release` dates the `Unreleased` section before the preflight runs
    the tests, so on a release this is the version about to be tagged.
    """
    for version, (date, _) in changelog.sections(text).items():
        if date is not None:
            return version
    msg = "the changelog has no dated release"
    raise AssertionError(msg)


def stale(
    entries: Iterable[FutureChange | Rename | Removal | Moved], version: str
) -> list[FutureChange | Rename | Removal | Moved]:
    """Return the entries that `version` should already have switched or removed."""
    current = _release(version)
    return [
        entry
        for entry in entries
        if _release(
            entry.switch_in
            if isinstance(entry, FutureChange)
            else entry.removed_in
        )
        <= current
    ]


SET_WORKER = "ignore:`LeaderElection .+ holds its lease as:grelmicro.errors.Grelmicro047Warning"
"""Filter out the 0.46 warning for a `LeaderElection` given a fixed `worker`.

For tests that pin a worker to read it back. The warning itself is tested
in `tests/coordination/test_leaderelection_shared_worker.py`.
"""


NO_ISSUER = (
    "ignore:`JWTVerifier .+ on a published key set with no `issuer=`"
    ":grelmicro.errors.Grelmicro047Warning"
)
"""Filter out the 0.46 warning for a key set verifier that names no issuer.

For tests about something else than the issuer. The warning itself is
tested in `tests/security/test_jwks_unchecked_issuer.py`.
"""


DERIVED_NAME = (
    "ignore:The .+, named after its function, raises"
    ":grelmicro.errors.Grelmicro047Warning"
)
"""Filter out the 0.46 warning for a claim-gated task without `name=`.

For tests that build such tasks for something else than their name. The
warning itself is tested in `tests/task/test_derived_task_name.py`.
"""


POSITIONAL_BACKOFF = (
    "ignore:`Retry` takes `backoff` by keyword only"
    ":grelmicro.errors.Grelmicro047Warning"
)
"""Filter out the 0.46 warning for a `Retry` given `backoff` by position.

For tests that pass it by position on purpose. The warning itself is tested
in `tests/resilience/test_retry_positional_backoff.py`.
"""
