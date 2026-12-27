"""Checks on the key function and key template a component takes."""

import inspect
from annotationlib import Format
from collections.abc import Callable, Collection
from string import Formatter
from typing import Any
from weakref import WeakKeyDictionary

from grelmicro._wrapping import named

type KeyFunction = Callable[
    [Callable[..., Any], tuple[Any, ...], dict[str, Any]], str
]
"""A function deriving a key from a decorated call.

It receives the decorated function, the call's positional arguments, and its
keyword arguments, and returns the key string.
"""

type KeyRenderer = Callable[[tuple[Any, ...], dict[str, Any]], str]
"""A function rendering a key from a call's positional and keyword arguments."""


def check_key_function(key: object) -> None:
    """Refuse a `key=` that is neither `None` nor a function.

    Raises:
        TypeError: If `key` is not callable.
    """
    if key is not None and not callable(key):
        msg = "key must be a function"
        raise TypeError(msg)


def check_key_choice(
    key: object, key_template: str | None, name: str = "key"
) -> None:
    """Refuse a `key=` that is not a function, or both `key=` and `key_template=`.

    Args:
        key: The key function passed.
        key_template: The key template passed.
        name: The name of the key function parameter, as messages say it.

    Raises:
        TypeError: If `key` is not a function, or both were passed.
    """
    if isinstance(key, str):
        msg = f"{name} must be a function, use key_template= for a template"
        raise TypeError(msg)
    check_key_function(key)
    if key is not None and key_template is not None:
        msg = (
            f"Pass either {name}= or key_template=, not both. key_template= "
            f"renders the key from the call's arguments, a {name}= function "
            "derives it for the fully dynamic case."
        )
        raise TypeError(msg)


_CONVERSIONS = frozenset({"r", "s", "a"})
"""The conversions `str.format` takes, as in `{user_id!r}`."""


def takes_self(func: Callable[..., Any]) -> bool:
    """Return whether `func` receives an instance as its first argument.

    Matches the parameter name rather than the enclosing class, because a
    `staticmethod` carries no instance and a `classmethod` receives a class,
    whose `repr()` is stable. Only an instance drags an unstable `repr()`
    into the key.
    """
    parameters = iter(
        inspect.signature(
            func, annotation_format=Format.FORWARDREF
        ).parameters.values()
    )
    first = next(parameters, None)
    return first is not None and first.name == "self"


def template_fields(template: str, what: str) -> list[str]:
    """Return the parameter names a key template reads.

    A format spec can hold fields of its own, as in `{user_id:{width}}`,
    and those are read too.

    Args:
        template: The template, as in `"user:{user_id}"`.
        what: What the template is, as the message opens, for example
            `"Rate limiter key template"`.

    Raises:
        ValueError: If the template cannot be read, reads a positional
            field, which names no parameter, or converts a field with
            anything but `!r`, `!s` or `!a`. The message quotes the whole
            template.
    """
    fields: list[str] = []
    pending = [template]
    while pending:
        try:
            parsed = list(Formatter().parse(pending.pop()))
        except ValueError as error:
            msg = f"{what} {template!r} cannot be read: {error}."
            raise ValueError(msg) from None
        for _, field, spec, conversion in parsed:
            if field is not None:
                name = field.split(".")[0].split("[")[0]
                if name == "" or name.isdigit():
                    msg = (
                        f"{what} {template!r} reads a positional field. Name "
                        'the parameter instead, as in "user:{user_id}".'
                    )
                    raise ValueError(msg)
                if conversion is not None and conversion not in _CONVERSIONS:
                    msg = (
                        f"{what} {template!r} converts {name} with "
                        f"!{conversion}. Use !r, !s or !a."
                    )
                    raise ValueError(msg)
                fields.append(name)
            if spec:
                pending.append(spec)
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


class KeyTemplate:
    """A key template, rendered from the arguments of each call.

    A template with no opening brace is the key as written. Any other
    template is read once, so one that no call can render is refused
    before the first call.
    """

    __slots__ = ("_bound", "_fields", "_plain", "_what", "template")

    def __init__(self, template: str, what: str) -> None:
        """Read the template.

        Args:
            template: The template, as in `"user:{user_id}"`.
            what: What the template is, as a refusal opens, for example
                `"Rate limiter key template"`.

        Raises:
            ValueError: If the template cannot be read, or reads a
                positional field, which names no parameter.
        """
        self.template = template
        self._what = what
        self._fields = (
            template_fields(template, what) if "{" in template else []
        )
        self._plain: WeakKeyDictionary[Callable[..., Any], KeyRenderer] = (
            WeakKeyDictionary()
        )
        self._bound: WeakKeyDictionary[Callable[..., Any], KeyRenderer] = (
            WeakKeyDictionary()
        )

    def renderer(self, function: Callable[..., Any]) -> KeyRenderer:
        """Return the function rendering the key of a call of `function`.

        A renderer that reads a signature is kept per function. It closes
        over the signature rather than over the function, so it is held
        without keeping the function alive. A function that cannot be a
        weak key gets a fresh one.

        Raises:
            ValueError: If the template names a parameter `function`
                does not take.
        """
        if not self._fields:
            return self._build(function)
        bound = inspect.ismethod(function)
        cache = self._bound if bound else self._plain
        cache_key = (
            getattr(function, "__func__", function) if bound else function
        )
        try:
            kept = cache.get(cache_key)
        except TypeError:
            return self._build(function)
        if kept is not None:
            return kept
        renderer = self._build(function)
        cache[cache_key] = renderer
        return renderer

    def _build(self, function: Callable[..., Any]) -> KeyRenderer:
        """Build the renderer for one function."""
        template = self.template
        if not self._fields:
            constant = template.format_map({}) if "{" in template else template
            return lambda _args, _kwargs: constant
        signature = inspect.signature(
            function, annotation_format=Format.FORWARDREF
        )
        check_template_fields(
            template, self._fields, signature.parameters, function, self._what
        )
        name = named(function)

        def render(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
            try:
                bound = signature.bind(*args, **kwargs)
            except TypeError as error:
                msg = f"{name}() {error}"
                raise TypeError(msg) from None
            bound.apply_defaults()
            return template.format_map(bound.arguments)

        return render
