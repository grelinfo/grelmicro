"""Checks on the key function and key template a component takes."""

from collections.abc import Callable, Collection
from string import Formatter
from typing import Any

from grelmicro._wrapping import named

type KeyFunction = Callable[
    [Callable[..., Any], tuple[Any, ...], dict[str, Any]], str
]
"""A function deriving a key from a decorated call.

It receives the decorated function, the call's positional arguments, and its
keyword arguments, and returns the key string.
"""


def check_key_function(key: object) -> None:
    """Refuse a `key=` that is neither `None` nor a function.

    Raises:
        TypeError: If `key` is not callable.
    """
    if key is not None and not callable(key):
        msg = "key must be a function"
        raise TypeError(msg)


def check_key_choice(key: object, key_template: str | None) -> None:
    """Refuse a `key=` that is not a function, or both `key=` and `key_template=`.

    Raises:
        TypeError: If `key` is not a function, or both were passed.
    """
    if isinstance(key, str):
        msg = "key must be a function, use key_template= for a template"
        raise TypeError(msg)
    check_key_function(key)
    if key is not None and key_template is not None:
        msg = (
            "Pass either key= or key_template=, not both. key_template= "
            "renders the key from the call's arguments, a key= function "
            "derives it for the fully dynamic case."
        )
        raise TypeError(msg)


def template_fields(template: str, what: str) -> list[str]:
    """Return the parameter names a key template reads.

    Args:
        template: The template, as in `"user:{user_id}"`.
        what: What the template is, as the message opens, for example
            `"Rate limiter key template"`.

    Raises:
        ValueError: If the template cannot be read, or reads a
            positional field, which names no parameter.
    """
    try:
        parsed = list(Formatter().parse(template))
    except ValueError as error:
        msg = f"{what} {template!r} cannot be read: {error}."
        raise ValueError(msg) from None
    fields = []
    for _, field, spec, _ in parsed:
        if field is not None:
            fields.append(field.split(".")[0].split("[")[0])
        if spec:
            fields.extend(template_fields(spec, what))
    if any(name == "" or name.isdigit() for name in fields):
        msg = (
            f"{what} {template!r} reads a positional field. Name the "
            'parameter instead, as in "user:{user_id}".'
        )
        raise ValueError(msg)
    return fields


def check_template_fields(
    template: str,
    fields: Collection[str],
    parameters: Collection[str],
    function: object,
    what: str,
) -> None:
    """Refuse a key template naming a parameter `function` does not take.

    Args:
        template: The template, as in `"user:{user_id}"`.
        fields: The names the template reads, from `template_fields`.
        parameters: The parameter names of `function`.
        function: The decorated function, named in the message.
        what: What the template is, as the message opens.

    Raises:
        ValueError: If a field names no parameter of `function`.
    """
    unknown = sorted(set(fields) - set(parameters))
    if unknown:
        names = ", ".join(unknown)
        msg = (
            f"{what} {template!r} names {names}, which {named(function)} "
            "does not take."
        )
        raise ValueError(msg)
