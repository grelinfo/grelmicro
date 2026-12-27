"""A worker's last test is timed apart from the session teardown.

Each case runs a small suite in a child pytest, on one worker and on three,
so every worker has a last test.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

pytestmark = [pytest.mark.slow, pytest.mark.timeout(120)]

CASES = 3
"""Tests in the child suite, one per worker at three workers."""

HUNG_RUN_LIMIT = 50
"""Seconds a child run with a 60 s hung teardown must end within."""

WORKERS = pytest.mark.parametrize("workers", ["1", "3"])

SUITE = """
import time

import pytest


@pytest.fixture(scope="session")
def session_fixture():
    yield
    time.sleep({session_stop})


@pytest.fixture
def own_fixture():
    yield
    time.sleep({own_stop})


@pytest.mark.parametrize("case", range({cases}))
@pytest.mark.timeout(1)
def test_quick(case, session_fixture, own_fixture):
    pass
"""


def _run(
    tmp_path: Path,
    workers: str,
    *,
    session_stop: float = 0,
    own_stop: float = 0,
    plugin: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run the suite in a child pytest with the global timeout at 3 s."""
    suite = SUITE.format(
        cases=CASES, session_stop=session_stop, own_stop=own_stop
    )
    (tmp_path / "test_suite.py").write_text(textwrap.dedent(suite))
    args = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
    args += ["-n", workers, "-o", "timeout=3"]
    if plugin:
        args += ["-p", "tests._timeouts"]
    return subprocess.run(  # noqa: S603
        [*args, str(tmp_path)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )


@WORKERS
def test_without_the_plugin_a_slow_session_teardown_fails_the_last_test(
    tmp_path: Path, workers: str
) -> None:
    """A 1.5 s session teardown counts against the last test's 1 s."""
    result = _run(tmp_path, workers, session_stop=1.5, plugin=False)
    assert "Timeout (>1.0s)" in result.stdout, result.stdout


@WORKERS
def test_a_slow_session_teardown_leaves_the_last_test_passing(
    tmp_path: Path, workers: str
) -> None:
    """The 1.5 s session teardown runs under the 3 s session budget."""
    result = _run(tmp_path, workers, session_stop=1.5)
    assert result.returncode == 0, result.stdout


@WORKERS
def test_a_hang_in_the_last_tests_own_teardown_still_times_out(
    tmp_path: Path, workers: str
) -> None:
    """The last test's own fixture still ends under the test's 1 s."""
    result = _run(tmp_path, workers, own_stop=4)
    assert f"{CASES} errors" in result.stdout, result.stdout
    assert result.stdout.count("Timeout (>1.0s)") >= CASES, result.stdout


@WORKERS
def test_a_hung_session_teardown_still_ends(
    tmp_path: Path, workers: str
) -> None:
    """A session teardown that never ends fails at the 3 s session budget."""
    start = time.monotonic()
    result = _run(tmp_path, workers, session_stop=60)
    assert "Timeout (>3.0s)" in result.stdout, result.stdout
    assert result.returncode != 0
    assert time.monotonic() - start < HUNG_RUN_LIMIT
