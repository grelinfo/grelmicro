"""The suite refuses a container started by a test outside the integration tier."""

import pytest
from testcontainers.core.container import DockerContainer


def test_refuses_a_container_started_outside_the_integration_tier() -> None:
    """A test not marked `integration` that starts a container fails at once."""
    # Act and Assert
    with pytest.raises(pytest.fail.Exception, match="not marked integration"):
        DockerContainer("postgres").start()
