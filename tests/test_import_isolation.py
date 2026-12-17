"""Importing a grelmicro package loads no optional dependency.

Each package is imported in a fresh interpreter, so a module another test
already loaded cannot hide one the import pulls in.
"""

from __future__ import annotations

import importlib
import importlib.abc
import json
import os
import pkgutil
import subprocess
import sys

import pytest

import grelmicro

_OPTIONAL = frozenset(
    {
        "aiosqlite",
        "asyncpg",
        "cryptography",
        "fastapi",
        "faststream",
        "httpx",
        "litestar",
        "lightkube",
        "loguru",
        "opentelemetry",
        "orjson",
        "redis",
        "sqlalchemy",
        "starlette",
        "structlog",
        "valkey",
        "yaml",
    }
)
"""Top-level modules of the optional dependencies a module could load."""

_PUBLIC_MODULES = sorted(
    f"grelmicro.{info.name}"
    for info in pkgutil.iter_modules(grelmicro.__path__)
    if not info.name.startswith("_")
    and info.name not in {"integrations", "providers"}
)
"""The public modules, without the framework and vendor entry points."""

_EVERYWHERE: frozenset[str] = frozenset()
"""Optional dependencies every module loads at import when they are installed."""

_USES = {"grelmicro.log": frozenset({"opentelemetry"})}
"""Optional dependencies one module loads at import when they are installed.

`grelmicro.log` loads OpenTelemetry to add the trace and span ids to each record.
"""

_DEFAULT_HEALTH_TIMEOUT = 5.0
_ENV_HEALTH_TIMEOUT = 3.0


def _run(code: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        check=True,
        text=True,
        env=env,
    )
    return result.stdout


def _loaded_after_import(module: str) -> set[str]:
    code = (
        "import json, sys\n"
        f"import {module}\n"
        "print(json.dumps(sorted({name.split('.')[0] for name in sys.modules})))"
    )
    return set(json.loads(_run(code)))


def _without_env_load() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GREL_")
    }


_BUILD_HEALTH_CHECKS = (
    "import json, sys\n"
    "from grelmicro.health import HealthChecks\n"
    "timeout = HealthChecks().config.timeout\n"
    "print(json.dumps([timeout, 'pydantic_settings' in sys.modules]))"
)
"""Build a component that resolves its config, and report what it read."""


def test_grelmicro_import_does_not_load_pydantic_settings() -> None:
    """`import grelmicro` leaves pydantic-settings unloaded."""
    # Act
    loaded = _loaded_after_import("grelmicro")

    # Assert
    assert "pydantic_settings" not in loaded


def test_config_with_env_load_off_does_not_load_pydantic_settings() -> None:
    """A component built with environment reads off never loads pydantic-settings."""
    # Arrange
    env = _without_env_load()
    env["GREL_ENV_LOAD"] = "0"
    env["GREL_HEALTH_TIMEOUT"] = "3"

    # Act
    timeout, loaded = json.loads(_run(_BUILD_HEALTH_CHECKS, env))

    # Assert
    assert timeout == _DEFAULT_HEALTH_TIMEOUT
    assert loaded is False


@pytest.mark.parametrize("flag", [None, "1"])
def test_config_with_env_load_reads_the_environment(flag: str | None) -> None:
    """With `GREL_ENV_LOAD` unset or `1`, pydantic-settings loads and reads the variable."""
    # Arrange
    env = _without_env_load()
    if flag is not None:
        env["GREL_ENV_LOAD"] = flag
    env["GREL_HEALTH_TIMEOUT"] = "3"

    # Act
    timeout, loaded = json.loads(_run(_BUILD_HEALTH_CHECKS, env))

    # Assert
    assert timeout == _ENV_HEALTH_TIMEOUT
    assert loaded is True


@pytest.mark.parametrize(
    "submodule", ["config", "errors", "health", "providers", "types"]
)
def test_grelmicro_import_still_reaches_the_submodules_it_loaded(
    submodule: str,
) -> None:
    """`import grelmicro` alone still reaches the submodules 0.44.1 loaded eagerly."""
    # Arrange
    code = f"import grelmicro\nprint(grelmicro.{submodule}.__name__)"

    # Act
    name = _run(code).strip()

    # Assert
    assert name == f"grelmicro.{submodule}"


@pytest.mark.parametrize(
    "submodule", ["config", "errors", "health", "providers", "types"]
)
def test_grelmicro_resolves_a_submodule_not_bound_on_the_package(
    submodule: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`grelmicro.<submodule>` resolves through the package when unbound."""
    # Arrange
    expected = importlib.import_module(f"grelmicro.{submodule}")
    monkeypatch.delattr(grelmicro, submodule)

    # Act
    resolved = getattr(grelmicro, submodule)

    # Assert
    assert resolved is expected


def test_grelmicro_app_import_loads_only_the_health_endpoint_marker() -> None:
    """`Grelmicro` loads no metrics or trace module, and of health only `_served`."""
    # Arrange
    code = (
        "import json, sys\n"
        "from grelmicro import Grelmicro\n"
        "print(json.dumps(sorted(name for name in sys.modules"
        " if name.split('.')[:2] in (['grelmicro', 'health'],"
        " ['grelmicro', 'metrics'], ['grelmicro', 'trace']))))"
    )

    # Act
    loaded = set(json.loads(_run(code)))

    # Assert
    assert loaded == {"grelmicro.health", "grelmicro.health._served"}


@pytest.mark.parametrize("module", _PUBLIC_MODULES)
def test_package_import_loads_no_optional_dependency(module: str) -> None:
    """Importing a public module loads no framework, vendor SDK or OpenTelemetry."""
    # Act
    loaded = _loaded_after_import(module)

    # Assert
    assert loaded & _OPTIONAL <= _EVERYWHERE | _USES.get(module, frozenset())


def test_log_import_loads_no_resilience_module() -> None:
    """`import grelmicro.log` loads no `grelmicro.resilience` module."""
    # Arrange
    code = (
        "import json, sys\n"
        "import grelmicro.log\n"
        "print(json.dumps(sorted(name for name in sys.modules"
        " if name.split('.')[:2] == ['grelmicro', 'resilience'])))"
    )

    # Act
    loaded = json.loads(_run(code))

    # Assert
    assert loaded == []


def test_plain_context_manager_in_uses_loads_no_backend_kind() -> None:
    """A plain async context manager in `uses=[...]` loads no backend Protocol."""
    # Arrange
    code = (
        "import contextlib, json, sys\n"
        "from grelmicro import Grelmicro\n"
        "@contextlib.asynccontextmanager\n"
        "async def plain():\n"
        "    yield\n"
        "Grelmicro(uses=[plain()])\n"
        "print(json.dumps(sorted(name for name in sys.modules"
        " if name.split('.')[:2] in (['grelmicro', 'cache'],"
        " ['grelmicro', 'coordination'], ['grelmicro', 'outbox'],"
        " ['grelmicro', 'resilience']))))"
    )

    # Act
    loaded = json.loads(_run(code))

    # Assert
    assert loaded == []


_WITHOUT_ASYNCPG = (
    "import importlib.abc, sys\n"
    "class Block(importlib.abc.MetaPathFinder):\n"
    "    def find_spec(self, name, path, target=None):\n"
    "        if name.split('.')[0] == 'asyncpg':\n"
    "            raise ImportError('asyncpg is not installed')\n"
    "sys.meta_path.insert(0, Block())\n"
)
"""Make every later `import asyncpg` fail, as without the postgres extra."""


@pytest.mark.parametrize(
    "module",
    [
        "grelmicro.integrations.fastapi",
        "grelmicro.integrations.litestar",
        "grelmicro.integrations.starlette",
    ],
)
def test_star_import_works_without_asyncpg(module: str) -> None:
    """`from <integration> import *` loads every public name without asyncpg."""
    # Arrange
    code = (
        f"{_WITHOUT_ASYNCPG}"
        "import json\n"
        "names = {}\n"
        f"exec('from {module} import *', names)\n"
        "print(json.dumps(['asyncpg' in sys.modules, len(names) > 1]))"
    )

    # Act
    loaded, imported = json.loads(_run(code))

    # Assert
    assert not loaded
    assert imported


@pytest.mark.parametrize(
    ("module", "name"),
    [
        (
            "grelmicro.integrations._fastapi_transaction",
            "TransactionConnection",
        ),
        (
            "grelmicro.integrations._litestar_transaction",
            "transaction_connection",
        ),
        (
            "grelmicro.integrations._starlette_transaction",
            "transaction_connection",
        ),
    ],
)
def test_transaction_accessor_loads_without_asyncpg(
    module: str, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each transaction accessor module loads, and hands out its name, without asyncpg.

    The module is reloaded in this process so coverage sees its fallback,
    and the loaded module and its package attribute are put back after the
    test, so no later test sees the copy built without asyncpg.
    """
    # Arrange
    original = importlib.import_module(module)
    package, _, child = module.rpartition(".")
    monkeypatch.setattr(sys.modules[package], child, original)
    monkeypatch.delitem(sys.modules, module)
    for loaded in [m for m in sys.modules if m.split(".")[0] == "asyncpg"]:
        monkeypatch.delitem(sys.modules, loaded)
    monkeypatch.setattr(sys, "meta_path", [_BlockAsyncpg(), *sys.meta_path])

    # Act
    loaded_module = importlib.import_module(module)

    # Assert
    assert loaded_module is not original
    assert getattr(loaded_module, name) is not None
    assert "asyncpg" not in sys.modules


class _BlockAsyncpg(importlib.abc.MetaPathFinder):
    """Refuse every import of asyncpg, as without the postgres extra."""

    def find_spec(
        self,
        fullname: str,
        path: object,  # noqa: ARG002
        target: object = None,  # noqa: ARG002
    ) -> None:
        if fullname.split(".", maxsplit=1)[0] == "asyncpg":
            msg = "asyncpg is not installed"
            raise ImportError(msg)


def test_a_report_works_without_an_optional_dependency() -> None:
    """Both reports answer without asyncpg, with just a lock built."""
    # Arrange
    code = (
        f"{_WITHOUT_ASYNCPG}"
        "import json\n"
        "from grelmicro import Grelmicro\n"
        "from grelmicro.coordination import Lock\n"
        "from grelmicro.coordination.memory import MemoryLockAdapter\n"
        "lock = Lock('report', backend=MemoryLockAdapter(), lease_duration=30)\n"
        "micro = Grelmicro()\n"
        "fields = micro.describe_config().of(lock)\n"
        "micro.describe()\n"
        "print(json.dumps([\n"
        "    'asyncpg' in sys.modules, fields['lease_duration'].source,\n"
        "    fields['lease_duration'].sensitive,\n"
        "]))"
    )

    # Act
    loaded, source, sensitive = json.loads(_run(code))

    # Assert
    assert not loaded
    assert source == "keyword"
    assert not sensitive
