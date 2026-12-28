"""grelmicro's own fixed message text never counts as a repeat of the input."""

from __future__ import annotations

import importlib
import pkgutil
import warnings
from typing import Any

from pydantic import BaseModel, ValidationError

import grelmicro
from grelmicro.errors import settings_error

_REPEATS = "Its message repeats part of the value"
_DURATION_HINT = "must be whole seconds or an ISO 8601 duration"
_DURATION_FIELDS = 18
_PROBES = ("x", "10 seconds", "-1", "nope nope", "1e999", "PT", "a/b")


def _config_classes() -> list[type[BaseModel]]:
    found: dict[str, type[BaseModel]] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for module in pkgutil.walk_packages(grelmicro.__path__, "grelmicro."):
            try:
                loaded = importlib.import_module(module.name)
            except ImportError:
                continue
            for value in vars(loaded).values():
                if (
                    isinstance(value, type)
                    and issubclass(value, BaseModel)
                    and value.__module__.startswith("grelmicro")
                ):
                    found[f"{value.__module__}.{value.__qualname__}"] = value
    return [found[key] for key in sorted(found)]


def _report(model: type[BaseModel], key: str, given: object) -> str | None:
    """Return the settings error line for `key`, or None when it holds no own message."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            model.model_validate({key: given})
    except ValidationError as error:
        own = [
            data
            for data in error.errors(include_url=False)
            if data["loc"][:1] == (key,) and data["type"] == "value_error"
        ]
        if not own:
            return None
        lines = str(settings_error(error, model)).splitlines()
        return next(
            (line for line in lines if line.startswith(f"- {key}")), None
        )
    except Exception:  # noqa: BLE001
        return None
    return None


def _hand_written() -> list[tuple[type[BaseModel], str, str]]:
    """Return every built-in field and the message its own validator writes."""
    found: dict[tuple[str, str], tuple[type[BaseModel], str, str]] = {}
    for model in _config_classes():
        for name, info in model.model_fields.items():
            key = info.alias or name
            for given in _PROBES:
                line = _report(model, key, given)
                if line is not None and _REPEATS not in line:
                    found.setdefault(
                        (model.__qualname__, key), (model, key, line)
                    )
    return list(found.values())


_CASES = _hand_written()


def _duration_fields() -> list[tuple[type[BaseModel], str, str]]:
    return [case for case in _CASES if _DURATION_HINT in case[2]]


def test_every_duration_field_keeps_its_hint_for_words_it_shares() -> None:
    """An input that holds `seconds` still gets the duration hint."""
    fields = _duration_fields()
    lost = [
        f"{model.__qualname__}.{key}"
        for model, key, _ in fields
        if _DURATION_HINT not in (_report(model, key, "10 seconds") or "")
    ]

    assert len(fields) >= _DURATION_FIELDS
    assert lost == []


def _shared_words(line: str) -> str:
    message = line.split(": ", 1)[1].removeprefix("Value error, ")
    return f"10 {message}"


def test_no_built_in_field_withholds_its_own_message() -> None:
    """An input that repeats a field's own message text keeps the message."""
    withheld: list[Any] = []
    for model, key, line in _CASES:
        report = _report(model, key, _shared_words(line))
        if report is not None and _REPEATS in report:
            withheld.append(f"{model.__qualname__}.{key}: {report}")

    assert len(_CASES) >= _DURATION_FIELDS
    assert withheld == []
