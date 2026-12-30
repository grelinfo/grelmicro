"""`just test-matrix` reads the Pythons the release matrix runs from the workflow."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from tools import matrix_versions

_ROOT = Path(__file__).parent.parent
"""The repository root."""


def _supported() -> list[str]:
    """Return the Python versions the package classifiers name."""
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]
    found = (
        re.fullmatch(r"Programming Language :: Python :: (3\.\d+)", each)
        for each in project["classifiers"]
    )
    return [each.group(1) for each in found if each]


def test_reads_the_pythons_of_the_real_workflow() -> None:
    """The real test job lists every Python the package says it supports."""
    assert matrix_versions.versions() == _supported()


def _workflow(*jobs: str) -> str:
    return "jobs:\n" + "".join(jobs)


_OTHER_FIRST = """  integration:
    strategy:
      matrix:
        python: ${{ fromJSON(inputs.full && '["3.14", "3.15"]' || '["3.14"]') }}
"""

_TEST_PLAIN = """  test:
    strategy:
      matrix:
        python: ["3.13", "3.14"]
"""

_TEST_FROM_JSON = """  test:
    strategy:
      matrix:
        python: ${{ fromJSON(inputs.full && '["3.14", "3.15"]' || '["3.14"]') }}
"""


def test_reads_the_test_job_even_when_another_job_comes_first() -> None:
    """Another job's matrix line, met first, is not the release matrix."""
    assert matrix_versions.versions(_workflow(_OTHER_FIRST, _TEST_PLAIN)) == [
        "3.13",
        "3.14",
    ]


def test_reads_the_full_list_of_a_reduced_pull_request_matrix() -> None:
    """With a shorter pull request list, the full list comes first."""
    assert matrix_versions.versions(_workflow(_TEST_FROM_JSON)) == [
        "3.14",
        "3.15",
    ]


def test_refuses_a_workflow_without_a_test_job() -> None:
    """No guess when the job is missing."""
    with pytest.raises(SystemExit, match="no 'test' job"):
        matrix_versions.versions(_workflow(_OTHER_FIRST))


def test_refuses_a_test_job_without_a_python_matrix() -> None:
    """No guess when the job has no python line."""
    with pytest.raises(SystemExit, match="no python matrix line"):
        matrix_versions.versions(
            _workflow("  test:\n    runs-on: ubuntu-latest\n")
        )
