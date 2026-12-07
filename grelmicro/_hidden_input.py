"""Validation errors that never carry the input they refused.

A model that holds a secret sees it in its input, so pydantic's error repeats
it under `input` in `errors()` and `json()`. `hide_input_in_errors` hides the
input from `str()` only.
"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    LiteralString,
    Self,
    cast,
    get_args,
)

from pydantic import BaseModel, ValidationError
from pydantic_core import (
    CoreSchema,
    ErrorType,
    PydanticCustomError,
    core_schema,
)

if TYPE_CHECKING:
    from pydantic import GetCoreSchemaHandler
    from pydantic.config import ExtraValues
    from pydantic_core import InitErrorDetails


HIDDEN_INPUT: Final = "**********"
"""What a validation error shows in place of the input it refused."""

_KNOWN_ERROR_TYPES: Final = frozenset(get_args(ErrorType))
"""Every error type pydantic raises itself, rebuilt from its type alone."""


def without_input(exc: ValidationError) -> ValidationError:
    """Return `exc` with the input of every error replaced by `HIDDEN_INPUT`.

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
            "input": HIDDEN_INPUT,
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
        raise without_input(exc) from None


class InputHidingModel(BaseModel):
    """A model whose validation errors never carry the input they refused.

    The input of a model that holds a secret carries that secret, and so does
    the input of any model that nests one. Every error a validation raises
    has its input replaced, so the secret stays out of `str()`, `repr()`,
    `errors()` and `json()` alike. A subclass and a `BaseSettings` built on
    one inherit this.
    """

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
            raise without_input(exc) from None
