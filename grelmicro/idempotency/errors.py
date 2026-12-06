"""Idempotency Errors."""

from grelmicro.errors import GrelmicroError


class IdempotencyError(GrelmicroError):
    """Base idempotency error."""


class IdempotencyKeyFunctionError(IdempotencyError, ValueError):
    """Raised when a `key=` function returns a key that cannot separate callers.

    A key that is partly missing does not fail, it merges. Callers whose key
    lost the same component share one entry and can replay each other's
    response, while the request still answers normally. The middleware
    refuses the key instead of widening the boundary silently.
    """


class IdempotencyStateError(IdempotencyError, RuntimeError):
    """Raised when an `Idempotency` or an `Operation` is used in the wrong state.

    `Operation.result()` returns the stored response and is valid only
    on a replay. Calling it on a first execution, before a response is
    stored, raises this error. Guard the call with `if op.replayed:`.

    An `Idempotency` built with `backend=` takes `within` and `run_within`
    only, and one without it takes every form but those two. Calling the
    other forms raises this error. A `within` block that ends without
    `op.store(...)` on a first execution raises it too, and so does a key
    claimed twice in one transaction before its response is stored.
    """


class IdempotencyTransactionError(IdempotencyError, RuntimeError):
    """Raised when `within` gets a handle with no open transaction.

    The record must join the caller's transaction so it commits with the
    work. A connection outside a transaction would commit the record on its
    own, so `within` refuses it. It is checked again at `op.store(...)` and
    when the block ends.
    """


class IdempotencyHandleError(IdempotencyError, TypeError):
    """Raised when `within` gets a handle it cannot use.

    A pool or an engine hands out a fresh connection, so the record would
    land in a separate transaction. Pass a connection that is already
    inside your transaction.
    """


class IdempotencyWaitTimeoutError(IdempotencyError, TimeoutError):
    """Raised when a duplicate waits past `max_wait` for the first execution.

    Subclasses `TimeoutError`, so an `except TimeoutError` around the
    block catches it. Catch this instead to tell a single-flight wait
    apart from a backend that timed out inside the block.
    """

    def __init__(self, *, name: str, key: str, timeout: float) -> None:
        """Initialize the error."""
        self.name = name
        self.key = key
        self.timeout = timeout
        super().__init__(
            f"Idempotency({name!r}) waited {timeout}s for an execution "
            f"already in flight: key={key!r}"
        )


class IdempotencyConflictError(IdempotencyError):
    """Raised when a key is replayed with a different payload fingerprint.

    The same idempotency key arrived twice with different payloads. The
    stored fingerprint from the first execution does not match the
    fingerprint supplied on the replay, so the second call is rejected
    instead of returning a response computed for a different request.
    """

    def __init__(
        self,
        *,
        name: str,
        key: str,
    ) -> None:
        """Initialize the error."""
        self.name = name
        self.key = key
        super().__init__(
            f"Idempotency key {key!r} on {name!r} replayed with a "
            f"different payload fingerprint"
        )
