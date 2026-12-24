"""Shared types used across grelmicro modules and in user configuration."""

import re
from collections.abc import Iterable
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Generic,
    Literal,
    LiteralString,
    Self,
    TypeVar,
    cast,
    get_args,
)

from pydantic import (
    AnyUrl,
    BaseModel,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    Secret,
    ValidationError,
)
from pydantic.config import ExtraValues
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import (
    CoreSchema,
    ErrorType,
    PydanticCustomError,
    core_schema,
)

from grelmicro._redact import redact_url
from grelmicro._timezone import normalize_timezone_name

if TYPE_CHECKING:
    from pydantic_core import InitErrorDetails

__all__ = [
    "BackendScope",
    "Environment",
    "LogLevel",
    "SecretUrl",
    "TableNames",
    "TimeZoneName",
]

_TZ_ERROR_CODE = "time_zone_name"
"""Error code pydantic reports for an unusable timezone name."""

_TZ_ERROR_TEMPLATE = "{reason}"
"""Error template rendering the reason `normalize_timezone_name` reported."""

type LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
"""Standard logging level names, matching `logging.getLevelName` output."""

type Environment = Literal["development", "test", "staging", "production"]
"""Deployment tier the application runs in.

The well-known values of the OpenTelemetry `deployment.environment.name`
attribute. `Grelmicro(environment=...)` and `GREL_ENVIRONMENT` take one, and
`staging` and `production` turn the backend scope check into an error. A tier
your organisation calls something else maps onto the closest of the four.
"""

type BackendScope = Literal["process", "host", "cluster"]
"""How far a backend shares the state it holds.

Ordered: `process` is one process (Memory), `host` is the processes on one
host (SQLite), `cluster` is every process that connects to the backend
(Redis, Valkey, Postgres, Kubernetes). An Adapter declares its own as a
`scope` class attribute, and a Component `requires` at least one of them.
"""

type TableNames = Literal["legacy", "prefixed"]
"""The default table names a SQL provider gives its stores, in any case.

`legacy` keeps the names stores use until 0.46.0, such as `locks`.
`prefixed` gives each `grelmicro_` plus that name, such as
`grelmicro_locks`, the default from 0.46.0. `PostgresProvider` and
`SQLiteProvider` take it as `table_names=`.
"""


class TimeZoneName(str):
    """An IANA timezone name, such as `UTC` or `Europe/Zurich`.

    Validation accepts any casing and stores the name in the casing the
    timezone database uses, so `europe/zurich` and `Europe/Zurich` behave
    the same on every filesystem.

    A name is accepted only when `zoneinfo` can load it. An abbreviation
    that names no zone, such as `PST`, is rejected where it is written
    rather than at the first use of the value.
    """

    __slots__ = ()

    @classmethod
    def _validate(cls, value: str) -> TimeZoneName:
        """Return the validated timezone name.

        Raises:
            PydanticCustomError: If no timezone of that name can be loaded.
        """
        try:
            return cls(normalize_timezone_name(value))
        except ValueError as error:
            raise PydanticCustomError(
                _TZ_ERROR_CODE, _TZ_ERROR_TEMPLATE, {"reason": str(error)}
            ) from None

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[Any], handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        """Return the core schema that validates the timezone name."""
        return core_schema.no_info_after_validator_function(
            cls._validate,
            core_schema.str_schema(min_length=1),
        )


UrlType = TypeVar("UrlType", default=AnyUrl)
"""The URL type carried by a `SecretUrl`, defaulting to `AnyUrl`."""


_URL_SHAPE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
"""The start of a URL, whose credentials `redact_url` can find."""


class _RedactedInput(str):
    """A `SecretUrl` input as a validation error shows it, redacted.

    A string without a `scheme://` is masked whole, since a keyword DSN or
    a bare password has no URL shape to redact by. `raw` is the input until
    it is refused.
    """

    __slots__ = ("raw",)

    raw: object

    def __new__(cls, value: object) -> Self:
        """Return the redacted text of `value`, holding `value`."""
        shown = "**********"
        if isinstance(value, Secret):
            shown = str(value)
        elif isinstance(value, str) and _URL_SHAPE.match(value):
            shown = redact_url(value)
        # An error is written as JSON, which holds no lone surrogate.
        shown = shown.encode(errors="replace").decode()
        self = super().__new__(cls, shown)
        self.raw = value
        return self


def _validate_redacted(
    held: _RedactedInput, handler: core_schema.ValidatorFunctionWrapHandler
) -> object:
    """Validate the held input, raising an error that never carries it.

    The value keeps the text to show, read off the input as it was
    written.

    Raises:
        PydanticCustomError: If the inner type rejects the input. It keeps
            the type, message and context of the inner error.
    """
    raw = held.raw
    held.raw = None
    try:
        value = handler(raw)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        raise PydanticCustomError(
            cast("LiteralString", errors[0]["type"]),  # type: ignore[redundant-cast]
            "{reason}",
            {
                **errors[0].get("ctx", {}),
                "reason": ", ".join(error["msg"] for error in errors),
            },
        ) from None
    url = cast("SecretUrl[Any]", value)
    url._keep_display(raw)  # noqa: SLF001
    return url


class SecretUrl(Secret[UrlType], Generic[UrlType]):
    """A URL whose embedded credentials never reach any output.

    A URL carries its credentials inside itself: the password sits in the
    userinfo section (`redis://user:password@host`) and tokens often ride
    in the query string (`?api_key=...`) or fragment
    (`#access_token=...`). A plain URL field puts those in `repr()`,
    `model_dump()`, `model_dump_json()`, and any log line that prints the
    settings object.

    `SecretUrl` shows the URL with its credentials replaced by `***`
    everywhere the value is displayed or dumped, so an operator still
    reads the scheme, host, port, and path. The real URL comes back from
    `get_secret_value()`:

    ```python
    from pydantic import BaseModel, RedisDsn
    from grelmicro.types import SecretUrl


    class Settings(BaseModel):
        url: SecretUrl[RedisDsn]


    settings = Settings(url="redis://app:hunter2@cache:6379/0")

    print(repr(settings))
    #> Settings(url=SecretUrl('redis://app:***@cache:6379/0'))

    print(settings.url.get_secret_value())
    #> redis://app:hunter2@cache:6379/0
    ```

    Parametrize it with any pydantic URL type to keep that type's
    validation: `SecretUrl[RedisDsn]` accepts only Redis schemes, and
    `SecretUrl[PostgresDsn]` accepts the multi-host Postgres form.
    Unparametrized, `SecretUrl` accepts any URL. Use `SecretUrl[str]` for
    an endpoint that is not always a full URL, such as the `host:port`
    form the OTLP gRPC exporter takes.

    Parametrized with anything that is not a URL or a string, the whole
    value is masked instead, since nothing can be redacted from it
    safely.

    A value the inner type rejects shows the same redacted form in the
    `ValidationError`, so a model needs no `hide_input_in_errors` to keep
    the credentials out of the error.

    A default written as a string is part of the JSON schema of the model,
    as it is for every pydantic type. Put no credential in one.
    """

    _shown: str | None = None
    """The redacted text of the input, kept when it was validated."""

    def _keep_display(self, raw: object) -> None:
        """Keep the redacted text of `raw`, the input this was validated from.

        A parser moves or drops pieces of a password it could not read, so
        only the text as written tells where the password is.
        """
        if isinstance(raw, SecretUrl):
            self._shown = raw._display()  # noqa: SLF001
        elif isinstance(raw, str) and self._holds_url():
            self._shown = redact_url(raw)

    def _holds_url(self) -> bool:
        """Return whether the value is a URL or a string."""
        value = self.get_secret_value()
        return isinstance(value, str) or hasattr(value, "unicode_string")

    def _display(self) -> str:
        """Return the URL with every credential replaced by `***`."""
        if self._shown is not None:
            return self._shown
        value = self.get_secret_value()
        if not self._holds_url():
            return "**********"
        return redact_url(str(value), rewritten=not isinstance(value, str))

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[Any], handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        """Return the secret schema, with the input redacted in its errors."""
        schema: Any = super().__get_pydantic_core_schema__(source, handler)
        return core_schema.chain_schema(
            [
                core_schema.no_info_plain_validator_function(_RedactedInput),
                core_schema.no_info_wrap_validator_function(
                    _validate_redacted, schema
                ),
            ],
            serialization=schema.get("serialization"),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        """Mark the field write-only so generated schemas flag it as secret."""
        if core_schema["type"] == "chain":
            chain: Any = core_schema
            core_schema = chain["steps"][-1]["schema"]
        schema: dict[str, Any] = handler(core_schema)
        schema["writeOnly"] = True
        return schema


_HIDDEN_INPUT: Final = "**********"
"""What a validation error shows in place of the input it refused."""

_KNOWN_ERROR_TYPES: Final = frozenset(get_args(ErrorType))
"""Every error type pydantic raises itself, rebuilt from its type alone."""


def _without_input(exc: ValidationError) -> ValidationError:
    """Return `exc` with the input of every error replaced by `_HIDDEN_INPUT`.

    Each error keeps its type, location, message and context. An error type
    pydantic does not define is rebuilt as a `PydanticCustomError` with the
    message it already rendered.
    """
    details: list[InitErrorDetails] = []
    for error in exc.errors(include_url=False, include_input=False):
        context = error.get("ctx")
        error_type: str | PydanticCustomError = error["type"]
        if error_type not in _KNOWN_ERROR_TYPES:
            error_type = PydanticCustomError(
                cast("LiteralString", error["type"]),  # type: ignore[redundant-cast]
                cast("LiteralString", error["msg"]),  # type: ignore[redundant-cast]
                context,
            )
        detail: InitErrorDetails = {
            "type": error_type,
            "loc": error["loc"],
            "input": _HIDDEN_INPUT,
        }
        if context is not None:
            detail["ctx"] = context
        details.append(detail)
    return ValidationError.from_exception_data(
        exc.title, details, hide_input=True
    )


def _validate_without_input(
    value: object, handler: core_schema.ValidatorFunctionWrapHandler
) -> object:
    """Validate `value`, raising an error that never carries any input.

    Raises:
        ValidationError: If validation fails. It keeps the type, location,
            message and context of every error.
    """
    try:
        return handler(value)
    except ValidationError as exc:
        raise _without_input(exc) from None


def _shown_field(value: object) -> object:
    """Return a field value to show, a URL in it with its credentials masked."""
    if type(value) is dict:
        return {
            _shown_field(key): _shown_field(item) for key, item in value.items()
        }
    for collection in (list, tuple, set, frozenset):
        if type(value) is collection:
            return collection(
                map(_shown_field, cast("Iterable[object]", value))
            )
    is_text = type(value) is str and "://" in value
    if is_text or hasattr(value, "unicode_string"):
        shown = redact_url(str(value), rewritten=not is_text)
        return value if shown == str(value) else shown
    return value


class _InputHidingModel(BaseModel):
    """A model whose validation errors never carry the input they refused.

    The input of a model that holds a secret carries that secret, and so does
    the input of any model that nests one. Every error a validation raises
    has its input replaced, so the secret stays out of `str()`, `repr()`,
    `errors()` and `json()` alike. A subclass and a `BaseSettings` built on
    one inherit this.

    Its `repr()` shows a URL held as plain text with its credentials
    replaced by `***`.
    """

    def __repr_args__(self) -> Iterable[tuple[str | None, Any]]:
        """Return the fields to show, with the credentials in a URL masked."""
        return [
            (name, _shown_field(value))
            for name, value in super().__repr_args__()
        ]

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[BaseModel], handler: GetCoreSchemaHandler, /
    ) -> CoreSchema:
        """Return the model schema, wrapped so its errors carry no input."""
        schema: dict[str, Any] = dict(handler(source))
        ref = schema.pop("ref", None)
        metadata = schema.pop("metadata", None)
        return core_schema.no_info_wrap_validator_function(
            _validate_without_input,
            cast("CoreSchema", schema),
            ref=ref,
            metadata=metadata,
        )

    @classmethod
    def model_validate_json(
        cls,
        json_data: str | bytes | bytearray,
        *,
        strict: bool | None = None,
        extra: ExtraValues | None = None,
        context: Any | None = None,  # noqa: ANN401
        by_alias: bool | None = None,
        by_name: bool | None = None,
    ) -> Self:
        """Validate a JSON document, refusing it with no input in the error.

        A document that is not valid JSON is refused before the model
        schema runs, with the whole document as the input of the error.
        That input is hidden here.
        """
        try:
            return super().model_validate_json(
                json_data,
                strict=strict,
                extra=extra,
                context=context,
                by_alias=by_alias,
                by_name=by_name,
            )
        except ValidationError as exc:
            raise _without_input(exc) from None
