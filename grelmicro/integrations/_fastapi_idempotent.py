"""FastAPI route idempotency key: `Idempotent`.

`grelmicro.integrations.fastapi` loads this on first access to one of its
names.
"""

from typing import Annotated, Any

try:
    from fastapi import Depends as _Depends

    HAS_FASTAPI = True
except ImportError:  # pragma: no cover - the reimport test walks this
    HAS_FASTAPI = False

from typing_extensions import Doc

from grelmicro.http._route_marks import idempotent_dependency

__all__ = ["Idempotent"]


def Idempotent(  # noqa: N802
    *,
    required: Annotated[
        bool,
        Doc(
            "Answer `400` to a request that sends no `Idempotency-Key`, "
            "even when `IdempotentRequests` does not require one. A route "
            "never relaxes `IdempotentRequests(require_key=True)`."
        ),
    ] = False,
) -> Any:  # noqa: ANN401
    """Declare that this route takes an `Idempotency-Key`.

    `IdempotentRequests(...)` covers the methods and paths it names. Declare
    this on a route it does not cover, or on one that must require the key:

    ```python
    from grelmicro.integrations.fastapi import Idempotent


    @app.post("/payments", dependencies=[Idempotent(required=True)])
    async def pay(payment: Payment) -> Receipt: ...
    ```

    It needs a registered `IdempotentRequests()`, which holds the store and
    the window a key replays for. Without one, nothing reads the
    declaration and the route runs every time. The OpenAPI schema lists the
    header on the route, marked required with `required=True`.

    A route's `GET`, `HEAD` and `OPTIONS` change nothing, so they take no
    key. `micro.install(app)` refuses it written on a route answering only
    those, naming the path.

    Read more in the [Idempotency](../http/idempotency.md#declare-it-on-a-route)
    docs.
    """
    if not HAS_FASTAPI:  # pragma: no cover - the reimport test walks this
        from grelmicro.errors import (  # noqa: PLC0415
            DependencyNotFoundError,
        )

        raise DependencyNotFoundError(module="fastapi")
    return _Depends(idempotent_dependency(required=required))


Idempotent.__module__ = "grelmicro.integrations.fastapi"
