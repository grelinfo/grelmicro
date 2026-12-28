"""Kubernetes Coordination Adapters."""

import asyncio
import json
import random
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from time import monotonic
from types import TracebackType
from typing import Annotated, ClassVar, Final, Self, cast

from lightkube import AsyncClient, KubeConfig
from lightkube.core.exceptions import ApiError
from lightkube.models.coordination_v1 import LeaseSpec
from lightkube.models.meta_v1 import ObjectMeta
from lightkube.resources.coordination_v1 import Lease
from pydantic_settings import BaseSettings
from typing_extensions import Doc

from grelmicro._duration import round_up
from grelmicro._json import json_loads
from grelmicro.coordination._protocol import (
    LeaderElectionBackend,
    LeaderRecord,
    LockBackend,
    ReadWriteLockBackend,
    ReadWriteLockState,
    WriteGrant,
    _not_held,
)
from grelmicro.errors import OutOfContextError, SettingsValidationError
from grelmicro.types import BackendScope

_LABEL_MANAGED_BY = "app.kubernetes.io/managed-by"
_LABEL_MANAGED_BY_VALUE = "grelmicro"
_METADATA_ANNOTATION_PREFIX = "grelmicro.io/"
_INVALID_CHARS = re.compile(r"[^a-z0-9-]")
_CONSECUTIVE_HYPHENS = re.compile(r"-{2,}")
_MAX_NAME_LENGTH = 253


class _KubernetesSettings(BaseSettings):
    """Kubernetes settings from the environment variables."""

    KUBE_NAMESPACE: str | None = None


_MAX_LEASE_SECONDS = 2**31 - 1
"""Longest lease a Lease stores, about 68 years."""


def _lease_seconds(duration: timedelta) -> int:
    """Return `duration` in whole seconds, rounded up.

    A Lease stores its duration as a 32-bit count of whole seconds.

    Raises:
        ValueError: If the lease is longer than 2**31 - 1 seconds.
    """
    seconds = round_up(duration, timedelta(seconds=1))
    if seconds > _MAX_LEASE_SECONDS:
        msg = (
            f"A Kubernetes lease is at most {_MAX_LEASE_SECONDS} seconds"
            f" (about 68 years), got {seconds} seconds"
        )
        raise ValueError(msg)
    return seconds


def _get_kube_namespace() -> str:
    """Get the Kubernetes namespace from the environment variables.

    Raises:
        SettingsValidationError: If KUBE_NAMESPACE is not set.
    """
    settings = _KubernetesSettings()

    if settings.KUBE_NAMESPACE:
        return settings.KUBE_NAMESPACE

    msg = "KUBE_NAMESPACE must be set"
    raise SettingsValidationError(msg)


def _sanitize_lease_name(name: str) -> str:
    """Sanitize an election name to a valid Kubernetes resource name.

    RFC 1123: lowercase, alphanumeric and hyphens, max 253 chars, must start
    and end with alphanumeric.

    Raises:
        SettingsValidationError: If the name contains no valid characters.

    Examples:
        ``"election:my-service"`` -> ``"election-my-service"``
        ``"UPPER_CASE"``          -> ``"upper-case"``
    """
    sanitized = _INVALID_CHARS.sub("-", name.lower())
    sanitized = _CONSECUTIVE_HYPHENS.sub("-", sanitized)
    sanitized = sanitized[:_MAX_NAME_LENGTH].strip("-")
    if not sanitized:
        msg = f"Name produces an empty Kubernetes resource name: {name!r}"
        raise SettingsValidationError(msg)
    return sanitized


type _LeaseUser = tuple[str, str, str]
"""What takes a Lease, as the adapter prefix, the lock name and the adapter."""

_OWNER_ANNOTATION: Final = "coordination.grelmicro.io/name"
"""The annotation that keeps the name a Lease was last taken under.

It sits outside the `grelmicro.io/` prefix, so a leader election never reads
it back as metadata, and a read-write lock keeps its readers apart from it.
It holds a lock name, which is not secret.
"""

_PATTERNS: Final = {
    ("KubernetesLockAdapter", "lock"): "Lock",
    ("KubernetesLockAdapter", "tasklock"): "TaskLock",
    ("KubernetesReadWriteLockAdapter", "rwlock"): "ReadWriteLock",
    ("KubernetesLeaderElectionAdapter", "leader"): "LeaderElection",
}
"""The class that builds each name, by adapter and by the name's first segment."""


def _owner(user: _LeaseUser) -> dict[str, str]:
    """Return the annotation that records `user` on the Lease it takes."""
    prefix, name, adapter = user
    value = {"adapter": adapter, "name": name, "prefix": prefix}
    return {_OWNER_ANNOTATION: json.dumps(value, separators=(",", ":"))}


def _kept_owner(lease: Lease | None) -> dict[str, str]:
    """Return the owner annotation `lease` carries, to write it back as is."""
    annotations = (
        lease.metadata.annotations if lease and lease.metadata else None
    ) or {}
    if _OWNER_ANNOTATION in annotations:
        return {_OWNER_ANNOTATION: annotations[_OWNER_ANNOTATION]}
    return {}


def _claimed_owner(lease: Lease | None, user: _LeaseUser) -> dict[str, str]:
    """Return the owner annotation a holder of `lease` writes back.

    It is the annotation `lease` carries, or the one of `user` when `lease`
    has no readable owner annotation, such as one an earlier release wrote.
    """
    if _stored_owner(lease) is None:
        return _owner(user)
    return _kept_owner(lease)


def _stored_owner(lease: Lease | None) -> _LeaseUser | None:
    """Return the name `lease` was last taken under.

    Returns `None` for a Lease without the annotation, such as one an
    earlier release or another tool wrote, and for an annotation that does
    not read back.
    """
    return _read_owner(_kept_owner(lease).get(_OWNER_ANNOTATION))


def _read_owner(raw: str | None) -> _LeaseUser | None:
    """Return the name an owner value records, or `None` if it does not read."""
    if raw is None:
        return None
    try:
        value = json_loads(raw)
    except ValueError, RecursionError:
        return None
    if not isinstance(value, dict):
        return None
    fields = (value.get("prefix"), value.get("name"), value.get("adapter"))
    if not all(isinstance(field, str) for field in fields):
        return None
    prefix, name, adapter = cast("tuple[str, str, str]", fields)
    return prefix, name, adapter


def _live_holders(
    lease: Lease, annotation: str, now: datetime, *, strict: bool = False
) -> dict[str, float]:
    """Return the live holders a read-write lock keeps in `annotation`.

    The annotation counts on a Lease whose owner annotation names a
    read-write lock, and on a Lease without a readable owner annotation
    whose grelmicro annotations are the reader and intent ones alone, as a
    read-write lock of 0.45 wrote them. The read-write lock reads its own
    Lease with `strict`, and without an owner annotation the annotation
    counts there too. On any other Lease, such as a leader's, it is
    metadata.

    With `strict`, the read-write lock reads its own Lease, and a value that
    does not read back raises `ValueError`, so the acquire fails. Otherwise
    such a value counts as no holders.

    Raises:
        ValueError: With `strict`, when the value does not read back.
    """
    owner = _stored_owner(lease)
    if owner is not None and owner[2] != "KubernetesReadWriteLockAdapter":
        return {}
    annotations = (lease.metadata.annotations if lease.metadata else None) or {}
    if owner is None and not strict and not _holds_reader_state(annotations):
        return {}
    try:
        value = json_loads(annotations.get(annotation) or "{}")
    except ValueError, RecursionError:
        value = None
    cutoff = now.timestamp()
    if isinstance(value, dict) and all(
        isinstance(token, str) and isinstance(expire_at, int | float)
        for token, expire_at in value.items()
    ):
        return {
            token: expire_at
            for token, expire_at in value.items()
            if _live(float(expire_at), cutoff)
        }
    if strict:
        msg = f"The {annotation!r} annotation of the Lease does not read back"
        raise ValueError(msg)
    return {}


def _holds_reader_state(annotations: dict[str, str]) -> bool:
    """Return whether the grelmicro annotations are a read-write lock's alone.

    A read-write lock of 0.45 writes the reader and intent annotations
    together and no other. A leader of 0.45 writes its metadata there, so a
    key of its own beside them, or one of them alone, is metadata.
    """
    return {
        key
        for key in annotations
        if key.startswith(_METADATA_ANNOTATION_PREFIX)
    } == {_READERS_ANNOTATION, _INTENTS_ANNOTATION}


def _named(user: _LeaseUser) -> tuple[str, str]:
    """Return what took `user` and its name, such as `Lock` and `jobs:eu`."""
    _prefix, name, adapter = user
    word, _, rest = name.partition(":")
    pattern = _PATTERNS.get((adapter, word))
    if pattern and rest:
        return pattern, rest
    return f"`{adapter}`", name


def _describe(user: _LeaseUser) -> str:
    """Return how a warning names `user`, such as `Lock('jobs:eu')`."""
    kind, name = _named(user)
    described = (
        f"`{kind}({name!r})`"
        if not kind.startswith("`")
        else f"the {kind} name {name!r}"
    )
    if user[0]:
        return f"{described} under the prefix {user[0]!r}"
    return described


def _free(lease: Lease | None, now: datetime, token: str | None = None) -> bool:
    """Return whether nobody but `token`'s own intent holds `lease` at `now`.

    A live holder in the spec holds it, and so do the live readers and the
    waiting writers of a read-write lock, counted as `_live_holders` counts
    them, on every Lease and for every primitive. Only a name that finds the
    Lease free writes its name on it.
    """
    if lease is None:
        return True
    expire_at = _get_expire_at(lease)
    if (
        lease.spec is not None
        and lease.spec.holderIdentity is not None
        and _live(expire_at, now)
    ):
        return False
    if _live_holders(lease, _READERS_ANNOTATION, now):
        return False
    intents = _live_holders(lease, _INTENTS_ANNOTATION, now)
    return not set(intents) - {token}


def _held(lease: Lease, now: datetime) -> bool:
    """Return whether anyone holds `lease` at `now`, a waiting writer too."""
    return not _free(lease, now)


def _check_owner(
    lease: Lease | None,
    user: _LeaseUser,
    lease_name: str,
    now: datetime,
    *,
    warn: bool = True,
) -> bool:
    """Return whether another name holds `lease`, so `user` must not touch it.

    The Lease is held under another name when anyone holds it and its owner
    annotation names another name, prefix or adapter. Then `user` changes
    nothing on the Lease and reports that it holds nothing. With `warn`, it
    also warns with `Grelmicro047Warning`. Every replica reads the same
    Lease, so every replica warns alike. The warning names both and reports
    the first line outside grelmicro. A free Lease, or one without a
    readable annotation, is not held under another name.
    """
    if lease is None:
        return False
    other = _stored_owner(lease)
    if other is None or other == user or not _held(lease, now):
        return False
    if warn:
        from grelmicro._deprecation import colliding_lease_name  # noqa: PLC0415

        kind, named = _named(user)
        colliding_lease_name(
            named,
            kind=kind,
            shared=f"the Lease {lease_name!r} with {_describe(other)}",
            prefix=user[0],
        ).warn(outside=True)
    return True


def _annotations_to_metadata(
    annotations: dict[str, str] | None,
) -> dict[str, str]:
    """Read the free-form metadata map back from Lease annotations.

    Only annotations under the grelmicro namespaced prefix are returned, with
    the prefix stripped from each key.
    """
    if not annotations:
        return {}
    return {
        key[len(_METADATA_ANNOTATION_PREFIX) :]: value
        for key, value in annotations.items()
        if key.startswith(_METADATA_ANNOTATION_PREFIX)
    }


def _metadata_to_annotations(metadata: dict[str, str]) -> dict[str, str]:
    """Map the free-form metadata into namespaced Lease annotations."""
    return {
        f"{_METADATA_ANNOTATION_PREFIX}{key}": value
        for key, value in metadata.items()
    }


class KubernetesLockAdapter(LockBackend):
    """Kubernetes Lock Adapter.

    Holds each lock in a `coordination.k8s.io/v1` Lease object, one per lock.
    The Lease spec carries the holder token and duration, and atomicity comes
    from Kubernetes optimistic concurrency: a Lease is read with its
    `resourceVersion` and written back with it, so a concurrent writer loses
    the race with a 409 Conflict.

    Fencing tokens use the Lease `spec.leaseTransitions` counter. It is
    incremented by one on every free-to-held transition (a fresh acquire or a
    takeover of a vacated or expired Lease) and kept on a same-holder extend.
    Release vacates the holder in place (clearing `holderIdentity`,
    `acquireTime`, and `renewTime`) but keeps the Lease object and its
    transitions counter, so fencing tokens are strictly monotonic per name
    across release and re-acquire cycles. The Lease is never deleted while the
    backend is open.
    """

    scope: ClassVar[BackendScope] = "cluster"
    """State is shared by every process that connects to it."""

    def __init__(
        self,
        namespace: Annotated[
            str | None,
            Doc("""
                The Kubernetes namespace.

                If not provided, the namespace will be taken from the
                environment variable KUBE_NAMESPACE.
                """),
        ] = None,
        *,
        prefix: Annotated[
            str,
            Doc("""
                Prefix prepended to lease names to avoid conflicts
                with other applications in the same namespace.

                By default no prefix is added.
                """),
        ] = "",
        kubeconfig: Annotated[
            str | None,
            Doc("Path to the kubeconfig file."),
        ] = None,
    ) -> None:
        """Initialize the lock backend."""
        self._namespace = namespace or _get_kube_namespace()
        self._prefix = prefix
        self._kubeconfig = kubeconfig
        self._client: AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> Self:
        """Open the lock backend."""
        self._loop = asyncio.get_running_loop()
        config = (
            KubeConfig.from_file(self._kubeconfig) if self._kubeconfig else None
        )
        self._client = AsyncClient(config=config)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the lock backend.

        Leaves every Lease as it is. An expired Lease is taken over by the
        next acquire, which bumps its fencing token.
        """
        if self._client:  # pragma: no branch
            await self._client.close()
            self._client = None

    def _user(self, name: str) -> _LeaseUser:
        """Return what takes the Lease of `name`."""
        return self._prefix, name, "KubernetesLockAdapter"

    async def acquire(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        """Acquire a lock, returning the fencing token or `None`.

        Warns when the Lease was last taken under another name.
        """
        if not self._client:
            raise OutOfContextError(self, "acquire")

        seconds = _lease_seconds(duration)
        lease_name = _sanitize_lease_name(f"{self._prefix}{name}")

        try:
            lease = await self._client.get(
                Lease, name=lease_name, namespace=self._namespace
            )
        except ApiError as error:
            if error.status.code != HTTPStatus.NOT_FOUND:
                raise
            return await self._create_lease(
                lease_name, token, seconds, owner=_owner(self._user(name))
            )

        now = datetime.now(tz=UTC)
        if _check_owner(lease, self._user(name), lease_name, now):
            return None
        current_holder = lease.spec.holderIdentity if lease.spec else None
        renewing = current_holder == token and _live(_get_expire_at(lease), now)
        free = _free(lease, now, token)
        if not renewing and not free:
            return None

        return await self._replace_lease(
            lease,
            token,
            seconds,
            live=renewing,
            holder=current_holder,
            owner=_owner(self._user(name))
            if free
            else _claimed_owner(lease, self._user(name)),
        )

    async def release(self, *, name: str, token: str) -> bool:
        """Release the lock by vacating the holder in place.

        Clears `holderIdentity`, `acquireTime`, and `renewTime` so the Lease
        reads as free, while keeping the Lease object and its
        `leaseTransitions` counter so fencing tokens keep climbing on the next
        acquire.
        """
        if not self._client:
            raise OutOfContextError(self, "release")

        lease_name = _sanitize_lease_name(f"{self._prefix}{name}")
        now = datetime.now(tz=UTC)

        try:
            lease = await self._client.get(
                Lease, name=lease_name, namespace=self._namespace
            )
        except ApiError as error:
            if error.status.code == HTTPStatus.NOT_FOUND:
                return False
            raise

        if _check_owner(lease, self._user(name), lease_name, now, warn=False):
            return False
        current_expire_at = _get_expire_at(lease)
        current_holder = lease.spec.holderIdentity if lease.spec else None

        if current_holder != token or not _live(current_expire_at, now):
            return False

        return await self._vacate_lease(lease)

    async def locked(self, *, name: str) -> bool:
        """Check if the lock is acquired."""
        if not self._client:
            raise OutOfContextError(self, "locked")

        lease_name = _sanitize_lease_name(f"{self._prefix}{name}")

        try:
            lease = await self._client.get(
                Lease, name=lease_name, namespace=self._namespace
            )
        except ApiError as error:
            if error.status.code == HTTPStatus.NOT_FOUND:
                return False
            raise

        return _held(lease, datetime.now(tz=UTC))

    async def owned(self, *, name: str, token: str) -> bool:
        """Check if the lock is owned."""
        if not self._client:
            raise OutOfContextError(self, "owned")

        lease_name = _sanitize_lease_name(f"{self._prefix}{name}")

        try:
            lease = await self._client.get(
                Lease, name=lease_name, namespace=self._namespace
            )
        except ApiError as error:
            if error.status.code == HTTPStatus.NOT_FOUND:
                return False
            raise

        now = datetime.now(tz=UTC)
        if _check_owner(lease, self._user(name), lease_name, now, warn=False):
            return False
        expire_at = _get_expire_at(lease)
        current_holder = lease.spec.holderIdentity if lease.spec else None
        return current_holder == token and _live(expire_at, now)

    async def _create_lease(
        self,
        lease_name: str,
        token: str,
        seconds: int,
        *,
        owner: dict[str, str],
    ) -> int | None:
        """Create a new Lease resource, returning fencing token `1`."""
        assert self._client  # noqa: S101

        now_dt = datetime.now(tz=UTC)
        fence = 1
        lease = Lease(
            metadata=ObjectMeta(
                name=lease_name,
                namespace=self._namespace,
                labels={
                    _LABEL_MANAGED_BY: _LABEL_MANAGED_BY_VALUE,
                },
                annotations=owner,
            ),
            spec=LeaseSpec(
                holderIdentity=token,
                leaseDurationSeconds=seconds,
                acquireTime=now_dt,
                renewTime=now_dt,
                leaseTransitions=fence,
            ),
        )

        try:
            await self._client.create(lease)
        except ApiError as error:
            if error.status.code == HTTPStatus.CONFLICT:
                return None
            raise

        return fence

    async def _replace_lease(
        self,
        existing_lease: Lease,
        token: str,
        seconds: int,
        *,
        live: bool,
        holder: str | None,
        owner: dict[str, str],
    ) -> int | None:
        """Replace an existing Lease using optimistic concurrency.

        A live same-holder extend keeps `leaseTransitions`. A takeover of a
        vacated or expired Lease bumps it by one. The new value is the fencing
        token, written back under the read `resourceVersion`.
        """
        assert self._client  # noqa: S101
        assert existing_lease.metadata  # noqa: S101

        now_dt = datetime.now(tz=UTC)
        current_transitions = (
            existing_lease.spec.leaseTransitions
            if existing_lease.spec and existing_lease.spec.leaseTransitions
            else 0
        )
        fence = (
            current_transitions
            if live and holder == token
            else current_transitions + 1
        )

        updated_lease = Lease(
            metadata=ObjectMeta(
                name=existing_lease.metadata.name,
                namespace=self._namespace,
                resourceVersion=existing_lease.metadata.resourceVersion,
                labels={
                    _LABEL_MANAGED_BY: _LABEL_MANAGED_BY_VALUE,
                },
                annotations=owner,
            ),
            spec=LeaseSpec(
                holderIdentity=token,
                leaseDurationSeconds=seconds,
                acquireTime=now_dt,
                renewTime=now_dt,
                leaseTransitions=fence,
            ),
        )

        try:
            await self._client.replace(updated_lease)
        except ApiError as error:
            if error.status.code == HTTPStatus.CONFLICT:
                return None
            raise

        return fence

    async def _vacate_lease(self, existing_lease: Lease) -> bool:
        """Clear the holder of a Lease in place, keeping its transitions.

        Writes back under the read `resourceVersion`. Returns False on a 409
        Conflict (a concurrent writer changed the Lease first) so the caller
        sees the release as not applied.
        """
        assert self._client  # noqa: S101
        assert existing_lease.metadata  # noqa: S101

        transitions = (
            existing_lease.spec.leaseTransitions
            if existing_lease.spec and existing_lease.spec.leaseTransitions
            else 0
        )
        vacated = Lease(
            metadata=ObjectMeta(
                name=existing_lease.metadata.name,
                namespace=self._namespace,
                resourceVersion=existing_lease.metadata.resourceVersion,
                labels={
                    _LABEL_MANAGED_BY: _LABEL_MANAGED_BY_VALUE,
                },
                annotations=_kept_owner(existing_lease),
            ),
            spec=LeaseSpec(
                holderIdentity=None,
                leaseDurationSeconds=None,
                acquireTime=None,
                renewTime=None,
                leaseTransitions=transitions,
            ),
        )

        try:
            await self._client.replace(vacated)
        except ApiError as error:
            if error.status.code in (HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT):
                return False
            raise

        return True


@dataclass(frozen=True, slots=True)
class _WriterSpec:
    """The Lease spec fields that describe the writer."""

    holder: str
    duration_seconds: int | None
    acquire_time: datetime | None
    renew_time: datetime | None


_READERS_ANNOTATION = f"{_METADATA_ANNOTATION_PREFIX}readers"
_INTENTS_ANNOTATION = f"{_METADATA_ANNOTATION_PREFIX}intents"
_CONFLICT_RETRIES = 5
_RELEASE_PATIENCE = 5.0
"""Seconds a release, an intent withdrawal or a downgrade retries conflicts."""
_RELEASE_BACKOFF = (0.005, 0.1)
"""The first and the longest pause between two of those retries, in seconds."""


async def _release_attempts() -> AsyncIterator[None]:
    """Yield once per attempt of a release until `_RELEASE_PATIENCE` ends.

    Each concurrent release of one Lease wins at most one write per round,
    so a fixed number of tries fails the last of many holders. Retrying
    until a deadline, with a random pause that doubles, lets each one in.
    """
    deadline = monotonic() + _RELEASE_PATIENCE
    pause, longest = _RELEASE_BACKOFF
    yield
    while monotonic() < deadline:
        await asyncio.sleep(random.uniform(0, pause))  # noqa: S311
        pause = min(pause * 2, longest)
        yield


def _conflicts_exhausted(lease_name: str) -> RuntimeError:
    """Return the error for a release that lost every conflict retry."""
    return RuntimeError(
        f"Lease {lease_name!r} kept answering 409 Conflict for"
        f" {_RELEASE_PATIENCE:g} seconds"
    )


class KubernetesReadWriteLockAdapter(ReadWriteLockBackend):
    """Kubernetes Read-Write Lock Adapter.

    Holds each lock in a `coordination.k8s.io/v1` Lease object, one per lock.
    The writer sits in the Lease spec, the same place a plain lock sits:
    `holderIdentity` carries the token, `renewTime` and
    `leaseDurationSeconds` carry the lease, and `leaseTransitions` is the
    generation. Reader leases and writer intents live in two annotations, a
    JSON map of token to expiry epoch each.

    Atomicity comes from Kubernetes optimistic concurrency. Every operation
    reads the Lease with its `resourceVersion` and writes it back with the
    same one, so a concurrent writer loses with a 409 Conflict and the call
    retries. A refused acquire that needs no write costs one read. A release
    or downgrade retries conflicts for a few seconds. One that loses every
    retry raises, so the lock reports a backend error and keeps the lease to
    release again.

    This backend is coarse-grained on purpose. Every reader acquire and
    renewal is a full object write against the API server and etcd, and the
    annotation size limit caps the reader set in the hundreds. Use it for a
    Kubernetes-native deployment with few, long-lived readers. Reach for
    Redis or PostgreSQL for a hot read path.
    """

    scope: ClassVar[BackendScope] = "cluster"
    """State is shared by every process that connects to it."""

    def __init__(
        self,
        namespace: Annotated[
            str | None,
            Doc("""
                The Kubernetes namespace.

                If not provided, the namespace will be taken from the
                environment variable KUBE_NAMESPACE.
                """),
        ] = None,
        *,
        prefix: Annotated[
            str,
            Doc("""
                Prefix prepended to lease names to avoid conflicts with other
                applications in the same namespace.

                By default no prefix is added.
                """),
        ] = "",
        kubeconfig: Annotated[
            str | None,
            Doc("Path to the kubeconfig file."),
        ] = None,
    ) -> None:
        """Initialize the read-write lock backend."""
        self._namespace = namespace or _get_kube_namespace()
        self._prefix = prefix
        self._kubeconfig = kubeconfig
        self._client: AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> Self:
        """Open the read-write lock backend."""
        self._loop = asyncio.get_running_loop()
        config = (
            KubeConfig.from_file(self._kubeconfig) if self._kubeconfig else None
        )
        self._client = AsyncClient(config=config)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the read-write lock backend."""
        if self._client:  # pragma: no branch
            await self._client.close()
            self._client = None

    def _require_client(self, operation: str) -> AsyncClient:
        """Return the open client.

        Raises:
            OutOfContextError: The backend is not open.
        """
        if not self._client:
            raise OutOfContextError(self, operation)
        return self._client

    def _lease_name(self, name: str) -> str:
        """Return the Lease name for a lock name."""
        return _sanitize_lease_name(f"{self._prefix}{name}")

    def _user(self, name: str) -> _LeaseUser:
        """Return what takes the Lease of `name`."""
        return self._prefix, name, "KubernetesReadWriteLockAdapter"

    async def _read(self, lease_name: str) -> Lease | None:
        """Return the Lease, or `None` when it does not exist yet."""
        client = self._require_client("read")
        try:
            return await client.get(
                Lease, name=lease_name, namespace=self._namespace
            )
        except ApiError as error:
            if error.status.code == HTTPStatus.NOT_FOUND:
                return None
            raise

    @staticmethod
    def _live_holders(
        lease: Lease, annotation: str, now: datetime
    ) -> dict[str, float]:
        """Read one holder map from an annotation, without expired entries.

        Holders count on a Lease this adapter took, or one without a
        readable owner annotation. On a leader's Lease the annotation is
        metadata.
        """
        return _live_holders(lease, annotation, now, strict=True)

    async def _write(
        self,
        lease_name: str,
        lease: Lease | None,
        *,
        writer: _WriterSpec | None,
        transitions: int,
        readers: dict[str, float],
        intents: dict[str, float],
        owner: dict[str, str],
    ) -> bool:
        """Write the Lease back, returning `False` on a conflict.

        A Lease that was deleted before its replace also returns `False`.

        Every operation writes the whole Lease, so an operation that only
        touches readers or intents passes the stored writer back verbatim.
        Rebuilding it would push a live writer's lease out, and dropping an
        expired one would lose the poison the next writer needs to see.
        """
        client = self._require_client("write")
        annotations = {
            **owner,
            _READERS_ANNOTATION: json.dumps(readers),
            _INTENTS_ANNOTATION: json.dumps(intents),
        }
        metadata = ObjectMeta(
            name=lease_name,
            namespace=self._namespace,
            labels={_LABEL_MANAGED_BY: _LABEL_MANAGED_BY_VALUE},
            annotations=annotations,
        )
        spec = LeaseSpec(
            holderIdentity=writer.holder if writer else None,
            leaseDurationSeconds=writer.duration_seconds if writer else None,
            acquireTime=writer.acquire_time if writer else None,
            renewTime=writer.renew_time if writer else None,
            leaseTransitions=transitions,
        )
        try:
            if lease is None:
                await client.create(Lease(metadata=metadata, spec=spec))
            else:
                assert lease.metadata  # noqa: S101
                metadata.resourceVersion = lease.metadata.resourceVersion
                await client.replace(Lease(metadata=metadata, spec=spec))
        except ApiError as error:
            retryable = (
                (HTTPStatus.CONFLICT,)
                if lease is None
                else (HTTPStatus.CONFLICT, HTTPStatus.NOT_FOUND)
            )
            if error.status.code in retryable:
                return False
            raise
        return True

    @staticmethod
    def _stored_writer(lease: Lease | None) -> _WriterSpec | None:
        """Return the writer fields exactly as stored, expired or not."""
        if (
            lease is None
            or lease.spec is None
            or lease.spec.holderIdentity is None
        ):
            return None
        return _WriterSpec(
            holder=lease.spec.holderIdentity,
            duration_seconds=lease.spec.leaseDurationSeconds,
            acquire_time=lease.spec.acquireTime,
            renew_time=lease.spec.renewTime,
        )

    @staticmethod
    def _writer(lease: Lease | None, now: datetime) -> tuple[str | None, bool]:
        """Return the stored writer token and whether its lease is live."""
        if lease is None or lease.spec is None:
            return None, False
        holder = lease.spec.holderIdentity
        expire_at = _get_expire_at(lease)
        return holder, holder is not None and _live(expire_at, now)

    @staticmethod
    def _generation(lease: Lease | None) -> int:
        """Return the generation counter stored on the Lease."""
        if lease is None or lease.spec is None:
            return 0
        return lease.spec.leaseTransitions or 0

    async def acquire_read(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        """Acquire a read lease, returning the generation or `None`.

        Warns when the Lease was last taken under another name.
        """
        lease_name = self._lease_name(name)
        for _ in range(_CONFLICT_RETRIES):
            lease = await self._read(lease_name)
            now = datetime.now(tz=UTC)
            user = self._user(name)
            if _check_owner(lease, user, lease_name, now):
                return None
            readers = (
                self._live_holders(lease, _READERS_ANNOTATION, now)
                if lease
                else {}
            )
            intents = (
                self._live_holders(lease, _INTENTS_ANNOTATION, now)
                if lease
                else {}
            )
            _holder, writing = self._writer(lease, now)
            generation = self._generation(lease)
            if token not in readers and (writing or intents):
                return None
            # Only a reader that finds the Lease free writes its name. One
            # that joins keeps the name there, or none. One that renews
            # writes its own name on a Lease without one.
            if _free(lease, now, token):
                owner = _owner(user)
            elif token in readers:
                owner = _claimed_owner(lease, user)
            else:
                owner = _kept_owner(lease)
            readers[token] = (now + duration).timestamp()
            if await self._write(
                lease_name,
                lease,
                writer=self._stored_writer(lease),
                transitions=generation,
                readers=readers,
                intents=intents,
                owner=owner,
            ):
                return generation
        return None

    async def acquire_write(
        self, *, name: str, token: str, duration: timedelta, intent: bool = True
    ) -> WriteGrant | None:
        """Acquire the write lease, returning the grant or `None`.

        Warns when the Lease was last taken under another name.
        """
        seconds = _lease_seconds(duration)
        lease_name = self._lease_name(name)
        for _ in range(_CONFLICT_RETRIES):
            lease = await self._read(lease_name)
            now = datetime.now(tz=UTC)
            user = self._user(name)
            if _check_owner(lease, user, lease_name, now):
                return None
            readers = (
                self._live_holders(lease, _READERS_ANNOTATION, now)
                if lease
                else {}
            )
            intents = (
                self._live_holders(lease, _INTENTS_ANNOTATION, now)
                if lease
                else {}
            )
            holder, writing = self._writer(lease, now)
            generation = self._generation(lease)

            if writing and holder == token:
                acquired = (
                    lease.spec.acquireTime
                    if lease and lease.spec and lease.spec.acquireTime
                    else now
                )
                if await self._write(
                    lease_name,
                    lease,
                    writer=_WriterSpec(
                        holder=token,
                        duration_seconds=seconds,
                        acquire_time=acquired,
                        renew_time=now,
                    ),
                    transitions=generation,
                    readers=readers,
                    intents=intents,
                    owner=_claimed_owner(lease, user),
                ):
                    return WriteGrant(fencing_token=generation, poisoned=False)
                continue

            if writing or readers:
                if not intent:
                    return None
                intents[token] = (now + duration).timestamp()
                if await self._write(
                    lease_name,
                    lease,
                    writer=self._stored_writer(lease),
                    transitions=generation,
                    readers=readers,
                    intents=intents,
                    owner=_kept_owner(lease),
                ):
                    return None
                continue

            intents.pop(token, None)
            if await self._write(
                lease_name,
                lease,
                writer=_WriterSpec(
                    holder=token,
                    duration_seconds=seconds,
                    acquire_time=now,
                    renew_time=now,
                ),
                transitions=generation + 1,
                readers=readers,
                intents=intents,
                owner=_owner(user)
                if _free(lease, now, token)
                else _kept_owner(lease),
            ):
                return WriteGrant(
                    fencing_token=generation + 1, poisoned=holder is not None
                )
        return None

    async def _drop_holder(
        self, name: str, token: str, annotation: str
    ) -> bool:
        """Drop `token` from one holder map, returning whether it was there."""
        lease_name = self._lease_name(name)
        async for _ in _release_attempts():
            lease = await self._read(lease_name)
            if lease is None:
                return False
            now = datetime.now(tz=UTC)
            if _check_owner(
                lease, self._user(name), lease_name, now, warn=False
            ):
                return False
            readers = self._live_holders(lease, _READERS_ANNOTATION, now)
            intents = self._live_holders(lease, _INTENTS_ANNOTATION, now)
            target = readers if annotation == _READERS_ANNOTATION else intents
            if token not in target:
                return False
            del target[token]
            if await self._write(
                lease_name,
                lease,
                writer=self._stored_writer(lease),
                transitions=self._generation(lease),
                readers=readers,
                intents=intents,
                owner=_kept_owner(lease),
            ):
                return True
        raise _conflicts_exhausted(lease_name)

    async def release_read(self, *, name: str, token: str) -> bool:
        """Drop a read lease."""
        return await self._drop_holder(name, token, _READERS_ANNOTATION)

    async def cancel_intent(self, *, name: str, token: str) -> bool:
        """Withdraw a writer intent."""
        return await self._drop_holder(name, token, _INTENTS_ANNOTATION)

    async def release_write(self, *, name: str, token: str) -> bool:
        """Drop the write lease, leaving the Lease object and its counter."""
        lease_name = self._lease_name(name)
        async for _ in _release_attempts():
            lease = await self._read(lease_name)
            if lease is None:
                return False
            now = datetime.now(tz=UTC)
            if _check_owner(
                lease, self._user(name), lease_name, now, warn=False
            ):
                return False
            holder, writing = self._writer(lease, now)
            if not writing or holder != token:
                return False
            if await self._write(
                lease_name,
                lease,
                writer=None,
                transitions=self._generation(lease),
                readers=self._live_holders(lease, _READERS_ANNOTATION, now),
                intents=self._live_holders(lease, _INTENTS_ANNOTATION, now),
                owner=_kept_owner(lease),
            ):
                return True
        raise _conflicts_exhausted(lease_name)

    async def downgrade(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        """Turn a held write lease into a read lease."""
        lease_name = self._lease_name(name)
        async for _ in _release_attempts():
            lease = await self._read(lease_name)
            if lease is None:
                return None
            now = datetime.now(tz=UTC)
            if _check_owner(
                lease, self._user(name), lease_name, now, warn=False
            ):
                return None
            holder, writing = self._writer(lease, now)
            if not writing or holder != token:
                return None
            readers = self._live_holders(lease, _READERS_ANNOTATION, now)
            readers[token] = (now + duration).timestamp()
            generation = self._generation(lease)
            if await self._write(
                lease_name,
                lease,
                writer=None,
                transitions=generation,
                readers=readers,
                intents=self._live_holders(lease, _INTENTS_ANNOTATION, now),
                owner=_kept_owner(lease),
            ):
                return generation
        raise _conflicts_exhausted(lease_name)

    async def state(self, *, name: str) -> ReadWriteLockState:
        """Return a point-in-time view of the lock."""
        lease = await self._read(self._lease_name(name))
        now = datetime.now(tz=UTC)
        if lease is None:
            return ReadWriteLockState(
                generation=0, writing=False, readers=0, waiting_writers=0
            )
        _holder, writing = self._writer(lease, now)
        return ReadWriteLockState(
            generation=self._generation(lease),
            writing=writing,
            readers=len(self._live_holders(lease, _READERS_ANNOTATION, now)),
            waiting_writers=len(
                self._live_holders(lease, _INTENTS_ANNOTATION, now)
            ),
        )

    async def owned_read(self, *, name: str, token: str) -> bool:
        """Check whether `token` holds a live read lease."""
        lease_name = self._lease_name(name)
        lease = await self._read(lease_name)
        if lease is None:
            return False
        now = datetime.now(tz=UTC)
        if _check_owner(lease, self._user(name), lease_name, now, warn=False):
            return False
        return token in self._live_holders(lease, _READERS_ANNOTATION, now)

    async def owned_write(self, *, name: str, token: str) -> bool:
        """Check whether `token` holds the live write lease."""
        lease_name = self._lease_name(name)
        lease = await self._read(lease_name)
        if lease is None:
            return False
        now = datetime.now(tz=UTC)
        if _check_owner(lease, self._user(name), lease_name, now, warn=False):
            return False
        holder, writing = self._writer(lease, now)
        return writing and holder == token


def _live[T: (datetime, float)](expire_at: T | None, now: T) -> bool:
    """Return whether something that expires at `expire_at` is live at `now`.

    It expires at `expire_at` itself, so it is live only before then.
    """
    return expire_at is not None and expire_at > now


def _get_expire_at(lease: Lease) -> datetime | None:
    """Get the expire_at timestamp from Lease spec fields."""
    if (
        lease.spec
        and lease.spec.renewTime
        and lease.spec.leaseDurationSeconds is not None
    ):
        return lease.spec.renewTime + timedelta(
            seconds=lease.spec.leaseDurationSeconds
        )
    return None


def _lease_to_record(lease: Lease) -> LeaderRecord | None:
    """Map a Kubernetes Lease to a `LeaderRecord`.

    Returns `None` when the Lease lacks the spec fields required to describe a
    holder, so a half-written Lease never produces a partial record.
    """
    spec = lease.spec
    if (
        spec is None
        or spec.holderIdentity is None
        or spec.leaseDurationSeconds is None
        or spec.acquireTime is None
        or spec.renewTime is None
    ):
        return None
    annotations = lease.metadata.annotations if lease.metadata else None
    return LeaderRecord(
        holder=spec.holderIdentity,
        lease_duration=timedelta(seconds=spec.leaseDurationSeconds),
        acquired_at=spec.acquireTime,
        renewed_at=spec.renewTime,
        transitions=spec.leaseTransitions or 0,
        metadata=_annotations_to_metadata(annotations),
    )


def _is_live(record: LeaderRecord, now: datetime) -> bool:
    """Return whether the record's lease is still valid at `now`."""
    return _live(record.renewed_at + record.lease_duration, now)


class KubernetesLeaderElectionAdapter(LeaderElectionBackend):
    """Kubernetes Leader Election Adapter.

    Stores the `LeaderRecord` in a `coordination.k8s.io/v1` Lease object, one
    per election. The Lease spec carries the holder, durations, and transition
    count, and the free-form metadata is stored under namespaced annotations.
    Atomicity comes from Kubernetes optimistic concurrency: a Lease is read
    with its `resourceVersion` and written back with it, so a concurrent writer
    loses the race with a 409 Conflict.
    """

    scope: ClassVar[BackendScope] = "cluster"
    """State is shared by every process that connects to it."""

    def __init__(
        self,
        namespace: Annotated[
            str | None,
            Doc("""
                The Kubernetes namespace.

                If not provided, the namespace will be taken from the
                environment variable KUBE_NAMESPACE.
                """),
        ] = None,
        *,
        prefix: Annotated[
            str,
            Doc("""
                Prefix prepended to lease names to avoid conflicts
                with other applications in the same namespace.

                By default no prefix is added.
                """),
        ] = "",
        kubeconfig: Annotated[
            str | None,
            Doc("Path to the kubeconfig file."),
        ] = None,
    ) -> None:
        """Initialize the leader election backend."""
        self._namespace = namespace or _get_kube_namespace()
        self._prefix = prefix
        self._kubeconfig = kubeconfig
        self._client: AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> Self:
        """Open the leader election backend."""
        self._loop = asyncio.get_running_loop()
        config = (
            KubeConfig.from_file(self._kubeconfig) if self._kubeconfig else None
        )
        self._client = AsyncClient(config=config)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the leader election backend."""
        if self._client:  # pragma: no branch
            await self._client.close()
            self._client = None

    def _user(self, name: str) -> _LeaseUser:
        """Return what takes the Lease of `name`."""
        return self._prefix, name, "KubernetesLeaderElectionAdapter"

    async def acquire_or_renew(
        self,
        *,
        name: str,
        token: str,
        duration: timedelta,
        metadata: Mapping[str, str] | None = None,
    ) -> LeaderRecord:
        """Acquire or renew the lease, returning the resulting record.

        Warns when the Lease was last taken under another name.
        """
        if not self._client:
            raise OutOfContextError(self, "acquire_or_renew")

        seconds = _lease_seconds(duration)
        lease_name = _sanitize_lease_name(f"{self._prefix}{name}")
        meta = dict(metadata or {})
        user = self._user(name)
        owner = _owner(user)

        try:
            lease = await self._client.get(
                Lease, name=lease_name, namespace=self._namespace
            )
        except ApiError as error:
            if error.status.code != HTTPStatus.NOT_FOUND:
                raise
            return await self._create(
                lease_name, token, seconds, meta, owner, user=user
            )

        if _check_owner(lease, user, lease_name, datetime.now(tz=UTC)):
            # Another name holds the Lease, maybe with this worker's token,
            # so this one never leads on it.
            return _other_record(lease, token)
        return await self._replace(
            lease, token, seconds, meta, owner, user=user
        )

    async def release(self, *, name: str, token: str) -> bool:
        """Release the lease when held by `token`.

        Clears the holder in place under the read `resourceVersion`, so a
        Lease another writer changed first is left as it is and the
        release returns False.
        """
        if not self._client:
            raise OutOfContextError(self, "release")

        lease_name = _sanitize_lease_name(f"{self._prefix}{name}")
        now = datetime.now(tz=UTC)

        try:
            lease = await self._client.get(
                Lease, name=lease_name, namespace=self._namespace
            )
        except ApiError as error:
            if error.status.code == HTTPStatus.NOT_FOUND:
                return False
            raise

        record = _lease_to_record(lease)
        if (
            record is None
            or record.holder != token
            or not _is_live(record, now)
            or _check_owner(
                lease, self._user(name), lease_name, now, warn=False
            )
        ):
            return False

        assert lease.metadata  # noqa: S101
        vacated = Lease(
            metadata=ObjectMeta(
                name=lease.metadata.name,
                namespace=self._namespace,
                resourceVersion=lease.metadata.resourceVersion,
                labels={_LABEL_MANAGED_BY: _LABEL_MANAGED_BY_VALUE},
                annotations=_kept_owner(lease),
            ),
            spec=LeaseSpec(leaseTransitions=record.transitions),
        )

        try:
            await self._client.replace(vacated)
        except ApiError as error:
            if error.status.code in (HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT):
                return False
            raise

        return True

    async def get(self, *, name: str) -> LeaderRecord | None:
        """Return the current live record, or `None`."""
        if not self._client:
            raise OutOfContextError(self, "get")

        lease_name = _sanitize_lease_name(f"{self._prefix}{name}")

        try:
            lease = await self._client.get(
                Lease, name=lease_name, namespace=self._namespace
            )
        except ApiError as error:
            if error.status.code == HTTPStatus.NOT_FOUND:
                return None
            raise

        record = _lease_to_record(lease)
        if record is None or not _is_live(record, datetime.now(tz=UTC)):
            return None
        return record

    async def _create(
        self,
        lease_name: str,
        token: str,
        seconds: int,
        metadata: dict[str, str],
        owner: dict[str, str],
        *,
        user: _LeaseUser,
    ) -> LeaderRecord:
        """Create a new Lease for a fresh election.

        On an AlreadyExists race another writer won, so the Lease is re-read
        and its current record is returned.
        """
        assert self._client  # noqa: S101

        now = datetime.now(tz=UTC)
        record = LeaderRecord(
            holder=token,
            lease_duration=timedelta(seconds=seconds),
            acquired_at=now,
            renewed_at=now,
            transitions=0,
            metadata=metadata,
        )
        lease = Lease(
            metadata=ObjectMeta(
                name=lease_name,
                namespace=self._namespace,
                labels={_LABEL_MANAGED_BY: _LABEL_MANAGED_BY_VALUE},
                annotations={**_metadata_to_annotations(metadata), **owner},
            ),
            spec=LeaseSpec(
                holderIdentity=record.holder,
                leaseDurationSeconds=seconds,
                acquireTime=now,
                renewTime=now,
                leaseTransitions=0,
            ),
        )

        try:
            await self._client.create(lease)
        except ApiError as error:
            if error.status.code == HTTPStatus.CONFLICT:
                return await self._reread(lease_name, token, user)
            raise

        return record

    async def _replace(
        self,
        lease: Lease,
        token: str,
        seconds: int,
        metadata: dict[str, str],
        owner: dict[str, str],
        *,
        user: _LeaseUser,
    ) -> LeaderRecord:
        """Compute the next state of an existing Lease and write it back.

        A live lease held by another token is returned unchanged. Otherwise the
        record is renewed (same holder) or taken over (different or expired
        holder, bumping transitions), then written with the read
        `resourceVersion`. On a 409 Conflict another writer won, so the Lease
        is re-read and its current record is returned.
        """
        assert self._client  # noqa: S101
        assert lease.metadata  # noqa: S101

        now = datetime.now(tz=UTC)
        current = _lease_to_record(lease)

        free = _free(lease, now, token)
        if not free:
            # Only a name that finds the Lease free writes its name. A
            # renewal keeps the name the leader took the Lease under, or
            # writes its own when the Lease has none.
            owner = _claimed_owner(lease, user)
        if current is not None and _is_live(current, now):
            if current.holder != token:
                return current
            acquired_at = current.acquired_at
            transitions = current.transitions
        elif not free:
            # Readers or a waiting writer of a read-write lock hold it.
            return _empty_record()
        else:
            acquired_at = now
            if current is not None and current.holder != token:
                transitions = current.transitions + 1
            else:
                transitions = current.transitions if current else 0

        record = LeaderRecord(
            holder=token,
            lease_duration=timedelta(seconds=seconds),
            acquired_at=acquired_at,
            renewed_at=now,
            transitions=transitions,
            metadata=metadata,
        )
        updated = Lease(
            metadata=ObjectMeta(
                name=lease.metadata.name,
                namespace=self._namespace,
                resourceVersion=lease.metadata.resourceVersion,
                labels={_LABEL_MANAGED_BY: _LABEL_MANAGED_BY_VALUE},
                annotations={**_metadata_to_annotations(metadata), **owner},
            ),
            spec=LeaseSpec(
                holderIdentity=record.holder,
                leaseDurationSeconds=seconds,
                acquireTime=record.acquired_at,
                renewTime=record.renewed_at,
                leaseTransitions=record.transitions,
            ),
        )

        try:
            await self._client.replace(updated)
        except ApiError as error:
            if error.status.code == HTTPStatus.CONFLICT:
                return await self._reread(
                    lease.metadata.name or "", token, user
                )
            raise

        return record

    async def _reread(
        self, lease_name: str, token: str, user: _LeaseUser
    ) -> LeaderRecord:
        """Re-read the Lease after losing a write race, returning its record.

        Falls back to an empty placeholder record only when the Lease has since
        vanished or carries no holder, so the caller never sees itself as
        leader after losing the race. Checks the name the Lease was taken
        under, as an acquire does.
        """
        assert self._client  # noqa: S101

        try:
            lease = await self._client.get(
                Lease, name=lease_name, namespace=self._namespace
            )
        except ApiError as error:
            if error.status.code != HTTPStatus.NOT_FOUND:
                raise
            return _empty_record()

        if _check_owner(lease, user, lease_name, datetime.now(tz=UTC)):
            return _other_record(lease, token)
        record = _lease_to_record(lease)
        return record if record is not None else _empty_record()


def _other_record(lease: Lease, token: str) -> LeaderRecord:
    """Return the record of a Lease another name holds, for the worker `token`.

    It names who leads under the other name. When that is `token` itself,
    the record is empty, so a worker never finds its own name in the record
    of a Lease it does not lead on.
    """
    record = _lease_to_record(lease)
    if record is None or record.holder == token:
        return _empty_record()
    return _not_held(record)


def _empty_record() -> LeaderRecord:
    """Build a placeholder record that no worker holds, for lost races.

    Its holder is empty, and it is marked so that even the worker `""`
    never reads it as its own leadership.
    """
    now = datetime.now(tz=UTC)
    return _not_held(
        LeaderRecord(
            holder="",
            lease_duration=timedelta(0),
            acquired_at=now,
            renewed_at=now,
            transitions=0,
            metadata={},
        )
    )
