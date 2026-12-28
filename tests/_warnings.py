"""Read the warning a test expects among those a run records."""

import warnings
from collections.abc import Iterable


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
