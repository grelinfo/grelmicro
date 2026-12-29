"""Read the warning a test expects among those a run records."""

import warnings
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from typing import TextIO


def first_warning(
    caught: Iterable[warnings.WarningMessage],
    category: type[Warning] | tuple[type[Warning], ...],
) -> warnings.WarningMessage:
    """Return the first recorded warning of `category`.

    A warning of another kind, such as the `ResourceWarning` of an object
    another test left behind and the collector frees now, is skipped.
    """
    return next(each for each in caught if issubclass(each.category, category))


def without_resource_warnings(
    caught: Iterable[warnings.WarningMessage],
) -> list[warnings.WarningMessage]:
    """Return the recorded warnings bar each `ResourceWarning`.

    The collector raises one when it frees an object another test left
    open, in whichever test runs then.
    """
    return [
        each
        for each in caught
        if not issubclass(each.category, ResourceWarning)
    ]


@contextmanager
def recorded_warnings() -> Generator[list[warnings.WarningMessage]]:
    """Record the warnings the block raises, as they come, bar `ResourceWarning`.

    The filters stay as the block sets them. A `ResourceWarning` is the
    collector freeing an object some test left open, in whichever test runs
    then, so it is raised again after the block, under the filters set there.
    """
    recorded: list[warnings.WarningMessage] = []
    leaks: list[warnings.WarningMessage] = []

    def record(
        message: Warning | str,
        category: type[Warning],
        filename: str,
        lineno: int,
        file: TextIO | None = None,  # noqa: ARG001 - as `showwarning` takes it
        line: str | None = None,
    ) -> None:
        kept = leaks if issubclass(category, ResourceWarning) else recorded
        kept.append(
            warnings.WarningMessage(
                message, category, filename, lineno, None, line
            )
        )

    with warnings.catch_warnings():
        warnings.showwarning = record  # ty: ignore[invalid-assignment]
        yield recorded
    for leak in leaks:
        warnings.warn_explicit(
            leak.message, leak.category, leak.filename, leak.lineno
        )
