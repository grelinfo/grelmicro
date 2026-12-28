"""An outbox table named by the environment, and the 0.47.0 refusal.

The table holds the messages an outbox stages, so it is stored data and its
name belongs in code. An `Outbox` that takes its table from
`GREL_OUTBOX_TABLE`, or the variable of its name, warns once where it is
built. From 0.47.0 it raises `SettingsValidationError`.
"""

import warnings

import pytest

from grelmicro.errors import Grelmicro047Warning
from grelmicro.outbox import Outbox, OutboxConfig
from grelmicro.outbox.memory import MemoryOutboxAdapter
from tests._warnings import first_warning, without_resource_warnings

pytestmark = [pytest.mark.timeout(10)]

BATCH = 7
"""A batch size the environment sets."""


@pytest.mark.parametrize(
    ("name", "variable"),
    [
        pytest.param("default", "GREL_OUTBOX_TABLE", id="default"),
        pytest.param("orders", "GREL_OUTBOX_ORDERS_TABLE", id="named"),
        pytest.param("orders", "GREL_OUTBOX_TABLE", id="kind-wide"),
    ],
)
def test_a_table_from_the_environment_warns_at_the_caller(
    name: str, variable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The variable that named the table is named in the warning."""
    monkeypatch.setenv(variable, "staged")

    with pytest.warns(Grelmicro047Warning) as caught:
        outbox = Outbox(MemoryOutboxAdapter(), name=name, env_load=True)

    assert outbox.config.table == "staged"
    assert len(without_resource_warnings(caught)) == 1
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert f"`Outbox {name!r}` raises `SettingsValidationError`" in message
    assert f"`{variable}` is set" in message
    assert "from 0.47.0" in message
    assert "Pass `table='staged'` in code" in message
    assert first_warning(caught, Grelmicro047Warning).filename == __file__


def test_a_table_in_code_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A table passed in code wins over the variable and warns nothing."""
    monkeypatch.setenv("GREL_OUTBOX_TABLE", "staged")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        outbox = Outbox(MemoryOutboxAdapter(), table="outbox", env_load=True)
        from_config = Outbox.from_config(
            MemoryOutboxAdapter(), OutboxConfig(table="outbox")
        )

    assert outbox.config.table == "outbox"
    assert from_config.config.table == "outbox"


def test_other_settings_from_the_environment_are_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the table is stored data, so other variables warn nothing."""
    monkeypatch.setenv("GREL_OUTBOX_BATCH_SIZE", str(BATCH))

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        outbox = Outbox(MemoryOutboxAdapter(), env_load=True)

    assert outbox.config.batch_size == BATCH
    assert outbox.config.table == "grelmicro_outbox"
