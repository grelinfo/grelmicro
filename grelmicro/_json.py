"""Internal JSON helpers: reads and writes with ``pydantic_core``."""

from __future__ import annotations

import gc
import json
import math
import re
from collections import OrderedDict, defaultdict
from collections.abc import (
    Callable,
    Generator,
    Iterator,
    Mapping,
    Sequence,
    ValuesView,
)
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from functools import partial
from itertools import chain, compress
from operator import itemgetter, methodcaller
from types import SimpleNamespace, UnionType
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Literal,
    NoReturn,
    TypeAlias,
    TypeAliasType,
    Union,
    cast,
    get_args,
    get_origin,
)
from uuid import UUID
from weakref import ref

from pydantic import PlainSerializer, RootModel, WrapSerializer
from pydantic_core import from_json, to_json

if TYPE_CHECKING:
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


_MISSING: Final = object()
"""A field left unset, which `_private` passes over."""


_Fields: TypeAlias = dict[int, tuple[object, dict[str, object]]]  # noqa: UP040
"""The public fields read of each dataclass, by its id, with the dataclass."""


class _Reads(_Fields):
    """The public fields of each dataclass read during the write under way.

    Each one is read once per write, however many times the writer looks.
    `kinds` are the warnings the write owes, set by the first one and
    emitted once the write has ended.
    """

    __slots__ = ("kinds",)

    kinds: set[str]


_READ: Final[ContextVar[_Reads | None]] = ContextVar("_READ", default=None)
"""The state of the write under way.

None outside a write, and in a write until a dataclass is met or a check
starts.
"""


def _start_reads(seed: _Fields) -> None:
    """Keep the reads of the write under way from now on, starting with `seed`.

    Removed in 0.48.0.
    """
    if _READ.get() is None:
        _READ.set(_Reads(seed))


def public_fields(obj: DataclassInstance) -> dict[str, object]:
    """Return the fields of a dataclass instance, without those named with a leading ``_``.

    orjson leaves those out, so a private field such as a lock or a token is
    never written.
    """
    public = _public_read(obj)
    if any(value is _MISSING for value in public.values()):
        return {name: getattr(obj, name) for name in public}
    return public


def _public_read(
    obj: object, names: tuple[str, ...] | None = None
) -> dict[str, object]:
    """Return the public fields of the dataclass `obj`, `_MISSING` when unset.

    During a write, each dataclass is read once and the read is reused.
    `names` are its public field names, when already known. A field named
    with a leading ``_`` is never read.
    """
    reads = _READ.get()
    if reads is not None:
        entry = reads.get(id(obj))
        if entry is not None and entry[0] is obj:
            return entry[1]
    if names is None:
        names = tuple(
            field.name
            for field in fields(cast("DataclassInstance", obj))
            if not field.name.startswith("_")
        )
    public = {name: getattr(obj, name, _MISSING) for name in names}
    if reads is not None:
        reads[id(obj)] = (obj, public)
    return public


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
    than `_MAX_LEVELS`, holds more than `_MAX_ITEMS` values, or holds a
    value whose class cannot be hashed or raises when hashed.
    """
    scan = _scan(obj)
    return None if scan is None else scan[0]


def _scan(obj: object) -> tuple[set[type], set[type]] | None:
    """Return `types_in` for `obj`, with the types of the keys of each dict looked inside.

    Removed in 0.48.0.
    """
    try:
        return _scanned(obj)
    except Exception:  # noqa: BLE001
        return None


def _scanned(obj: object) -> tuple[set[type], set[type]] | None:
    """Return `_scan`, raising for a class that cannot be hashed. Removed in 0.48.0."""
    kind = type(obj)
    found = {kind}
    if kind not in _CONTAINERS:
        return found, set()
    pending = [obj]
    dicts: list[object] = []
    seen = {id(obj)}
    items = 0
    for _ in range(_MAX_LEVELS):
        dicts.extend(compress(pending, map(_IS_DICT, map(type, pending))))
        held = gc.get_referents(*pending)
        items += len(held)
        kinds = set(map(type, held))
        found |= kinds
        if kinds.isdisjoint(_CONTAINERS):
            keys = chain.from_iterable(
                cast("list[dict[object, object]]", dicts)
            )
            return found, set(map(type, keys))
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


_IS_DICT: Final = frozenset({dict}).__contains__
"""Whether a class is exactly `dict`. Removed in 0.48.0."""


def _is_pydantic(kind: type) -> bool:
    """Return whether instances of `kind` carry their own pydantic serializer."""
    return hasattr(kind, "__pydantic_serializer__")


_SCALARS_AS_TEXT: Final = (str, bytes, bytearray, memoryview)
"""Sequences written whole, never looked inside."""

_SCALARS: Final = (str, int, float, datetime, date, time)
"""Values written as one value even when they are also a dataclass.

The standard library writes a str, an int or a float itself, and 0.45.7
checked a date or time before a dataclass.
"""


def _is_fields(obj: object) -> bool:
    """Return whether `obj` is written as its fields: a dataclass, not a scalar.

    A dataclass that is also a dict, a list or a tuple is written as one.
    """
    return (
        is_dataclass(obj)
        and not isinstance(obj, type)
        and not isinstance(obj, (*_SCALARS, dict, list, tuple))
    )


_SHAPES: Final[tuple[tuple[str, Callable[[object], bool]], ...]] = (
    ("enum", lambda obj: isinstance(obj, Enum)),
    ("leaf", lambda obj: isinstance(obj, _SCALARS)),
    ("mapping", lambda obj: isinstance(obj, dict)),
    ("items", lambda obj: isinstance(obj, list | tuple)),
    ("pydantic", lambda obj: _is_pydantic(type(obj))),
    ("dataclass", _is_fields),
    ("leaf", lambda obj: isinstance(obj, _SCALARS_AS_TEXT)),
    ("mapping", lambda obj: isinstance(obj, Mapping)),
    ("items", lambda obj: isinstance(obj, AbstractSet | Sequence | ValuesView)),
    ("namespace", lambda obj: isinstance(obj, SimpleNamespace)),
    ("unknown", lambda obj: isinstance(obj, Iterator)),
)
"""Each shape `_shape` names, with its test, tried in order."""


def _shape(obj: object) -> str:
    """Return how the private-field rule looks at `obj`.

    Tries the types 0.45.7 wrote before a dataclass first: a str, an int,
    a float, a date or time, a dict, a list and a tuple, subclasses
    included. `enum` for an `Enum`, looked at as its value. `pydantic` and `dataclass`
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


def _enum_value(obj: object) -> object:
    """Return the value of the `Enum` `obj`, through `Enum` values that hold one.

    Any other value is returned as it is.

    An `Enum` met again, such as one whose value is itself, ends the walk:
    a str, an int or a float `Enum` is then its plain scalar, as the
    standard library writes it, and any other is returned as it is.
    """
    seen: dict[int, object] = {}
    value: object = obj
    while isinstance(value, Enum):
        if id(value) in seen:
            for kind, plain in _AS_PLAIN:
                if isinstance(value, kind):
                    return plain(value)
            return value
        seen[id(value)] = value
        value = value.value
    return value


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
            inner = _enum_value(value)
            if isinstance(inner, Enum):
                return False
            pending.append(inner)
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
    field named with a leading ``_``, such as a lock or a token, of a
    plain dataclass it walks itself, at any depth outside pydantic
    objects. A dataclass becomes a dict of its other fields. A pydantic
    dataclass or model becomes what its own serializer writes, as
    `model_dump_json()` writes it, read back: its aliases and every
    ``ser_json_*`` setting decided by its own configuration. The one
    difference: every field named with a leading ``_`` is left out of
    each plain dataclass its declared fields hold. What its own code
    returns, a computed field or a serializer of its
    own, is written exactly as pydantic writes it, fields with a leading
    ``_`` included. An `Enum` is its value. Any `Mapping` becomes a dict, any
    `Set`, `Sequence` or dict view a list, and a `SimpleNamespace` a dict.
    Every other value is kept. With `quiet`, a pydantic serializer warns
    nothing about a value that does not fit its field.

    Raises:
        TypeError: `obj` holds an iterator, a dict key holding more than
            single values, or a pydantic object holding a dataclass where
            its serializer cannot be told to leave a field out. Nobody can
            tell what those write. Or a pydantic object that writes a
            non-finite float as a bare `Infinity` or `NaN`, which is not
            JSON.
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
    written = type(obj).__pydantic_serializer__.to_json(
        obj, exclude=exclude, warnings=not quiet
    )
    return public_view(
        json.loads(written, parse_constant=_bare_constant), quiet=quiet
    )


def _bare_constant(constant: str) -> NoReturn:
    """Refuse a bare `Infinity`, `-Infinity` or `NaN` a pydantic object writes.

    Raises:
        TypeError: Always, since it is not JSON.
    """
    msg = (
        f"A pydantic object writes a non-finite float as a bare {constant}, "
        "which is not JSON, so it is not written"
    )
    raise TypeError(msg)


def _unknown_view(obj: object, _quiet: bool) -> object:  # noqa: FBT001
    """Refuse a value nobody can tell the private fields of."""
    raise _refuse(obj)


_AS_PLAIN: Final[tuple[tuple[type, Callable[[Any], object]], ...]] = (
    (str, str.__str__),
    (int, int.__int__),
    (float, float.__float__),
    (
        datetime,
        lambda obj: datetime(
            obj.year,
            obj.month,
            obj.day,
            obj.hour,
            obj.minute,
            obj.second,
            obj.microsecond,
            obj.tzinfo,
            fold=obj.fold,
        ),
    ),
    (date, lambda obj: date(obj.year, obj.month, obj.day)),
    (
        time,
        lambda obj: time(
            obj.hour,
            obj.minute,
            obj.second,
            obj.microsecond,
            obj.tzinfo,
            fold=obj.fold,
        ),
    ),
)
"""Each scalar type with how to copy a subclass of it as the type itself."""


def _leaf_view(obj: object, _quiet: bool) -> object:  # noqa: FBT001
    """Return a single value, a dataclass one as its plain scalar.

    ``to_json`` would write such a dataclass as its fields.
    """
    if is_dataclass(obj):
        for kind, plain in _AS_PLAIN:
            if isinstance(obj, kind):
                return plain(obj)
    return obj


def _enum_view(obj: Enum, quiet: bool) -> object:  # noqa: FBT001
    """Return the view of an `Enum`: the view of its value.

    Raises:
        TypeError: Its value leads back to an `Enum` already met that is
            not a str, an int or a float.
    """
    value = _enum_value(obj)
    if isinstance(value, Enum):
        msg = f"{CIRCULAR} detected"
        raise TypeError(msg)
    return public_view(value, quiet=quiet)


_VIEWS: Final[dict[str, Callable[[Any, bool], object]]] = {
    "leaf": _leaf_view,
    "enum": _enum_view,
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


def _weak_cache[K: type, V](function: Callable[[K], V]) -> Callable[[K], V]:
    """Cache `function` by class, holding each class weakly.

    A class made at run time, such as a model or an `Enum` built per call,
    is still freed. A class is found by its identity, never hashed, so a
    class that cannot be hashed or raises when hashed is cached too.
    """
    results: dict[int, tuple[ref[K], V]] = {}

    def forget(reference: ref[K], key: int) -> None:
        entry = results.get(key)
        if entry is not None and entry[0] is reference:
            del results[key]

    def cached(kind: K) -> V:
        entry = results.get(id(kind))
        if entry is not None and entry[0]() is kind:
            return entry[1]
        result = function(kind)
        results[id(kind)] = (ref(kind, partial(forget, key=id(kind))), result)
        return result

    return cached


@_weak_cache
def runs_user_code(kind: type) -> bool:
    """Return whether writing the pydantic class `kind` runs code its author declared.

    A computed field, a `field_serializer`, a `model_serializer`, a
    `PlainSerializer` or `WrapSerializer` in a field's annotation, an
    `exclude_if` predicate, a `json_encoders` entry, or a serializer a
    type declares in its own `__get_pydantic_core_schema__`, on `kind` or
    on a pydantic class a field of it declares. A serializer pydantic
    builds for its own types, such as a `Sequence` or a `Path`, is not
    one.
    """
    pending: list[type] = [kind]
    seen: set[int] = set()
    held: list[type] = []
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        held.append(current)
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
        if _schema_runs_code(
            getattr(current, "__pydantic_core_schema__", None)
        ):
            return True
    return False


_PYDANTIC_MODULES: Final = frozenset(
    {"pydantic", "pydantic_core", "operator", "builtins"}
)
"""The top modules of the serializers pydantic builds for its own types.

A builtin, such as `int` for a `ByteSize`, runs no code of the author.
"""


def _schema_runs_code(schema: object) -> bool:
    """Return whether writing with the pydantic core schema `schema` calls user code.

    An `exclude_if` predicate, a computed field, or a serializer function
    from outside pydantic, such as one a `json_encoders` entry or a type's
    own `__get_pydantic_core_schema__` declares.
    """
    pending = [schema]
    seen: dict[int, object] = {}
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen[id(node)] = node
        if isinstance(node, dict):
            if node.get("serialization_exclude_if") or (
                node.get("type") != "computed-field"
                and node.get("computed_fields")
            ):
                return True
            serialization = node.get("serialization")
            if isinstance(serialization, dict) and _foreign(
                serialization.get("function")
            ):
                return True
            pending.extend(node.values())
        elif isinstance(node, list | tuple):
            pending.extend(node)
    return False


def _foreign(function: object) -> bool:
    """Return whether `function` is code from outside pydantic and the builtins."""
    if function is None:
        return False
    module = getattr(function, "__module__", None) or ""
    return module.partition(".")[0] not in _PYDANTIC_MODULES


def _declares_serializer(found: list[object], classes: list[type]) -> bool:
    """Return whether the annotations in `found` declare a serializer.

    Looks through `Annotated` metadata, type arguments and `type` aliases
    at any depth. Each pydantic class met goes to `classes`.
    """
    seen: dict[int, object] = {}
    while found:
        annotation = found.pop()
        if id(annotation) in seen:
            continue
        seen[id(annotation)] = annotation
        if isinstance(annotation, PlainSerializer | WrapSerializer):
            return True
        if isinstance(annotation, type) and _is_pydantic(annotation):
            classes.append(annotation)
        alias = get_origin(annotation) or annotation
        if isinstance(alias, TypeAliasType):
            found.append(alias.__value__)
        found.extend(get_args(annotation))
        found.extend(getattr(annotation, "__metadata__", ()))
    return False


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
    `RootModel` is named by what it holds, as pydantic names it. A field
    left unset is passed over. None when there is none. A value met
    again inside itself ends that branch. The walk keeps its own stack, so
    no nesting depth raises.

    `custom` gets an item when writing a pydantic object in it runs code of
    its own. `unsure` gets one when a dataclass or a pydantic object sits
    where an `exclude=` cannot reach, such as in a set or a mapping that is
    not a dict, when a dict key holds more than single values, when an
    iterator sits anywhere, or when the `exclude=` would name a key
    ``__all__`` inside a pydantic object, which pydantic reads as every
    entry. A key ``__all__`` outside any pydantic object, or with nothing
    to leave out below it, is plain data.
    """
    root: dict[object, object] = {}
    entered: list[
        tuple[dict[object, object], dict[object, object] | None, object, bool]
    ] = []
    path: set[int] = set()
    stack: _Stack = [(False, obj, None, None, False)]
    while stack:
        leaving, value, parent, key, inside = stack.pop()
        if leaving:
            path.discard(id(value))
            continue
        keyed_inside = inside
        value = _enum_value(value)
        if isinstance(value, RootModel):
            inside = True
            value = _enum_value(_root_value(value, custom))
        if value is _CYCLE or isinstance(value, Enum) or id(value) in path:
            continue
        inside = inside or _shape(value) == "pydantic"
        held = _held(value, custom, unsure)
        if held is None:
            continue
        node: dict[object, object] = root if parent is None else {}
        if parent is not None:
            parent[key] = node
        entered.append((node, parent, key, keyed_inside))
        path.add(id(value))
        stack.append((True, value, None, None, inside))
        _visit(value, held, node, stack, inside=inside)
    for node, parent, key, _ in reversed(entered):
        if not node and parent is not None:
            del parent[key]
    if any(
        key == _EVERY and keyed_inside and parent is not None and key in parent
        for _, parent, key, keyed_inside in entered
    ):
        unsure.append(True)
    return root or None


def _root_value(value: RootModel[Any], custom: list[bool]) -> object:
    """Return what the `RootModel` `value` holds, through any `RootModel` inside.

    pydantic applies an `exclude=` to that value itself, never under a key
    ``root``. `custom` gets an item when writing one of them runs code of
    its own. `_CYCLE` when one holds itself, which pydantic refuses when
    it writes it.
    """
    current: object = value
    seen: dict[int, object] = {}
    while isinstance(current, RootModel):
        if id(current) in seen:
            return _CYCLE
        seen[id(current)] = current
        if runs_user_code(type(current)):
            custom.append(True)
        current = current.root
    return current


_CYCLE: Final = object()
"""What `_root_value` returns for a `RootModel` that holds itself."""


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
    dataclass_fields = _shape(value) in {"dataclass", "pydantic"} and (
        is_dataclass(value)
    )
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
        return _pydantic_held(obj, kind)
    if shape == "dataclass":
        return {field.name: _field(obj, field.name) for field in fields(obj)}
    if _holds_fields(obj):
        unsure.append(True)
    return None


def _pydantic_held(obj: Any, kind: type) -> dict[object, object]:  # noqa: ANN401
    """Return what the pydantic object `obj` writes as its fields, as pydantic reads them.

    A declared field comes from the instance's own values, never from an
    attribute lookup, and an extra from its extras. A field pydantic always
    leaves out, `Field(exclude=True)`, is passed over. A field it may leave
    out, by `exclude_if`, is kept.
    """
    declared: dict[str, Any] = getattr(kind, "__pydantic_fields__", {})
    held: dict[object, object] = {}
    if is_dataclass(obj):
        for field in fields(obj):
            info = declared.get(field.name)
            if info is None or info.exclude is not True:
                held[field.name] = _field(obj, field.name)
    else:
        values: dict[str, object] = getattr(obj, "__dict__", {})
        for name, info in declared.items():
            if info.exclude is not True:
                held[name] = values.get(name, _MISSING)
    extra: dict[str, object] | None = getattr(obj, "__pydantic_extra__", None)
    for name, value in (extra or {}).items():
        held.setdefault(name, value)
    return held


def _field(obj: object, name: str) -> object:
    """Return the field `name` of `obj`, `_MISSING` when unset.

    A dataclass field named with a leading ``_`` is never read, as
    `public_fields` never reads one: it is `_MISSING` too.
    """
    if is_dataclass(obj):
        if name.startswith("_"):
            return _MISSING
        public = _public_read(obj)
        if name in public:
            return public[name]
    return getattr(obj, name, _MISSING)


def _holds_fields(obj: object) -> bool:
    """Return whether `obj` holds a dataclass, a pydantic object or an iterator.

    Looks through every shape `public_view` walks, with its own stack and
    passing over a value met twice.
    """
    pending: list[Any] = [obj]
    seen: dict[int, object] = {}
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen[id(value)] = value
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
# them, never what that code returns: that is written as pydantic writes
# it, fields with a leading `_` included. 0.47.0 writes any other object that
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

_MARKS: Final = re.compile(rb"[Z+-]")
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


def _plain_enum(kind: type) -> bool:
    """Return whether `kind` is an `Enum` whose every value is a plain scalar.

    Only an `Enum` is cached, so no other class is kept. Removed in 0.48.0.
    """
    return issubclass(kind, Enum) and _plain_values(kind)


@_weak_cache
def _plain_values(kind: type[Enum]) -> bool:
    """Return whether every value of the `Enum` `kind` is a plain scalar.

    Removed in 0.48.0.
    """
    return all(map(_plain_member, kind))


def _plain_member(member: Enum) -> bool:
    """Return whether ``to_json`` writes the `Enum` member as 0.45.7 did.

    Its value is a plain scalar. A str, int or float member, which 0.45.7
    wrote as its own content, holds that content as its value. Removed in
    0.48.0.
    """
    value = member.value
    if not _is_any(type(value), _PLAIN_VALUES):
        return False
    content = _as_base(member)
    return content is _MISSING or (
        type(content) is type(value) and repr(content) == repr(value)
    )


_PLAIN_VALUES: Final = (str, int, float, bool, type(None))
"""The types of `Enum` value ``to_json`` writes as 0.45.7 did. Removed in 0.48.0."""


def _is_any(kind: type, kinds: tuple[type, ...]) -> bool:
    """Return whether `kind` is one of `kinds`, never hashing it. Removed in 0.48.0."""
    return any(kind is each for each in kinds)


def _finite_plain_default(obj: object) -> object:
    """Encode a ``UUID`` or an ``Enum``, writing a non-finite float as ``None``.

    Removed in 0.48.0.
    """
    return finite(plain_default(obj))


def _suspect(written: bytes, found: set[type], keys: set[type]) -> bool:
    """Whether `written` may hold a value 0.45.7 wrote so it reads back differently.

    That is a UTC or offset `datetime` or `time`, looked for only when
    `found` holds one, or a `None` key, which ``to_json`` writes as a
    non-finite float key too, looked for only when `keys` holds one. Plain
    text can look the same, which only costs the check that follows. Each
    search first looks for one byte, which is fast. Removed in 0.48.0.
    """
    if (_NONE in keys or float in keys) and b'"None":' in written:
        return True
    return (datetime in found or time in found) and _offset_text(written)


def _offset_text(written: bytes) -> bool:
    """Whether `written` may hold a `datetime` or `time` with a UTC offset.

    Removed in 0.48.0.
    """
    if len(written) < _SHORT and _MARKS.search(written) is None:
        return False
    if b"Z" in written and b'Z"' in written:
        return True
    if b"+" not in written and b"-" not in written:
        return False
    match = _CLOCK.search(written)
    while match is not None:
        if written[match.start() - 3 : match.start() - 2] in (b"+", b"-"):
            return True
        match = _CLOCK.search(written, match.end())
    return False


_NONE: Final = type(None)
"""The type of `None`. Removed in 0.48.0."""


def _standard(obj: object, default: Callable[[object], object]) -> bytes:
    """Serialize exactly as 0.45.7 did, a non-finite float as `null`.

    The first value 0.45.7 could not write decides the error, as before.
    Removed in 0.48.0.

    Raises:
        TypeError: `obj` holds itself or a value `default` refuses.
        ValueError: A dict key is a non-finite float.
        RecursionError: `obj` is nested deeper than 0.45.7 wrote.
    """
    return _dumps(obj, default)


def _dumps(obj: object, default: Callable[[object], object]) -> bytes:
    """Serialize as 0.45.7 did. Removed in 0.48.0.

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


_UNSURE: Final = object()
"""What `_first_refusal` returns when 0.45.7 may have raised something else."""


def _first_refusal(
    obj: object, default: Callable[[object], object]
) -> TypeError | None:
    """Return the `TypeError` 0.45.7 raised for `obj`, without writing it.

    Visits `obj` in the order the standard library writes it and stops at
    the first value it refuses: one `default` refuses, a dict key that is
    not a str, an int, a float, a bool or None, or a value that holds
    itself. Each value is looked inside once, however many times it is
    held, so a value shared many times costs no more than its distinct
    parts. None when 0.45.7 raised no `TypeError`, or something else may
    have come first, such as a non-finite float. Removed in 0.48.0.
    """
    try:
        found = _Refusals(default).visit(obj)
    except RecursionError:
        return None
    return found if isinstance(found, TypeError) else None


class _Refusals:
    """The walk of `_first_refusal`. Removed in 0.48.0."""

    __slots__ = ("_default", "_done", "_kept", "_path")

    def __init__(self, default: Callable[[object], object]) -> None:
        self._default = default
        self._done: set[int] = set()
        self._path: set[int] = set()
        self._kept: list[object] = []

    def visit(self, value: object) -> object:
        """Return the first refusal in `value`, `_UNSURE`, or None."""
        if isinstance(value, str | int) or value is None:
            return None
        if isinstance(value, float):
            return None if math.isfinite(value) else _UNSURE
        if id(value) in self._done:
            return None
        if id(value) in self._path:
            return TypeError(f"{CIRCULAR} detected")
        self._path.add(id(value))
        self._kept.append(value)
        if isinstance(value, dict):
            found = self._mapping(value)
        elif isinstance(value, list | tuple):
            found = next(filter(None, map(self.visit, value)), None)
        else:
            found = self._converted(value)
        if found is None:
            self._path.discard(id(value))
            self._done.add(id(value))
        return found

    def _mapping(self, value: dict[object, object]) -> object:
        """Return the first refusal in a dict, keys included."""
        for key, item in value.items():
            if isinstance(key, float) and not math.isfinite(key):
                return _UNSURE
            if not isinstance(key, str | int | float) and key is not None:
                return TypeError(
                    "keys must be str, int, float, bool or None, "
                    f"not {type(key).__name__}"
                )
            found = self.visit(item)
            if found is not None:
                return found
        return None

    def _converted(self, value: object) -> object:
        """Return the first refusal in what `default` turns `value` into."""
        try:
            converted = self._default(value)
        except TypeError as error:
            return error
        except Exception:  # noqa: BLE001
            return _UNSURE
        self._kept.append(converted)
        return self.visit(converted)


_Fast: TypeAlias = tuple[object, set[type], set[type]]  # noqa: UP040
"""What `_fast` writes, with the types it holds and the types of its keys."""


def _fast(
    obj: object, accepted: frozenset[type], reads: _Fields
) -> _Fast | None:
    """Return what ``to_json`` writes as 0.45.7 did, or None to take the slow path.

    That is `obj` itself, or its view with each plain dataclass turned into
    its public fields and each subclass of a plain type into that type,
    when every type in it is plain, in `accepted`, an `Enum` of plain
    values, or a pydantic dataclass that writes the same as its fields,
    and when every dict key in it is one 0.45.7 wrote. The fields read go
    to `reads`. The types the value holds and those of its keys come with
    it. Removed in 0.48.0.
    """
    scan = _scan(obj)
    if scan is None:
        return None
    found, keys = scan
    extra = found - _PLAIN
    if not extra or all(
        kind in accepted or _plain_enum(kind) or _plain_leaf(kind)
        for kind in extra
    ):
        return None if _odd_keys(keys) else (obj, found, keys)
    if not all(_viewable(kind, accepted) for kind in extra):
        return None
    view = _plain_view(obj, accepted, reads)
    if view is None:
        return None
    rescan = _scan(view)
    return None if rescan is None else (view, *rescan)


def _odd_keys(keys: set[type]) -> bool:
    """Return whether a dict key type in `keys` is one 0.45.7 refused.

    A tuple, a `UUID`, a date or time, or an `Enum` that is not a str or
    an int. Removed in 0.48.0.
    """
    return not keys <= _KEYS and any(
        kind not in _KEYS
        and not (issubclass(kind, Enum) and issubclass(kind, str | int))
        for kind in keys
    )


_SUBCLASSED: Final = (dict, list, tuple, str, int, float)
"""The plain types whose subclasses 0.45.7 wrote as the type itself.

Removed in 0.48.0.
"""


def _plain_leaf(kind: type) -> bool:
    """Return whether `kind` subclasses a str, an int or a float, written as that type.

    ``to_json`` writes a value of it as 0.45.7 did. Removed in 0.48.0.
    """
    return issubclass(kind, str | int | float) and _plain_subclass(kind)


@_weak_cache
def _plain_subclass(kind: type) -> bool:
    """Return whether `kind` is a subclass of a plain type written as that type.

    Not an `Enum`, a dataclass or a pydantic object, and no class it comes
    from, short of the plain type, defines a method that a writer could
    call to read it. Removed in 0.48.0.
    """
    if (
        not issubclass(kind, _SUBCLASSED)
        or issubclass(kind, Enum)
        or is_dataclass(kind)
        or _is_pydantic(kind)
    ):
        return False
    watched = next(names for base, names in _WATCHED if issubclass(kind, base))
    return all(
        current in _TRUSTED or watched.isdisjoint(vars(current))
        for current in kind.__mro__
    )


_TRUSTED: Final = frozenset(
    {object, dict, list, tuple, str, int, float, OrderedDict, defaultdict}
)
"""The classes whose own methods a writer reads as 0.45.7 did.

Removed in 0.48.0.
"""

_READ_ANY: Final = frozenset(
    {
        "__bool__",
        "__class__",
        "__contains__",
        "__getattr__",
        "__getattribute__",
        "__getitem__",
        "__iter__",
        "__len__",
        "__reversed__",
    }
)
"""The methods a writer could call to read a value of any plain type."""

_READ_NUMBER: Final = _READ_ANY | {
    "__abs__",
    "__eq__",
    "__float__",
    "__format__",
    "__hash__",
    "__index__",
    "__int__",
    "__repr__",
    "__str__",
    "__trunc__",
    "as_integer_ratio",
    "is_integer",
}
"""The methods a writer could call to read an int or a float."""

_WATCHED: Final[tuple[tuple[type, frozenset[str]], ...]] = (
    (dict, _READ_ANY | {"get", "items", "keys", "values"}),
    (list, _READ_ANY),
    (tuple, _READ_ANY),
    (
        str,
        _READ_ANY
        | {"__eq__", "__format__", "__hash__", "__repr__", "__str__", "encode"},
    ),
    (int, _READ_NUMBER),
    (float, _READ_NUMBER),
)
"""For each plain type, the methods a subclass must leave alone to be written as it.

Removed in 0.48.0.
"""


def _viewable(kind: type, accepted: frozenset[type]) -> bool:
    """Return whether `_PlainView` may turn a value of `kind` as 0.45.7 wrote it.

    Removed in 0.48.0.
    """
    if kind in accepted or _plain_enum(kind) or _plain_subclass(kind):
        return True
    if accepted is not _FAST or not is_dataclass(kind):
        return False
    return not _is_pydantic(kind) or _pydantic_plain(kind) is not None


_Check: TypeAlias = Callable[[object], bool]  # noqa: UP040
"""Whether a field value is written the same by its field and as it is."""

_Checks: TypeAlias = dict[str, _Check | None]  # noqa: UP040
"""For each field of a pydantic dataclass, its check, None when any value is."""

_PLAIN_CONFIG: Final = frozenset(
    {
        "arbitrary_types_allowed",
        "frozen",
        "revalidate_instances",
        "strict",
        "title",
        "use_attribute_docstrings",
        "validate_assignment",
        "validate_default",
    }
)
"""The pydantic settings that never change what a pydantic dataclass writes."""

_EXACT: Final = (str, int, float, bool)
"""The field types whose value must have that exact type to be written the same."""


@_weak_cache
def _pydantic_plain(kind: type) -> _Checks | None:
    """Return the checks under which the pydantic dataclass `kind` writes as its fields.

    None when it never does: it runs code of its own, names, adds or leaves
    out a field, has a setting that changes what it writes, or a field type
    whose serializer may turn its value. A field typed `Any` keeps its
    value. A field typed str, int, float or bool, or that or None, keeps a
    value of that exact type, and one typed a list of one of them a list
    of such values. Removed in 0.48.0.
    """
    if not is_dataclass(kind) or runs_user_code(kind):
        return None
    config = getattr(kind, "__pydantic_config__", None) or {}
    if not set(config) <= _PLAIN_CONFIG:
        return None
    declared: dict[str, Any] = getattr(kind, "__pydantic_fields__", {})
    names = [field.name for field in fields(kind)]
    if set(names) != set(declared):
        return None
    checks: _Checks = {}
    for name in names:
        info = declared[name]
        if (
            name.startswith("_")
            or info.alias is not None
            or info.serialization_alias is not None
            or info.exclude is not None
            or getattr(info, "exclude_if", None) is not None
        ):
            return None
        allowed = _field_types(info.annotation)
        if allowed is False:
            return None
        checks[name] = allowed
    return checks


def _field_types(annotation: object) -> _Check | Literal[False] | None:
    """Return the check a value of a field typed `annotation` must pass, None for any.

    False for a type whose serializer may turn a value. Removed in 0.48.0.
    """
    if annotation is Any:
        return None
    origin = get_origin(annotation)
    args = get_args(annotation)
    if annotation in _EXACT:
        return partial(_is_exactly, (cast("type", annotation),))
    if origin in {Union, UnionType} and len(args) == 2 and type(None) in args:  # noqa: PLR2004
        inner = args[0] if args[1] is type(None) else args[1]
        if inner in _EXACT:
            return partial(_is_exactly, (inner, type(None)))
    if origin is list and len(args) == 1 and args[0] in _EXACT:
        return partial(_all_exactly, args[0])
    return False


def _is_exactly(kinds: tuple[type, ...], value: object) -> bool:
    """Return whether `value` is exactly of one of `kinds`. Removed in 0.48.0."""
    return _is_any(type(value), kinds)


def _all_exactly(kind: type, value: object) -> bool:
    """Return whether `value` is a list of values exactly of `kind`. Removed in 0.48.0."""
    return type(value) is list and all(
        type(item) is kind for item in cast("list[object]", value)
    )


def _fits(values: dict[str, object], checks: _Checks) -> bool:
    """Return whether each field value passes its check. Removed in 0.48.0."""
    return all(
        check is None or check(values.get(name))
        for name, check in checks.items()
    )


def _as_base(value: object) -> object:
    """Return a str, int or float subclass value as that type, else `_MISSING`.

    Removed in 0.48.0.
    """
    for base, copy in _BASE_COPY.items():
        if isinstance(value, base):
            return copy(value)
    return _MISSING


_BASE_COPY: Final[dict[type, Callable[[Any], object]]] = {
    str: str.__str__,
    int: int.__int__,
    float: float.__float__,
}
"""How to copy a subclass value as its base type, never calling its own code."""


def _plain_view(
    obj: object, accepted: frozenset[type], reads: _Fields
) -> object | None:
    """Return the `_PlainView` of `obj`, or None when it refuses.

    Removed in 0.48.0.
    """
    try:
        view = _PlainView(accepted, reads).view(obj)
    except Exception:  # noqa: BLE001
        return None
    return None if view is _REFUSED else view


_REFUSED: Final = object()
"""What `_PlainView` returns for a value the fast path leaves alone.

Removed in 0.48.0.
"""

_KEPT: Final = frozenset(
    {str, int, float, bool, type(None), UUID, datetime, date, time}
)
"""The types `_PlainView` keeps as they are without a second look.

Removed in 0.48.0.
"""

_KEPT_PLAIN: Final = frozenset({str, int, float, bool, type(None), UUID})
"""The same, for the writer that refused a date or time. Removed in 0.48.0."""


_KEEP, _REFUSE, _MAPPING, _LIST, _TUPLE, _RECORD = range(6)
"""How `_PlainView` turns a value of a class: kept, refused, or looked inside."""


def _how(kind: type, accepted: frozenset[type]) -> int:
    """Return how `_PlainView` turns a value of `kind`, one of `_KEEP` to `_RECORD`.

    Removed in 0.48.0.
    """
    records = accepted is _FAST
    if (
        kind in (_KEPT if records else _KEPT_PLAIN)
        or kind in accepted
        or _plain_enum(kind)
        or _plain_leaf(kind)
    ):
        return _KEEP
    if _is_pydantic(kind):
        plain = records and _pydantic_plain(kind) is not None
        return _RECORD if plain else _REFUSE
    for base, how in ((dict, _MAPPING), (list, _LIST), (tuple, _TUPLE)):
        if issubclass(kind, base):
            return how if kind is base or _plain_subclass(kind) else _REFUSE
    if is_dataclass(kind) and not issubclass(kind, _SCALARS):
        return _RECORD if records else _REFUSE
    return _REFUSE


@_weak_cache
def _how_fast(kind: type) -> int:
    """Return `_how` for the writer that wrote a dataclass. Removed in 0.48.0."""
    return _how(kind, _FAST)


@_weak_cache
def _how_plain(kind: type) -> int:
    """Return `_how` for the writer that refused a dataclass. Removed in 0.48.0."""
    return _how(kind, _FAST_PLAIN)


_ITEMS: Final = methodcaller("items")
"""Return the items of a dict, by its own `items`. Removed in 0.48.0."""

_KEY: Final = itemgetter(0)
"""Return the key of a dict item. Removed in 0.48.0."""

_VALUE: Final = itemgetter(1)
"""Return the value of a dict item. Removed in 0.48.0."""

_BASE_HOW: Final[dict[type, int]] = {
    dict: _MAPPING,
    list: _LIST,
    tuple: _TUPLE,
}
"""How `_PlainView` turns the plain containers, looked up first."""


@_weak_cache
def _public_names(kind: type) -> tuple[str, ...]:
    """Return the names of the fields of the dataclass `kind` without a leading ``_``.

    Removed in 0.48.0.
    """
    return tuple(
        field.name
        for field in fields(cast("DataclassInstance", kind))
        if not field.name.startswith("_")
    )


def _plain_key_enum(kind: type) -> bool:
    """Return whether `kind` is a str or int `Enum` key ``to_json`` writes as 0.45.7 did.

    Removed in 0.48.0.
    """
    return (
        issubclass(kind, Enum)
        and issubclass(kind, str | int)
        and _plain_enum(kind)
    )


class _PlainView:
    """A value with each plain dataclass turned into its public fields.

    A subclass of a dict, a list or a tuple becomes that type, and a
    pydantic dataclass that writes the same as its fields becomes its
    fields. `view` returns `_REFUSED` when the value holds any other
    pydantic object, itself, a dict key 0.45.7 refused, or any other type
    that is neither in `accepted`, an `Enum` of plain values, nor a
    subclass of a str, an int or a float, at any depth. A dataclass is
    refused when `accepted` is not `_FAST`. Each value is looked inside
    once, however many times it is held, and the walk ends at the first
    refusal. A field named with a leading ``_`` is never read. Removed in
    0.48.0.
    """

    __slots__ = ("_how", "_kept", "_reads", "_views", "_walking")

    def __init__(self, accepted: frozenset[type], reads: _Fields) -> None:
        self._reads = reads
        records = accepted is _FAST
        self._how = _how_fast if records else _how_plain
        self._kept = _KEPT if records else _KEPT_PLAIN
        self._views: dict[int, tuple[object, object]] = {}
        self._walking: dict[int, object] = {}

    def view(self, value: Any) -> object:  # noqa: ANN401
        """Return the view of `value`, or `_REFUSED`.

        Raises:
            Exception: A class in `value` cannot be hashed, or raises when
                hashed, or a field read raises.
            RecursionError: `value` is nested too deep.
        """
        kind = type(value)
        how = _BASE_HOW.get(kind)
        if how is None:
            how = self._how(kind)
        if how == _KEEP:
            return value
        if how == _REFUSE:
            return _REFUSED
        known = self._views.get(id(value))
        if known is not None:
            return known[1]
        if id(value) in self._walking:
            return _REFUSED
        self._walking[id(value)] = value
        result = self._inside(value, kind, how)
        if result is not _REFUSED:
            del self._walking[id(value)]
            self._views[id(value)] = (value, result)
        return result

    def _inside(self, value: Any, kind: type, how: int) -> object:  # noqa: ANN401
        """Return the view of a dict, a list, a tuple or a dataclass."""
        if how == _MAPPING:
            return self._mapping(value)
        if how == _LIST:
            return self._items(list(list.__iter__(value)))
        if how == _TUPLE:
            return self._items(list(tuple.__iter__(value)))
        return self._record(value, kind)

    def _batch(self, values: list[Any]) -> list[Any] | None:
        """Return the views of `values` at once when they need no walk, else None.

        That is when each is kept as it is, or when all are containers of
        one kind holding only values kept as they are.
        """
        kinds = set(map(type, values))
        if kinds <= self._kept:
            return values
        if len(kinds) != 1:
            return None
        kind = kinds.pop()
        how = _BASE_HOW.get(kind)
        if how is None:
            how = self._how(kind)
        if how in {_LIST, _TUPLE}:
            each = list.__iter__ if how == _LIST else tuple.__iter__
            inner = list(map(list, map(each, values)))
            if set(map(type, chain.from_iterable(inner))) <= self._kept:
                return inner
        elif how == _MAPPING:
            pairs = list(map(list, map(_ITEMS, values)))
            flat = list(chain.from_iterable(pairs))
            if (
                set(map(type, map(_KEY, flat))) <= _KEYS
                and set(map(type, map(_VALUE, flat))) <= self._kept
            ):
                return list(map(dict, pairs))
        return None

    def _mapping(self, value: Any) -> object:  # noqa: ANN401
        """Return the view of a dict, or `_REFUSED`."""
        pairs = list(value.items())
        keys = list(map(_KEY, pairs))
        if set(map(type, keys)) <= _KEYS:
            batch = self._batch(list(map(_VALUE, pairs)))
            if batch is not None:
                return dict(zip(keys, batch, strict=True))
        mapping: dict[object, object] = {}
        for key, item in pairs:
            key_kind = type(key)
            if key_kind not in _KEYS and not _plain_key_enum(key_kind):
                return _REFUSED
            inner = item if type(item) in self._kept else self.view(item)
            if inner is _REFUSED:
                return _REFUSED
            mapping[key] = inner
        return mapping

    def _items(self, values: list[object]) -> object:
        """Return the view of what a list or a tuple holds, or `_REFUSED`."""
        batch = self._batch(values)
        if batch is not None:
            return batch
        items: list[object] = []
        for item in values:
            inner = item if type(item) in self._kept else self.view(item)
            if inner is _REFUSED:
                return _REFUSED
            items.append(inner)
        return items

    def _record(self, value: object, kind: type) -> object:
        """Return the public fields of a plain dataclass, or `_REFUSED`."""
        entry = self._reads.get(id(value))
        if entry is not None and entry[0] is value:
            values = entry[1]
        else:
            values = {
                name: getattr(value, name, _MISSING)
                for name in _public_names(kind)
            }
            self._reads[id(value)] = (value, values)
        if _is_pydantic(kind) and not _fits(
            values, cast("_Checks", _pydantic_plain(kind))
        ):
            return _REFUSED
        record: dict[object, object] = {}
        for name, item in values.items():
            if item is _MISSING:
                return _REFUSED
            inner = item if type(item) in self._kept else self.view(item)
            if inner is _REFUSED:
                return _REFUSED
            record[name] = inner
        return record


_KEYS: Final = frozenset({str, int, float, bool, type(None)})
"""The dict key types 0.45.7 wrote, besides a str or int `Enum`.

Removed in 0.48.0.
"""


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
    outer = _READ.get()
    try:
        return _write_once(obj, default, accepted, ascii_only=ascii_only)
    finally:
        state = _READ.get()
        if state is not outer:
            _READ.set(outer)
            if state is not None and hasattr(state, "kinds"):
                _emit(state.kinds)


def _write_once(
    obj: object,
    default: Callable[[object], object],
    accepted: frozenset[type],
    *,
    ascii_only: bool,
) -> bytes:
    """Return what `_write` writes, each dataclass field read once.

    Removed in 0.48.0.

    Raises:
        TypeError: `obj` holds itself or a value with no JSON form.
        ValueError: A dict key is a non-finite float.
    """
    reads: _Fields = {}
    fast = _fast(obj, accepted, reads)
    if fast is None:
        _start_reads(reads)
        refused = _first_refusal(obj, default)
        if refused is not None:
            raise refused
        return _slow(obj, default, ascii_only=ascii_only)
    view, found, keys = fast
    try:
        written = to_json(
            view,
            inf_nan_mode="null",
            fallback=unknown,
            ensure_ascii=ascii_only,
        )
    except ValueError:
        _start_reads(reads)
        return _slow(obj, default, ascii_only=ascii_only)
    if not _suspect(written, found, keys):
        return written
    _start_reads(reads)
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
        return _standard(obj, default)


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
        _warn(_unverified(obj))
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
        _warn(_unverified(obj))
        return released
    return _released(obj, default, written, released)


def _unverified(obj: object) -> set[str]:
    """Return the warnings for `obj` when its 0.47.0 form cannot be built here.

    A pydantic dataclass accounts for its own part. Any other kind alone
    cannot be shown to account for the difference, so the general one
    comes with it. Removed in 0.48.0.
    """
    kinds = _changes(obj)
    return kinds if "pydantic-dataclass" in kinds else kinds | {""}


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
    before = json.loads(released, object_pairs_hook=_object)
    after = json.loads(written, object_pairs_hook=_object)
    if _same_form(before, after):
        return written
    _warn(_causes(obj, before, after))
    return released


class _Repeated(list[list[object]]):
    """A JSON object that holds a key twice, read back as its pairs in order.

    Removed in 0.48.0.
    """

    __slots__ = ()


def _object(pairs: list[tuple[str, object]]) -> object:
    """Return a JSON object read back as a dict, or as `_Repeated` when a key repeats.

    Removed in 0.48.0.
    """
    read = dict(pairs)
    if len(read) == len(pairs):
        return read
    return _Repeated([key, value] for key, value in pairs)


def _causes(obj: object, before: object, after: object) -> set[str]:
    """Return the warnings for `obj`, read back as `before` in 0.45.7 and `after` in 0.47.0.

    Each kind `_changes` names, and the general one when those kinds do
    not account for the whole difference. A pydantic dataclass that reads
    back differently accounts for its own part. Removed in 0.48.0.
    """
    kinds = _changes(obj)
    if "pydantic-dataclass" in kinds or _explains(kinds, before, after):
        return kinds
    return kinds | {""}


_TIME_END: Final = re.compile(
    r"(\d\d:\d\d(?::\d\d(?:\.\d+)?)?[+-]\d\d:\d\d)(?::\d\d(?:\.\d+)?)?$"
)
"""The end of a date and time or a time with a UTC offset, its seconds apart.

Removed in 0.48.0.
"""


def _explains(kinds: set[str], before: object, after: object) -> bool:
    """Return whether the changes in `kinds` alone turn `before` into `after`.

    Both read-back values are read as if only those changes were made, then
    compared type by type. Removed in 0.48.0.
    """
    return bool(kinds) and _same_form(before, after, kinds)


def _as_changed(text: str, kinds: set[str]) -> str:
    """Return the read-back `text` with each change in `kinds` made.

    Removed in 0.48.0.
    """
    match = _TIME_END.search(text)
    if match is None:
        return text
    changed = text[: match.start()] + (
        match.group(1) if "offset-seconds" in kinds else match.group(0)
    )
    if "utc" in kinds and changed.endswith("+00:00"):
        changed = changed[:-6] + "Z"
    return changed


def _changed_keys(
    value: dict[str, object], kinds: set[str]
) -> dict[str, object]:
    """Return the read-back dict `value` with its keys as `kinds` changes them.

    Removed in 0.48.0.
    """
    if "none-key" not in kinds or "null" not in value:
        return value
    return {
        "None" if key == "null" else key: item for key, item in value.items()
    }


def _same_form(
    first: object, second: object, kinds: set[str] | None = None
) -> bool:
    """Return whether two read-back JSON values are the same, type by type.

    `True`, `1` and `1.0` differ, at any depth. With `kinds`, both are read
    as if each change in it were made. The walk keeps its own stack.
    Removed in 0.48.0.
    """
    pending: list[tuple[object, object]] = [(first, second)]
    while pending:
        left, right = pending.pop()
        if not _same_step(left, right, kinds, pending):
            return False
    return True


def _same_step(
    left: object,
    right: object,
    kinds: set[str] | None,
    pending: list[tuple[object, object]],
) -> bool:
    """Return whether `left` and `right` may be the same, stacking what they hold.

    Removed in 0.48.0.
    """
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        if kinds:
            left, right = (
                _changed_keys(left, kinds),
                _changed_keys(right, kinds),
            )
        same = left.keys() == right.keys()
        if same:
            pending.extend((left[key], right[key]) for key in left)
        return same
    if isinstance(left, list) and isinstance(right, list):
        same = len(left) == len(right)
        if same:
            pending.extend(zip(left, right, strict=True))
        return same
    if kinds and isinstance(left, str) and isinstance(right, str):
        return _as_changed(left, kinds) == _as_changed(right, kinds)
    return left == right


def _warn(kinds: set[str]) -> None:
    """Warn with `Grelmicro047Warning` for each kind of value in `kinds`.

    In a write, the warnings wait until the write has ended and cleared
    its own state, so nothing a warning handler runs sees that state.
    Removed in 0.48.0.
    """
    state = _READ.get()
    if state is None:
        _emit(kinds)
    elif hasattr(state, "kinds"):
        state.kinds |= kinds
    else:
        state.kinds = set(kinds)


_SILENT: Final[ContextVar[bool]] = ContextVar("_SILENT", default=False)
"""Whether a write in this context warns nothing. Removed in 0.48.0."""


@contextmanager
def no_json_write_warnings() -> Generator[None]:
    """Warn nothing about a value written differently from 0.47.0, in this context only.

    For JSON grelmicro owns, whose readers are its own. The warning filters
    and every other thread are left alone. Removed in 0.48.0.
    """
    token = _SILENT.set(True)
    try:
        yield
    finally:
        _SILENT.reset(token)


def _emit(kinds: set[str]) -> None:
    """Warn with `Grelmicro047Warning` for each kind in `kinds`. Removed in 0.48.0."""
    if not kinds or _SILENT.get():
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
    return _Changes().of(obj)


class _Changes:
    """The walk behind `_changes`, each value visited once.

    A value is done after what it holds, so the walk takes time in line
    with the values in `obj` and keeps its own stack. A pydantic dataclass
    is checked as a whole where no other one holds it, since its form holds
    what it holds. A value met again inside itself adds nothing. Removed
    in 0.48.0.
    """

    __slots__ = ("_checked", "_differs", "_found", "_held", "_open")

    def __init__(self) -> None:
        self._found: dict[int, set[str]] = {}
        self._open: set[int] = set()
        self._checked: set[int] = set()
        self._held: list[object] = []
        self._differs = False

    def of(self, obj: object) -> set[str]:
        """Return the kinds of value in `obj` that read back differently."""
        stack: list[tuple[object, list[object] | None, bool]] = [
            (obj, None, False)
        ]
        while stack:
            value, inner, inside = stack.pop()
            if inner is not None:
                self._leave(value, inner, inside=inside)
            elif id(value) in self._found:
                if not inside and id(value) not in self._open:
                    self._check(value)
            elif not isinstance(value, datetime | time):
                self._enter(value, stack, inside=inside)
        kinds = self.kinds(obj)
        return kinds | {"pydantic-dataclass"} if self._differs else kinds

    def kinds(self, value: object) -> set[str]:
        """Return the kinds found in `value`, a pydantic dataclass left out."""
        if isinstance(value, datetime | time):
            return _offset_change(value)
        return self._found.get(id(value), set())

    def _enter(
        self,
        value: object,
        stack: list[tuple[object, list[object] | None, bool]],
        *,
        inside: bool,
    ) -> None:
        """Stack `value` to be done after what it holds."""
        inner = _inner(value)
        if inner is None:
            return
        self._held.append(value)
        self._found[id(value)] = set()
        self._open.add(id(value))
        stack.append((value, inner, inside))
        within = inside or _is_pydantic_fields(value)
        stack.extend((item, None, within) for item in inner)

    def _leave(
        self, value: object, inner: list[object], *, inside: bool
    ) -> None:
        """Record the kinds in `value`, from those found in `inner`."""
        kinds: set[str] = set()
        for item in inner:
            kinds |= self.kinds(item)
        if isinstance(value, dict) and None in value:
            kinds.add("none-key")
        self._found[id(value)] = kinds
        self._open.discard(id(value))
        if not inside:
            self._check(value)

    def _check(self, value: object) -> None:
        """Check the pydantic dataclass `value` as a whole, once."""
        if (
            self._differs
            or id(value) in self._checked
            or not _is_pydantic_fields(value)
        ):
            return
        self._checked.add(id(value))
        self._differs = _pydantic_form_differs(value, self.kinds)


def _is_pydantic_fields(value: object) -> bool:
    """Return whether `value` is a pydantic dataclass. Removed in 0.48.0."""
    return _is_fields(value) and _is_pydantic(type(value))


def _inner(value: object) -> list[object] | None:
    """Return the values `_changes` looks into in `value`, or None for a single value.

    Removed in 0.48.0.
    """
    if isinstance(value, dict):
        return list(value.values())
    if isinstance(value, list | tuple):
        return list(value)
    if isinstance(value, Enum):
        return [value.value]
    if _is_fields(value):
        return list(public_fields(cast("DataclassInstance", value)).values())
    return None


def _pydantic_form_differs(
    value: Any,  # noqa: ANN401
    kinds_of: Callable[[object], set[str]],
) -> bool:
    """Return whether the pydantic dataclass `value` itself reads back differently in 0.47.0.

    Its own serializer may name, add or leave out fields: an alias, a
    computed field, an excluded field. A pydantic dataclass a field holds
    counts as part of it. A field that differs only by a kind `_changes`
    names on its own, such as a UTC `datetime`, is left to that kind.
    `kinds_of` returns those kinds for a field value. A pydantic
    object that runs code of its own, or that nobody can vouch for, counts
    as differing, since 0.46 never runs that code. Removed in 0.48.0.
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
        if _same_form(before, after):
            continue
        if not _explains(kinds_of(field_value), before, after):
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
