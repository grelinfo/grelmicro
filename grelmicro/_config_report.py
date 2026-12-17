"""The configuration report behind `Grelmicro.describe_config()`.

One report per configured object, each one row per field: the value in
effect, which source supplied it, and every value that was set for it and
lost. The sources are recorded when each config resolves, in
`grelmicro._config`, so building the report reads records and never the
environment.

The user-facing section is "See where a value came from" in `docs/config.md`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Final, cast

from pydantic import BaseModel
from pydantic_core import to_jsonable_python
from typing_extensions import Doc

from grelmicro._config import (
    ConfigSource,
    ConfigSources,
    EnvFallbacks,
    FieldSource,
    Unapplied,
    leaf_source,
    passed_whole,
    reconfigurable_instances,
    secret_fields,
    sources_for,
)
from grelmicro._redact import (
    MAX_DEPTH,
    UNREADABLE,
    field_names,
    has_type,
    is_own_config,
    mask_setting,
    names_a_secret,
    placeholder,
    read_field,
)

if TYPE_CHECKING:
    from grelmicro._app import Grelmicro

__all__ = ["ConfigReport", "FieldReport", "InstanceReport"]

_ENV_NAMESPACE = "GREL_"


@dataclass(frozen=True, slots=True)
class FieldReport:
    """One configuration field, the value in effect, and where it came from."""

    name: Annotated[
        str,
        Doc(
            """
            The field name, such as `lease_duration`. A field of a nested
            config adds its own name after a dot, such as
            `backoff.base_delay`.
            """,
        ),
    ]
    value: Annotated[
        Any,
        Doc(
            """
            The value in effect, such as `timedelta(seconds=120)`. A
            sensitive value is stored as `"***"`, or as a URL with its
            credentials masked, never as the secret itself.
            """,
        ),
    ]
    source: Annotated[ConfigSource, Doc("Which source supplied the value.")]
    variable: Annotated[
        str | None,
        Doc(
            """
            The exact name that was read: the environment variable for
            `env`, the key for `external`. `None` for any other source.
            """,
        ),
    ] = None
    location: Annotated[
        str | None,
        Doc(
            """
            The path or URL of the `ExternalConfig` source for `external`,
            with credentials masked. `None` for any other source.
            """,
        ),
    ] = None
    sensitive: Annotated[
        bool,
        Doc("Whether the value was masked because it holds a credential."),
    ] = False
    key_removed: Annotated[
        bool,
        Doc(
            """
            Whether the `ExternalConfig` key that set the value is gone from
            its source. The value stays in effect until the process restarts
            or the key comes back with a new one.
            """,
        ),
    ] = False
    unapplied: Annotated[
        tuple[Unapplied, ...],
        Doc(
            """
            Values that were set for this field and are not in effect, each
            with the reason. Empty when nothing lost.
            """,
        ),
    ] = ()


class InstanceReport(Mapping[str, FieldReport]):
    """The fields of one configured object, indexed by field name.

    Returned by `ConfigReport.of()`, and yielded by iterating a
    `ConfigReport`. `kind` and `name` say which object it is.
    """

    __slots__ = ("_fields", "kind", "name")

    kind: str
    """The object's kind, as in its environment prefix, such as `"lock"`."""

    name: str
    """The object's name, such as `"cart"`. `"default"` for most."""

    def __init__(
        self, kind: str, name: str, fields: Mapping[str, FieldReport]
    ) -> None:
        """Hold the fields of the object `kind`/`name`, in field order."""
        self.kind = kind
        self.name = name
        self._fields = dict(fields)

    def __getitem__(self, field: str) -> FieldReport:
        """Return the report of `field`."""
        return self._fields[field]

    def __iter__(self) -> Iterator[str]:
        """Iterate over the field names, in declaration order."""
        return iter(self._fields)

    def __len__(self) -> int:
        """Return the number of fields."""
        return len(self._fields)

    def __repr__(self) -> str:
        """Return the fields, which hold no credential."""
        fields = list(self._fields.values())
        return f"InstanceReport({self.kind!r}, {self.name!r}, {fields!r})"

    def render(self) -> str:
        """Return the object as text: a heading, then one line per field."""
        return "\n".join(_render(self))


class ConfigReport:
    """Every configured object and the source of each of its values.

    Returned by `Grelmicro.describe_config()`. Iterate it for one
    `InstanceReport` per object, or ask for one object with `of()`:

    ```python
    report = micro.describe_config()

    lease = report.of(lock)["lease_duration"]
    assert lease.source == "env"

    print(report.render())
    ```
    """

    __slots__ = ("_by_object", "_reports")

    def __init__(self, entries: list[tuple[object, InstanceReport]]) -> None:
        """Hold one report per object, in the order they were found."""
        self._reports = tuple(report for _, report in entries)
        # Holds each object, so its identity cannot be reused for another
        # while the report lives.
        self._by_object = {id(item): (item, report) for item, report in entries}

    def __reduce__(
        self,
    ) -> tuple[Callable[..., ConfigReport], tuple[tuple[InstanceReport, ...]]]:
        """Pickle the object reports alone, never the objects they describe.

        `of()` finds no object in a report read back.
        """
        return _without_objects, (self._reports,)

    def of(self, item: object) -> InstanceReport:
        """Return the report of `item`, a pattern, component or provider.

        Raises:
            KeyError: If `item` has no configuration in this report.
        """
        found = self._by_object.get(id(item))
        if found is None or found[0] is not item:
            msg = f"{type(item).__name__} has no configuration in this report"
            raise KeyError(msg)
        return found[1]

    def __iter__(self) -> Iterator[InstanceReport]:
        """Iterate over the object reports, components first."""
        return iter(self._reports)

    def __len__(self) -> int:
        """Return the number of objects."""
        return len(self._reports)

    def __repr__(self) -> str:
        """Return the object reports, which hold no credential."""
        return f"ConfigReport({list(self._reports)!r})"

    def render(self) -> str:
        """Return every object as text, a blank line between two."""
        if not self._reports:
            return "No configuration recorded."
        return "\n\n".join(report.render() for report in self._reports)


def _without_objects(reports: tuple[InstanceReport, ...]) -> ConfigReport:
    """Return a report of `reports` that holds no object."""
    report = ConfigReport([])
    report._reports = reports  # noqa: SLF001
    return report


def _text(value: object) -> str:
    """Return a value as it would be written in a variable.

    A value no serializer can write, such as bytes that are not UTF-8,
    falls back to its `repr`, so one field never breaks the whole report.
    """
    try:
        plain = to_jsonable_python(value, fallback=repr)
        return plain if isinstance(plain, str) else json.dumps(plain)
    except Exception:  # noqa: BLE001
        return _repr(value)


def _repr(value: object) -> str:
    """Return the `repr` of `value`, or its type when even that fails."""
    try:
        return repr(value)
    except Exception:  # noqa: BLE001
        return f"<{type(value).__name__}>"


def _origin(field: FieldReport) -> str:
    """Return the source column of one line."""
    if field.source == "env":
        return f"env {field.variable}"
    if field.source == "external":
        where = f" ({field.location})" if field.location else ""
        removed = ", key removed" if field.key_removed else ""
        return f"external {field.variable}{where}{removed}"
    return field.source


_SET_IN_CODE: Final[Mapping[str, str]] = {
    "keyword": "keyword argument",
    "from_config": "from_config",
    "reconfigure": "reconfigure() call",
}
"""How a line names a value that lost and was set in code, by its source."""


def _lost(unapplied: Unapplied) -> str:
    """Return the line naming one value that lost.

    A variable is written after the source it was set in, `env` or
    `external`, as the source column writes it.
    """
    name = (
        f"{unapplied.source} {unapplied.variable}"
        if unapplied.variable
        else _SET_IN_CODE.get(unapplied.source, unapplied.source)
    )
    return f"    not applied: {name} ({unapplied.reason})"


def _render(report: InstanceReport) -> Iterator[str]:
    """Yield the lines of one object: its heading, then aligned fields."""
    yield f"{report.kind}/{report.name}"
    fields = list(report.values())
    if not fields:
        return
    texts = [_text(field.value) for field in fields]
    name_width = max(len(field.name) for field in fields)
    value_width = max(len(text) for text in texts)
    for field, text in zip(fields, texts, strict=True):
        line = (
            f"  {field.name:<{name_width}}  {text:<{value_width}}"
            f"  {_origin(field)}"
        )
        yield line.rstrip()
        yield from (_lost(unapplied) for unapplied in field.unapplied)


def shown_field(
    value: object, *, name: str, own: bool, secret: bool
) -> tuple[object, bool]:
    """Return a field as both reports show it, and whether it was masked.

    The one masking door of `describe()` and `describe_config()`, by the
    deny-by-default rule of `mask_setting`. `secret` says a secret source
    set the value, from its record or from the mark on its config object.
    """
    return mask_setting(value, name=name, own=own, secret=secret)


def _opens(value: object, *, name: str, own: bool, secret: bool) -> bool:
    """Return whether a field is reported as one row per field of its model.

    Only a grelmicro config model is opened. A model of yours is one row,
    shown as its type. Never raises: a value that cannot be inspected is
    one row, which the masking walk shows as its type.
    """
    if secret or (not own and names_a_secret(name)):
        return False
    return has_type(value, BaseModel) and is_own_config(value)


def _leaf_source(
    parent: FieldSource, model: BaseModel, field: str
) -> FieldSource:
    """Return the source of a nested field, the parent's when it cannot be read."""
    try:
        return leaf_source(parent, model, field)
    except Exception:  # noqa: BLE001
        return replace(parent, leaves=None)


def _rows(
    prefix: tuple[str, ...],
    name: str,
    value: object,
    source: FieldSource,
    *,
    own: bool = True,
    secret: bool = False,
    seen: frozenset[int] = frozenset(),
) -> Iterator[FieldReport]:
    """Yield the rows of one field, one per leaf of a nested grelmicro model.

    `own` says whether the model holding the field is grelmicro's, whose
    fields are masked by type only. A model that holds itself, or one
    nested deeper than `MAX_DEPTH`, is one row shown as its type.
    """
    path = (*prefix, name)
    secret = secret or source.secret
    if _opens(value, name=name, own=own, secret=secret):
        value = cast("BaseModel", value)
        if len(path) > MAX_DEPTH or id(value) in seen:
            shown: object = placeholder(value)
            sensitive = True
        else:
            marked = secret_fields(value)
            for inner in field_names(value):
                yield from _rows(
                    path,
                    inner,
                    read_field(value, inner),
                    _leaf_source(source, value, inner),
                    secret=inner in marked,
                    seen=seen | {id(value)},
                )
            return
    else:
        shown, sensitive = shown_field(value, name=name, own=own, secret=secret)
    yield FieldReport(
        name=".".join(path),
        value=shown,
        source=source.source,
        variable=source.variable,
        location=source.location,
        sensitive=sensitive,
        key_removed=source.key_removed,
        unapplied=source.unapplied,
    )


def instance_report(
    kind: str,
    name: str,
    config: BaseModel,
    sources: ConfigSources | None,
    fallbacks: EnvFallbacks | None = None,
) -> InstanceReport:
    """Return the report of one config, for the object `kind`/`name`.

    A config with no record was built some other way and handed over whole,
    so a field it set reports `from_config` and the rest `default`. A field
    in `fallbacks` reports the value it takes from outside the config, and
    the source of that value.
    """
    recorded = sources if sources is not None else passed_whole(config)
    own = is_own_config(config)
    marked = secret_fields(config)
    rows: dict[str, FieldReport] = {}
    for field in field_names(config):
        found = fallbacks.get(field) if fallbacks else None
        value, source = (
            found
            if found is not None
            else (read_field(config, field), recorded.of(field))
        )
        for row in _rows(
            (),
            field,
            value,
            source,
            own=own,
            secret=field in marked,
        ):
            rows[row.name] = row
    return InstanceReport(kind, name, rows)


def _segment(prefix: str) -> str:
    """Return a prefix as one lower-case segment."""
    return prefix.removeprefix(_ENV_NAMESPACE).strip("_").lower()


def _identity(item: object, sources: ConfigSources | None) -> tuple[str, str]:
    """Return an object's kind and name.

    The kind is the segment of the prefix its config resolved under, as the
    environment spells it. The name is the object's own, as written, since
    a report is looked up by object and a name can hold any character.
    """
    prefix = sources.env_prefix if sources is not None else None
    found = _attribute(item, "_env_prefix")
    prefix = prefix or (cast("str", found) if has_type(found, str) else None)
    kind_prefix = sources.kind_env_prefix if sources is not None else None
    named = _attribute(item, "name")
    own = cast("str", named) if has_type(named, str) else None
    if prefix:
        if kind_prefix and prefix.upper().startswith(kind_prefix.upper()):
            name = _segment(prefix[len(kind_prefix) :]) if own is None else own
            return _segment(kind_prefix), name
        return _segment(prefix), "default" if own is None else own
    kind = _attribute(item, "kind")
    if not has_type(kind, str) or not kind:
        kind = type(item).__name__.lower()
    return cast("str", kind), "default" if own is None else own


def _setting(provider: object, field: str) -> object:
    """Return a provider setting, `UNREADABLE` when reading it raises."""
    try:
        return getattr(provider, f"_{field}", None)
    except Exception:  # noqa: BLE001
        return UNREADABLE


def _attribute(item: object, name: str) -> object:
    """Return an attribute of `item`, or `None` when reading it raises."""
    try:
        return getattr(item, name, None)
    except Exception:  # noqa: BLE001
        return None


def _config_of(item: object) -> BaseModel | None:
    """Return the config an object runs on, or `None` if it holds none yet.

    Most objects keep it in `_config`. `Log`, `Metrics` and `Trace` resolve
    theirs when the app opens and keep it in `_resolved` until it closes.
    """
    for attribute in ("_config", "_resolved"):
        config = _attribute(item, attribute)
        if has_type(config, BaseModel):
            return cast("BaseModel", config)
    return None


def _provider_report(provider: object) -> InstanceReport:
    """Return the report of a provider.

    A provider composes its connection rather than holding a config, so it
    records the source of each setting it reads and reports those, each
    read from the attribute of the same name. One that reads no setting,
    such as one built from a client it was handed, reports no field.
    """
    found = _attribute(provider, "_sources")
    sources = cast("dict[str, Any]", found) if has_type(found, dict) else {}
    short_name = _attribute(provider, "short_name")
    kind = (
        cast("str", short_name)
        if has_type(short_name, str)
        else type(provider).__name__
    )
    prefix = _attribute(provider, "_env_prefix")
    env_prefix = cast("str", prefix) if has_type(prefix, str) else ""
    default_prefix = f"{kind.upper()}_"
    name = (
        "default"
        if env_prefix in {"", default_prefix}
        else _segment(env_prefix)
    )
    rows: dict[str, FieldReport] = {}
    for field, source in sources.items():
        if not has_type(source, FieldSource):
            continue
        rows.update(
            (row.name, row)
            for row in _rows((), field, _setting(provider, field), source)
        )
    return InstanceReport(kind, name, rows)


def build_config_report(micro: Grelmicro) -> ConfigReport:
    """Build the configuration report for `micro`.

    Covers its providers, its registered components and every live pattern
    in the process, the set `ExternalConfig` reconfigures. Each object is
    reported once, however many ways it was found.
    """
    entries: list[tuple[object, InstanceReport]] = []
    seen: set[int] = set()
    for provider in micro.providers:
        if id(provider) not in seen:
            seen.add(id(provider))
            entries.append((provider, _guarded(provider, _provider_report)))
    entries.extend(_reports_of(micro.components, seen))
    patterns = _reports_of(reconfigurable_instances(), seen)
    # The process-wide set has no order of its own, so sort it to keep the
    # report stable from one call to the next.
    patterns.sort(key=lambda entry: (entry[1].kind, entry[1].name))
    entries.extend(patterns)
    return ConfigReport(entries)


def _reports_of(
    items: Iterable[object], seen: set[int]
) -> list[tuple[object, InstanceReport]]:
    """Return the report of each item with a config not reported yet."""
    found: list[tuple[object, InstanceReport]] = []
    for item in items:
        config = _config_of(item)
        if config is None or id(item) in seen:
            continue
        seen.add(id(item))
        found.append((item, _guarded(item, partial(_report_of, config=config))))
    return found


def _report_of(item: object, *, config: BaseModel) -> InstanceReport:
    """Return the report of one object running on `config`."""
    sources = sources_for(item, config)
    kind, name = _identity(item, sources)
    return instance_report(
        kind, name, config, sources, _env_fallbacks(item, config)
    )


def _env_fallbacks(item: object, config: BaseModel) -> EnvFallbacks | None:
    """Return what an object recorded it takes from outside `config`.

    `Metrics` and `Trace` record it when they resolve their config. A
    record kept for another config is not read.
    """
    match _attribute(item, "_env_fallbacks"):
        case (recorded, fallbacks) if recorded is config:
            return cast("EnvFallbacks", fallbacks)
        case _:
            return None


def _guarded(
    item: object, build: Callable[[object], InstanceReport]
) -> InstanceReport:
    """Return `build(item)`, or a report with no field when it raises.

    One object that cannot be read never breaks the report of the others.
    """
    try:
        return build(item)
    except Exception:  # noqa: BLE001
        return InstanceReport(type(item).__name__.lower(), "default", {})
