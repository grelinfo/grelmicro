"""The timeout of a worker's last test leaves out the session teardown."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

SLOW_TEARDOWN = """
import time

import pytest


@pytest.fixture(scope="session")
def slow_to_stop():
    yield
    time.sleep(1.5)


@pytest.mark.timeout(1)
def test_quick(slow_to_stop):
    pass
"""


def _run(tmp_path: Path, *plugins: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "test_slow_teardown.py").write_text(
        textwrap.dedent(SLOW_TEARDOWN)
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    args = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
    for plugin in plugins:
        args += ["-p", plugin]
    return subprocess.run(  # noqa: S603
        [*args, str(tmp_path)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.timeout(60)
def test_a_slow_session_teardown_fails_the_last_test_without_the_plugin(
    tmp_path: Path,
) -> None:
    """The run itself proves the teardown reaches past the 1 s timeout."""
    result = _run(tmp_path)
    assert "Timeout (>1.0s)" in result.stdout


@pytest.mark.timeout(60)
def test_a_slow_session_teardown_leaves_the_last_test_passing(
    tmp_path: Path,
) -> None:
    """The plugin stops the timer before the 1.5 s session teardown."""
    result = _run(tmp_path, "tests._timeouts")
    assert result.returncode == 0, result.stdout
