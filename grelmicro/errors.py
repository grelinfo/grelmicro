"""Errors."""

import re
from collections.abc import Callable, Sequence
from typing import Any, ClassVar, Final, TypeGuard, cast, get_args, get_origin
from urllib.parse import quote, unquote, urlsplit

from pydantic import (
    AliasChoices,
    AliasPath,
    Secret,
    SecretBytes,
    SecretStr,
    ValidationError,
)
from pydantic_core import ErrorType

from grelmicro._guards import OwnTextError, is_instance
from grelmicro._redact import (
    MASK,
    PUBLIC,
    is_credential_name,
    redact_text,
    redact_url,
)


class GrelmicroError(Exception):
    """Base grelmicro error."""


class EventLoopDeadlockError(BaseException):
    """Raised by a sync entry point reached from the loop that has to serve it.

    `lock.from_thread`, `rwlock.read.from_thread`, `rwlock.write.from_thread`,
    `task_lock.from_thread`, `breaker.from_thread`, and the sync `@cached`
    wrapper hand their work to the event loop the backend runs on and block
    until it answers. Called from that loop, the answer never arrives: the
    call waits on the loop it is blocking. Each one raises this instead, so
    the deadlock is reported rather than reached.

    Not a `GrelmicroError`, and not an `Exception` at all, so
    `except Exception`, a `Retry`, and a `Fallback` all pass it through to
    whoever ran the call.

    Use the async API from async code, or reach the sync one through
    `asyncio.to_thread(...)`. A caller on a different event loop, or on a
    thread with no loop at all, is served by the backend's own loop and is
    unaffected.
    """


class GrelmicroConfigWarning(UserWarning):
    """Warned when configuration is set in a way that will not take effect.

    A category of its own so it can be filtered precisely, without silencing
    every `UserWarning` and without matching on the message text:

    ```toml
    filterwarnings = ["error", "ignore::grelmicro.GrelmicroConfigWarning"]
    ```

    Each diagnostic also has its own subclass, so one can be silenced without
    silencing the rest. The `code` attribute is the diagnostic's stable
    identifier, matching the section at `/diagnostics/#{code}`.
    """

    code: ClassVar[str] = ""
    """Stable diagnostic code, empty on the base category."""


class EnvLoadOffWarning(GrelmicroConfigWarning):
    """A `GREL_*` variable is set but `GREL_ENV_LOAD` is off."""

    code: ClassVar[str] = "env-load-off"


class UnknownEnvironmentWarning(GrelmicroConfigWarning):
    """`GREL_ENVIRONMENT` names no tier grelmicro knows."""

    code: ClassVar[str] = "unknown-environment"


class BackendScopeWarning(GrelmicroConfigWarning):
    """A bound backend reaches less far than its component requires.

    The same problem raises `BackendScopeError` in `staging` and
    `production`. Both carry the `backend-scope` code.
    """

    code: ClassVar[str] = "backend-scope"


class AmbientBindingWarning(GrelmicroConfigWarning):
    """Ambient components are registered but the binding middleware is missing.

    The same problem raises `AmbientBindingError` under
    `Grelmicro(strict=True)`. Both carry the `ambient-binding` code.
    """

    code: ClassVar[str] = "ambient-binding"


class MiddlewarePlacementWarning(GrelmicroConfigWarning):
    """A grelmicro middleware wraps middleware the app declared itself.

    A middleware that answers a request on its own, such as an idempotent
    replay, then answers it before the app's own middleware runs, including
    whatever authenticates the caller.
    """

    code: ClassVar[str] = "middleware-placement"


class SentinelPasswordWarning(GrelmicroConfigWarning):
    """A Sentinel password is set but the URL scheme cannot apply it."""

    code: ClassVar[str] = "sentinel-password"


class OrjsonSerializerWarning(GrelmicroConfigWarning):
    """`orjson` is set as the log JSON serializer, which grelmicro no longer uses.

    Log records are written as with `auto` instead.
    """

    code: ClassVar[str] = "orjson-serializer"


class HealthNotServedWarning(GrelmicroConfigWarning):
    """A `HealthChecks` is registered but nothing serves its endpoints.

    `micro.install(app)` mounts no health route, so a probe to `/livez` or
    `/readyz` gets `404` until `health_router()`, `health_asgi()` or
    `OpsServer` serves them.
    """

    code: ClassVar[str] = "health-not-served"


class RoutesNotDeclaredWarning(GrelmicroConfigWarning):
    """`AuthenticatedRequests` is installed on an app whose integration gates no route.

    An integration without `install_route_gate` declares no route that
    serves a caller with no credential, so every route answers `401` to
    one, `Anonymous()` included.
    """

    code: ClassVar[str] = "routes-not-declared"


class LeaderNotRunningWarning(GrelmicroConfigWarning):
    """A task is gated on a leader election that does not run.

    An election acquires leadership only while it runs, so the task it
    gates skips every fire.
    """

    code: ClassVar[str] = "leader-not-running"


class UngatedCronWarning(GrelmicroConfigWarning):
    """A cron task with no `gate=` starts beside a schedule backend.

    The task runs each fire on every worker, although the backend could
    run it on one.
    """

    code: ClassVar[str] = "ungated-cron"


class SplitTablesWarning(GrelmicroConfigWarning):
    """A store left at its default table opens beside its table from before 0.46.0.

    The store uses its new table, such as `grelmicro_locks`. A replica that
    still uses the old one, such as `locks`, does not share its state.
    """

    code: ClassVar[str] = "split-tables"


class GrelmicroFutureWarning(FutureWarning):
    """Warned when a default or a name changes in a coming minor release.

    A changed default warns only while the setting is left at its default.
    Choosing the value explicitly keeps the chosen behavior across the switch
    and emits nothing. A value that becomes refused warns each time it is
    passed. A renamed or removed name warns on every use of the
    old name, which is removed in the release the message names.

    A category of its own so it can be promoted or filtered precisely:

    ```toml
    filterwarnings = ["error::grelmicro.GrelmicroFutureWarning"]
    ```

    Each switching release also has its own subclass, such as
    `Grelmicro047Warning` for every change that lands in 0.47.0. The
    `switch_in` attribute is that release.
    """

    switch_in: ClassVar[str] = ""
    """The release that brings the change, empty on the base category."""


class Grelmicro045Warning(GrelmicroFutureWarning):
    """Warned for a change that lands in 0.45.0.

    The change is a default, a read-back value, a check result, or a removed
    name or value.

    A filter on it promotes or silences every change that lands in 0.45.0
    and leaves the other releases alone:

    ```toml
    filterwarnings = ["error::grelmicro.Grelmicro045Warning"]
    ```

    Every change it announced has landed, so grelmicro no longer emits it.
    It stays importable, so a filter that names it keeps loading.
    """

    switch_in: ClassVar[str] = "0.45.0"


class EnvLoadDefaultWarning(Grelmicro045Warning, EnvLoadOffWarning):
    """A `GREL_*` variable was set while `GREL_ENV_LOAD` was unset.

    Grelmicro no longer emits it. It stays importable, so a filter that names
    it keeps loading. Filter on `EnvLoadOffWarning`, which reports a `GREL_*`
    variable left unread.
    """

    code: ClassVar[str] = "env-load-off"


class Grelmicro046Warning(GrelmicroFutureWarning):
    """Warned for a change that lands in 0.46.0.

    The change is a default, a read-back value, a check result, or a removed
    name or value.

    A filter on it promotes or silences every change that lands in 0.46.0
    and leaves the other releases alone:

    ```toml
    filterwarnings = ["error::grelmicro.Grelmicro046Warning"]
    ```

    Every change it announced has landed, so grelmicro no longer emits it.
    It stays importable, so a filter that names it keeps loading.
    """

    switch_in: ClassVar[str] = "0.46.0"


class Grelmicro047Warning(GrelmicroFutureWarning):
    """Warned for a change that lands in 0.47.0.

    The change is a default, a read-back value, a check result, or a removed
    name or value.

    A filter on it promotes or silences every change that lands in 0.47.0
    and leaves the other releases alone:

    ```toml
    filterwarnings = ["error::grelmicro.Grelmicro047Warning"]
    ```
    """

    switch_in: ClassVar[str] = "0.47.0"


class OrjsonSerializerFutureWarning(
    Grelmicro047Warning, OrjsonSerializerWarning
):
    """`orjson` is set as the log JSON serializer, which 0.47.0 refuses.

    Log records are written the way `auto` writes them until then. A filter
    on `Grelmicro047Warning` or on `OrjsonSerializerWarning` matches it.
    """

    code: ClassVar[str] = "orjson-serializer"


class MiddlewarePlacementError(GrelmicroError, RuntimeError):
    """Raised when `micro.install(app)` cannot place a middleware that must run.

    `AuthenticatedRequests` is registered, and the app's integration has no
    `install_middleware`, so no request to the app would be authenticated.
    The app is refused before anything is wired.

    Carries the `middleware-placement` code, the same one
    `MiddlewarePlacementWarning` carries.
    """

    code: ClassVar[str] = "middleware-placement"


class BackendScopeError(GrelmicroError, RuntimeError):
    """Raised when a backend does not reach as far as its component requires.

    A `Lock` on a memory backend excludes nothing once a second replica runs.
    So in `staging` and `production`, a component bound to a backend whose
    `scope` falls short of what it requires refuses to open, before the first
    connection is made. Wire a backend that reaches far enough, or pass
    `requires=` to declare the reach you meant.

    `micro.check_backends()` raises the same error from a test, so the wiring
    is answered for before a pod answers for it.

    Carries the `backend-scope` code, the same one `BackendScopeWarning`
    carries when no tier is declared.
    """

    code: ClassVar[str] = "backend-scope"


class AdmissionError(GrelmicroError):
    """Raised when a gatekeeping primitive refuses a call.

    The shared base for every "turned away" rejection: a rate limiter over
    budget (`RateLimitExceededError`), a full bulkhead (`BulkheadFullError`),
    an open circuit breaker (`CircuitBreakerError`), or a lock acquire that
    did not get in (`WouldBlockError`, and `LockTimeoutError` for the
    bounded form). Catch `AdmissionError` to handle any admission
    rejection with one `except`.
    """


class WouldBlockError(AdmissionError, RuntimeError):
    """Raised by a non-blocking acquire that would have blocked.

    Catch this to handle a lock you did not get, whether the acquire
    refused to wait at all or waited and ran out. `LockTimeoutError`
    subclasses it, because the outcome is the same and only the wait
    differs.
    """


class LockTimeoutError(WouldBlockError, TimeoutError):
    """Raised by a bounded acquire whose `timeout` elapsed.

    A `WouldBlockError`, because the outcome is the one a non-blocking
    acquire reports: another holder has the lock. A builtin
    `TimeoutError` as well, so an `except TimeoutError` around a bounded
    acquire keeps working.

    Carries the lock and the wait that elapsed, which a bare
    `TimeoutError` could not, and which is why a bounded acquire used to
    be indistinguishable from a socket timeout raised underneath it.
    """

    def __init__(
        self,
        *,
        name: str,
        timeout: float,
    ) -> None:
        """Initialize the error."""
        self.name = name
        self.timeout = timeout
        super().__init__(f"Lock '{name}' not acquired within {timeout}s")


_SCOPE_TOKEN = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")
"""An OAuth scope token, RFC 6749 section 3.3.

Printable ASCII with no space, no double quote and no backslash, which is
also what lets a scope sit inside a quoted `WWW-Authenticate` parameter.
"""


def _scope_tokens(scopes: Sequence[str]) -> tuple[str, ...]:
    """Return `scopes` as a tuple, refusing anything that is not a scope token.

    A scope reaches the `WWW-Authenticate` header, so one carrying a quote
    or a line break would end the header early. The names come from the
    route that declared them, so they are checked where they are written.

    Raises:
        TypeError: If `scopes` is a single string, which would read as one
            scope per character.
        ValueError: If a scope is not an OAuth scope token.
    """
    if isinstance(scopes, str):
        msg = "scopes takes a sequence of scope names, not a single string"
        raise TypeError(msg)
    tokens = tuple(scopes)
    for token in tokens:
        if not isinstance(token, str) or _SCOPE_TOKEN.fullmatch(token) is None:
            msg = f"scope {token!r} is not an OAuth scope token"
            raise ValueError(msg)
    return tokens


class AuthenticationRequiredError(GrelmicroError):
    """Raised when a request that must be authenticated carries no credential.

    No `Authorization` header, or one in another scheme such as `Basic`.
    Answers `401` with a `Bearer` challenge that names no scope.
    """

    resource_metadata: str | None = None
    """The URL of the protected resource metadata its challenge points at.

    Set by `AuthenticatedRequestsMiddleware` on a refusal a route raised,
    when the service publishes the metadata, so the challenge names it
    wherever the refusal is rendered.
    """

    def __init__(self) -> None:
        """Initialize the error."""
        super().__init__(
            "No credential was presented where one is required. Send a "
            "bearer token in the Authorization header."
        )


class AmbiguousCredentialsError(GrelmicroError):
    """Raised when a request carries more than one credential.

    Two `Authorization` headers, for example. Choosing one to believe is not
    a decision a server should make for its caller, so neither is used.
    Answers `400`.
    """

    resource_metadata: str | None = None
    """The URL of the protected resource metadata its challenge points at.

    Set by `AuthenticatedRequestsMiddleware` on a refusal a route raised,
    when the service publishes the metadata, so the challenge names it
    wherever the refusal is rendered.
    """

    def __init__(self) -> None:
        """Initialize the error."""
        super().__init__(
            "More than one credential was presented. Send one Authorization "
            "header."
        )


class InsufficientScopeError(GrelmicroError):
    """Raised when an authenticated caller lacks a scope the request needs.

    Answers `403`, never `401`: the caller is known, and a fresh token with
    the same grants would get the same answer. The challenge names every
    scope required, in sorted order, so a client can ask its authorization
    server for them.
    """

    resource_metadata: str | None = None
    """The URL of the protected resource metadata its challenge points at.

    Set by `AuthenticatedRequestsMiddleware` on a refusal a route raised,
    when the service publishes the metadata, so the challenge names it
    wherever the refusal is rendered.
    """

    def __init__(self, *, scopes: Sequence[str]) -> None:
        """Initialize the error with the scopes the request requires."""
        self.scopes = _scope_tokens(scopes)
        super().__init__(
            "The caller lacks a scope this request needs. Ask your "
            "authorization server for a token carrying every scope the "
            "challenge names."
        )


class OutOfContextError(GrelmicroError, RuntimeError):
    """Raised when something is used while it is not open.

    The message names the object and the call that reached it, whether the
    object was never opened or already closed. It then names the fixes:
    registering it on the app so the app opens it, or making the call while
    it is open.
    """

    def __init__(self, cls: object, method_name: str | None = None) -> None:
        """Initialize the error.

        Pass a context object and a method name for the default message,
        or a single ready-made message string.
        """
        if method_name is None:
            super().__init__(str(cls))
        else:
            name = cls.__class__.__name__
            super().__init__(
                f"Could not call {name}.{method_name}: the {name} is not "
                f"open. It was never opened, or it already closed. Register "
                f"it in Grelmicro(uses=[...]) so the app opens it, or make "
                f"the call while it is open."
            )


class _AmbientMissError(OutOfContextError):
    """Raised when a pattern resolved no component through the active app.

    `key` is the `(kind, name)` looked up. `bound` is whether an app was bound
    in the scope, so the component was not registered, rather than no app
    being open at all.
    """

    def __init__(
        self, message: str, *, key: tuple[str, str], bound: bool
    ) -> None:
        """Initialize the error with the lookup that missed."""
        super().__init__(message)
        self.key = key
        self.bound = bound


_AMBIENT_SCOPE_NOTE = (
    "micro.install(app) covers request and message handlers, and not a "
    "lifespan of your own."
)
"""Closing line of every message raised when a pattern resolves no backend.

`micro.install(app)` binds the app around each handler it serves. A lifespan
the caller wrote runs outside that scope, so a call made there resolves
nothing even though `install` was called.
"""


class DependencyNotFoundError(GrelmicroError, ImportError):
    """Dependency Not Found Error."""

    def __init__(self, *, module: str) -> None:
        """Initialize the error."""
        super().__init__(
            f"Could not import module {module}, try running 'pip install {module}'"
        )


class DependencyVersionError(GrelmicroError, ImportError):
    """Raised at import when a framework is outside the range its extra allows.

    For a framework older than the range, the message names the version
    found, the oldest version grelmicro runs on and the grelmicro extra to
    add to the app's dependencies. A module whose version cannot be read is
    refused the same way. For a release the extra does not allow yet, it
    names the range grelmicro runs on.
    """

    def __init__(
        self,
        *,
        module: str,
        version: str | None,
        floor: str,
        extra: str,
        below: str | None = None,
    ) -> None:
        """Initialize the error."""
        install = (
            f"Add the {extra} extra to your app's dependencies, "
            f'for example "grelmicro[{extra}]", and reinstall.'
        )
        if below is not None:
            message = (
                f"Module {module} {version} is not supported yet. "
                f"grelmicro runs on {floor} up to, not including, {below}. "
                "Install a release in that range, "
                f'for example "{module}>={floor},<{below}".'
            )
        elif version is None:
            message = (
                f"Could not read the version of module {module}. {install}"
            )
        else:
            message = (
                f"Module {module} {version} is older than {floor}. {install}"
            )
        super().__init__(message)


class MultipleActiveAppsError(GrelmicroError, RuntimeError):
    """Raised when a second `Grelmicro` app is opened while one is active.

    Components such as `Log` and `Trace` configure process-global state
    (the stdlib root logger, the OpenTelemetry tracer provider) and restore
    it in reverse order on exit. Two overlapping app lifecycles in the same
    process would restore that state out of order and clobber each other,
    so a second concurrent app is blocked by default. Run apps one at a
    time, or pass `Grelmicro(allow_multiple=True)` if you are sure no two
    active apps configure the same global state.
    """

    def __init__(self) -> None:
        """Initialize the error."""
        super().__init__(
            "Another Grelmicro app is already active in this process. "
            "Components like Log and Trace own process-global state that "
            "cannot be shared across overlapping app lifecycles. Open apps "
            "one at a time, or pass Grelmicro(allow_multiple=True) to opt "
            "out of this check."
        )


class ProviderNotRegisteredError(GrelmicroError, LookupError):
    """Raised when no Provider is registered under a requested short name.

    Short names resolve against the `grelmicro.providers` entry-point group.
    A miss usually means the package that ships the Provider is not installed,
    or the name is misspelled.
    """

    def __init__(self, short_name: str, available: list[str]) -> None:
        """Initialize the error."""
        known = ", ".join(available) if available else "none installed"
        super().__init__(
            f"No provider registered as {short_name!r} in the "
            f"'grelmicro.providers' entry-point group. Available: {known}. "
            f"Install the package that ships it, or check the name."
        )


class AdapterNotRegisteredError(GrelmicroError, LookupError):
    """Raised when no Adapter is registered under a short name for a kind.

    Short names resolve against the `grelmicro.{kind}.adapters` entry-point
    group. A miss usually means the package that ships the Adapter is not
    installed, or the name is misspelled.
    """

    def __init__(
        self, kind: str, short_name: str, available: list[str]
    ) -> None:
        """Initialize the error."""
        group = f"grelmicro.{kind}.adapters"
        known = ", ".join(available) if available else "none installed"
        super().__init__(
            f"No {kind} adapter registered as {short_name!r} in the "
            f"{group!r} entry-point group. Available: {known}. "
            f"Install the package that ships it, or check the name."
        )


class AppNotInstalledError(GrelmicroError, LookupError):
    """Raised when `route_template(scope)` cannot read the route of a request.

    `route_template(scope)` reads the route of a request to an app
    `micro.install(app)` wired, once that app runs. It raises on a request
    to any other app, and from a wrapper that calls it before the
    installed app runs.
    """

    def __init__(self) -> None:
        """Initialize the error."""
        super().__init__(
            "route_template(scope) was called on a request to an app "
            "micro.install(app) did not wire, or before that app ran. Call "
            "it from a middleware or a handler of an installed app."
        )


class SettingsValidationError(GrelmicroError, ValueError):
    """Raised when a configuration value fails validation.

    Every grelmicro class raises this one error, whichever pattern or
    component it is, so one `except` covers the whole library. A config
    class you build yourself, such as `RetryConfig(...)`, raises
    pydantic's `ValidationError` like any pydantic model.

    Subclasses `ValueError`, which `pydantic.ValidationError` also is, so
    an `except ValueError` catches either.

    Pydantic ValidationError messages already describe the failure shape
    ("Input should be a valid string", "Input should be greater than 0",
    ...) so the raw input is intentionally omitted from the rendered
    error. Settings often originate from environment variables that may
    carry credentials (DSNs, tokens), and echoing the offending value
    into a log line would leak them.
    """

    def __init__(self, error: ValidationError | str) -> None:
        """Initialize the error."""
        details = (
            _details(error) if isinstance(error, ValidationError) else error
        )
        super().__init__(f"Could not validate settings:\n{details}")


def settings_error(
    error: ValidationError, model: type[Any]
) -> SettingsValidationError:
    """Return the `SettingsValidationError` of `error`, raised validating `model`.

    Knowing the model, a field that is secret by its type withholds the
    validator's message as one that is secret by its name does.
    """
    return SettingsValidationError(_details(error, model))


def _details(error: ValidationError, model: type[Any] | None = None) -> str:
    """Return one line per failure of `error`: the field and why it failed.

    A field that holds a credential, by its type, its name or its value,
    shows a fixed reason instead of the validator's message, which may
    quote the value in any form. Every other message is scrubbed.
    """
    lines = []
    for data in error.errors(include_url=False):
        # `loc` is empty for a model-level validator, which checks the
        # config as a whole rather than one field. Indexing it directly
        # raised `IndexError` and hid the real error.
        loc = data["loc"]
        value = data.get("input")
        if (
            data["type"] != "import_error"
            and _is_echoing(data["type"])
            and (_holds_credential(loc, value, model))
        ):
            reason = _WITHHELD
        else:
            reason = _scrub(
                data["msg"], value, data["type"], own=_own_text(data)
            )
        lines.append(
            f"- {'.'.join(str(part) for part in loc) or '(config)'}: {reason}"
        )
    return "\n".join(lines)


_WITHHELD = "Value is not valid. The field holds a credential, so its message is not shown."
"""Stands in for a validator's message on a field that holds a credential."""


def _holds_credential(
    loc: tuple[int | str, ...], value: object, model: type[Any] | None
) -> bool:
    """Return whether the failed field holds a credential.

    It does when its type is or nests a secret type, when a part of its
    location or its field name reads as a credential name, or when its value
    is one or reads as one: a URL with a password, a `password=` pair or a
    PEM block. The location is read as the field's name, alias, validation
    alias, alias path or alias choice wrote it. A field marked `PUBLIC` is
    not read by its name.
    """
    from grelmicro.types import _RedactedInput  # noqa: PLC0415

    names = [part for part in loc if isinstance(part, str)]
    found = None if model is None else _field_at(model, loc)
    if found is not None:
        field_name, info, used = found
        if _has_secret_type(info.annotation):
            return True
        if any(each is PUBLIC for each in info.metadata):
            names = [part for part in loc[used:] if isinstance(part, str)]
        else:
            names.append(field_name)
    if any(is_credential_name(name) for name in names):
        return True
    if is_instance(value, (Secret, SecretStr, SecretBytes, _RedactedInput)):
        return True
    if not is_instance(value, str):
        return False
    text = _text_of(value)
    return "-----BEGIN" in text or redact_text(text) != text


def _field_at(
    model: type[Any], loc: tuple[int | str, ...]
) -> tuple[str, Any, int] | None:
    """Return the field of `model` a location starts at, and how many parts name it.

    Its name, its alias, its validation alias, an alias path and each alias
    choice can name it.
    """
    fields = cast("dict[str, Any]", getattr(model, "model_fields", {}))
    for field_name, info in fields.items():
        for path in _paths_of(field_name, info):
            if tuple(loc[: len(path)]) == path:
                return field_name, info, len(path)
    return None


def _paths_of(field_name: str, info: Any) -> list[tuple[int | str, ...]]:  # noqa: ANN401
    """Return every location path a field can be written under."""
    paths: list[tuple[int | str, ...]] = [(field_name,)]
    if isinstance(info.alias, str):
        paths.append((info.alias,))
    validation = info.validation_alias
    choices = (
        validation.choices
        if isinstance(validation, AliasChoices)
        else [validation]
    )
    for choice in choices:
        if isinstance(choice, str):
            paths.append((choice,))
        elif isinstance(choice, AliasPath):
            paths.append(tuple(choice.path))
    return paths


def _has_secret_type(
    annotation: object, seen: frozenset[type] = frozenset()
) -> bool:
    """Return whether `annotation` is, holds or nests a model with a secret type."""
    from grelmicro.types import SecretUrl  # noqa: PLC0415

    origin = get_origin(annotation) or annotation
    if isinstance(origin, type):
        if issubclass(origin, (Secret, SecretStr, SecretBytes, SecretUrl)):
            return True
        fields = getattr(origin, "model_fields", None)
        if isinstance(fields, dict) and origin not in seen:
            return any(
                _has_secret_type(field.annotation, seen | {origin})
                for field in cast("dict[str, Any]", fields).values()
            )
    return any(_has_secret_type(arg, seen) for arg in get_args(annotation))


_REDACTED = "[redacted]"
"""Stands in for a rejected value that a message would otherwise carry."""

_IMPORT_ERROR_MESSAGE = "Invalid python path"
"""Replaces pydantic's `import_error` text, which quotes the module.

The module is one half of the rejected value, so the message is replaced
outright rather than edited. What remains still says which field failed and
why, and `docs/architecture/config.md` states the form an entry must take.
"""

_ECHOING_ERROR_TYPES = frozenset(
    {"union_tag_invalid", "value_error", "assertion_error"}
)
"""Pydantic error types whose `msg` can repeat the rejected input verbatim.

Checked against pydantic rather than assumed. `union_tag_invalid` quotes the
tag, while the constraint messages (`int_parsing`, `literal_error`,
`greater_than`, ...) describe what was expected and never repeat what
arrived. `value_error` and `assertion_error` carry a message someone else
wrote, so they are included in case a third-party config class names the
value.

Scrubbing every type would garble the messages that are already safe:
with `INF` as the input, "Input should be 'DEBUG', 'INFO', ..." would lose
the option the operator was reaching for.
"""


_KNOWN_ERROR_TYPES = frozenset(get_args(ErrorType))
"""Every error code pydantic raises itself.

Read from pydantic rather than listed here, so a code added by a later
release is not mistaken for someone's own. An empty set means the
catalogue could not be read, and `_is_echoing` then falls back to the
explicit list alone rather than treating every message as unreviewed.
"""

_SAFE_CUSTOM_ERROR_TYPES = frozenset({"time_zone_name"})
"""grelmicro's own custom codes, whose messages are written not to echo.

`time_zone_name` offers a member of the timezone database, which can
share a segment with the name it rejects. Scrubbing would take the
suggestion apart, and the message carries nothing else.
"""


def _is_echoing(error_type: str) -> bool:
    """Whether a message of this type can repeat the rejected input.

    A code pydantic does not define comes from a `PydanticCustomError`
    someone wrote, so its message is unreviewed and treated as echoing.
    Without this the backstop covered only the codes pydantic ships and
    missed every custom one.
    """
    if error_type in _ECHOING_ERROR_TYPES:
        return True
    if error_type in _SAFE_CUSTOM_ERROR_TYPES:
        return False
    return bool(_KNOWN_ERROR_TYPES) and error_type not in _KNOWN_ERROR_TYPES


def _text_of(value: object) -> str:
    """Render a rejected value, and never raise doing it.

    A `str` subclass runs caller code from `__str__`, and this is the
    backstop that keeps a credential out of an error message, so it
    cannot be the thing that fails. An unrenderable value is one no
    message could have quoted.
    """
    if type(value) is str:
        return value
    if is_instance(value, str):
        # A `str` subclass runs its own `__str__`, and this one is here to
        # be removed from a message, so it is read without asking it.
        return str.__str__(cast("str", value))
    try:
        return str(value)
    except KeyboardInterrupt, SystemExit:
        raise
    except BaseException:  # noqa: BLE001
        return ""


def _candidates(value: object) -> set[str]:
    """Return every string inside `value`, whole and unsplit.

    Containers are walked because pydantic reports the input at the level
    that failed, not the level that offends: `union_tag_invalid` hands back
    the whole mapping, with the tag one key down.

    Numbers count too. A validator that names a rejected number leaks a
    value read from the environment the same way a string does, and the
    reason to withhold it does not depend on its type.

    The strings are never split on separators. Splitting once seemed
    thorough and was the bug: a piece of the rejected value matches the
    correct value that shares it, so `Europe/Zurichh` redacted the `Europe`
    of the `did you mean 'Europe/Zurich'` written to replace it.

    Every shape test is total. This runs while an error is already being
    reported, and a lazy proxy raising from `__class__` used to replace
    the `SettingsValidationError` a component owes its caller.
    """
    if is_instance(value, bool):
        # `True` and `False` carry nothing, and removing those words would
        # garble a message that legitimately uses them.
        return set()
    if is_instance(value, (str, int, float)):
        text = _text_of(value)
        return {text} if len(text) >= _MIN_REDACTED_LENGTH else set()
    if is_instance(value, dict):
        return _candidates_in(cast("dict[Any, Any]", value).values)
    if is_instance(value, (list, tuple, set)):
        return _candidates_in(lambda: cast("tuple[Any, ...]", value))
    return set()


def _candidates_in(items: Callable[[], Any]) -> set[str]:
    """Walk a container for strings, and never raise walking it.

    A container subclass defines its own traversal, and this runs while
    an error is already being reported. What cannot be walked holds
    nothing this can redact.
    """
    found: set[str] = set()
    try:
        for item in items():
            found |= _candidates(item)
    except KeyboardInterrupt, SystemExit:
        raise
    except BaseException:  # noqa: BLE001
        return found
    return found


def _own_text(data: Any) -> tuple[str, ...] | None:  # noqa: ANN401
    """Return the input's pieces of a message grelmicro wrote, or `None`.

    A message counts as grelmicro's own only when its validator raised an
    `OwnTextError` and the message is that error's, unchanged. Text that
    merely reads like grelmicro's is read as any other.
    """
    context = data.get("ctx") or {}
    error = context.get("error") if is_instance(context, dict) else None
    if (
        type(error) is OwnTextError
        and data.get("type") == "value_error"
        and data.get("msg") == f"Value error, {error.message}"
    ):
        return tuple(error.from_input)
    return None


def _scrub(
    msg: str,
    value: object,
    error_type: str,
    *,
    own: tuple[str, ...] | None = None,
) -> str:
    """Remove the rejected input from a message built elsewhere.

    grelmicro's own validators are written not to name the value. This is
    the backstop that holds rule R7 when the message came from pydantic or
    from a third-party config class.

    Only whole-token occurrences are removed. A typo is usually a prefix of
    the value that was meant, so a substring replace would take the correct
    spelling out of the very message offering it. Each one is matched in
    any case and with any spacing, and the credential parts of a value are
    removed on their own too: a message that names only the password of a
    URL, or a lowercased or stripped copy of it, carries it all the same.
    """
    if error_type == "import_error":
        return _IMPORT_ERROR_MESSAGE
    if not _is_echoing(error_type):
        return msg
    candidates = _candidates(value)
    for text in tuple(candidates):
        candidates |= _credential_parts(text)
    msg = _remove(msg, candidates)
    # grelmicro's own fixed text repeats nothing of the input, so only the
    # pieces it took from the input are read for a repeat.
    read = (
        msg
        if own is None
        else "\0".join(_remove(each, candidates) for each in own)
    )
    if _repeats_a_run(read, candidates):
        return _REPEATS_VALUE
    return msg


def _remove(msg: str, candidates: set[str]) -> str:
    """Return `msg` with each whole-token candidate replaced, longest first."""
    for candidate in sorted(candidates, key=len, reverse=True):
        msg = re.sub(
            _spaced_pattern(candidate), _REDACTED, msg, flags=re.IGNORECASE
        )
    return msg


_REPEATS_VALUE = "Value is not valid. Its message repeats part of the value, so it is not shown."

_SHARED_RUN = 8
"""How many characters of a rejected value a message may not repeat."""


def _repeats_a_run(msg: str, candidates: set[str]) -> bool:
    """Return whether `msg` repeats `_SHARED_RUN` characters of a candidate.

    A validator may reshape the value it rejects: slice it, quote it, or
    encode it. Each candidate is read as written, escaped as `repr` writes
    it, percent-encoded and unicode-escaped, all in any case.
    """
    text = msg.casefold()
    for candidate in candidates:
        for form in _written_forms(candidate):
            folded = form.casefold()
            if any(
                folded[start : start + _SHARED_RUN] in text
                for start in range(len(folded) - _SHARED_RUN + 1)
            ):
                return True
    return False


def _written_forms(text: str) -> set[str]:
    """Return `text` as written, `repr`-escaped, percent-encoded and unicode-escaped."""
    return {
        text,
        repr(text)[1:-1],
        quote(text, safe=""),
        text.encode("unicode_escape").decode("ascii"),
    }


def _spaced_pattern(candidate: str) -> str:
    """Return a whole-token pattern for `candidate`, with any spacing inside it."""
    words = candidate.split()
    body = r"\s+".join(re.escape(word) for word in words) or re.escape(
        candidate
    )
    return rf"(?<![\w]){body}(?![\w])"


def _credential_parts(text: str) -> set[str]:
    """Return the credential parts of `text`, each long enough to remove.

    These are the password of a URL, as written and decoded, the value of a
    credential parameter, and `text` with its outer spaces taken off.
    """
    parts = {text.strip()}
    for masked in (
        redact_url(text),
        redact_url(text, rewritten=True),
        redact_text(text),
    ):
        parts |= _hidden_by(text, masked)
    try:
        password = urlsplit(text.strip()).password
    except ValueError:
        password = None
    if password:
        parts |= {password, unquote(password)}
    return {part for part in parts if len(part) >= _MIN_REDACTED_LENGTH}


def _hidden_by(text: str, masked: str) -> set[str]:
    """Return each piece of `text` that `masked` shows as the mask."""
    shown = "(.*?)".join(re.escape(piece) for piece in masked.split(MASK))
    found = re.fullmatch(shown, text, re.DOTALL)
    return set() if found is None else set(found.groups())


_MIN_REDACTED_LENGTH = 3
"""Shortest input worth removing.

Below this the value is as likely to be a word in the surrounding sentence
as it is to be the rejected input, and removing it would garble the message
without protecting anything.
"""


_SHARED_LEASE: Final = "_grelmicro_shared_lease"
"""Marks the warning and the error of a name that shares a Lease."""


def _shared_lease_warning(message: str) -> Grelmicro047Warning:
    """Return the warning that two names share one Kubernetes Lease.

    It is a plain `Grelmicro047Warning`, marked so `_is_shared_lease` tells
    it apart from any other. A leader election ends on it when it is turned
    into an error, and keeps retrying on any other error.
    """
    warning = Grelmicro047Warning(message)
    setattr(warning, _SHARED_LEASE, True)
    return warning


def _shared_lease_error(message: str) -> SettingsValidationError:
    """Return the refusal, from 0.47.0, of a name that shares a Kubernetes Lease.

    It is a plain `SettingsValidationError`, marked so `_is_shared_lease`
    tells it apart from any other.
    """
    error = SettingsValidationError(message)
    setattr(error, _SHARED_LEASE, True)
    return error


def _is_shared_lease(
    error: BaseException | None,
) -> TypeGuard[Grelmicro047Warning | SettingsValidationError]:
    """Return whether `error` refuses a name that shares a Kubernetes Lease.

    That is the warning `_shared_lease_warning` builds turned into an
    error, or the refusal `_shared_lease_error` builds. Any other
    `SettingsValidationError`, such as one a body raises, is not.
    """
    return (
        isinstance(error, Grelmicro047Warning | SettingsValidationError)
        and vars(error).get(_SHARED_LEASE) is True
    )
