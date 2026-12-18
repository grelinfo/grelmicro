"""Internal JSON helpers: reads and writes with ``pydantic_core``."""

from __future__ import annotations

import functools
import gc
import json
import math
import re
from collections.abc import Iterator, Mapping, Sequence, ValuesView
from collections.abc import Set as AbstractSet
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from itertools import compress
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final, TypeAlias, get_args
from uuid import UUID

from pydantic import PlainSerializer, WrapSerializer
from pydantic_core import from_json, to_json

if TYPE_CHECKING:
    from collections.abc import Callable

    from _typeshed import DataclassInstance

# Recursive aliases stay on `TypeAlias`, not PEP 695 `type`: the `type`
# keyword breaks recursive expansion in `ty`.
JSONEncodable: TypeAlias = (  # noqa: UP040
    str
    | int
    | float
    | bool
    | datetime
    | Mapping[str, "JSONEncodable"]
    | list["JSONEncodable"]
    | tuple["JSONEncodable", ...]
    | None
)
"""Recursive JSON-encodable value (``datetime`` becomes an ISO 8601 string)."""


JSONDecodable: TypeAlias = (  # noqa: UP040
    dict[str, Any] | list[Any] | str | int | float | bool | None
)
"""Value returned by ``json_loads``."""


def plain_default(obj: object) -> object:
    """Encode a ``UUID`` as its text and an ``Enum`` as its value, else raise ``TypeError``."""
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Enum):
        return obj.value
    msg = f"Type is not JSON serializable: {type(obj).__name__}"
    raise TypeError(msg)


CIRCULAR: Final = "Circular reference"
"""The start of the error the standard library raises for a value that holds itself."""


def public_fields(obj: DataclassInstance) -> dict[str, object]:
    """Return the fields of a dataclass instance, without those named with a leading ``_``.

    orjson leaves those out, so a private field such as a lock or a token is
    never written.
    """
    return {
        field.name: getattr(obj, field.name)
        for field in fields(obj)
        if not field.name.startswith("_")
    }


def json_default(obj: object) -> object:
    """Encode the values orjson writes natively, else raise ``TypeError``.

    A ``datetime``, ``date`` or ``time`` becomes ISO 8601, a ``UUID`` its
    text, an ``Enum`` its value, and a dataclass instance its fields.
    """
    if isinstance(obj, datetime | date | time):
        return obj.isoformat()
    if is_dataclass(obj) and not isinstance(obj, type):
        return finite(public_fields(obj))
    return finite(plain_default(obj))


def finite(obj: object, _seen: frozenset[int] = frozenset()) -> object:
    """Return `obj` with every non-finite float replaced by `None`.

    Lists, tuples and dicts are rebuilt, and every other value is kept.

    Raises:
        TypeError: `obj` holds itself, which JSON cannot write.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict | list | tuple):
        if id(obj) in _seen:
            msg = f"{CIRCULAR} detected"
            raise TypeError(msg)
        seen = _seen | {id(obj)}
        if isinstance(obj, dict):
            return {key: finite(value, seen) for key, value in obj.items()}
        return [finite(value, seen) for value in obj]
    return obj


def json_loads(data: bytes | str) -> JSONDecodable:
    """Deserialize JSON bytes or string, read by ``pydantic_core``.

    ``NaN`` and ``Infinity`` read back as floats, as an earlier release
    could write them. A lone surrogate escape, which an earlier release
    wrote and ``pydantic_core`` refuses, reads back as the standard
    library reads it. A document that is not JSON raises
    ``ValueError``.
    """
    try:
        return from_json(data, cache_strings=False)
    except ValueError, TypeError:
        return json.loads(data)


def json_loads_document(data: bytes) -> JSONDecodable:
    """Deserialize a JSON document fetched from the network.

    The bytes are read as UTF-8, UTF-16 or UTF-32, with or without a byte
    order mark, as RFC 8259 and the standard library allow. A lone surrogate
    escape, which is not valid Unicode, and nesting deeper than
    ``pydantic_core`` reads are refused.

    Raises:
        ValueError: `data` is not a JSON document.
    """
    return from_json(
        data.decode(json.detect_encoding(data)), cache_strings=False
    )


def unknown(obj: object) -> object:
    """Refuse a value ``pydantic_core`` has no JSON form for, with `TypeError`."""
    msg = f"Type is not JSON serializable: {type(obj).__name__}"
    raise TypeError(msg)


_PLAIN: Final = frozenset(
    {str, int, float, bool, type(None), dict, list, tuple}
)
"""The types ``to_json`` and the standard library write the same way."""

_CONTAINERS: Final = frozenset({dict, list, tuple})
"""The types `types_in` looks inside."""

_MAX_LEVELS: Final = 500
"""How deep `types_in` looks before it gives up."""

_MAX_ITEMS: Final = 10_000_000
"""How many values `types_in` looks at before it gives up."""


def types_in(obj: object) -> set[type] | None:
    """Return the type of `obj` and of every value it holds, keys included.

    Looks inside dicts, lists and tuples only, one level at a time, so the
    walk runs in C. Each one is looked inside once, however many times it
    is held, so a value that holds itself ends the walk, and writing it
    then raises as the standard library does. None when `obj` nests deeper
    than `_MAX_LEVELS` or holds more than `_MAX_ITEMS` values.
    """
    kind = type(obj)
    found = {kind}
    if kind not in _CONTAINERS:
        return found
    pending = [obj]
    seen = {id(obj)}
    items = 0
    for _ in range(_MAX_LEVELS):
        held = gc.get_referents(*pending)
        items += len(held)
        kinds = set(map(type, held))
        found |= kinds
        if kinds.isdisjoint(_CONTAINERS):
            return found
        if items > _MAX_ITEMS:
            return None
        pending = list(
            compress(held, map(_CONTAINERS.__contains__, map(type, held)))
        )
        ids = list(map(id, pending))
        fresh = set(ids)
        if len(fresh) < len(ids) or not fresh.isdisjoint(seen):
            pending = list(
                {
                    id(item): item for item in pending if id(item) not in seen
                }.values()
            )
            fresh -= seen
        seen |= fresh
    return None


def _is_pydantic(kind: type) -> bool:
    """Return whether instances of `kind` carry their own pydantic serializer."""
    return hasattr(kind, "__pydantic_serializer__")


_SCALARS_AS_TEXT: Final = (str, bytes, bytearray, memoryview)
"""Sequences written whole, never looked inside."""


_SHAPES: Final[tuple[tuple[str, Callable[[object], bool]], ...]] = (
    ("enum", lambda obj: isinstance(obj, Enum)),
    ("leaf", lambda obj: isinstance(obj, _SCALARS_AS_TEXT)),
    ("pydantic", lambda obj: _is_pydantic(type(obj))),
    ("dataclass", lambda obj: is_dataclass(obj) and not isinstance(obj, type)),
    ("mapping", lambda obj: isinstance(obj, Mapping)),
    ("items", lambda obj: isinstance(obj, AbstractSet | Sequence | ValuesView)),
    ("namespace", lambda obj: isinstance(obj, SimpleNamespace)),
    ("unknown", lambda obj: isinstance(obj, Iterator)),
)
"""Each shape `_shape` names, with its test, tried in order."""


def _shape(obj: object) -> str:
    """Return how the private-field rule looks at `obj`.

    `enum` for an `Enum`, looked at as its value. `pydantic` and `dataclass`
    for an object with fields. `mapping` for any `Mapping`, keys and values.
    `items` for any `Set`, any `Sequence` but text and bytes, and a dict's
    values. `namespace` for a `SimpleNamespace`. `unknown` for an iterator,
    which ``to_json`` would consume and write as a list, so nobody can tell
    what it holds. `leaf` for any other value, which ``to_json`` writes as
    one value or refuses.
    """
    for shape, test in _SHAPES:
        if test(obj):
            return shape
    return "leaf"


def _plain_key(key: object) -> bool:
    """Return whether the dict key `key` holds nothing but single values.

    A key that holds a dataclass would be written through its `repr()`,
    private fields included.
    """
    pending: list[Any] = [key]
    while pending:
        value = pending.pop()
        shape = _shape(value)
        if shape == "enum":
            pending.append(value.value)
        elif isinstance(value, tuple):
            pending.extend(value)
        elif shape != "leaf":
            return False
    return True


def _refuse(obj: object) -> TypeError:
    """Return the error for a value whose private fields nobody can vouch for."""
    msg = (
        f"Cannot tell whether a {type(obj).__name__} holds a dataclass "
        "field named with a leading `_`, so it is not written"
    )
    return TypeError(msg)


def public_view(obj: object, *, quiet: bool = False) -> object:
    """Return `obj` with each dataclass and pydantic model turned into plain data.

    Security rule, kept after every release: grelmicro never writes a
    dataclass field named with a leading ``_``, such as a lock or a token,
    at any depth. A dataclass becomes a dict of its other fields. A pydantic
    dataclass or model becomes what its own serializer writes, as
    `model_dump_json()` writes it, with its aliases decided by its own
    configuration, and with every field named with a leading ``_`` left
    out of every dataclass its fields hold. What its own code writes, a
    computed field or a serializer of its own, is written as that code
    returns it. An `Enum` is its value. Any `Mapping` becomes a dict, any
    `Set`, `Sequence` or dict view a list, and a `SimpleNamespace` a dict.
    Every other value is kept. With `quiet`, a pydantic serializer warns
    nothing about a value that does not fit its field.

    Raises:
        TypeError: `obj` holds an iterator, a dict key holding more than
            single values, or a pydantic object holding a dataclass where
            its serializer cannot be told to leave a field out. Nobody can
            tell what those write.
    """
    return _VIEWS[_shape(obj)](obj, quiet)


def _mapping_view(obj: Any, quiet: bool) -> object:  # noqa: ANN401, FBT001
    """Return the view of a `Mapping`: a dict whose keys hold single values."""
    view: dict[object, object] = {}
    for key, value in obj.items():
        if not _plain_key(key):
            raise _refuse(key)
        view[key] = public_view(value, quiet=quiet)
    return view


def _pydantic_view(obj: Any, quiet: bool) -> object:  # noqa: ANN401, FBT001
    """Return what the pydantic object `obj` writes, its private fields left out."""
    unsure: list[bool] = []
    exclude = _private(obj, [], unsure)
    if unsure:
        raise _refuse(obj)
    return public_view(
        type(obj).__pydantic_serializer__.to_python(
            obj, mode="json", exclude=exclude, warnings=not quiet
        ),
        quiet=quiet,
    )


def _unknown_view(obj: object, _quiet: bool) -> object:  # noqa: FBT001
    """Refuse a value nobody can tell the private fields of."""
    raise _refuse(obj)


_VIEWS: Final[dict[str, Callable[[Any, bool], object]]] = {
    "leaf": lambda obj, _quiet: obj,
    "enum": lambda obj, quiet: public_view(obj.value, quiet=quiet),
    "mapping": _mapping_view,
    "items": lambda obj, quiet: [
        public_view(value, quiet=quiet) for value in obj
    ],
    "namespace": lambda obj, quiet: public_view(dict(vars(obj)), quiet=quiet),
    "dataclass": lambda obj, quiet: {
        name: public_view(value, quiet=quiet)
        for name, value in public_fields(obj).items()
    },
    "pydantic": _pydantic_view,
    "unknown": _unknown_view,
}
"""How `public_view` turns a value of each shape, quiet or not."""


@functools.cache
def runs_user_code(kind: type) -> bool:
    """Return whether writing the pydantic class `kind` runs code its author declared.

    A computed field, a `field_serializer`, a `model_serializer`, or a
    `PlainSerializer` or `WrapSerializer` in a field's annotation, on
    `kind` or on a pydantic class a field of it declares. A serializer
    pydantic builds for its own types, such as a `Sequence` or a `Path`,
    is not one.
    """
    pending: list[type] = [kind]
    seen: set[type] = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        decorators = getattr(current, "__pydantic_decorators__", None)
        if decorators is not None and (
            decorators.computed_fields
            or decorators.field_serializers
            or decorators.model_serializers
        ):
            return True
        for field in getattr(current, "__pydantic_fields__", {}).values():
            if _declares_serializer(
                [*field.metadata, field.annotation], pending
            ):
                return True
    return False


def _declares_serializer(found: list[object], classes: list[type]) -> bool:
    """Return whether the annotations in `found` declare a serializer.

    Looks through `Annotated` metadata and type arguments at any depth.
    Each pydantic class met goes to `classes`.
    """
    seen: set[int] = set()
    while found:
        annotation = found.pop()
        if id(annotation) in seen:
            continue
        seen.add(id(annotation))
        if isinstance(annotation, PlainSerializer | WrapSerializer):
            return True
        if isinstance(annotation, type) and _is_pydantic(annotation):
            classes.append(annotation)
        found.extend(get_args(annotation))
        found.extend(getattr(annotation, "__metadata__", ()))
    return False


_MISSING: Final = object()
"""A field left unset, which `_private` passes over."""

_Stack: TypeAlias = list[  # noqa: UP040
    tuple[bool, object, "dict[object, object] | None", object, bool]
]
"""The walk of `_private`.

Whether it leaves, the value, the parent spec, the key, and whether a
pydantic object holds the value.
"""

_EVERY: Final = "__all__"
"""The key a pydantic `exclude=` reads as every entry, not as a key."""


def _private(
    obj: object, custom: list[bool], unsure: list[bool]
) -> dict[object, object] | None:
    """Return the pydantic `exclude=` that leaves out every `_` field in `obj`.

    The fields named with a leading ``_`` of every dataclass `obj` holds,
    at any depth, through dicts, lists, tuples, `Enum` values, dataclasses
    and the declared fields of pydantic objects, never a computed one. A
    field left unset is passed over. None when there is none. A value met
    again inside itself ends that branch. The walk keeps its own stack, so
    no nesting depth raises.

    `custom` gets an item when writing a pydantic object in it runs code of
    its own. `unsure` gets one when a dataclass or a pydantic object sits
    where an `exclude=` cannot reach, such as in a set or a mapping that is
    not a dict, when a dict key holds more than single values, when an
    iterator sits anywhere, or when a pydantic object holds a key
    ``__all__``, which an `exclude=` reads as every entry.
    """
    root: dict[object, object] = {}
    entered: list[
        tuple[dict[object, object], dict[object, object] | None, object]
    ] = []
    path: set[int] = set()
    stack: _Stack = [(False, obj, None, None, False)]
    while stack:
        leaving, value, parent, key, inside = stack.pop()
        if leaving:
            path.discard(id(value))
            continue
        while isinstance(value, Enum):
            value = value.value
        if id(value) in path:
            continue
        inside = inside or _shape(value) == "pydantic"
        held = _held(value, custom, unsure)
        if held is None:
            continue
        if inside and _EVERY in held:
            unsure.append(True)
        node: dict[object, object] = root if parent is None else {}
        if parent is not None:
            parent[key] = node
        entered.append((node, parent, key))
        path.add(id(value))
        stack.append((True, value, None, None, inside))
        _visit(value, held, node, stack, inside=inside)
    for node, parent, key in reversed(entered):
        if not node and parent is not None:
            del parent[key]
    return root or None


def _visit(
    value: object,
    held: dict[object, object],
    node: dict[object, object],
    stack: _Stack,
    *,
    inside: bool,
) -> None:
    """Mark each `_` field of the dataclass `value` in `node`, and stack what it holds.

    An unset field is passed over. `inside` tells whether a pydantic
    object holds `value`.
    """
    dataclass_fields = is_dataclass(value)
    for name, item in held.items():
        if isinstance(name, str) and name.startswith("_") and dataclass_fields:
            node[name] = True
        elif item is not _MISSING:
            stack.append((False, item, node, name, inside))


def _held(
    obj: Any,  # noqa: ANN401
    custom: list[bool],
    unsure: list[bool],
) -> dict[object, object] | None:
    """Return what `obj` holds, by the key a pydantic `exclude=` names it with.

    An unset field holds `_MISSING`. None for a value that holds nothing an
    `exclude=` can reach. `custom` gets an item when writing the pydantic
    object `obj` runs code of its own, and `unsure` one when `obj` holds a
    dataclass or a pydantic object no `exclude=` can reach.
    """
    shape = _shape(obj)
    if shape == "leaf":
        return None
    if isinstance(obj, dict):
        if not all(map(_plain_key, obj)):
            unsure.append(True)
        return dict(obj)
    if isinstance(obj, list | tuple):
        return dict(enumerate(obj))
    if shape == "pydantic":
        kind: type = type(obj)
        if runs_user_code(kind):
            custom.append(True)
        names = [
            *(getattr(kind, "__dataclass_fields__", None) or {}),
            *getattr(kind, "__pydantic_fields__", {}),
            *(getattr(obj, "__pydantic_extra__", None) or {}),
        ]
        return {
            name: getattr(obj, name, _MISSING) for name in dict.fromkeys(names)
        }
    if shape == "dataclass":
        return {
            field.name: getattr(obj, field.name, _MISSING)
            for field in fields(obj)
        }
    if _holds_fields(obj):
        unsure.append(True)
    return None


def _holds_fields(obj: object) -> bool:
    """Return whether `obj` holds a dataclass, a pydantic object or an iterator.

    Looks through every shape `public_view` walks, with its own stack and
    passing over a value met twice.
    """
    pending: list[Any] = [obj]
    seen: set[int] = set()
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        shape = _shape(value)
        if shape in {"dataclass", "pydantic", "unknown"}:
            return True
        if shape == "enum":
            pending.append(value.value)
        elif shape == "mapping":
            if not all(map(_plain_key, value)):
                return True
            pending.extend(value.values())
        elif shape == "items":
            pending.extend(value)
        elif shape == "namespace":
            pending.extend(vars(value).values())
    return False


# Transitional, removed in 0.48.0 (see the map issue #1561).
#
# grelmicro writes JSON with `pydantic_core.to_json`. 0.46 writes only what
# 0.45.7 wrote: a value it refused still raises. A value 0.45.7 wrote so
# that it would read back differently keeps the 0.45.7 form and warns with
# `Grelmicro047Warning`, and 0.47.0 writes it as `to_json` does. A value
# `to_json` cannot write, such as a lone surrogate, is written by the
# standard library, until a later decision. `public_view` stays in front
# of `to_json` for good, as the private-field rule needs it.
#
# From 0.47.0 a pydantic object is written by its own serializer, as
# `model_dump_json()` writes it, computed fields and serializers of its own
# included. grelmicro removes the private fields of a dataclass only where
# it builds the view itself: the fields of a dataclass, a pydantic object,
# and any mapping, set, sequence, dict view or `SimpleNamespace` around
# them, never what that code returns. 0.47.0 writes any other object that
# `to_json` would look inside, such as an iterator, a set inside a pydantic
# object or a dict key holding a dataclass, only when it holds no dataclass:
# `public_view` refuses one it cannot vouch for. In 0.46 each of them takes
# the 0.45.7 path.


_FAST: Final = frozenset({UUID, date, datetime, time})
"""Types beyond the plain ones that ``to_json`` writes as 0.45.7 did.

A UTC or seconds offset `datetime` or `time` is caught after writing.
Removed in 0.48.0.
"""

_FAST_PLAIN: Final = frozenset({UUID})
"""The same, for the writer that refused a `datetime` and a dataclass.

Removed in 0.48.0.
"""

_MARKS: Final = re.compile(rb"[ZN+-]")
"""A byte every suspect text holds, searched in one call in a short text.

Removed in 0.48.0.
"""

_SHORT: Final = 512
"""The length under which one `_MARKS` search beats four byte searches.

Removed in 0.48.0.
"""

_CLOCK: Final = re.compile(rb':\d\d"')
"""The end of a time of day, where a UTC offset may end.

Removed in 0.48.0.
"""


@functools.cache
def _plain_enum(kind: type) -> bool:
    """Return whether `kind` is an `Enum` whose every value is a plain scalar.

    Removed in 0.48.0.
    """
    return issubclass(kind, Enum) and all(
        type(member.value) in {str, int, float, bool, type(None)}
        for member in kind
    )


def _finite_plain_default(obj: object) -> object:
    """Encode a ``UUID`` or an ``Enum``, writing a non-finite float as ``None``.

    Removed in 0.48.0.
    """
    return finite(plain_default(obj))


def _suspect(written: bytes) -> bool:
    """Whether `written` may hold a value 0.45.7 wrote so it reads back differently.

    That is a UTC or offset `datetime` or `time`, or a `None` key, which
    ``to_json`` writes as a non-finite float key too. Plain text can look
    the same, which only costs the check that follows. Each search first
    looks for one byte, which is fast. Removed in 0.48.0.
    """
    if len(written) < _SHORT and _MARKS.search(written) is None:
        return False
    if b"Z" in written and b'Z"' in written:
        return True
    if b"N" in written and b'"None":' in written:
        return True
    if b"+" not in written and b"-" not in written:
        return False
    match = _CLOCK.search(written)
    while match is not None:
        if written[match.start() - 3 : match.start() - 2] in (b"+", b"-"):
            return True
        match = _CLOCK.search(written, match.end())
    return False


def _non_finite(key: object) -> bool:
    """Return whether `key` is a NaN or infinite float. Removed in 0.48.0."""
    return isinstance(key, float) and not math.isfinite(key)


def _has_non_finite_key(obj: object) -> bool:
    """Return whether a dict in `obj` has a NaN or infinite float key.

    The walk keeps its own stack, so no nesting depth raises. Removed in
    0.48.0.
    """
    pending = [obj]
    seen: set[int] = set()
    while pending:
        value = pending.pop()
        if not isinstance(value, dict | list | tuple) or id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, dict):
            if any(map(_non_finite, value)):
                return True
            pending.extend(value.values())
        else:
            pending.extend(value)
    return False


def _finite_keys(obj: object) -> tuple[object, bool]:
    """Return `obj` with each NaN or infinite float key written as text, and whether one was.

    Dicts, lists and tuples are rebuilt only when one holds such a key, and
    a value that holds itself still does. The walk keeps its own stack, so
    no nesting depth raises. Removed in 0.48.0.
    """
    if not _has_non_finite_key(obj):
        return obj, False
    copies: dict[int, object] = {}
    todo: list[tuple[object, object]] = []

    def shell(value: object) -> object:
        if not isinstance(value, dict | list | tuple):
            return value
        if id(value) not in copies:
            copies[id(value)] = {} if isinstance(value, dict) else []
            todo.append((value, copies[id(value)]))
        return copies[id(value)]

    root = shell(obj)
    while todo:
        source, copy = todo.pop()
        if isinstance(source, dict) and isinstance(copy, dict):
            for key, value in source.items():
                copy[repr(key) if _non_finite(key) else key] = shell(value)
        elif isinstance(source, list | tuple) and isinstance(copy, list):
            copy.extend(shell(value) for value in source)
    return root, True


def _standard(obj: object, default: Callable[[object], object]) -> bytes:
    """Serialize as 0.45.7 did, a non-finite float as `null`.

    A value 0.45.7 refused with `TypeError` still raises `TypeError`, even
    beside a NaN key. Removed in 0.48.0.

    Raises:
        TypeError: `obj` holds itself or a value `default` refuses.
        ValueError: A dict key is a non-finite float.
    """
    target, non_finite_key = _finite_keys(obj)
    try:
        text = json.dumps(
            target, separators=(",", ":"), allow_nan=False, default=default
        )
    except ValueError as error:
        if CIRCULAR in str(error):
            raise TypeError(str(error)) from error
        text = json.dumps(
            finite(target),
            separators=(",", ":"),
            allow_nan=False,
            default=default,
        )
    if non_finite_key:
        msg = "Out of range float values are not JSON compliant"
        raise ValueError(msg)
    return text.encode()


def _fast(obj: object, accepted: frozenset[type]) -> object | None:
    """Return what ``to_json`` writes as 0.45.7 did, or None to take the slow path.

    That is `obj` itself, or its view with each plain dataclass turned into
    its public fields, when every type in it is plain, in `accepted`, or an
    `Enum` of plain values, when it holds no pydantic object at any depth,
    and when every dict key in it is one 0.45.7 wrote. Removed in 0.48.0.
    """
    found = types_in(obj)
    if found is None:
        return None
    extra = found - _PLAIN
    if extra:
        return _fast_extra(obj, found, accepted)
    if tuple in found and dict in found and _has_odd_key(obj):
        return None
    return obj


def _fast_extra(
    obj: object, found: set[type], accepted: frozenset[type]
) -> object | None:
    """Return `_fast` for `obj`, which holds types beyond the plain ones in `found`.

    Removed in 0.48.0.
    """
    if (
        accepted is _FAST
        and any(map(is_dataclass, found))
        and not any(map(_is_pydantic, found))
    ):
        obj = _plain_view(obj, set())
        if obj is _REFUSED or (view_found := types_in(obj)) is None:
            return None
        found = view_found
    if not all(
        kind in accepted or _plain_enum(kind) for kind in found - _PLAIN
    ):
        return None
    if dict in found and _has_odd_key(obj):
        return None
    return obj


_REFUSED: Final = object()
"""What `_plain_view` returns for a value the fast path leaves alone.

Removed in 0.48.0.
"""


def _plain_view(obj: object, walking: set[int]) -> object:
    """Return `obj` with each plain dataclass turned into its public fields.

    `_REFUSED` when it holds a pydantic object or itself, at any depth.
    Removed in 0.48.0.
    """
    if isinstance(obj, dict | list | tuple) or is_dataclass(obj):
        if id(obj) in walking:
            return _REFUSED
        walking.add(id(obj))
    if _is_pydantic(type(obj)):
        return _REFUSED
    view: object
    if isinstance(obj, dict):
        mapping: dict[object, object] = {}
        for key, value in obj.items():
            inner = _plain_view(value, walking)
            if inner is _REFUSED:
                return _REFUSED
            mapping[key] = inner
        view = mapping
    elif isinstance(obj, list | tuple):
        items = [_plain_view(value, walking) for value in obj]
        if any(item is _REFUSED for item in items):
            return _REFUSED
        view = items
    elif is_dataclass(obj) and not isinstance(obj, type):
        view = _plain_view(public_fields(obj), walking)
    else:
        return obj
    walking.discard(id(obj))
    return view


_KEYS: Final = frozenset({str, int, float, bool, type(None)})
"""The dict key types 0.45.7 wrote, besides a str or int `Enum`.

Removed in 0.48.0.
"""


def _has_odd_key(obj: object) -> bool:
    """Return whether a dict in `obj` has a key 0.45.7 refused.

    A tuple, a `UUID`, a date or time, or an `Enum` that is not a str or
    an int. Removed in 0.48.0.
    """
    pending = [obj]
    seen: set[int] = set()
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, dict):
            for key in value:
                kind = type(key)
                if kind not in _KEYS and not (
                    issubclass(kind, Enum) and issubclass(kind, str | int)
                ):
                    return True
            pending.extend(value.values())
        elif isinstance(value, list | tuple):
            pending.extend(value)
    return False


def _write(
    obj: object,
    default: Callable[[object], object],
    accepted: frozenset[type],
    *,
    ascii_only: bool = False,
) -> bytes:
    """Serialize to compact JSON with ``pydantic_core``, a non-finite float as `null`.

    `default` is how 0.45.7 turned a value, and `accepted` the types beyond
    the plain ones it wrote as ``to_json`` does. A value 0.45.7 refused
    still raises. A value ``pydantic_core`` cannot write, such as a lone
    surrogate, is written by the standard library. A value that would read
    back differently than 0.45.7 wrote it keeps that form and warns with
    `Grelmicro047Warning`. With `ascii_only`, text outside ASCII is written
    as an escape. Removed in 0.48.0.

    Raises:
        TypeError: `obj` holds itself or a value with no JSON form.
        ValueError: A dict key is a non-finite float.
    """
    view = _fast(obj, accepted)
    if view is None:
        return _slow(obj, default, ascii_only=ascii_only)
    try:
        written = to_json(
            view,
            inf_nan_mode="null",
            fallback=unknown,
            ensure_ascii=ascii_only,
        )
    except ValueError:
        return _slow(obj, default, ascii_only=ascii_only)
    if not _suspect(written):
        return written
    return _released(obj, default, written)


def _slow(
    obj: object,
    default: Callable[[object], object],
    *,
    ascii_only: bool = False,
) -> bytes:
    """Write `obj` as 0.45.7 did, or as ``to_json`` does when it reads back the same.

    A value ``to_json`` cannot write, such as a lone surrogate, keeps the
    standard library in 0.47.0 as well, so it warns nothing.

    A value whose pydantic object runs code of its own when written, a
    computed field or a serializer, never runs that code here: it keeps
    the 0.45.7 form and warns, and so does a value whose 0.47.0 form
    raises. A value nested too deep for any check here is written as 0.45.7
    wrote it, with nothing else. Removed in 0.48.0.

    Raises:
        TypeError: 0.45.7 refused `obj`.
        ValueError: A dict key is a non-finite float.
        RecursionError: `obj` is nested deeper than 0.45.7 wrote.
    """
    try:
        return _checked(obj, default, ascii_only=ascii_only)
    except RecursionError:
        return _as_0_45_7(obj, default)


def _as_0_45_7(obj: object, default: Callable[[object], object]) -> bytes:
    """Serialize exactly as 0.45.7 did. Removed in 0.48.0.

    Raises:
        TypeError: `obj` holds itself or a value `default` refuses.
        ValueError: A dict key is a non-finite float.
        RecursionError: `obj` is nested deeper than 0.45.7 wrote.
    """
    try:
        text = json.dumps(
            obj, separators=(",", ":"), allow_nan=False, default=default
        )
    except ValueError as error:
        if CIRCULAR in str(error):
            raise TypeError(str(error)) from error
        text = json.dumps(
            finite(obj), separators=(",", ":"), allow_nan=False, default=default
        )
    return text.encode()


def _checked(
    obj: object,
    default: Callable[[object], object],
    *,
    ascii_only: bool,
) -> bytes:
    """Return what `_slow` writes, raising `RecursionError` when too deep to check.

    Removed in 0.48.0.

    Raises:
        TypeError: 0.45.7 refused `obj`.
        ValueError: A dict key is a non-finite float.
        RecursionError: `obj` is nested too deep to check.
    """
    released = _standard(obj, default)
    user_code: list[bool] = []
    _private(obj, user_code, user_code)
    if user_code:
        _warn(_changes(obj) or {""})
        return released
    try:
        written = to_json(
            public_view(obj, quiet=True),
            inf_nan_mode="null",
            fallback=unknown,
            ensure_ascii=ascii_only,
        )
    except ValueError, RecursionError:
        return released
    except Exception:  # noqa: BLE001
        _warn(_changes(obj) or {""})
        return released
    return _released(obj, default, written, released)


def _released(
    obj: object,
    default: Callable[[object], object],
    written: bytes,
    released: bytes | None = None,
) -> bytes:
    """Return `written`, or what 0.45.7 wrote for `obj` when it reads back differently.

    Removed in 0.48.0.

    Raises:
        TypeError: 0.45.7 refused `obj`.
        ValueError: A dict key is a non-finite float.
    """
    if released is None:
        released = _standard(obj, default)
    if _same_form(json.loads(released), json.loads(written)):
        return written
    _warn(_changes(obj) or {""})
    return released


def _same_form(first: object, second: object) -> bool:
    """Return whether two read-back JSON values are the same, type by type.

    `True`, `1` and `1.0` differ, at any depth. The walk keeps its own
    stack. Removed in 0.48.0.
    """
    pending = [(first, second)]
    while pending:
        left, right = pending.pop()
        if type(left) is not type(right):
            return False
        if isinstance(left, dict) and isinstance(right, dict):
            if left.keys() != right.keys():
                return False
            pending.extend((left[key], right[key]) for key in left)
        elif isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                return False
            pending.extend(zip(left, right, strict=True))
        elif left != right:
            return False
    return True


def _warn(kinds: set[str]) -> None:
    """Warn with `Grelmicro047Warning` for each kind of value in `kinds`.

    Removed in 0.48.0.
    """
    if not kinds:
        return
    from grelmicro._deprecation import json_write  # noqa: PLC0415

    for kind in sorted(kinds):
        json_write(kind).warn(outside=True)


def _offset_change(value: datetime | time) -> set[str]:
    """Return how the UTC offset of `value` reads back differently, if it does.

    Removed in 0.48.0.
    """
    offset = value.utcoffset()
    if offset is None:
        return set()
    if not offset:
        return {"utc"}
    if offset % timedelta(minutes=1):
        return {"offset-seconds"}
    return set()


def _changes(obj: object) -> set[str]:
    """Return the kinds of value in `obj` that read back differently in 0.47.0.

    Each is a kind `json_write` names. Removed in 0.48.0.
    """
    found: set[str] = set()
    pending = [obj]
    seen: set[int] = set()
    while pending:
        value = pending.pop()
        if isinstance(value, datetime | time):
            found.update(_offset_change(value))
            continue
        if id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, dict):
            if None in value:
                found.add("none-key")
            pending.extend(value.values())
        elif isinstance(value, list | tuple):
            pending.extend(value)
        elif isinstance(value, Enum):
            pending.append(value.value)
        elif is_dataclass(value) and not isinstance(value, type):
            if _is_pydantic(type(value)) and _pydantic_form_differs(value):
                found.add("pydantic-dataclass")
            pending.extend(public_fields(value).values())
    return found


def _pydantic_form_differs(value: Any) -> bool:  # noqa: ANN401
    """Return whether the pydantic dataclass `value` itself reads back differently in 0.47.0.

    Its own serializer may name, add or leave out fields: an alias, a
    computed field, an excluded field. A field that differs only by a kind
    `_changes` names on its own, such as a UTC `datetime`, is left to that
    kind. A pydantic object that runs code of its own, or that nobody can
    vouch for, counts as differing, since 0.46 never runs that code.
    Removed in 0.48.0.
    """
    custom: list[bool] = []
    _private(value, custom, custom)
    if custom:
        return True
    old = public_fields(value)
    try:
        new = public_view(value, quiet=True)
    except Exception:  # noqa: BLE001
        return True
    if not isinstance(new, dict) or set(new) != set(old):
        return True
    for name, field_value in old.items():
        try:
            before = json.loads(_standard(field_value, json_default))
            after = json.loads(to_json(new[name], inf_nan_mode="null"))
        except Exception:  # noqa: BLE001
            return True
        if not _same_form(before, after) and not _changes(field_value):
            return True
    return False


def json_dumps_bytes(obj: JSONEncodable) -> bytes:
    """Serialize object to compact JSON bytes.

    Removed in 0.48.0, for ``to_json`` behind `public_view`.
    """
    return _write(obj, json_default, _FAST)


def json_dumps_plain_bytes(obj: object) -> bytes:
    """Serialize JSON types to compact JSON bytes.

    A ``UUID`` is written as its text and an ``Enum`` as its value.
    Removed in 0.48.0, for ``to_json`` behind `public_view`.
    """
    return _write(obj, _finite_plain_default, _FAST_PLAIN)


def json_dumps_str(obj: JSONEncodable) -> str:
    """Serialize object to a compact JSON string, in ASCII.

    Text outside ASCII is written as an escape, as 0.45.7 wrote it, so a
    SQL column in any database encoding stores it: job arguments, context
    and results, outbox payloads and headers, and config values. Removed
    in 0.48.0, for ``to_json(..., ensure_ascii=True)`` behind `public_view`.
    """
    return _write(obj, json_default, _FAST, ascii_only=True).decode("ascii")
