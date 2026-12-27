"""The integration tier runs Ryuk privileged unless told otherwise."""

from __future__ import annotations

import os

import pytest
from testcontainers.core.config import testcontainers_config


def test_ryuk_runs_privileged_by_default() -> None:
    """Ryuk can reach the rootless Podman socket on an SELinux host.

    Unprivileged, it dies a second after it starts there, and every
    container start that waits for it is refused.
    """
    if os.environ.get("TESTCONTAINERS_RYUK_PRIVILEGED", "true") != "true":
        pytest.skip("TESTCONTAINERS_RYUK_PRIVILEGED is set otherwise")
    assert testcontainers_config.ryuk_privileged is True
