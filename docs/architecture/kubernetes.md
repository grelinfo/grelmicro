# Kubernetes Backend

This page documents the internal design of the Kubernetes [Coordination backend](../coordination/index.md#backends).

## Lease Resources

The backend uses **Lease** resources from the `coordination.k8s.io/v1` API group. Leases are the idiomatic Kubernetes resource for coordination: they are used by kube-scheduler and client-go leader election. Unlike ConfigMaps, Leases have a dedicated schema for holder identity, duration, and timestamps.

### Field Mapping

| Lease Field | Lock Concept |
|---|---|
| `holderIdentity` | Lock token |
| `leaseDurationSeconds` | `ceil(duration)` |
| `acquireTime` / `renewTime` | Set on acquire/extend |

## Optimistic Concurrency

The backend uses Kubernetes **resourceVersion** for optimistic concurrency control:

- **Acquire**: GET the Lease. If 404 → CREATE. If expired or same token → REPLACE (with resourceVersion). If held by another → return `False`. On 409 Conflict → return `False`.
- **Release**: GET the Lease. If token matches and not expired → REPLACE clearing `holderIdentity`, `acquireTime`, and `renewTime` (vacate in place, never DELETE). Otherwise `False`.
- **Locked**: GET the Lease. Check `renewTime + leaseDurationSeconds >= now`.
- **Owned**: GET the Lease. Check `holderIdentity == token` and `renewTime + leaseDurationSeconds >= now`.

The REPLACE operation includes the `resourceVersion` from the GET, so the API server rejects the update with a 409 Conflict if another client modified the Lease in between. This provides the same atomicity guarantees as database transactions.

## Lease Labeling

All Lease resources created by grelmicro are labeled with `app.kubernetes.io/managed-by: grelmicro`. This label tells grelmicro Leases apart from those owned by kube-scheduler or other controllers.

## Name Sanitization

Lock names (e.g., `"lock:my-resource"`) must become valid Kubernetes resource names per RFC 1123:

- Lowercase alphanumeric characters and hyphens only
- Must start and end with an alphanumeric character
- Maximum 253 characters

The sanitization strategy replaces invalid characters with hyphens, collapses consecutive hyphens, truncates to 253 characters, and strips leading/trailing hyphens. The resulting lease names are human-readable and visible via `kubectl get lease`.

Two names can reach one Lease, such as `jobs:eu` and `jobs/eu`, which both become `jobs-eu`. Locks on one Lease block each other when they should not, and leader elections on one Lease share a single leader. Each Lease keeps the name it was last taken under in the `coordination.grelmicro.io/name` annotation. An acquire under another name while the Lease is held warns with `Grelmicro047Warning`, naming both and the Lease, on every replica that reads it. A free or expired Lease never warns, so the acquire takes it and writes its own name. From 0.47.0 such an acquire raises `SettingsValidationError`, which ends a leader election, so rename one of them. The check runs on acquire, not where the lock is built, because the Lease name depends on the backend prefix. [Migration](../migration.md#0-46-shared-lease) has the deploy step.

The check runs on acquire, so it also covers names declared at import, before the backend is set. A Lease is held while a holder, a reader or a waiting writer on it is live. While another name holds it, a name never touches it: it does not acquire, renew, read, write, wait to write, downgrade or release, and it writes no annotation. It reports that it holds nothing, so a lock is not acquired, an election does not lead and a release does nothing. This holds with the same worker, such as the pod name, and whatever the warning filter. An acquire warns, and a release, a renewal under the same name or a read of the state never warns.

A warning turned into an error ends a leader election, and so does the 0.47.0 refusal. Its waiters get a `CoordinationError` chained from it. Any other error that ends an election keeps its waiters waiting for a restart, as in 0.45. A run that starts later begins clean: its waiters never get an error from an earlier run. A cron task gated on that election fails with the same error, also when it slept as leader through it, and keeps waiting through any other crash. A `Lock`, `TaskLock` or `ReadWriteLock` raises the warning or the refusal itself on acquire, not `LockAcquireError`. A renewal under the error filter, or refused from 0.47.0, raises `LockNotOwnedError` chained from it, so the lease counts as lost at once. An automatic renewal cancels the body without a retry, as it does when the Lease is no longer held. A task gated on a `TaskLock` cancels its body too, where a claim that is only lost lets the body finish. A synchronous body runs in a thread that cannot be stopped, so the task keeps the claim and counts the fire as running until the thread returns, and the next fire never starts before. A lease lost this way stays lost, also once the other name lets the Lease go. A later extend of a `TaskLock` or a read-write lock raises `LockNotOwnedError` without asking the backend. A `Lock` asks the backend again, releases a lease it gets back under a new fencing token, and raises `LockNotOwnedError`. A refused acquire releases nothing, so a nested lock under another name in the same task leaves the outer one held.

Only a name that finds the Lease free writes its name: no live holder, no live reader and no waiting writer but itself. A reader that joins others and a waiting writer keep the name there, or none. A renewal keeps the name there, or writes its own on a Lease without one, so the first name to renew a Lease a 0.45 replica holds takes it, and a colliding name is then refused, also with the same worker. A Lease without the annotation, written by 0.45 or by another tool, warns nothing, and the next acquire that finds it free, or the next renewal of its holder, writes it. An annotation that does not read back, or is nested too deep to read, warns nothing. When two replicas race to write a Lease, the API server picks one, and the other checks the winner's name when it reads the Lease again. The annotation holds the lock name, the adapter and its prefix, which are not secret. It sits outside the `grelmicro.io/` annotations, so it never shows in a leader's metadata or among a read-write lock's readers. A Lease's readers and waiting writers count when its annotation names a read-write lock, and when the Lease has no annotation, as one a 0.45 read-write lock wrote. They count the same way for every primitive, so during a rolling upgrade a lock or an election never takes a Lease that 0.45 readers or a 0.45 waiting writer hold. On a leader's Lease that carries the annotation, metadata named `readers` stays metadata. A reader value that does not read back counts as no readers for a lock or a leader election, and fails a read-write lock's acquire on its own Lease, as in 0.45. While live readers or a waiting writer hold a Lease, a lock's `locked()` reads it as locked, as its acquire does. Once a collision has warned, 0.46 keeps mutual exclusion only, so a gated cron task whose election restarts and leads again before the next fire never sees the failure.

## Multi-App Isolation

When multiple applications share the same Kubernetes namespace, use the `prefix` parameter to avoid lease name collisions (similar to Redis's `prefix` parameter). For example:

```python
backend = KubernetesLockAdapter(namespace="default", prefix="myapp-")
```

This prepends `myapp-` to every lease name before sanitization, ensuring different applications cannot interfere with each other's locks.

## Client Library

The backend uses [lightkube](https://lightkube.readthedocs.io/) as the Kubernetes async client. lightkube is lightweight, async-native (built on httpx), and provides strong typing for Kubernetes resources.

## Operational Assumptions

The Kubernetes backend depends on the cluster control plane for every primitive call. Plan deployments around these assumptions:

- **Single cluster**: Locks coordinate within one Kubernetes cluster. Multi-cluster fleets need a backend that fronts a shared store (Redis, Postgres).
- **API server availability**: Every `acquire`, `extend`, `release`, `locked`, and `owned` call hits the kube-apiserver. If the control plane is unreachable, the operation fails. Acquire-time errors surface as `LockAcquireError`, and extend-time errors as `LockExtendError`. Pair the backend with retries or fall back to a Memory adapter for self-healing flows.
- **etcd latency**: Lease writes are replicated through etcd, so per-call latency is at least one Raft round-trip. Expect tens to low hundreds of milliseconds, not microseconds.
- **RBAC**: The Pod's ServiceAccount must hold a Role granting `get`, `create`, `update`, `delete`, and `list` on `leases.coordination.k8s.io` in the target namespace. A minimal Role is:

    ```yaml
    apiVersion: rbac.authorization.k8s.io/v1
    kind: Role
    metadata:
      name: grelmicro-leases
      namespace: default
    rules:
      - apiGroups: ["coordination.k8s.io"]
        resources: ["leases"]
        verbs: ["get", "list", "create", "update", "delete"]
    ```

    Bind it to the workload's ServiceAccount with a `RoleBinding` in the same namespace.

- **Clock skew**: Each Pod writes `renewTime` from its own clock, and judges whether a Lease has expired, `renewTime + leaseDurationSeconds`, by its own clock too. The API server's clock plays no part. A Pod whose clock runs ahead of the holder's by more than the lease takes a Lease that is still held, so run NTP on every Node and keep clocks within a small part of the lease. The fencing token still rises on each takeover, so work that checks it stays safe.
