"""Run mutmut from the project root so the mutants/ copy is imported.

String-literal mutations are off through ``disable_mutation_types`` in
[tool.mutmut]: in this codebase those are almost all log and exception
message text, and the project deliberately avoids asserting exact messages.

Usage (via `just mutation`): uv run python tools/run_mutmut.py run
"""

import sys
from pathlib import Path

from mutmut.__main__ import cli

# Match `python -m mutmut`: put the project root first so the mutants/ copy
# shadows the editable install during the test runs.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if __name__ == "__main__":
    cli()
