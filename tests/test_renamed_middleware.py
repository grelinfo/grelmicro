"""The two HTTP middleware renamed to `<Component>Middleware` in 0.46.

`IdempotencyMiddleware` and `RateLimitMiddleware` still import from
`grelmicro.http` until 0.47.0, as the renamed class, and warn at the line
that reads them.
"""

from __future__ import annotations

import importlib
import warnings

import pytest

import grelmicro.http
from grelmicro import Grelmicro047Warning
from grelmicro._deprecation import PENDING, RENAMED_MIDDLEWARE
from grelmicro.http import (
    IdempotentRequestsMiddleware,
    RateLimitedRequestsMiddleware,
)

_RENAMED = [
    ("IdempotencyMiddleware", IdempotentRequestsMiddleware),
    ("RateLimitMiddleware", RateLimitedRequestsMiddleware),
]


@pytest.mark.parametrize(("old", "new"), _RENAMED)
def test_old_name_imports_the_new_class_and_warns_at_the_import_line(
    old: str, new: type
) -> None:
    """`from grelmicro.http import <old>` gives the new class and warns there."""
    namespace: dict[str, object] = {}
    code = compile(f"\n\nfrom grelmicro.http import {old}\n", "app.py", "exec")
    with pytest.warns(Grelmicro047Warning) as caught:
        exec(code, namespace)  # noqa: S102
    assert namespace[old] is new
    assert {(w.filename, w.lineno) for w in caught} == {("app.py", 3)}
    assert str(caught[0].message) == (
        f"`{old}` is renamed to `{new.__name__}`. `{old}` is removed in 0.47.0."
    )


@pytest.mark.parametrize(("old", "new"), _RENAMED)
def test_old_name_read_as_an_attribute_warns_at_that_line(
    old: str, new: type
) -> None:
    """`grelmicro.http.<old>` gives the new class and warns at that line."""
    code = compile(f"\nvalue = http.{old}\n", "app.py", "exec")
    namespace: dict[str, object] = {"http": grelmicro.http}
    with pytest.warns(Grelmicro047Warning) as caught:
        exec(code, namespace)  # noqa: S102
    assert namespace["value"] is new
    assert [(w.filename, w.lineno) for w in caught] == [("app.py", 2)]


_IMPORT_FORMS = {
    "from-import": "from grelmicro.http import {old}",
    "from-import-as": "from grelmicro.http import {old} as renamed",
    "attribute": "import grelmicro.http\ngrelmicro.http.{old}",
    "importlib": "importlib.import_module('grelmicro.http').{old}",
    "getattr": "getattr(importlib.import_module('grelmicro.http'), '{old}')",
}


@pytest.mark.parametrize("form", _IMPORT_FORMS.values(), ids=_IMPORT_FORMS)
@pytest.mark.parametrize("old", [old for old, _ in _RENAMED])
def test_each_import_form_warns_exactly_once(old: str, form: str) -> None:
    """A `from ... import` reads the name twice, and still warns once.

    The import system checks the name with `hasattr` before the import
    reads it, so a warning on each read would print twice under an
    "always" filter or in `pytest.warns`.
    """
    code = compile(form.format(old=old), "app.py", "exec")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        exec(code, {"importlib": importlib})  # noqa: S102
    assert [(w.category, w.filename) for w in caught] == [
        (Grelmicro047Warning, "app.py")
    ]


@pytest.mark.parametrize("old", [old for old, _ in _RENAMED])
def test_from_import_turned_into_an_error_raises_at_the_import(
    old: str,
) -> None:
    """With the class turned into an error, the import line raises it."""
    code = compile(f"from grelmicro.http import {old}", "app.py", "exec")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        with pytest.raises(Grelmicro047Warning, match=old):
            exec(code, {})  # noqa: S102


@pytest.mark.parametrize("old", [old for old, _ in _RENAMED])
def test_old_name_is_never_cached_on_the_package(old: str) -> None:
    """Each access warns again, so a second module importing it is told too."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        getattr(grelmicro.http, old)
        getattr(grelmicro.http, old)
    assert [w.category for w in caught] == [Grelmicro047Warning] * 2
    assert old not in vars(grelmicro.http)


@pytest.mark.parametrize("new", [new for _, new in _RENAMED])
def test_new_name_warns_nothing(new: type) -> None:
    """The new name is a plain public name."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert getattr(grelmicro.http, new.__name__) is new


def test_old_names_stay_out_of_all_and_dir() -> None:
    """The reference docs and the API snapshot list only the new names."""
    listed = {*grelmicro.http.__all__, *dir(grelmicro.http)}
    assert listed.isdisjoint(old for old, _ in _RENAMED)


def test_star_import_binds_no_old_name_and_warns_nothing() -> None:
    """A star import, which uses no old name, gets no warning."""
    namespace: dict[str, object] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        exec("from grelmicro.http import *", namespace)  # noqa: S102
    assert "IdempotentRequestsMiddleware" in namespace
    assert namespace.keys().isdisjoint(old for old, _ in _RENAMED)


def test_unknown_name_still_raises_attribute_error() -> None:
    """A name that was never served is still missing."""
    with pytest.raises(AttributeError, match="IdempotencyMiddlewares"):
        getattr(grelmicro.http, "IdempotencyMiddlewares")  # noqa: B009


def test_each_rename_is_pending_until_0_47() -> None:
    """The release audit finds both renames, removed in 0.47.0."""
    for entry in RENAMED_MIDDLEWARE.values():
        assert entry in PENDING
        assert entry.removed_in == "0.47.0"
        assert entry.category is Grelmicro047Warning
