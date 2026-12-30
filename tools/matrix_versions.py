"""Print the Python versions the release matrix runs, one per line.

The list lives in `.github/workflows/reusable-tests.yml`, so reading it here
keeps `just test-matrix` from drifting away from what CI actually runs. A
local preflight that tests a different set of interpreters than the release
is worse than none, because it reports confidence it has not earned.

Fails loudly rather than falling back to a guess.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

WORKFLOW = (
    Path(__file__).resolve().parent.parent
    / ".github"
    / "workflows"
    / "reusable-tests.yml"
)

JOB = "test"
"""The job whose matrix lists every Python the release supports."""

# A job starts at two spaces of indent under `jobs:`. Its matrix line reads
# either `python: ["3.14", "3.15"]` or, when a pull request runs fewer,
# `python: ${{ fromJSON(inputs.full && '[...]' || '[...]') }}`, whose first
# array is the full matrix.
JOB_START = re.compile(r"^  (\S[^:]*):\s*$", re.MULTILINE)
MATRIX = re.compile(
    r"^\s*python:\s*(?:\$\{\{\s*fromJSON\(.*?'(\[[^']*\])'|(\[[^\]]*\]))",
    re.MULTILINE,
)


def _job_text(text: str, job: str) -> str:
    """Return the lines of `job`, up to the next job."""
    starts = [(m.group(1), m.start()) for m in JOB_START.finditer(text)]
    for index, (name, start) in enumerate(starts):
        if name == job:
            end = starts[index + 1][1] if index + 1 < len(starts) else len(text)
            return text[start:end]
    msg = f"no {job!r} job found in {WORKFLOW}"
    raise SystemExit(msg)


def versions(text: str | None = None) -> list[str]:
    """Return the full-matrix Python versions of the workflow's test job."""
    if text is None:
        text = WORKFLOW.read_text(encoding="utf-8")
    match = MATRIX.search(_job_text(text, JOB))
    if match is None:
        msg = f"no python matrix line found in the {JOB!r} job of {WORKFLOW}"
        raise SystemExit(msg)
    found = json.loads(match.group(1) or match.group(2))
    if not found:
        msg = f"the python matrix in {WORKFLOW} is empty"
        raise SystemExit(msg)
    return [str(version) for version in found]


def main() -> int:
    """Print one version per line."""
    for version in versions():
        print(version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
