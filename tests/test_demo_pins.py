"""The demo installs every package it shares with grelmicro at grelmicro's floor or above.

The demo image and project name their own versions. One below the floor an
extra declares makes the demo app refuse to start, which only the nightly
demo smoke would show.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

_ROOT = Path(__file__).parent.parent
"""The repository root."""

_DEMO = _ROOT / "examples" / "fastapi-demo"
"""The FastAPI demo."""

_QUOTED = re.compile(r'"([^"]+)"')
"""A quoted argument on a Dockerfile line."""

_LOWER_BOUNDS = (">=", "==", "~=")
"""The operators whose version is the lowest one a requirement allows."""


def _floors() -> dict[str, Version]:
    """Return grelmicro's floor for each package it requires or offers as an extra."""
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]
    declared = list(project["dependencies"])
    for extra in project["optional-dependencies"].values():
        declared += extra
    floors: dict[str, Version] = {}
    for line in declared:
        requirement = Requirement(line)
        for spec in requirement.specifier:
            if spec.operator == ">=":
                name = canonicalize_name(requirement.name)
                floors[name] = max(
                    floors.get(name, Version(spec.version)),
                    Version(spec.version),
                )
    return floors


def _dockerfile_pins() -> list[Requirement]:
    """Return the requirements the demo image installs by name."""
    text = (_DEMO / "Dockerfile").read_text()
    return [
        Requirement(argument)
        for argument in _QUOTED.findall(text)
        if re.match(r"[A-Za-z]", argument) and re.search(r"[=<>~]", argument)
    ]


def _project_pins() -> list[Requirement]:
    """Return the requirements the demo project declares."""
    project = tomllib.loads((_DEMO / "pyproject.toml").read_text())["project"]
    return [Requirement(line) for line in project["dependencies"]]


def _lowest(requirement: Requirement) -> Version | None:
    """Return the lowest version `requirement` allows, or None if it names none."""
    bounds = [
        Version(spec.version)
        for spec in requirement.specifier
        if spec.operator in _LOWER_BOUNDS
    ]
    return max(bounds) if bounds else None


@pytest.mark.parametrize(
    ("source", "pins"),
    [
        ("examples/fastapi-demo/Dockerfile", _dockerfile_pins()),
        ("examples/fastapi-demo/pyproject.toml", _project_pins()),
    ],
)
def test_demo_pins_meet_grelmicro_floors(
    source: str, pins: list[Requirement]
) -> None:
    """Each package the demo shares with grelmicro allows nothing below the floor."""
    floors = _floors()
    shared = {canonicalize_name(pin.name) for pin in pins} & floors.keys()
    below = [
        f"{source}: {pin} allows {lowest}, below grelmicro's {name}>={floors[name]}"
        for name, pin in ((canonicalize_name(p.name), p) for p in pins)
        if name in floors
        and (lowest := _lowest(pin)) is not None
        and lowest < floors[name]
    ]

    assert "fastapi" in shared
    assert below == []
