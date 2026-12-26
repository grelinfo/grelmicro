"""Internal JSON helpers: reads and writes with ``pydantic_core``."""

from __future__ import annotations

import builtins
import gc
import json
import math
import re
from collections import OrderedDict, defaultdict, deque
from collections.abc import (
    Callable,
    Collection,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
    ValuesView,
)
from collections.abc import Set as AbstractSet
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum, Flag
from functools import partial
from itertools import chain, compress
from operator import attrgetter, itemgetter, methodcaller
from types import (
    SimpleNamespace,
    UnionType,
)
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Final,
    Literal,
    NoReturn,
    TypeAlias,
    TypeAliasType,
    TypeIs,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)
from uuid import UUID
from weakref import ref

from annotated_types import BaseMetadata, GroupedMetadata
from pydantic import BaseModel, PlainSerializer, RootModel, WrapSerializer
from pydantic_core import PydanticSerializationError, from_json, to_json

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
    emitted once the write has ended. `shared` is what the views of the
    write share, as `_Call` holds it.
    """

    __slots__ = ("kinds", "shared")

    kinds: set[str]

    def __init__(self, seed: _Fields) -> None:
        super().__init__(seed)
        self.shared: list[_Met] = []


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


_FROZENDICT: Final[type | None] = getattr(builtins, "frozendict", None)
"""The builtin `frozendict`, or None on a Python that has none."""

DICTS: Final[tuple[type, ...]] = (
    (dict,) if _FROZENDICT is None else (dict, _FROZENDICT)
)
"""The mappings written as a dict: `dict`, and `frozendict` where Python has it."""


def is_dict(obj: object) -> TypeIs[Mapping[Any, Any]]:
    """Return whether `obj` is written as a dict.

    A `frozendict` is found by its real type, never its `__class__`.
    """
    return isinstance(obj, dict) or issubclass(type(obj), DICTS)


def finite(obj: object, _seen: frozenset[int] = frozenset()) -> object:
    """Return `obj` with every non-finite float replaced by `None`.

    Lists, tuples, dicts and frozendicts are rebuilt, and every other value
    is kept.

    Raises:
        TypeError: `obj` holds itself, which JSON cannot write.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if is_dict(obj) or isinstance(obj, list | tuple):
        if id(obj) in _seen:
            msg = f"{CIRCULAR} detected"
            raise TypeError(msg)
        seen = _seen | {id(obj)}
        if is_dict(obj):
            items = list(cast("Mapping[object, object]", obj).items())
            return {key: finite(value, seen) for key, value in items}
        return [
            finite(value, seen)
            for value in cast("list[object] | tuple[object, ...]", obj)
        ]
    return obj


def elided(obj: object) -> str:
    """Return the text `repr` writes for a container met again inside itself.

    `{...}` for a dict or a `frozendict` and `[...]` for a list or a tuple.
    """
    return "{...}" if is_dict(obj) else "[...]"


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
    order mark, as RFC 8259 and the standard library allow. A document
    ``pydantic_core`` refuses, such as one holding a lone surrogate escape
    or nested deeper than it reads, reads as the standard library reads it.

    Raises:
        ValueError: `data` is not a JSON document.
    """
    try:
        return from_json(
            data.decode(json.detect_encoding(data)), cache_strings=False
        )
    except ValueError, TypeError:
        return json.loads(data)


_CORE_SCHEMA: Final = "__pydantic_core_schema__"
"""The attribute that holds the core schema of a pydantic class."""


def _is_built(kind: type) -> bool:
    """Return whether nothing is left to build in the class `kind`."""
    return (
        isinstance(getattr(kind, _CORE_SCHEMA, None), dict | None)
        or kind is BaseModel
    )


def _core_schema(kind: type) -> object:
    """Return the core schema of the class `kind`, built first when pydantic put it off.

    None for a class that is not a pydantic one, and for `BaseModel`
    itself, which has no fields. Not a dict when it cannot
    be built, such as for a class that names one not defined yet.
    """
    if _is_built(kind):
        schema = getattr(kind, _CORE_SCHEMA, None)
        return schema if isinstance(schema, dict) else None
    schema = getattr(kind, _CORE_SCHEMA, None)
    with suppress(Exception):
        cast("Mapping[str, object]", schema)["type"]
    return getattr(kind, _CORE_SCHEMA, None)


def _weak_cache[K: type, V](function: Callable[[K], V]) -> Callable[[K], V]:
    """Cache `function` by class, holding each class weakly.

    A class made at run time, such as a model or an `Enum` built per call,
    is still freed. A class is found by its identity, never hashed, so a
    class that cannot be hashed or raises when hashed is cached too. The
    result for a pydantic class that is not built yet is never kept.
    """
    results: dict[int, tuple[ref[K], V]] = {}

    def forget(_reference: ref[K], key: int) -> None:
        results.pop(key, None)

    def cached(kind: K) -> V:
        entry = results.get(id(kind))
        if entry is not None and entry[0]() is kind:
            return entry[1]
        result = function(kind)
        if _is_built(kind):
            forgets = partial(forget, key=id(kind))
            results[id(kind)] = (ref(kind, forgets), result)
        return result

    return cached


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


_Scan: TypeAlias = tuple[set[type], set[type], bool]  # noqa: UP040
"""The types `_scan` found, those of the dict keys, and whether a value has a time zone."""


def _scan(obj: object) -> _Scan | None:
    """Return `types_in` for `obj`, with the types of the keys of each dict looked inside.

    And whether a `datetime` or a `time` in it has a time zone.

    Removed in 0.48.0.
    """
    try:
        return _scanned(obj)
    except Exception:  # noqa: BLE001
        return None


def _scanned(obj: object) -> _Scan | None:
    """Return `_scan`, raising for a class that cannot be hashed. Removed in 0.48.0."""
    kind = type(obj)
    found = {kind}
    if kind not in _CONTAINERS:
        return found, set(), kind in _ZONED and _zoned([obj])
    zoned = False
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
        if not zoned and not kinds.isdisjoint(_ZONED):
            zoned = _zoned(held)
        if kinds.isdisjoint(_CONTAINERS):
            keys = chain.from_iterable(
                cast("list[dict[object, object]]", dicts)
            )
            return found, set(map(type, keys)), zoned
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

_ZONED: Final = frozenset({datetime, time})
"""The types whose value may have a time zone. Removed in 0.48.0."""


def _zoned(held: list[object]) -> bool:
    """Return whether a `datetime` or a `time` in `held` has a time zone.

    Removed in 0.48.0.
    """
    zoned = compress(held, map(_ZONED.__contains__, map(type, held)))
    return any(
        cast("datetime | time", value).tzinfo is not None for value in zoned
    )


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
    which ``to_json`` would consume and write as a list, and for an object
    that passes for a dataclass or a pydantic object its class is not, which
    ``to_json`` would open, so nobody can tell what either holds. `leaf` for
    any other value, which ``to_json`` writes as one value or refuses.
    """
    if id(type(obj)) not in _NEVER_PASS and _passes_for_fields(obj):
        return "unknown"
    for shape, test in _SHAPES:
        if test(obj):
            return shape
    return "leaf"


_BUILTIN: Final = frozenset(
    map(id, (str, int, float, bool, type(None), dict, list, tuple))
)
"""The id of each plain type, which finds a class without hashing it."""

_NEVER_PASS: Final = _BUILTIN | frozenset(
    map(id, (datetime, date, time, timedelta, UUID, bytes, set, frozenset))
)
"""The id of each type whose values show no attribute but their own."""

_SERIALIZER: Final = "__pydantic_serializer__"
"""The attribute ``to_json`` looks for on a value to write it with that serializer."""

_FIELDS: Final = "__dataclass_fields__"
"""The attribute ``to_json`` looks for on a value to write it as its fields."""


def _passes_for_fields(obj: object) -> bool:
    """Return whether `obj` shows `_SERIALIZER` or `_FIELDS` where its class has none.

    Such as an object that hands out the attributes of another one. A
    lookup that raises counts as one. A class is never one.
    """
    kind = type(obj)
    try:
        shown = (
            hasattr(obj, _SERIALIZER) and not hasattr(kind, _SERIALIZER)
        ) or (hasattr(obj, _FIELDS) and not hasattr(kind, _FIELDS))
    except Exception:  # noqa: BLE001
        return True
    return shown and not isinstance(obj, type)


def _value_of(member: Enum) -> object:
    """Return the value of the `Enum` member.

    Raises:
        TypeError: Its `value` cannot be read, so nobody can tell what it
            holds.
    """
    try:
        return member.value
    except Exception as error:
        raise _refuse(member) from error


def _enum_value(obj: object) -> object:
    """Return the value of the `Enum` `obj`, through `Enum` values that hold one.

    Any other value is returned as it is.

    An `Enum` met again, such as one whose value is itself, ends the walk:
    a str, an int or a float `Enum` is then its plain scalar, as the
    standard library writes it, and any other is returned as it is.

    Raises:
        TypeError: A `value` cannot be read.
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
        value = _value_of(value)
    return value


def _field_members(obj: object) -> list[Enum]:
    """Return each `Enum` that is a dataclass too, from `obj` through `Enum` values.

    ``pydantic_core`` writes such a member as its own fields where it finds
    it, and as its value where a field declares the `Enum`.
    """
    found: list[Enum] = []
    seen: dict[int, object] = {}
    value = obj
    while isinstance(value, Enum) and id(value) not in seen:
        seen[id(value)] = value
        if is_dataclass(value):
            found.append(value)
        value = _value_of(value)
    return found


def _mixed(obj: object) -> bool:
    """Return whether `obj` is a plain value or an `Enum` that is a dataclass too.

    Such as a dataclass that is also a str or a dict. ``pydantic_core``
    writes one as its fields inside a pydantic object, and as its `repr()`
    in a dict key, where the rest of this module looks at the plain value.
    An `Enum` whose value is the dataclass it comes from is not one, since
    both have the same fields. An `Enum` that holds one counts.
    """
    seen: dict[int, object] = {}
    value: Any = obj
    while id(value) not in seen:
        seen[id(value)] = value
        kind = type(value)
        held = _value_of(value) if isinstance(value, Enum) else None
        if (
            is_dataclass(kind)
            and fields(kind)
            and _shape(value) not in {"dataclass", "pydantic"}
            and not (is_dataclass(held) and isinstance(value, type(held)))
        ):
            return True
        if not isinstance(value, Enum):
            return False
        value = held
    return False


def _plain_key(key: object) -> bool:
    """Return whether the dict key `key` holds nothing but single values.

    A key that holds a dataclass would be written through its `repr()`,
    private fields included.
    """
    pending: list[Any] = [key]
    while pending:
        value = pending.pop()
        if _mixed(value):
            return False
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
    ``_`` included. A `model_serializer` in wrap mode counts as its own
    code for all it returns, what its handler wrote included. An `Enum`
    is its value. Any `Mapping` becomes a dict, any
    `Set`, `Sequence` or dict view a list, and a `SimpleNamespace` a dict.
    Every other value is kept. With `quiet`, a pydantic serializer warns
    nothing about a value that does not fit its field.

    What a pydantic object wrote is looked through for the name of each
    private field in all it holds, written or not. A key with such a name
    is kept when public data accounts for it, a dict entry, an extra or an
    alias of another field, or when the object's own code wrote it. The
    code of a class counts where that class is known to have written: for
    `obj` itself, and for an object in a field that declares no other
    class able to write it. pydantic writes an object in a field with the
    class the field declares, whatever the class of the object.

    Raises:
        TypeError: `obj` holds an iterator, a dict key holding more than
            single values, an object that passes for a dataclass or a
            pydantic object its class is not, an `Enum` whose value cannot
            be read, or a pydantic object holding a dataclass where its
            serializer cannot be told to leave a field out, or did not.
            Nobody can tell what those write. Or a pydantic object that
            writes a non-finite float as a bare `Infinity` or `NaN`, which
            is not JSON.
    """
    return _VIEWS[_shape(obj)](obj, (quiet, []))


class _Met:
    """What one `public_view` call met in the pydantic objects it wrote.

    `names` are the names of the ``_`` dataclass fields they hold, `seen`
    each value `_private_names` looked inside, by its id, and `known` each
    value `_private` found in a pydantic object, by its id, with each
    class `_candidates` gave for it.

    The others keep what is the same for each value of a class in the same
    place: `fitting` its candidates, `written` what those write, and
    `places` and `scopes` what their fields declare. Each is found by id,
    and holds what the id stands for.
    """

    __slots__ = (
        "fitting",
        "known",
        "names",
        "places",
        "scopes",
        "seen",
        "written",
    )

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.seen: dict[int, object] = {}
        self.known: dict[int, tuple[object, tuple[type, ...]]] = {}
        self.fitting: dict[
            tuple[int, int], tuple[_Scope, tuple[type, ...]]
        ] = {}
        self.written: dict[int, tuple[tuple[type, ...], _Written]] = {}
        self.places: dict[
            tuple[int, int],
            tuple[tuple[type, ...], tuple[type, ...], _Merged],
        ] = {}
        self.scopes: dict[_Classes, _Merged] = {}


_Call: TypeAlias = tuple[bool, list[_Met]]  # noqa: UP040
"""One `public_view` call: whether it is quiet, and its `_Met` once a pydantic object is met."""


def _view(obj: object, call: _Call) -> object:
    """Return the view of `obj`, a value inside the one given to the call `call`."""
    return _VIEWS[_shape(obj)](obj, call)


def _mapping_view(obj: Any, call: _Call) -> object:  # noqa: ANN401
    """Return the view of a `Mapping`: a dict whose keys hold single values."""
    view: dict[object, object] = {}
    for key, value in obj.items():
        if not _plain_key(key):
            raise _refuse(key)
        view[key] = _view(value, call)
    return view


def _pydantic_view(obj: Any, call: _Call) -> object:  # noqa: ANN401
    """Return what the pydantic object `obj` writes, its private fields left out.

    Its serializer is told to leave them out, and what it wrote is then
    looked through for the name of each of them.

    Raises:
        TypeError: Nobody can tell what `obj` holds, or it wrote a key
            named as a private field it holds where neither public data
            nor its own code accounts for it.
    """
    quiet, shared = call
    if not shared:
        shared.append(_Met())
    met = shared[0]
    unsure: list[bool] = []
    _private_names(obj, met)
    exclude = _private(obj, [], unsure, met)
    if unsure:
        raise _refuse(obj)
    written = type(obj).__pydantic_serializer__.to_json(
        obj, exclude=exclude, warnings=not quiet
    )
    view = json.loads(written, parse_constant=_bare_constant)
    if met.names and not _accounted(obj, view, met):
        raise _refuse(obj)
    return _view(view, call)


_OPENED: Final = (Collection, SimpleNamespace)
"""The classes of the values with no field that `_private_names` looks inside."""

_CONTAINER_IDS: Final = frozenset(map(id, (dict, list, tuple, set, frozenset)))
"""The id of each builtin container, which `_private_names` looks inside."""

_Plan: TypeAlias = tuple[frozenset[str], tuple[tuple[int, str], ...]]  # noqa: UP040
"""The names `_private_names` gets from a class, and where it holds a field itself.

Each place is a class it comes from, by its rank among them, and the
name of the attribute.
"""


@_weak_cache
def _plan(kind: type) -> _Plan | bool:
    """Return how `_private_names` looks at a value of `kind`.

    True for a container and a `SimpleNamespace`, looked inside for what
    it refers to. False for any other value with no field, such as a
    logger or a client, never looked inside. For a
    dataclass, a pydantic class or an `Enum`: the name of each ``_`` field
    any class it comes from declares, with each alias one of them would
    write one under, and each class attribute named as a field. The class
    itself is never kept.
    """
    if not (is_dataclass(kind) or _is_pydantic(kind) or issubclass(kind, Enum)):
        return issubclass(kind, _OPENED) and not issubclass(kind, type)
    declared: set[str] = set()
    for base in kind.__mro__:
        for fields_of in (_FIELDS, "__pydantic_fields__"):
            declared.update(vars(base).get(fields_of, ()))
    names = {name for name in declared if name.startswith("_")}
    held = tuple(
        (rank, name)
        for rank, base in enumerate(kind.__mro__)
        for name in declared
        if name in vars(base)
    )
    aliases = chain.from_iterable(map(_private_aliases, kind.__mro__))
    return frozenset(names.union(aliases)), held


def _private_names(obj: object, met: _Met) -> None:
    """Add to `met` the name of each ``_`` dataclass field in all that `obj` holds.

    Looks at each value ``to_json`` could write, left out or not: what a
    container holds itself, the attributes and slots of a dataclass, a
    pydantic object or a `SimpleNamespace`, extras and private attributes
    included, the class attributes named as fields, and each `Enum` member
    with its value. Any other object is not looked inside. Nothing is read
    through a method of the value but the `value` of an `Enum`, so an
    iterator is never consumed. Each value is looked at once, also when
    `met` has seen it for another object of the same call.
    """
    names, seen = met.names, met.seen
    held: list[object] = [obj]
    while held:
        kinds = dict(
            zip(map(id, map(type, held)), map(type, held), strict=True)
        )
        plans = {
            key: key in _CONTAINER_IDS if key in _NEVER_PASS else _plan(kind)
            for key, kind in kinds.items()
        }
        opened = {key for key, plan in plans.items() if plan}.__contains__
        looked = {
            key for key, plan in plans.items() if plan and plan is not True
        }
        inside = list(compress(held, map(opened, map(id, map(type, held)))))
        fresh = dict(zip(map(id, inside), inside, strict=True))
        for known in seen.keys() & fresh.keys():
            del fresh[known]
        seen.update(fresh)
        held = gc.get_referents(*fresh.values())
        for item in compress(
            fresh.values(),
            map(looked.__contains__, map(id, map(type, fresh.values()))),
        ):
            found, places = cast("_Plan", plans[id(type(item))])
            names |= found
            bases = type(item).__mro__
            held.extend(vars(bases[rank]).get(name) for rank, name in places)
            if isinstance(item, Enum):
                with suppress(Exception):
                    held.append(item.value)


def _accounted(obj: object, view: object, met: _Met) -> bool:
    """Return whether public data or its own code makes `obj` write each key named in `met`.

    `view` is what `obj` wrote. Walks `view` and `obj` together, once,
    through each part of `view` that holds such a key. A key is accounted
    for when `_children` places it and each step down to it, or when a
    step leads to what the code of a pydantic object returns.
    """
    names, known = met.names, met.known
    inside = _holding(view, names)
    stack: list[tuple[object, Any]] = [(obj, view)] if inside else []
    while stack:
        value, part = stack.pop()
        children = _children(value, known)
        if not isinstance(children, dict):
            continue
        for key, item in (
            part.items() if isinstance(part, dict) else enumerate(part)
        ):
            deep = id(item) in inside
            if not deep and key not in names:
                continue
            child = children.get(key, _MISSING)
            if child is _MISSING:
                return False
            if deep:
                stack.append((child, item))
    return True


def _holding(view: object, names: set[str]) -> set[int]:
    """Return the id of each dict and list of the JSON data `view` that holds a key in `names`.

    At any depth, so each one on the way down to such a key is in it.
    """
    found: set[int] = set()
    parents: dict[int, int] = {}
    pending = [view] if isinstance(view, dict | list) else []
    while pending:
        node = pending.pop()
        inner = [
            item
            for item in (node.values() if isinstance(node, dict) else node)
            if isinstance(item, dict | list)
        ]
        parents.update(dict.fromkeys(map(id, inner), id(node)))
        pending.extend(inner)
        current = id(node)
        if isinstance(node, dict) and not names.isdisjoint(node):
            while current not in found:
                found.add(current)
                current = parents.get(current, current)
    return found


_OWN_CODE: Final = object()
"""What `_children` gives for what the code of a pydantic object writes."""

_SINGLE: Final = _NEVER_PASS - _CONTAINER_IDS
"""The id of each type ``to_json`` writes as one value, never as a dict or a list."""


def _children(value: Any, known: _Known) -> object:  # noqa: ANN401
    """Return the public value that `value` writes under each key.

    The entries of a dict whose keys are all exactly a str, the items of a
    list, a tuple or a deque by index, and each field or extra of a
    dataclass or a pydantic object that alone writes its key, by its name
    or an alias, as `_sources` tells. A `RootModel` is what it holds. A
    key is `_OWN_CODE` when a serializer or a computed field writes it.
    `_OWN_CODE` in place of the dict when a serializer writes all of
    `value`: one of its class, or one that wrote a dict or a list where
    `value` is a single value. A key that is absent or `_MISSING` is one
    nobody can place. So is each key of a value that `known` does not
    hold, but a value that is exactly a dict, a list or a tuple, and each
    key of a container that another class may write.
    """
    kind = type(value)
    if value is _OWN_CODE or id(kind) in _SINGLE:
        return _OWN_CODE
    candidates = known.get(id(value), (None, ()))[1]
    if id(kind) in _BUILTIN:
        candidates = (kind,)
    if _mixed(value) or not candidates:
        return {}
    if _shape(value) in {"pydantic", "dataclass"}:
        return _field_children(value, candidates, known)
    if len(candidates) > 1:
        return {}
    if isinstance(value, dict):
        keys = dict.keys(value)
        return (
            dict(dict.items(value)) if all(type(k) is str for k in keys) else {}
        )
    indexed = isinstance(value, list | tuple | deque)
    return dict(enumerate(_raw_contents(value) if indexed else ()))


_Known: TypeAlias = dict[int, tuple[object, tuple[type, ...]]]  # noqa: UP040
"""What `_Met` knows of each value: the value and each class that may write it."""


def _field_children(
    value: Any,  # noqa: ANN401
    candidates: tuple[type, ...],
    known: _Known,
) -> object:
    """Return `_children` for an object with fields that one of `candidates` writes."""
    sources = _sources(candidates)
    if sources is None:
        return _OWN_CODE
    if isinstance(value, RootModel):
        root = sources.get(_ROOT)
        if root == [_ROOT]:
            return _children(value.root, known)
        return _OWN_CODE if root == [_OWN_CODE] else {}
    extra: dict[str, object] = getattr(value, _EXTRA, None) or {}
    names = dict.fromkeys(chain.from_iterable(map(_writes, candidates)))
    held = _fields_held(value, names)
    private = is_dataclass(value)
    children: dict[object, object] = {
        key: item for key, item in extra.items() if key not in sources
    }
    for key, (source, *others) in sources.items():
        if others or key in extra or (private and str(source).startswith("_")):
            continue
        own = source is _OWN_CODE
        children[key] = source if own else held.get(source, _MISSING)
    return children


def _sources(candidates: tuple[type, ...]) -> dict[object, list[object]] | None:
    """Return what writes each key of a value that one of the classes `candidates` writes.

    `_own_sources` of each, put together: a key that two of them write
    from different sources has both. None when each of them writes every
    field with a serializer, and no key at all when only some do.
    """
    if len(candidates) == 1:
        return _own_sources(candidates[0])
    found = [_own_sources(kind) for kind in candidates]
    merged: dict[object, list[object]] = {}
    for sources in found:
        for key, source in (sources or {}).items():
            merged[key] = list(dict.fromkeys(merged.get(key, []) + source))
    if None in found:
        return None if not any(found) else {}
    return merged


_ROOT: Final = "root"
"""The field of a `RootModel` that holds its value."""


@_weak_cache
def _own_sources(kind: type) -> dict[object, list[object]] | None:
    """Return what the serializer of the class `kind` writes each key from.

    For each key, the name of each field written under it, by its name or
    an alias, and `_OWN_CODE` for each computed field and each field whose
    whole value a serializer writes. A field `kind` always leaves out, by
    `Field(exclude=True)`, writes no key. None when a serializer of `kind`
    writes every field.
    """
    decorators = getattr(kind, "__pydantic_decorators__", None)
    coded: set[str] = set()
    sources: dict[object, list[object]] = {}
    if decorators is not None:
        if decorators.model_serializers:
            return None
        for serializer in decorators.field_serializers.values():
            coded.update(serializer.info.fields)
        for name, computed in decorators.computed_fields.items():
            for key in {name, computed.info.alias or name}:
                sources.setdefault(key, []).append(_OWN_CODE)
    if "*" in coded:
        return None
    declared: dict[str, Any] = getattr(kind, "__pydantic_fields__", {})
    for name in _writes(kind):
        info = declared.get(name)
        own = name in coded or any(
            isinstance(item, PlainSerializer | WrapSerializer)
            for item in getattr(info, "metadata", ())
        )
        aliases = (
            getattr(info, "alias", None),
            getattr(info, "serialization_alias", None),
        )
        for key in {name, *filter(None, aliases)}:
            sources.setdefault(key, []).append(_OWN_CODE if own else name)
    return sources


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


def _unknown_view(obj: object, _call: _Call) -> object:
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


def _leaf_view(obj: object, _call: _Call) -> object:
    """Return a single value, a dataclass one as its plain scalar.

    ``to_json`` would write such a dataclass as its fields.
    """
    if is_dataclass(obj):
        for kind, plain in _AS_PLAIN:
            if isinstance(obj, kind):
                return plain(obj)
    return obj


def _enum_view(obj: Enum, call: _Call) -> object:
    """Return the view of an `Enum`: the view of its value.

    Raises:
        TypeError: Its value leads back to an `Enum` already met that is
            not a str, an int or a float.
    """
    value = _enum_value(obj)
    if isinstance(value, Enum):
        msg = f"{CIRCULAR} detected"
        raise TypeError(msg)
    return _view(value, call)


_VIEWS: Final[dict[str, Callable[[Any, _Call], object]]] = {
    "leaf": _leaf_view,
    "enum": _enum_view,
    "mapping": _mapping_view,
    "items": lambda obj, call: [_view(value, call) for value in obj],
    "namespace": lambda obj, call: _view(dict(vars(obj)), call),
    "dataclass": lambda obj, call: {
        name: _view(value, call) for name, value in public_fields(obj).items()
    },
    "pydantic": _pydantic_view,
    "unknown": _unknown_view,
}
"""How `public_view` turns a value of each shape, in one call."""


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
        if _class_schema_runs_code(current):
            return True
    return False


@_weak_cache
def _class_schema_runs_code(kind: type) -> bool:
    """Return whether `_schema_runs_code` for the core schema of the class `kind`.

    True for a class that cannot be built.
    """
    schema = _core_schema(kind)
    return not isinstance(schema, dict | None) or _schema_runs_code(schema)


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


@_weak_cache
def _private_aliases(kind: type) -> frozenset[str]:
    """Return each alias the pydantic class `kind` writes a `_` dataclass field under.

    Read from its core schema, for each dataclass it declares, at any
    depth.
    """
    pending = [_core_schema(kind)]
    seen: dict[int, object] = {}
    found: set[str] = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen[id(node)] = node
        if isinstance(node, dict):
            alias = node.get("serialization_alias")
            if (
                node.get("type") == "dataclass-field"
                and str(node.get("name")).startswith("_")
                and isinstance(alias, str)
            ):
                found.add(alias)
            pending.extend(node.values())
        elif isinstance(node, list | tuple):
            pending.extend(node)
    return frozenset(found)


def _foreign(function: object) -> bool:
    """Return whether `function` is code from outside pydantic and the builtins."""
    if function is None:
        return False
    module = getattr(function, "__module__", None) or ""
    return module.partition(".")[0] not in _PYDANTIC_MODULES


def _declares_serializer(found: list[object], classes: list[type]) -> bool:
    """Return whether the annotations in `found` declare a serializer.

    Looks through `Annotated` metadata, type arguments and `type` aliases
    at any depth. Each pydantic class met goes to `classes`. An alias that
    cannot be evaluated, such as one naming an import made only for type
    checking, is passed over: pydantic never read it either.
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
            with suppress(Exception):
                found.append(alias.__value__)
        found.extend(get_args(annotation))
        found.extend(getattr(annotation, "__metadata__", ()))
    return False


_Scope: TypeAlias = tuple[tuple[type, ...], tuple[type, ...]]  # noqa: UP040
"""What the pydantic field that holds a value declares.

Each class with fields its core schema names, and the pydantic classes
whose core schema tells what the fields of those declare in turn.
"""

_Classed: TypeAlias = dict[object, tuple[ref[type], ...]]  # noqa: UP040
"""The classes that each field of some classes declares."""

_Merged: TypeAlias = tuple[_Classed, dict[object, "_Scope | None"]]  # noqa: UP040
"""What some classes declare, and the scope of each field asked for so far."""

_Classes: TypeAlias = tuple[frozenset[int], frozenset[int]]  # noqa: UP040
"""The ids of the classes that may write a value, and of the ones that declare its fields."""

_Written: TypeAlias = tuple[tuple[str, ...], tuple[type, ...], bool]  # noqa: UP040
"""What some classes write together.

The name of each field, the pydantic ones among the classes, and whether
one of those runs user code.
"""

_INFERRED: Final[_Scope] = ((), ())
"""The scope of a field that declares no class with fields.

pydantic writes each value in it by its own class.
"""

_Below: TypeAlias = tuple["_Scope | None", dict[object, _Scope]]  # noqa: UP040
"""The scope of what a value holds, and the scope of each key that has its own."""

_Stack: TypeAlias = list[  # noqa: UP040
    tuple[bool, object, "dict[object, object] | None", object, "_Scope | None"]
]
"""The walk of `_private`.

Whether it leaves, the value, the parent spec, the key, and the scope of
the value, None outside any pydantic object.
"""

_Entered: TypeAlias = tuple[  # noqa: UP040
    "dict[object, object]", "dict[object, object] | None", object, bool
]
"""A spec `_private` built, its parent, its key, and whether a pydantic object holds it."""

_EVERY: Final = "__all__"
"""The key a pydantic `exclude=` reads as every entry, not as a key."""


def _private(
    obj: object,
    custom: list[bool],
    unsure: list[bool],
    met: _Met | None = None,
) -> dict[object, object] | None:
    """Return the pydantic `exclude=` that leaves out every `_` field in `obj`.

    The fields named with a leading ``_`` of every dataclass `obj` holds,
    at any depth, through dicts, lists, tuples, `Enum` values, dataclasses
    and the declared fields of pydantic objects, never a computed one. An
    object in a pydantic object is read as each class that may write it,
    as `_candidates` tells. A `RootModel` is named by what it holds, as
    pydantic names it. An `Enum` member that is a dataclass too counts
    with its own fields and with its value. A field left unset is passed
    over. None when there is none. A value met again inside itself ends
    that branch. The walk keeps its own stack, so no nesting depth raises.

    `custom` gets an item when writing a pydantic object in it runs code of
    its own. `unsure` gets one when a dataclass or a pydantic object sits
    where an `exclude=` cannot reach, such as in a set or a mapping that is
    not a dict, when a pydantic object holds a plain value that is a
    dataclass too, when a dict key holds more than single values, when an
    iterator sits anywhere, or when the `exclude=` would name a key
    ``__all__`` inside a pydantic object, which pydantic reads as every
    entry. A key ``__all__`` outside any pydantic object, or with nothing
    to leave out below it, is plain data.

    `met` gets the names of the ``_`` fields of each object read that
    `_private_names` has not seen, and each value in a pydantic object
    with the classes that may write it.
    """
    met = met or _Met()
    root: dict[object, object] = {}
    entered: list[_Entered] = []
    path: set[int] = set()
    stack: _Stack = [(False, obj, None, None, None)]
    while stack:
        leaving, value, parent, key, scope = stack.pop()
        if leaving:
            path.discard(id(value))
            continue
        keyed_inside = scope is not None
        below: _Below = (scope, {})
        if type(value) is _Member:
            value = value.member
            held: dict[object, object] | None = _fields_held(
                value, _writes(type(value))
            )
        else:
            members = _field_members(value) if isinstance(value, Enum) else []
            written = value
            value = _enum_value(value)
            if isinstance(value, RootModel):
                written, scope = _root_value(value, custom, scope, met)
                members += _field_members(written)
                value = _enum_value(written)
            stack.extend(
                (False, _Member(member), parent, key, scope)
                for member in members
                if id(member) not in path
            )
            if scope is not None and _mixed(written):
                unsure.append(True)
            if value is _CYCLE or isinstance(value, Enum) or id(value) in path:
                continue
            held, below = _held(value, custom, unsure, scope, met)
        if held is None:
            continue
        node = cast(
            "dict[object, object]",
            root if parent is None else parent.setdefault(key, {}),
        )
        entered.append((node, parent, key, keyed_inside))
        path.add(id(value))
        stack.append((True, value, None, None, None))
        _visit(value, held, node, stack, below)
    if _pruned_names_every(entered):
        unsure.append(True)
    return root or None


class _Member:
    """An `Enum` member that `_private` walks as the dataclass it is too."""

    __slots__ = ("member",)

    def __init__(self, member: Any) -> None:  # noqa: ANN401
        self.member = member


def _pruned_names_every(entered: list[_Entered]) -> bool:
    """Drop each spec with nothing to leave out, and look for a key ``__all__``.

    Return whether a spec left inside a pydantic object is under that key.
    """
    for node, parent, key, _ in reversed(entered):
        if not node and parent is not None and parent.get(key) is node:
            del parent[key]
    return any(
        key == _EVERY and keyed_inside and parent is not None and key in parent
        for _, parent, key, keyed_inside in entered
    )


def _root_value(
    value: RootModel[Any],
    custom: list[bool],
    scope: _Scope | None,
    met: _Met,
) -> tuple[object, _Scope]:
    """Return what the `RootModel` `value` holds, through any `RootModel` inside, with its scope.

    pydantic applies an `exclude=` to that value itself, never under a key
    ``root``. `custom` gets an item when writing one of them runs code of
    its own. `_CYCLE` when one holds itself, which pydantic refuses when
    it writes it. `scope` is the scope of `value`, and `met` gets each one
    its own class is known to write.
    """
    current: object = value
    below = scope or _INFERRED
    seen: dict[int, object] = {}
    while isinstance(current, RootModel):
        if id(current) in seen:
            return _CYCLE, below
        seen[id(current)] = current
        candidates = _candidates(current, below, met)
        if any(map(runs_user_code, candidates)):
            custom.append(True)
        scopes = _scopes(candidates, candidates, [_ROOT], met)
        below = scopes.get(_ROOT, _INFERRED)
        current = current.root
    return current, below


_CYCLE: Final = object()
"""What `_root_value` returns for a `RootModel` that holds itself."""


def _visit(
    value: object,
    held: dict[object, object],
    node: dict[object, object],
    stack: _Stack,
    below: _Below,
) -> None:
    """Mark each `_` field of the dataclass `value` in `node`, and stack what it holds.

    An unset field is passed over. `below` is the scope of what `value`
    holds.
    """
    dataclass_fields = _shape(value) in {
        "dataclass",
        "pydantic",
        "enum",
    } and is_dataclass(value)
    scope, keyed = below
    for name, item in held.items():
        if isinstance(name, str) and name.startswith("_") and dataclass_fields:
            node[name] = True
        elif item is not _MISSING:
            stack.append((False, item, node, name, keyed.get(name, scope)))


def _held(
    obj: Any,  # noqa: ANN401
    custom: list[bool],
    unsure: list[bool],
    scope: _Scope | None,
    met: _Met,
) -> tuple[dict[object, object] | None, _Below]:
    """Return what `obj` holds, by the key a pydantic `exclude=` names it with, and its scope.

    An unset field holds `_MISSING`. None for a value that holds nothing an
    `exclude=` can reach. A dataclass or a pydantic object holds each field
    that a class `_candidates` returns writes, and its extras. So does any
    other object in a field that declares a class that may write it.
    `scope` is the scope of `obj`.

    `custom` gets an item when writing `obj` runs code of a pydantic
    class, and `unsure` one when `obj` holds a dataclass or a pydantic
    object no `exclude=` can reach, such as in an extra named as one of
    its fields, and when `obj` is a container with an attribute that a
    declared class may write as a field.
    """
    shape = _shape(obj)
    below: _Below = (scope, {})
    if shape == "unknown":
        unsure.append(True)
        return None, below
    fielded = shape in {"pydantic", "dataclass"}
    candidates: tuple[type, ...] = (type(obj),)
    if id(candidates[0]) not in _NEVER_PASS and (
        scope is not None or shape == "pydantic"
    ):
        candidates = _candidates(obj, scope or _INFERRED, met)
    if not fielded and shape != "leaf" and len(candidates) > 1:
        names = chain.from_iterable(map(_writes, candidates))
        if not vars(obj).keys().isdisjoint(names):
            unsure.append(True)
        candidates = candidates[:1]
    if fielded or len(candidates) > 1:
        return _fields_of(obj, candidates, custom, unsure, scope, met)
    if isinstance(obj, dict | list | tuple):
        return _contents(obj, unsure), below
    if shape != "leaf" and _holds_fields(obj):
        unsure.append(True)
    return None, below


def _fields_of(
    obj: object,
    candidates: tuple[type, ...],
    custom: list[bool],
    unsure: list[bool],
    scope: _Scope | None,
    met: _Met,
) -> tuple[dict[object, object], _Below]:
    """Return `_held` for an object that the classes `candidates` may write."""
    kind = candidates[0]
    names, owners, runs_code = _written_by(candidates, met)
    held: dict[object, object] = dict(getattr(obj, _EXTRA, None) or {})
    shadowed = [held[name] for name in held if name in names]
    if shadowed and _holds_fields(shadowed):
        unsure.append(True)
    if runs_code:
        custom.append(True)
    plan = id(obj) not in met.seen and _plan(kind)
    if isinstance(plan, tuple):
        met.names.update(plan[0])
    held.update(_fields_held(obj, names))
    if not owners and scope is None:
        return held, (None, {})
    owners = owners or cast("_Scope", scope)[1]
    return held, (_INFERRED, _scopes(candidates, owners, held, met))


def _written_by(candidates: tuple[type, ...], met: _Met) -> _Written:
    """Return what the classes `candidates` write together, kept in `met`."""
    known = met.written.get(id(candidates))
    if known is None:
        names = dict.fromkeys(chain.from_iterable(map(_writes, candidates)))
        owners = tuple(filter(_is_pydantic, candidates))
        written = (tuple(names), owners, any(map(runs_user_code, owners)))
        known = met.written[id(candidates)] = (candidates, written)
    return known[1]


def _candidates(obj: object, scope: _Scope, met: _Met) -> tuple[type, ...]:
    """Return each class whose serializer may write `obj`, its own first.

    pydantic writes a value with the class its field declares when that
    class takes the value, whatever its own class, and with its own class
    where the field declares none that does. A `RootModel` takes its own
    instances, a dataclass any dataclass, and any other pydantic class any
    object with attributes. `scope` names the declared classes.

    `met` gets `obj` with those classes, added to the ones it had for
    `obj` found somewhere else.
    """
    kind = type(obj)
    place = (id(kind), id(scope))
    fitting = met.fitting.get(place)
    if fitting is None:
        others = tuple(
            declared
            for declared in scope[0]
            if declared is not kind
            and (
                isinstance(obj, declared)
                if issubclass(declared, RootModel)
                else hasattr(
                    obj, _FIELDS if is_dataclass(declared) else "__dict__"
                )
            )
        )
        fitting = met.fitting[place] = (scope, (kind, *others))
    candidates = fitting[1]
    entry = met.known.get(id(obj))
    if entry is None:
        met.known[id(obj)] = (obj, candidates)
    elif entry[1] != candidates:
        both = tuple(dict.fromkeys(entry[1] + candidates))
        met.known[id(obj)] = (obj, both)
    return candidates


def _scopes(
    candidates: tuple[type, ...],
    owners: tuple[type, ...],
    names: Iterable[object],
    met: _Met,
) -> dict[object, _Scope]:
    """Return the scope of each field in `names` of a value that one of `candidates` writes.

    A name that a class does not declare is one of its extras. A field
    that declares no class is left out: its scope is `_INFERRED`. `met`
    keeps what the same classes declare for the next value.
    """
    place = (id(candidates), id(owners))
    entry = met.places.get(place)
    if entry is None:
        key = (frozenset(map(id, candidates)), frozenset(map(id, owners)))
        merged = met.scopes.get(key)
        if merged is None:
            merged = met.scopes[key] = (_merged(candidates, owners, key), {})
        entry = met.places[place] = (candidates, owners, merged)
    known, scopes = entry[2]
    if not known:
        return {}
    found: dict[object, _Scope] = {}
    for name in names:
        field = name if name in known else _EXTRA
        if field not in scopes:
            classes = tuple(
                kind
                for declared in known.get(field, ())
                if (kind := declared()) is not None
            )
            scopes[field] = (classes, owners) if classes else None
        if (scope := scopes[field]) is not None:
            found[name] = scope
    return found


_MERGED: Final[dict[_Classes, tuple[list[ref[type]], _Classed]]] = {}
"""What `_merged_classes` returned for some classes, until one of them is freed."""


def _merged(
    candidates: tuple[type, ...], owners: tuple[type, ...], key: _Classes
) -> _Classed:
    """Return `_merged_classes`, kept between calls once each owner is built.

    Each class is held weakly. `key` has the ids of both.
    """
    entry = _MERGED.get(key)
    if entry is not None and all(held() is not None for held in entry[0]):
        return entry[1]
    result = _merged_classes(candidates, owners)
    if all(map(_is_built, owners)):

        def forget(_reference: ref[type]) -> None:
            _MERGED.pop(key, None)

        held = [ref(kind, forget) for kind in (*candidates, *owners)]
        _MERGED[key] = (held, result)
    return result


def _merged_classes(
    candidates: tuple[type, ...], owners: tuple[type, ...]
) -> _Classed:
    """Return the classes of each field that `_declared` of a class in `owners` names.

    For the fields of each class in `candidates`, with each declared class
    once. Any other name has the classes of `_EXTRA`.
    """
    tables = [
        fields
        for owner in owners
        for candidate in candidates
        if (fields := _declared(owner).get(id(candidate)))
    ]
    return {
        name: tuple(
            {
                id(declared): declared
                for fields in tables
                for declared in fields.get(name, fields.get(_EXTRA, ()))
            }.values()
        )
        for name in ({_EXTRA, *chain.from_iterable(tables)} if tables else ())
    }


_UNDEFINED: Final = {"type": "model", "cls": object}
"""What a reference that the core schema does not define stands for."""


def _parts(node: dict[str, object]) -> list[object]:
    """Return what the core schema `node` holds, without its metadata."""
    return [item for key, item in node.items() if key != "metadata"]


def _definitions(schema: object) -> dict[object, object]:
    """Return each part of the core schema `schema` that has a name, by that name."""
    found: dict[object, object] = {}
    seen: dict[int, object] = {}
    pending = [schema]
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen[id(node)] = node
        if isinstance(node, dict):
            if "ref" in node:
                found[node["ref"]] = node
            pending.extend(_parts(node))
        elif isinstance(node, list | tuple):
            pending.extend(node)
    return found


@_weak_cache
def _declared(kind: type) -> dict[int, dict[object, tuple[ref[type], ...]]]:
    """Return the classes with fields that each field in the core schema of `kind` declares.

    By the id of the class that declares the field, `kind` or a dataclass
    or a pydantic class its schema holds, then by the name of the field:
    `_ROOT` for what a `RootModel` holds and `_EXTRA` for extras. Each
    class a field names counts, at any depth down to that class, the ones
    the schema names by reference included. A reference the schema does
    not define counts as `object`, and so does each field of a class that
    is not built. A class none of whose fields declares one is left out.
    """
    schema = _core_schema(kind)
    if not isinstance(schema, dict | None):
        return {id(kind): {_EXTRA: (ref(object),)}}
    found: dict[tuple[int, object], set[type]] = {}
    refs = _definitions(schema)
    seen: dict[tuple[int, int, object], object] = {}
    pending: list[tuple[object, int, object]] = [(schema, 0, None)]
    while pending:
        node, owner, name = pending.pop()
        if isinstance(node, list | tuple):
            pending.extend((item, owner, name) for item in node)
        if not isinstance(node, dict) or (id(node), owner, name) in seen:
            continue
        seen[id(node), owner, name] = node
        declared = node.get("cls")
        form = node.get("type")
        if form == "definition-ref":
            named = refs.get(node.get("schema_ref"), _UNDEFINED)
            pending.append((named, owner, name))
        elif form in {"model", "dataclass"} and isinstance(declared, type):
            found.setdefault((owner, name), set()).add(declared)
            owner, name = id(declared), _ROOT
            found.setdefault((owner, name), set())
        elif form == "dataclass-field":
            name = node.get("name")
            found.setdefault((owner, name), set())
        if form == "model-fields":
            for name, item in {
                **node["fields"],
                _EXTRA: node.get("extras_schema"),
            }.items():
                found.setdefault((owner, name), set())
                pending.append((item, owner, name))
        else:
            pending.extend((item, owner, name) for item in _parts(node))
    return _by_owner(found)


def _by_owner(
    found: dict[tuple[int, object], set[type]],
) -> dict[int, dict[object, tuple[ref[type], ...]]]:
    """Return the classes `_declared` found, by owner, then by field.

    An owner none of whose fields declares a class is left out.
    """
    tables: dict[int, dict[object, tuple[ref[type], ...]]] = {}
    for (owner, name), classes in found.items():
        tables.setdefault(owner, {})[name] = tuple(map(ref, classes))
    return {
        owner: fields
        for owner, fields in tables.items()
        if any(fields.values())
    }


def _contents(
    obj: dict[object, object] | list[object] | tuple[object, ...],
    unsure: list[bool],
) -> dict[object, object]:
    """Return what the dict, list or tuple `obj` holds, by its key or index.

    That is what it holds itself, as ``pydantic_core`` reads it, whatever
    a subclass overrides. `unsure` gets an item when a key holds more than
    single values, and when a subclass shows, through `items` or when
    iterated, another value that holds a dataclass, a pydantic object or
    an iterator.
    """
    if id(type(obj)) in _BUILTIN:
        if isinstance(obj, dict) and not all(map(_plain_key, obj)):
            unsure.append(True)
        return dict(obj if isinstance(obj, dict) else enumerate(obj))
    shown: Iterable[object]
    held: dict[object, object]
    if isinstance(obj, dict):
        held = dict(dict.items(obj))
        pairs = list(obj.items())
        if not all(map(_plain_key, chain(held, map(_KEY, pairs)))):
            unsure.append(True)
        shown = map(_VALUE, pairs)
    else:
        held = dict(enumerate(_raw_contents(obj)))
        shown = obj
    known = set(map(id, held.values()))
    if _holds_fields([item for item in shown if id(item) not in known]):
        unsure.append(True)
    return held


_RAW: Final[tuple[tuple[type, Callable[[Any], Iterable[object]]], ...]] = (
    (dict, lambda obj: chain(dict.keys(obj), dict.values(obj))),
    (list, list.__iter__),
    (tuple, tuple.__iter__),
    (set, set.__iter__),
    (frozenset, frozenset.__iter__),
    (deque, deque.__iter__),
)
"""Each builtin container with how to read what it holds, whatever a subclass overrides."""


def _raw_contents(obj: object) -> Iterable[object]:
    """Return what the builtin container `obj` holds itself, keys included.

    As ``pydantic_core`` reads it, whatever a subclass overrides. Nothing
    for any other value.
    """
    for kind, read in _RAW:
        if isinstance(obj, kind):
            return read(obj)
    return ()


_EXTRA: Final = "__pydantic_extra__"
"""The attribute that holds the extras of a pydantic model."""


@_weak_cache
def _writes(kind: type) -> tuple[str, ...]:
    """Return the name of each field the serializer of the class `kind` writes.

    Each field of a dataclass and each one a pydantic class declares, but
    one it always leaves out, by `Field(exclude=True)`. A field left out
    by `exclude_if` is kept. None for a class with no field.
    """
    declared: dict[str, Any] = getattr(kind, "__pydantic_fields__", {})
    names = [
        name for name, info in declared.items() if info.exclude is not True
    ]
    if is_dataclass(kind):
        names += [
            field.name for field in fields(kind) if field.name not in declared
        ]
    return tuple(names)


def _fields_held(obj: Any, names: Iterable[str]) -> dict[object, object]:  # noqa: ANN401
    """Return the fields `names` of `obj`, `_MISSING` when unset.

    As pydantic reads them. A dataclass gives each by an attribute lookup,
    but a field named with a leading ``_``, never read, as `public_fields`
    never reads one: it is `_MISSING` too. Any other object gives each
    from its own values, never from an attribute lookup.
    """
    if not is_dataclass(obj):
        values: dict[str, object] = getattr(obj, "__dict__", {})
        return {name: values.get(name, _MISSING) for name in names}
    public = _public_read(obj)
    return {
        name: _MISSING
        if name.startswith("_")
        else public[name]
        if name in public
        else getattr(obj, name, _MISSING)
        for name in names
    }


def _holds_fields(obj: object) -> bool:
    """Return whether `obj` holds a dataclass, a pydantic object or an iterator.

    Looks through every shape `public_view` walks, and through what a
    builtin container holds itself, whatever a subclass overrides, with
    its own stack and passing over a value met twice.
    """
    pending: list[Any] = [obj]
    seen: dict[int, object] = {}
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen[id(value)] = value
        shape = _shape(value)
        if shape in {"dataclass", "pydantic", "unknown"} or _mixed(value):
            return True
        if shape == "enum":
            pending.append(_value_of(value))
        elif shape == "mapping":
            if not all(map(_plain_key, value)):
                return True
            pending.extend(value.values())
        elif shape == "items":
            pending.extend(value)
        elif shape == "namespace":
            pending.extend(vars(value).values())
        if id(type(value)) not in _BUILTIN:
            pending.extend(_raw_contents(value))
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
    """Return whether ``to_json`` writes each member of the `Enum` `kind` as 0.45.7 did.

    Each value is a plain scalar. An `Enum` that is also a dataclass, a
    date or a time, or that has a `_missing_` of its own, which may make a
    member with any value, is not one. Only an `Enum` is cached, so no
    other class is kept. Removed in 0.48.0.
    """
    return issubclass(kind, Enum) and _plain_values(kind)


@_weak_cache
def _plain_values(kind: type[Enum]) -> bool:
    """Return whether every value of the `Enum` `kind` is a plain scalar.

    Removed in 0.48.0.
    """
    return _missing_of(kind) in _KNOWN_MISSING and _plain_members(kind)


def _plain_members(kind: type[Enum]) -> bool:
    """Return whether ``to_json`` writes each member the `Enum` `kind` lists as 0.45.7 did.

    Removed in 0.48.0.
    """
    return (
        not is_dataclass(kind)
        and not issubclass(kind, date | time)
        and all(map(_plain_member, kind.__members__.values()))
    )


def _listed(kind: type) -> frozenset[int] | None:
    """Return the id of each member the `Enum` `kind` lists, when only those are plain.

    That is an `Enum` of plain scalar values with a `_missing_` of its
    own: ``to_json`` writes a member it lists as 0.45.7 did, and a member
    `_missing_` made may hold any value. None for any other class.
    Removed in 0.48.0.
    """
    return _listed_members(kind) if issubclass(kind, Enum) else None


@_weak_cache
def _listed_members(kind: type[Enum]) -> frozenset[int] | None:
    """Return `_listed` for the `Enum` `kind`. Removed in 0.48.0."""
    if _missing_of(kind) in _KNOWN_MISSING or not _plain_members(kind):
        return None
    return frozenset(map(id, kind.__members__.values()))


def _holds_only_listed(obj: object, kinds: list[type]) -> bool:
    """Return whether each member of an `Enum` in `kinds` that `obj` holds is listed.

    Looks where `types_in` looks: at `obj` and inside dicts, lists and
    tuples, keys included. `kinds` are classes `_listed` knows. Removed in
    0.48.0.
    """
    listed: frozenset[int] = frozenset().union(
        *(cast("frozenset[int]", _listed(kind)) for kind in kinds)
    )
    wanted = frozenset(kinds).__contains__
    pending = [obj]
    members = [obj] if wanted(type(obj)) else []
    seen = {id(obj)}
    while pending:
        held = gc.get_referents(*pending)
        members.extend(compress(held, map(wanted, map(type, held))))
        inner = compress(held, map(_CONTAINERS.__contains__, map(type, held)))
        fresh = {id(item): item for item in inner if id(item) not in seen}
        seen.update(fresh)
        pending = list(fresh.values())
    return listed.issuperset(map(id, members))


def _missing_of(kind: type[Enum]) -> object:
    """Return the function behind the `_missing_` of `kind`. Removed in 0.48.0."""
    return getattr(kind._missing_, "__func__", None)


_KNOWN_MISSING: Final = (_missing_of(Enum), _missing_of(Flag))
"""The `_missing_` of the standard library, which makes no odd member.

Removed in 0.48.0.
"""


def _plain_member(member: Enum) -> bool:
    """Return whether ``to_json`` writes the `Enum` member as 0.45.7 did.

    Its value is a plain scalar. A str, int or float member, which 0.45.7
    wrote as its own content, holds that content as its value. Removed in
    0.48.0.
    """
    try:
        value = member.value
    except Exception:  # noqa: BLE001
        return False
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


def _suspect(written: bytes, keys: set[type], *, zoned: bool) -> bool:
    """Whether `written` may hold a value 0.45.7 wrote so it reads back differently.

    That is a UTC or offset `datetime` or `time`, looked for only when the
    value is `zoned`, holding one with a time zone, or a `None` key, which
    ``to_json`` writes as a non-finite float key too, looked for only when
    `keys` holds one. Plain text can look the same, which only costs the
    check that follows. Each search first looks for one byte, which is
    fast. Removed in 0.48.0.
    """
    if (_NONE in keys or float in keys) and b'"None":' in written:
        return True
    return zoned and _offset_text(written)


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


_Fast: TypeAlias = tuple[object, set[type], set[type], bool]  # noqa: UP040
"""What `_fast` writes, with `_scan` of it."""


def _fast(
    obj: object, accepted: frozenset[type], reads: _Fields
) -> _Fast | None:
    """Return what ``to_json`` writes as 0.45.7 did, or None to take the slow path.

    That is `obj` itself, or its view with each plain dataclass turned into
    its public fields and each subclass of a plain type into that type,
    when every type in it is plain, in `accepted`, an `Enum` of plain
    values, or a pydantic dataclass that writes the same as its fields,
    and when every dict key in it is one 0.45.7 wrote. A member of an
    `Enum` of plain values with a `_missing_` of its own counts when the
    `Enum` lists it. The fields read go to `reads`. The types the value
    holds and those of its keys come with it. Removed in 0.48.0.
    """
    scan = _scan(obj)
    if scan is None:
        return None
    found, keys, zoned = scan
    extra = found - _PLAIN
    if extra and not all(
        kind in accepted or _plain_enum(kind) or _plain_leaf(kind)
        for kind in extra
    ):
        if not all(_viewable(kind, accepted) for kind in extra):
            return _fast_listed(obj, scan, accepted, reads)
        view = _plain_view(obj, accepted, reads)
        if view is None:
            return None
        rescan = _scan(view)
        return None if rescan is None else (view, *rescan)
    return None if _odd_keys(keys) else (obj, found, keys, zoned)


def _fast_listed(
    obj: object, scan: _Scan, accepted: frozenset[type], reads: _Fields
) -> _Fast | None:
    """Return `_fast` for a value that holds an `Enum` with a `_missing_` of its own.

    `scan` is `_scan` of `obj`. None when it holds no such `Enum` of plain
    values, a member one of them does not list, or a type `_fast` leaves
    alone. Removed in 0.48.0.
    """
    found, keys, _ = scan
    extra = found - _PLAIN
    own = [kind for kind in extra if _listed(kind) is not None]
    if not own or not _holds_only_listed(obj, own):
        return None
    extra.difference_update(own)
    if _all_direct(extra, accepted):
        return None if _odd_keys(keys) else (obj, *scan)
    view = (
        _plain_view(obj, accepted, reads)
        if all(_viewable(kind, accepted) for kind in extra)
        else None
    )
    rescan = None if view is None else _scan(view)
    return None if rescan is None else (view, *rescan)


def _all_direct(kinds: set[type], accepted: frozenset[type]) -> bool:
    """Return whether ``to_json`` writes a value of each of `kinds` as 0.45.7 did.

    Removed in 0.48.0.
    """
    return all(
        kind in accepted or _plain_enum(kind) or _plain_leaf(kind)
        for kind in kinds
    )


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
    if (
        accepted is not _FAST
        or not is_dataclass(kind)
        or issubclass(kind, Enum)
    ):
        return False
    return not _is_pydantic(kind) or _pydantic_plain(kind) is not None


_Check: TypeAlias = Callable[[object], bool]  # noqa: UP040
"""Whether a field value is written the same by its field and as it is."""

_Checks: TypeAlias = dict[str, _Check | None]  # noqa: UP040
"""For each field of a pydantic dataclass, its check, None when any value is."""

_PLAIN_CONFIG: Final = frozenset(
    {
        "arbitrary_types_allowed",
        "defer_build",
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

_EXACT: Final = (str, int, float, bool, UUID, date, datetime, time)
"""The field types whose value must have that exact type to be written the same."""

_QUIET_METADATA: Final = (BaseMetadata, GroupedMetadata, str)
"""The `Annotated` metadata that never changes what a field writes."""


@_weak_cache
def _pydantic_plain(kind: type) -> _Checks | None:
    """Return the checks under which the pydantic dataclass `kind` writes as its fields.

    None when it never does: it runs code of its own, names, adds or leaves
    out a field, has a setting that changes what it writes, a serializer in
    its core schema, or a field type whose serializer may turn its value.
    `_field_types` gives the check of each field. Removed in 0.48.0.
    """
    if (
        not is_dataclass(kind)
        or runs_user_code(kind)
        or _schema_serializes(_core_schema(kind))
    ):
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
        allowed = _field_types(info.annotation, info.metadata)
        if allowed is False:
            return None
        checks[name] = allowed
    return checks


def _schema_serializes(schema: object) -> bool:
    """Return whether the pydantic core schema `schema` declares a serializer.

    True for an entry whose key starts with ``serialization`` at any depth,
    such as a serializer, an excluded field or a serialization alias, and
    for a schema that is not a dict, such as one pydantic has yet to build.
    Removed in 0.48.0.
    """
    if not isinstance(schema, dict):
        return True
    pending: list[object] = [schema]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, dict):
            if any(
                isinstance(key, str) and key.startswith("serialization")
                for key in node
            ):
                return True
            pending.extend(node.values())
        elif isinstance(node, list | tuple):
            pending.extend(node)
    return False


@_weak_cache
def _dataclass_plain(kind: type) -> _Checks | None:
    """Return the checks under which pydantic writes the plain dataclass `kind` as its fields.

    Only the fields without a leading ``_`` are checked, since no writer
    writes the others. None when a field type may turn its value, or its
    types cannot be read. Removed in 0.48.0.
    """
    config = getattr(kind, "__pydantic_config__", None) or {}
    if not set(config) <= _PLAIN_CONFIG:
        return None
    try:
        hints = get_type_hints(kind, include_extras=True)
    except Exception:  # noqa: BLE001
        return None
    checks: _Checks = {}
    for name in _public_names(kind):
        allowed = _field_types(hints.get(name, Any))
        if allowed is False:
            return None
        checks[name] = allowed
    return checks


def _field_types(
    annotation: object, metadata: Iterable[object] = ()
) -> _Check | Literal[False] | None:
    """Return the check a value of a field typed `annotation` must pass, None for any.

    A str, an int, a float, a bool, a `UUID`, a date, a datetime or a time
    keeps a value of that exact type, an `Enum` of plain values one of its
    members, a `Literal` of str, int, bool or None one of its values, and
    a dataclass a value of that exact class whose fields keep theirs. A
    list, a tuple or a dict with str keys keeps that exact container of
    values that each keep theirs, and an optional type None too. False for
    any other type, or for `metadata` that may change what it writes. A
    type or metadata that defines its own ``__get_pydantic_core_schema__``
    may. Removed in 0.48.0.
    """
    if not all(
        isinstance(item, _QUIET_METADATA) and not _own_schema(item)
        for item in metadata
    ):
        return False
    if annotation is Any:
        return None
    origin = get_origin(annotation)
    if origin is None:
        if not isinstance(annotation, type) or _own_schema(annotation):
            return False
        return _class_types(annotation)
    return _shaped_types(annotation, origin, get_args(annotation))


def _shaped_types(
    annotation: object, origin: object, args: tuple[object, ...]
) -> _Check | Literal[False] | None:
    """Return `_field_types` for a type with arguments. Removed in 0.48.0."""
    if origin is Annotated:
        return _field_types(args[0], cast("Any", annotation).__metadata__)
    if origin in {Union, UnionType}:
        return _optional_types(args)
    if origin is Literal:
        if all(_is_any(type(arg), _LITERALS) for arg in args):
            return partial(_is_literal, args)
        return False
    return _container_types(origin, args)


_LITERALS: Final = (str, int, bool, type(None))
"""The types of the `Literal` values a field keeps as they are."""


def _class_types(kind: type) -> _Check | Literal[False] | None:
    """Return `_field_types` for a field typed by the class `kind`. Removed in 0.48.0."""
    if _is_any(kind, _EXACT):
        return partial(_is_type, kind)
    if _is_any(kind, (list, tuple, dict)):
        return partial(_is_type, kind)
    if issubclass(kind, Enum):
        return partial(_is_type, kind) if _plain_enum(kind) else False
    if is_dataclass(kind):
        held: ref[type] = ref(cast("type", kind))
        return partial(
            _is_held_type if _is_pydantic(kind) else _fits_dataclass, held
        )
    return False


def _own_schema(item: object) -> bool:
    """Return whether `item` defines its own ``__get_pydantic_core_schema__``.

    Removed in 0.48.0.
    """
    return hasattr(item, "__get_pydantic_core_schema__")


def _optional_types(args: tuple[object, ...]) -> _Check | Literal[False] | None:
    """Return `_field_types` for a union, an optional type only. Removed in 0.48.0."""
    if len(args) != 2 or type(None) not in args:  # noqa: PLR2004
        return False
    inner = _field_types(args[0] if args[1] is type(None) else args[1])
    if inner is False or inner is None:
        return inner
    return partial(_is_none_or, inner)


def _container_types(
    origin: object, args: tuple[object, ...]
) -> _Check | Literal[False] | None:
    """Return `_field_types` for a list, a tuple or a dict of types. Removed in 0.48.0."""
    if origin is list and len(args) == 1:
        inner = _field_types(args[0])
        return False if inner is False else partial(_all_of, list, inner)
    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:  # noqa: PLR2004
        inner = _field_types(args[0])
        return False if inner is False else partial(_all_of, tuple, inner)
    if origin is tuple and args and Ellipsis not in args:
        each = [_field_types(arg) for arg in args]
        if any(check is False for check in each):
            return False
        return partial(_each_of, tuple(cast("list[_Check | None]", each)))
    if origin is dict and len(args) == 2 and args[0] is str:  # noqa: PLR2004
        inner = _field_types(args[1])
        return False if inner is False else partial(_text_keyed, inner)
    return False


def _is_type(kind: type, value: object) -> bool:
    """Return whether `value` is exactly of `kind`. Removed in 0.48.0."""
    return type(value) is kind


def _is_held_type(held: ref[type], value: object) -> bool:
    """Return whether `value` is exactly of the class `held` points to.

    Removed in 0.48.0.
    """
    return type(value) is held()


def _is_none_or(check: _Check, value: object) -> bool:
    """Return whether `value` is None or passes `check`. Removed in 0.48.0."""
    return value is None or check(value)


def _is_literal(allowed: tuple[object, ...], value: object) -> bool:
    """Return whether `value` is one of `allowed`, of the same type. Removed in 0.48.0."""
    return any(type(value) is type(each) and value == each for each in allowed)


def _all_of(kind: type, check: _Check | None, value: object) -> bool:
    """Return whether `value` is exactly a `kind` whose items pass `check`.

    Removed in 0.48.0.
    """
    if type(value) is not kind:
        return False
    return check is None or all(map(check, cast("list[object]", value)))


def _each_of(checks: tuple[_Check | None, ...], value: object) -> bool:
    """Return whether `value` is exactly a tuple whose items pass `checks`, in order.

    Removed in 0.48.0.
    """
    if type(value) is not tuple:
        return False
    return len(value) == len(checks) and all(
        check is None or check(item)
        for check, item in zip(checks, value, strict=True)
    )


def _text_keyed(check: _Check | None, value: object) -> bool:
    """Return whether `value` is exactly a dict of str keys whose values pass `check`.

    Removed in 0.48.0.
    """
    if type(value) is not dict:
        return False
    mapping = cast("dict[object, object]", value)
    if not all(type(key) is str for key in mapping):
        return False
    return check is None or all(map(check, mapping.values()))


def _fits_dataclass(held: ref[type], value: object) -> bool:
    """Return whether `value` is exactly the plain dataclass `held` points to, its fields fitting.

    Removed in 0.48.0.
    """
    kind = held()
    if kind is None or type(value) is not kind:
        return False
    checks = _dataclass_plain(kind)
    return checks is not None and _fits(
        _public_read(value, _public_names(kind)), checks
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
    if issubclass(kind, Enum):
        return _REFUSE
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


def _plain_key_enum(key: object, kind: type) -> bool:
    """Return whether ``to_json`` writes `key`, a str or int `Enum` of class `kind`, as 0.45.7 did.

    Removed in 0.48.0.
    """
    if not issubclass(kind, Enum) or not issubclass(kind, str | int):
        return False
    return _plain_enum(kind) or id(key) in (_listed(kind) or ())


class _PlainView:
    """A value with each plain dataclass turned into its public fields.

    A subclass of a dict, a list or a tuple becomes that type, and a
    pydantic dataclass that writes the same as its fields becomes its
    fields. `view` returns `_REFUSED` when the value holds any other
    pydantic object, itself, a dict key 0.45.7 refused, or any other type
    that is neither in `accepted`, an `Enum` of plain values, nor a
    subclass of a str, an int or a float, at any depth. A member of an
    `Enum` of plain values with a `_missing_` of its own is kept when the
    `Enum` lists it. A dataclass is refused when `accepted` is not
    `_FAST`. Each value is looked inside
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
            return value if id(value) in (_listed(kind) or ()) else _REFUSED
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

        That is when each is kept as it is, when all are containers of one
        kind holding only values kept as they are, or when all are plain
        dataclasses of one class.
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
        elif how == _RECORD:
            return self._records(kind, values)
        return None

    def _records(self, kind: type, values: list[Any]) -> list[Any] | None:
        """Return the public fields of each plain dataclass in `values`, of class `kind`.

        Each field is read once, and checked and turned a whole column at a
        time. None when a value refuses.
        """
        names = _public_names(kind)
        rows = _rows(kind, values)
        reads = self._reads
        for value, row in zip(values, rows, strict=True):
            reads[id(value)] = (value, dict(zip(names, row, strict=True)))
        checks = _pydantic_plain(kind) if _is_pydantic(kind) else None
        columns: list[list[Any]] = []
        for name, column in zip(
            names, map(list, zip(*rows, strict=True)), strict=True
        ):
            check = None if checks is None else checks[name]
            if check is not None and not all(map(check, column)):
                return None
            turned = self._column(column)
            if turned is None:
                return None
            columns.append(turned)
        if not columns:
            return [{} for _ in values]
        return [
            dict(zip(names, row, strict=True))
            for row in zip(*columns, strict=True)
        ]

    def _column(self, column: list[Any]) -> list[Any] | None:
        """Return the views of the values of one field, or None when one refuses."""
        batch = self._batch(column)
        if batch is not None:
            return batch
        kept = self._kept
        turned = [
            item if type(item) in kept else self.view(item) for item in column
        ]
        return None if any(item is _REFUSED for item in turned) else turned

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
            if key_kind not in _KEYS and not _plain_key_enum(key, key_kind):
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


def _rows(kind: type, values: list[Any]) -> list[tuple[Any, ...]]:
    """Return the public fields of each dataclass in `values`, of class `kind`, in order.

    A field that is not set is `_MISSING`. Removed in 0.48.0.
    """
    names = _public_names(kind)
    if not names:
        return [() for _ in values]
    read = _reader(kind)
    try:
        if len(names) == 1:
            return [(field,) for field in map(read, values)]
        return list(map(read, values))
    except AttributeError:
        return [
            tuple(getattr(value, name, _MISSING) for name in names)
            for value in values
        ]


@_weak_cache
def _reader(kind: type) -> Callable[[Any], Any]:
    """Return what reads the public fields of a dataclass of class `kind`, in order.

    Removed in 0.48.0.
    """
    return attrgetter(*_public_names(kind))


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
    view, _, keys, zoned = fast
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
    if not _suspect(written, keys, zoned=zoned):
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
    try:
        _private(obj, user_code, user_code)
        written = None if user_code else _next_form(obj, ascii_only=ascii_only)
    except RecursionError:
        return released
    except Exception as error:  # noqa: BLE001
        if not _is_surrogate_error(error):
            _warn(_unverified(obj))
        return released
    if written is None:
        _warn(_unverified(obj))
        return released
    return _released(obj, default, written, released)


def _next_form(obj: object, *, ascii_only: bool) -> bytes:
    """Return what 0.47.0 writes for `obj`. Removed in 0.48.0.

    Raises:
        Exception: `public_view` or ``to_json`` refuses `obj`.
    """
    return to_json(
        public_view(obj, quiet=True),
        inf_nan_mode="null",
        fallback=unknown,
        ensure_ascii=ascii_only,
    )


def _is_surrogate_error(error: Exception) -> bool:
    """Return whether `error` is ``pydantic_core`` refusing a surrogate in a text.

    Removed in 0.48.0.
    """
    return isinstance(
        error, PydanticSerializationError
    ) and "surrogates not allowed" in str(error)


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

    Runs only in a write. The warnings wait until the write has ended and
    cleared its own state, so nothing a warning handler runs sees that
    state. Removed in 0.48.0.
    """
    state = cast("_Reads", _READ.get())
    if hasattr(state, "kinds"):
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
        if isinstance(value, dict) and any(
            key is None for key, _ in value.items()
        ):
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
        return [item for _, item in value.items()]
    if isinstance(value, list | tuple):
        return list(value)
    if isinstance(value, Enum):
        with suppress(Exception):
            return [value.value]
        return None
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
    old = public_fields(value)
    try:
        _private(value, custom, custom)
        state = _READ.get()
        call = (True, [] if state is None else state.shared)
        new = None if custom else _view(value, call)
    except Exception:  # noqa: BLE001
        return True
    if not isinstance(new, dict) or set(new) != set(old):
        return True
    for name, field_value in old.items():
        before = json.loads(_standard(field_value, json_default))
        after = json.loads(to_json(new[name], inf_nan_mode="null"))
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
