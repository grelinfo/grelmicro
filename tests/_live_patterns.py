"""Scope the live patterns a config report walks.

`describe_config()` reports every pattern alive in the process, so its
cost grows with what earlier tests left behind. A test that renders a
report many times scopes that set to the objects it checks:

```python
from tests._live_patterns import only_patterns

with only_patterns(item):
    report = micro.describe_config()
```
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest

from grelmicro import _config_report
from grelmicro._config import reconfigurable_instances

if TYPE_CHECKING:
    from collections.abc import Generator


@contextmanager
def only_patterns(*items: object) -> Generator[None]:
    """Make a config report see only `items` among the live patterns.

    An item that is not a live pattern, such as a provider, adds nothing,
    so the report then walks no pattern at all. Providers and registered
    components of the app are reported as usual.
    """
    live = [
        pattern
        for pattern in reconfigurable_instances()
        if any(pattern is item for item in items)
    ]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_config_report, "reconfigurable_instances", lambda: live)
        yield
