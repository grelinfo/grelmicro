"""The default table names a SQL provider gives the stores it builds."""

import warnings
from typing import Annotated

from pydantic import BaseModel, ConfigDict, ValidationError

from grelmicro._config import any_case
from grelmicro._diagnostics import SPLIT_TABLES, diagnostic
from grelmicro._unset import CallSite, DefaultTableName
from grelmicro.errors import SettingsValidationError, SplitTablesWarning
from grelmicro.types import TableNames

type _TableNamesField = Annotated[TableNames | None, any_case(TableNames)]


class _TableNamesValue(BaseModel):
    """Validate a `table_names` passed in."""

    model_config = ConfigDict(hide_input_in_errors=True)

    table_names: _TableNamesField = None


def resolve_table_names(table_names: str | None) -> TableNames | None:
    """Validate the `table_names` keyword, matched in any case.

    Returns None when it is None. The environment is never read.

    Raises:
        SettingsValidationError: When the value is not `legacy` or
            `prefixed`. The rejected value is not echoed.
    """
    if table_names is None:
        return None
    try:
        return _TableNamesValue.model_validate(
            {"table_names": table_names}
        ).table_names
    except ValidationError as error:
        raise SettingsValidationError(error) from None


def resolve_table_name(table_name: str, table_names: TableNames | None) -> str:
    """Return the table name a store uses, given its provider's `table_names`.

    A name passed in is kept. A default follows `table_names`, and stays a
    default that is checked on open when `table_names` is None.
    """
    if not isinstance(table_name, DefaultTableName) or table_names is None:
        return table_name
    if table_names == "legacy":
        return table_name.was
    return str(table_name)


def _provider_of(adapter: str) -> str:
    """Return the provider that builds `adapter`."""
    return (
        "PostgresProvider"
        if adapter.startswith("Postgres")
        else "SQLiteProvider"
    )


def old_table_only_message(*, adapter: str, old: str, new: str) -> str:
    """Return the error for a default store whose old table alone exists.

    `old` and `new` are named as the message names them, with a schema on
    Postgres.
    """
    rename = f"rename `{old}` to `{new}`"
    if adapter == "SQLiteReadWriteLockAdapter":
        rename += f" and `{old}_holders` to `{new}_holders`"
    return (
        f"`{adapter}` defaults to `{new}` from 0.46.0, but only `{old}` "
        f'exists. Pass `table_names="legacy"` to `{_provider_of(adapter)}` '
        f"to keep using it, or {rename}."
    )


def check_default_table(
    table_name: str,
    *,
    adapter: str,
    old: str | None,
    new: str | None,
    at: CallSite | None,
) -> None:
    """Refuse or warn when a default store finds its table from before 0.46.0.

    `old` and `new` are the old and the new default table as the database
    names them, or None when it has no such table. A name passed in, or one
    `table_names` picked, checks nothing.

    Raises:
        SettingsValidationError: When only the old table exists.
    """
    if not isinstance(table_name, DefaultTableName) or at is None:
        return
    if old is None:
        return
    if new is None:
        msg = old_table_only_message(
            adapter=adapter, old=old, new=str(table_name)
        )
        raise SettingsValidationError(msg)
    message = (
        f"`{adapter}` opens `{new}`, its default from 0.46.0, while `{old}` "
        f"still exists. A replica that uses `{old}` does not share its state "
        "with this one. Give every replica the same `table_names=` on its "
        "provider, then drop the table none of them uses."
    )
    warnings.warn_explicit(
        diagnostic(SPLIT_TABLES, message),
        SplitTablesWarning,
        at.filename,
        at.lineno,
        module=at.module,
        registry=at.registry,
    )
