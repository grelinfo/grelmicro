"""Packages with lazy re-exports resolve every public name on first access."""

from __future__ import annotations

import importlib
import pkgutil
import warnings
from types import FunctionType, ModuleType

import pytest

from tests._warnings import without_resource_warnings

_LAZY_PACKAGES = [
    "grelmicro",
    "grelmicro.cache",
    "grelmicro.clock",
    "grelmicro.config",
    "grelmicro.coordination",
    "grelmicro.health",
    "grelmicro.http",
    "grelmicro.idempotency",
    "grelmicro.metrics",
    "grelmicro.outbox",
    "grelmicro.providers",
    "grelmicro.resilience",
    "grelmicro.resilience.shield",
    "grelmicro.security",
    "grelmicro.task",
    "grelmicro.trace",
]
"""The packages whose `__init__` loads each public name on first access."""

_EAGER: dict[str, dict[str, str]] = {
    "grelmicro.cache": {
        "CachedFunction": "grelmicro.cache.cached",
        "CachedStream": "grelmicro.cache.cached",
        "cached": "grelmicro.cache.cached",
    },
    "grelmicro.resilience": {
        "fallback": "grelmicro.resilience.fallback",
        "falling_back": "grelmicro.resilience.fallback",
        "retry": "grelmicro.resilience.retry",
        "retrying": "grelmicro.resilience.retry",
        "shield": "grelmicro.resilience.shield",
    },
}
"""The public names a package binds at import, and their submodule, by package.

Each of these packages has a public name that is also a submodule name.
"""


def _package(name: str) -> ModuleType:
    return importlib.import_module(name)


def _current(package: ModuleType) -> set[str]:
    """Return the names in `__all__` that are not renamed and warned."""
    return set(package.__all__) - set(getattr(package, "_RENAMED", ()))


def _submodules(package: ModuleType) -> set[str]:
    return {info.name for info in pkgutil.iter_modules(package.__path__)}


@pytest.mark.parametrize("name", _LAZY_PACKAGES)
def test_every_public_name_resolves_to_its_submodule_object(name: str) -> None:
    """Each current name in `__all__` is the object its submodule defines.

    A renamed name resolves to its new name, and its own tests check it.
    """
    # Arrange
    package = _package(name)
    sources = {**package._LAZY, **_EAGER.get(name, {})}

    # Act
    resolved = {attr: getattr(package, attr) for attr in _current(package)}

    # Assert
    for attr, value in resolved.items():
        source = importlib.import_module(sources[attr])
        assert value is getattr(source, attr)


@pytest.mark.parametrize("name", _LAZY_PACKAGES)
def test_lazy_table_covers_exactly_the_public_names(name: str) -> None:
    """The table lists every name in `__all__` the package does not bind at import."""
    # Arrange
    package = _package(name)
    eager = set(_EAGER.get(name, {}))

    # Act
    table = set(package._LAZY)

    # Assert
    assert table == _current(package) - eager
    assert eager <= set(package.__all__)


@pytest.mark.parametrize(
    ("name", "attr"),
    [(name, attr) for name, names in _EAGER.items() for attr in names],
)
def test_name_shared_with_a_submodule_stays_the_function(
    name: str, attr: str
) -> None:
    """A public name that is also a submodule name never resolves to the module."""
    # Arrange
    package = _package(name)
    for submodule in _submodules(package):
        importlib.import_module(f"{name}.{submodule}")

    # Act
    value = getattr(package, attr)

    # Assert
    assert not isinstance(value, ModuleType)
    assert value is getattr(importlib.import_module(_EAGER[name][attr]), attr)


@pytest.mark.parametrize("name", _LAZY_PACKAGES)
def test_dir_lists_the_public_names(name: str) -> None:
    """`dir()` shows `__all__`, the loaded submodules and private names only.

    A renamed name stays in `__all__` for a star import, out of `dir()`.
    """
    # Arrange
    package = _package(name)
    listed = _current(package)

    # Act
    public = {attr for attr in dir(package) if not attr.startswith("_")}

    # Assert
    assert public - _submodules(package) == listed - _submodules(package)
    assert listed <= public


@pytest.mark.parametrize("name", _LAZY_PACKAGES)
def test_star_import_binds_every_public_name(name: str) -> None:
    """`from package import *` binds each name in `__all__`.

    It warns once for each renamed name, and for no other.
    """
    # Arrange
    namespace: dict[str, object] = {}
    package = _package(name)
    renamed = set(package.__all__) - _current(package)

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        exec(f"from {name} import *", namespace)  # noqa: S102

    # Assert
    assert sorted(
        str(w.message).split("`")[1] for w in without_resource_warnings(caught)
    ) == sorted(renamed)
    for attr in _current(package):
        assert namespace[attr] is getattr(package, attr)
    assert renamed <= set(namespace)


@pytest.mark.parametrize("name", _LAZY_PACKAGES)
def test_unknown_name_raises_attribute_error(name: str) -> None:
    """A name outside `__all__` raises `AttributeError` naming the package."""
    # Arrange
    package = _package(name)

    # Act / Assert
    with pytest.raises(AttributeError, match=f"module '{name}' has no attr"):
        package.missing_name  # noqa: B018


@pytest.mark.parametrize("name", _LAZY_PACKAGES)
def test_resolved_name_is_cached_on_the_package(name: str) -> None:
    """The first access stores the name in the package namespace."""
    # Arrange
    package = _package(name)
    attr = next(iter(package._LAZY))
    vars(package).pop(attr, None)

    # Act
    value = getattr(package, attr)

    # Assert
    assert vars(package)[attr] is value


_LAZY_MODULES: dict[str, frozenset[str]] = {
    "grelmicro.integrations.fastapi": frozenset(
        {
            "CheckResultResponse",
            "HealthzResponse",
            "health_router",
            "install",
            "install_error_responses",
            "install_middleware",
            "install_route_gate",
            "route_declarations",
        }
    ),
    "grelmicro.integrations.litestar": frozenset(
        {
            "install",
            "install_error_responses",
            "install_middleware",
            "install_route_gate",
            "is_bound",
            "route_declarations",
        }
    ),
    "grelmicro.integrations.starlette": frozenset(
        {
            "install",
            "install_error_responses",
            "install_middleware",
            "install_route_gate",
            "is_bound",
            "route_declarations",
        }
    ),
}
"""The modules that load some public names on first access, with the public names they define."""


@pytest.mark.parametrize("name", sorted(_LAZY_MODULES))
def test_module_table_and_own_names_cover_the_public_names(name: str) -> None:
    """The lazy table and the names a module defines itself make up `__all__`."""
    # Arrange
    module = _package(name)
    own = _LAZY_MODULES[name]

    # Act
    table = set(module._LAZY)

    # Assert
    assert table | own == set(module.__all__)
    assert not table & own
    for attr in own:
        assert vars(module)[attr].__module__ == name


@pytest.mark.parametrize("name", sorted(_LAZY_MODULES))
def test_module_lazy_names_resolve_and_are_cached(name: str) -> None:
    """Each lazy name is its submodule's object, stored on the module once read."""
    # Arrange
    module = _package(name)
    for attr in module._LAZY:
        vars(module).pop(attr, None)

    # Act
    resolved = {attr: getattr(module, attr) for attr in module._LAZY}

    # Assert
    for attr, value in resolved.items():
        source = importlib.import_module(module._LAZY[attr])
        assert value is getattr(source, attr)
        assert vars(module)[attr] is value


@pytest.mark.parametrize("name", sorted(_LAZY_MODULES))
def test_module_dir_lists_the_public_names(name: str) -> None:
    """`dir()` shows every name in `__all__`, loaded or not."""
    # Arrange
    module = _package(name)
    for attr in module._LAZY:
        vars(module).pop(attr, None)

    # Act
    listed = set(dir(module))

    # Assert
    assert set(module.__all__) <= listed


@pytest.mark.parametrize("name", sorted(_LAZY_MODULES))
def test_module_star_import_binds_every_public_name(name: str) -> None:
    """`from module import *` binds each name in `__all__`."""
    # Arrange
    namespace: dict[str, object] = {}

    # Act
    exec(f"from {name} import *", namespace)  # noqa: S102

    # Assert
    module = _package(name)
    assert set(module.__all__) <= set(namespace)
    for attr in module.__all__:
        assert namespace[attr] is getattr(module, attr)


@pytest.mark.parametrize("name", sorted(_LAZY_MODULES))
def test_module_unknown_name_raises_attribute_error(name: str) -> None:
    """A name the module neither defines nor loads raises `AttributeError` naming it."""
    # Arrange
    module = _package(name)

    # Act / Assert
    with pytest.raises(AttributeError, match=f"module '{name}' has no attr"):
        module.missing_name  # noqa: B018


_SHARED_HOMES: dict[str, str] = {
    "grelmicro.integrations._starlette_errors": (
        "grelmicro.integrations.starlette"
    ),
}
"""The public module of a private one that several modules load from."""


@pytest.mark.parametrize("name", sorted(_LAZY_MODULES))
def test_module_lazy_names_report_a_public_module(name: str) -> None:
    """Each lazy function or class names the public module it is served from."""
    # Arrange
    module = _package(name)

    # Act
    reported = {
        attr: (source, value.__module__)
        for attr, source in module._LAZY.items()
        if isinstance(value := getattr(module, attr), (type, FunctionType))
    }

    # Assert
    assert reported
    for attr, (source, home) in reported.items():
        private = any(part.startswith("_") for part in source.split("."))
        expected = _SHARED_HOMES.get(source, name) if private else source
        assert home == expected, attr
