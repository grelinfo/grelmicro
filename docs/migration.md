# Migration

One section per minor release from 0.30, newest first. Each section opens
with two lists:

- **Changes that do not raise**: your code keeps running, but something
  behaves differently. Nothing warns you, so read this list first.
- **Changes that raise**: an import, a constructor, the startup or the first
  call fails, and the error names what to change.

The detailed entries follow, with a Before and an After where code changes.
Each section ends with a link to its full changelog. Seeing an error or an
odd metric already? Match it in the table below.

For a version before 0.30, read the `Breaking` sections in the
[changelog](changelog.md), newest first.

In `0.x` the minor is the breaking position: a `0.x.0` release may change the
public API, and a `0.x.y` release is a safe patch. [Versions and
upgrades](versioning.md) says what each release may change and how long a
changed default warns first. So an upgrade within one
minor rarely needs this page. A few patches are exceptions, and each one sits in
its minor's section: [0.32.2](#0-32-2-circuit-breaker-state) closes an open
circuit once, [0.35.1](#0-35-1-uvicorn-format) reformats uvicorn's lines and
warns on an ignored variable, [0.37.1](#0-37-1-url-validation) refuses a
provider URL that a client library used to accept, and 0.42.1 [renames Starlette
mount routes](#0-42-silent) and [moves when an ambiguous provider
raises](#0-42-raising). [0.45.9](#0-45-9-sentinel-url) refuses a Sentinel URL
with more than a master name and a database index after its hosts, and
[needs newer versions of its dependencies](#0-45-9-minimum-versions).

## Find your symptom

| Symptom | Release | Fix |
|---|---|---|
| `AttributeError: 'Operation' object has no attribute 'response'` | 0.30 | [Use `result()`](#0-30-operation-result) |
| A password or URL reads back as `SecretStr(...)` or `***` | 0.31, 0.32 | [Call `.get_secret_value()`](#0-31-secret-credentials) |
| Metrics stopped arriving after upgrading, with no error | 0.31 | [Set an endpoint](#0-31-metrics-auto-exporter) |
| `TypeError` on a SQLite adapter, either `unexpected keyword argument 'path'` or `takes 1 positional argument` | 0.32 | [Pass `provider=`](#0-32-sqlite-provider) |
| An open circuit closed once, just after upgrading | 0.32.2 | [Nothing to change](#0-32-2-circuit-breaker-state) |
| `TypeError: @cached on ... needs an explicit key=` | 0.34 | [Name the key](#0-34-cached-method-key) |
| Task run totals jumped after upgrading, with no new failures | 0.34 | [Filter on the outcome](#0-34-task-run-outcomes) |
| A `/healthz` consumer fails on a missing `error` field | 0.35 | [Read an absent `error` as a pass](#0-35-healthz-fields) |
| A log pipeline stopped parsing uvicorn's lines | 0.35.1 | [Update the parser or turn it off](#0-35-1-uvicorn-format) |
| `GrelmicroConfigWarning` fails a test run under `-W error` | 0.35.1 | [Fix the configuration](#0-35-1-config-warning) |
| `ImportError: cannot import name 'LogTimeZoneType'` | 0.36 | [Use `TimeZoneName`](#0-36-timezone-type) |
| `SettingsValidationError: unknown timezone name` on a value like `CEST` | 0.36 | [Name the zone](#0-36-timezone-abbreviation) |
| `ImportError: cannot import name 'RateLimiterRegistry'` or `ImportError: cannot import name 'CircuitBreakerRegistry'` | 0.37 | [Rename to `Component`](#0-37-registry-renamed) |
| `TypeError: health_router() got an unexpected keyword argument 'registry'` | 0.37 | [Pass `component=`](#0-37-registry-renamed) |
| A provider error on a URL that used to connect | 0.37.1 | [Fix the URL](#0-37-1-url-validation) |
| A bare `GREL_{PATTERN}_` variable changed every instance, not only the default one | 0.38 | [Name the default instance](#0-38-bare-prefix) |
| `ModuleNotFoundError: No module named 'grelmicro.clientip'` | 0.39 | [Import from `grelmicro.security`](#0-39-clientip-moved) |
| A logging filter or level set on `grelmicro.clientip` stopped matching | 0.39 | [Rename the logger](#0-39-clientip-moved) |
| `ImportError: cannot import name 'LogSettingsValidationError'`, or any other `*SettingsValidationError` | 0.40 | [Catch the base error](#0-40-one-settings-error) |
| `SettingsValidationError` where you caught `pydantic.ValidationError` from `Fallback`, `Shield`, or `TTLCache` | 0.40 | [Catch the base error](#0-40-one-settings-error) |
| `SettingsValidationError` where you caught `ValueError` or `TypeError` from `cached()`, `TrustedProxies`, or `ExternalConfig` | 0.40 | [Catch the base error](#0-40-one-settings-error) |
| `SettingsValidationError` on a bad `Lock` name, adapter `table_name`, or Redis `prefix` | 0.40 | [Catch the base error](#0-40-one-settings-error) |
| `SettingsValidationError: environment= must be one of ...` on a `Grelmicro(...)` that used to build | 0.40 | [Name a real tier](#0-40-environment-validated) |
| `ValueError` where you caught `TypeError` from any `Match` argument error or a bad `when=` | 0.40 | [Catch `ValueError`](#0-40-match-value-error) |
| `ImportError: cannot import name 'RedisProviderConfigError'` or `'PostgresProviderConfigError'` | 0.40 | [Catch the base error](#0-40-provider-errors) |
| A dashboard or alert on a grelmicro metric label, such as `outcome` or `task_name`, shows no data | 0.41 | [Update the queries](#0-41-metric-names) |
| A dashboard on `grelmicro.bulkhead.rejections` or `grelmicro.rate_limiter.decisions` stopped receiving data | 0.41 | [Update the queries](#0-41-metric-names) |
| `grelmicro.retry.attempts` jumped after upgrading, with no new failures | 0.41 | [Update the queries](#0-41-metric-names) |
| `/livez`, `/readyz`, `/healthz` or `/metrics` is missing from the OpenAPI schema | 0.41 | [Pass `include_in_schema=True`](#0-41-health-openapi) |
| A JSON log field reads differently, such as a `UUID`, an `Enum` or non-ASCII text | 0.41 | [Pin the serializer](#0-41-json-serializer) |
| An idempotent request with `Authorization` or `Cookie` runs again instead of replaying | 0.41 | [Pass a key function](#0-41-idempotency-bypass) |
| A request retried across the upgrade ran twice | 0.41 | [Nothing to change](#0-41-idempotency-bypass) |
| Uvicorn's startup and error lines left stderr | 0.41 | [Turn the pass off](#0-41-uvicorn-stream) |
| A `@retry` or `@fallback` on a callable object never engaged, or `@measure` recorded almost no time for it | 0.41 | [Nothing to change](#0-41-async-callable-objects) |
| `TypeError: ... only decorates async functions` from `@timeout`, `@bulkhead` or `@shield` on a callable object | 0.41 | [Nothing to change](#0-41-async-callable-objects) |
| `TypeError: @cached(ttl=...) supports async functions only`, or `AttributeError: '...' object has no attribute '__qualname__'` from `@cached` | 0.41 | [Nothing to change](#0-41-async-callable-objects) |
| `EventLoopDeadlockError` from a `CircuitBreaker` on a callable object, which an `except Exception` did not catch | 0.41 | [Nothing to change](#0-41-async-callable-objects) |
| `TypeError: ... got an unexpected keyword argument 'lock'` or `'leader'` from `every` | 0.42 | [Pass `gate=`](#0-42-task-gate) |
| A cron task runs on every replica after upgrading | 0.42 | [Pass `gate="claim"`](#0-42-task-gate) |
| Rate limits and lockouts reset after upgrading | 0.42 | [Keep the overlap short](#0-42-rolling-deploy) |
| A caller gets twice its rate limit during a rolling deploy | 0.42 | [Keep the overlap short](#0-42-rolling-deploy) |
| Two leaders, or a task running twice, during a rolling deploy | 0.42 | [Stop every 0.41 worker first](#0-42-rolling-deploy) |
| `SettingsValidationError: lock= takes 'process', 'host', 'cluster' or None` | 0.42 | [Name the fold scope](#0-42-fold-scope) |
| `OutOfContextError` from a `@cached` function or `get_or_set` with `lock="cluster"` | 0.42 | [Register a lock backend](#0-42-fold-scope) |
| A `get_or_set` value computed once per replica after upgrading | 0.42 | [Pass `lock="cluster"`](#0-42-fold-scope) |
| `TypeError: ... got an unexpected keyword argument 'wait_timeout'` | 0.42 | [Pass `max_wait=`](#0-42-max-wait) |
| `ValidationError` from `BulkheadConfig(max_wait=None)`, or `SettingsValidationError` on `GREL_BULKHEAD_{NAME}_MAX_WAIT` set to `none` | 0.42 | [Pass `0`](#0-42-max-wait) |
| `BackendScopeError: ... is bound to InProcessLock` on `Idempotency` or `IdempotentRequests` | 0.42 | [Register a lock backend](#0-42-idempotency-lock) |
| `CachedResponses` misses run once per replica after upgrading | 0.42 | [Pass `lock="cluster"`](#0-42-idempotency-lock) |
| `ImportError: cannot import name 'metrics_router' from 'grelmicro.metrics'` | 0.42 | [Import from `grelmicro.integrations.fastapi`](#0-42-metrics-router-moved) |
| `ModuleNotFoundError: No module named 'grelmicro.metrics.fastapi'` | 0.42 | [Import from `grelmicro.integrations.fastapi`](#0-42-metrics-router-moved) |
| `ImportError: cannot import name 'CacheError' from 'grelmicro.cache'` | 0.42 | [Delete the `except CacheError:` block](#0-42-cache-error) |
| `SettingsValidationError: Could not validate settings: min_hold_duration must be greater than or equal to interval` | 0.42 | [Hold the claim for the interval](#0-42-task-gate) |
| `SettingsValidationError` or `ValueError`: `... must be an int of whole seconds or a timedelta, got float` | 0.42 | [Pass whole seconds or a `timedelta`](#0-42-durations) |
| `TypeError: TaskRouter.every() got an unexpected keyword argument 'seconds'` | 0.42 | [Pass `interval=`](#0-42-durations) |
| `TypeError: ... got an unexpected keyword argument 'misfire_grace_seconds'` | 0.42 | [Pass `misfire_grace=`](#0-42-durations) |
| `TypeError: ... got an unexpected keyword argument 'ignore_exceptions'` from a `CircuitBreaker` | 0.42 | [Pass `when=`](#0-42-when) |
| `TypeError: ... got an unexpected keyword argument 'timeout_errors'` from a `Shield` | 0.42 | [Pass `when=`](#0-42-when) |
| `SettingsValidationError: ... when: Field required` from a `Shield` | 0.42 | [Pass `when=`](#0-42-when) |
| `TypeError: '_ShieldDecorator' object is not callable` from a bare `@shield` | 0.42 | [Pass a preset and `when=`](#0-42-when) |
| `AttributeError: 'TaskLock' object has no attribute 'refresh'` | 0.42 | [Follow the `extend()` rename](#0-42-lock-extend) |
| `LockExtendError` where you caught `LockAcquireError` or `LockReleaseError` from extending a lease | 0.42 | [Catch `LockExtendError`](#0-42-lock-extend) |
| `LockNotOwnedError` passes an `except LockReleaseError` or `except LockBackendError` | 0.42 | [Catch `LockNotOwnedError`](#0-42-lock-extend) |
| A dashboard or alert on `grelmicro.lock.renewals` stopped receiving data | 0.42 | [Follow the `extend()` rename](#0-42-lock-extend) |
| `TypeError: key must be a function, use key_template= for a template` from `@cached` or `@limiter` | 0.42 | [Pass `key_template=`](#0-42-key-function) |
| `TypeError: ... got an unexpected keyword argument 'key_maker'` | 0.42 | [Pass `key=`](#0-42-key-function) |
| `ImportError: cannot import name 'IdempotencyKeyMakerError'` | 0.42 | [Catch `IdempotencyKeyFunctionError`](#0-42-key-function) |
| `SettingsValidationError` naming `GREL_SHIELD_{NAME}_PROFILE` or `GREL_SHIELD_PROFILE`: `is no longer read` | 0.42 | [Choose the preset in code](#0-42-shield-profile-env) |
| `SettingsValidationError: TaskLock has no name` | 0.42 | [Update the lock name](#0-42-lock-names) |
| `SettingsValidationError: Invalid lock name ...` from a `TaskLock`, a `LeaderElection` or a gated task | 0.42 | [Update the lock name](#0-42-lock-names) |
| `SettingsValidationError: Invalid task name ... The prefix 'task-' is reserved` | 0.42 | [Update the lock name](#0-42-lock-names) |
| A dashboard on `grelmicro.lock.name` lost a task defined in a script run directly | 0.42 | [Update the lock name](#0-42-lock-names) |
| `AttributeError: 'RedisProvider' object has no attribute 'lock'`, or `'cache'`, `'leaderelection'` and the other pattern names | 0.42 | [Call `lock_backend()`](#0-42-backend-names) |
| `AttributeError: 'Coordination' object has no attribute 'rwlock_backend'` or `'election_backend'` | 0.42 | [Read `readwritelock_backend`](#0-42-backend-names) |
| `TypeError: Coordination.__init__() got an unexpected keyword argument 'rwlock'` or `'election'` | 0.42 | [Pass `readwritelock=` or `leaderelection=`](#0-42-backend-names) |
| `TypeError: Rename MyProvider.lock() to lock_backend()` | 0.42 | [Rename it `lock_backend()`](#0-42-backend-names) |
| `ImportError: cannot import name 'document_idempotency'`, or `'document_conditional_requests'` and `'document_rate_limited_requests'` | 0.42 | [Register the component](#0-42-document-functions) |
| A URL no route answers is no longer served from the cache or replayed, on an app without `AuthenticatedRequests` | 0.42 | [Declare the route](#0-42-answered-at-route) |
| `404` or `405` where a write without `If-Match` got `428`, on an app without `AuthenticatedRequests` | 0.42 | [Nothing to change](#0-42-answered-at-route) |
| `404` or `405` where a request without `Idempotency-Key` got `400` from `require_key=True`, on an app without `AuthenticatedRequests` | 0.42 | [Nothing to change](#0-42-answered-at-route) |
| A path an `include=` pattern names under middleware on a mount or a mounted app is no longer cached | 0.42 | [Declare the route](#0-42-answered-at-route) |
| A route declaring `CachedResponse()` is no longer cached by a `CachedResponsesMiddleware` added by hand | 0.42 | [Register the component](#0-42-hand-added) |
| A middleware added by hand answers before a route's own checks, such as an authentication dependency | 0.42 | [Register the component](#0-42-hand-added) |
| `TypeError: ... got an unexpected keyword argument 'policies'` from `CachedResponsesMiddleware` | 0.42 | [Drop it](#0-42-hand-added) |
| `GREL_CIRCUITBREAKER_{NAME}_IGNORE_EXCEPTIONS` or `GREL_SHIELD_{NAME}_TIMEOUT_ERRORS` no longer applies, with no error | 0.42.0, 0.42.1 | [Rename the variable to `_WHEN`](#0-42-when) |
| `SettingsValidationError: ... IGNORE_EXCEPTIONS: is no longer read` or `... TIMEOUT_ERRORS: is no longer read` | 0.42.2 | [Rename the variable to `_WHEN`](#0-42-when) |
| `GREL_IDEMPOTENT_REQUESTS_WAIT_TIMEOUT` no longer applies, with no error | 0.42.0, 0.42.1 | [Rename the variable to `_MAX_WAIT`](#0-42-max-wait) |
| `SettingsValidationError: ... WAIT_TIMEOUT: is no longer read` | 0.42.2 | [Rename the variable to `_MAX_WAIT`](#0-42-max-wait) |
| A dashboard on `http.server.duration` stopped receiving data on FastAPI | 0.42 | [Read `http.server.request.duration`, in seconds](changelog.md#0420-2026-10-19) |
| `ImportError: cannot import name 'MetricsExporterType'`, or another mode enum such as `'LogLevelType'` | 0.44 | [Pass the string](#0-44-mode-strings) |
| `AttributeError: 'str' object has no attribute 'value'` on a mode field such as `config.exporter`, or `'_UppercaseFormat' object has no attribute 'value'` on `LogConfig.format` | 0.44 | [Compare with the string](#0-44-mode-strings) |
| `TypeError: HealthChecks.__init__() got an unexpected keyword argument 'auto_health'` | 0.44 | [Pass `provider_checks=`](#0-44-provider-checks) |
| `/healthz` lists `provider:` checks after upgrading | 0.44 | [Pick a mode](#0-44-provider-checks) |
| `BackendScopeWarning: Fold(...) is bound to InProcessLock` or `rides Coordination('default')` on startup | 0.44 | [Register a `Coordination`](#0-44-cached-lock-scope) |
| A `GREL_*` variable applies after upgrading, where it used to warn and be ignored | 0.44 | [Set `GREL_ENV_LOAD=0`](#0-44-env-load-default) |
| `SettingsValidationError` when a component is built, from a `GREL_*` variable with an invalid value such as `GREL_OPS_PORT=abc` | 0.44 | [Fix the variable or set `GREL_ENV_LOAD=0`](#0-44-env-load-default) |
| `config.format == "JSON"` is false after upgrading, with no error | 0.45 | [Compare with the lowercase name](#0-45-log-format-lowercase) |
| A type checker refuses `"JSON"` as a `LogFormat` | 0.45 | [Spell the format in lowercase](#0-45-log-format-lowercase) |
| `grelmicro check` fails on `gate-backend` in `staging` or `production`, or `micro.describe().ok` is `False` there | 0.45 | [Give each gated task a backend](#0-45-gate-backend) |
| `SettingsValidationError: provider_checks= must be one of off, report, require` | 0.45 | [Pass `"off"` or omit the argument](#0-45-provider-checks-none) |
| A warning filter on `EnvLoadDefaultWarning` matches nothing | 0.45 | [Filter on `EnvLoadOffWarning`](#0-45-env-load-default-warning) |
| `AttributeError: module 'grelmicro.integrations.fastapi' has no attribute 'RateLimiter'`, or the same for another name from `grelmicro.integrations.starlette` or `grelmicro.integrations.litestar` | 0.45 | [Import it from its home](#0-45-moved-names) |
| `ImportError: cannot import name 'AdmissionError' from 'grelmicro.security.bans'`, or `'GrelmicroError' from 'grelmicro.security.jwt'` | 0.45 | [Import it from `grelmicro.errors`](#0-45-moved-names) |
| An `ExceptionGroup` escapes `async with Tasks(...)` where `CancelledError` did, when a task fails at start or at stop | 0.45 | [Catch the task's own error](#0-45-task-errors) |
| `SettingsValidationError: a Sentinel URL takes no ... query`, or `the master service name in a Sentinel URL cannot hold ...` | 0.45.9 | [Fix the Sentinel URL](#0-45-9-sentinel-url) |
| `SettingsValidationError` where you caught `pydantic.ValidationError` from a provider | 0.45.9 | [Catch the base error](#0-45-9-provider-errors) |
| `safe_url` or a log line shows less of a URL than before | 0.45.9 | [Nothing to change](#0-45-9-safe-url) |
| The installer finds no version of `anyio`, `pyyaml` or an OpenTelemetry package that fits | 0.45.9 | [Raise the pin](#0-45-9-minimum-versions) |
| `Grelmicro047Warning: ... on the job table '...' with no column 'end_order'` on startup or on the first job call, `with no sequence` or `with no USAGE on sequence` | 0.46 | [Add the column](#0-46-job-end-order) |
| `Grelmicro047Warning: A ... in a JSON log record is written ...` | 0.46 | [Keep or take the pydantic_core form](#0-46-log-json-values) |
| `SettingsValidationError: ... requires='...'` names no scope | 0.46 | [Name a scope](#0-46-unknown-requires) |
| `SettingsValidationError: ... is longer than the ... characters it takes` from a Postgres adapter | 0.46 | [Pass a shorter name](#0-46-long-table-name) |
| `SettingsValidationError: ... defaults to grelmicro_locks from 0.46.0, but only locks exists`, or the same for `schedules` or `rwlocks` | 0.46 | [Pick the table names](#0-46-table-prefix) |
| `SplitTablesWarning: ... opens grelmicro_locks, its default from 0.46.0, while locks still exists` | 0.46 | [Pick the table names](#0-46-table-prefix) |
| An outbox handler for a parent model no longer receives the messages of a subclass, or of `Event[int]` | 0.46 | [Set the topic on the model](#0-46-outbox-subclass-topic) |
| `422` or `413` from an idempotent route that used to replay or run | 0.46 | [Choose the body check](#0-46-fingerprint-body) |
| A request retried across replicas on 0.45.3 and 0.46 ran twice | 0.46 | [Upgrade from 0.45.4 or later](#0-46-idempotency-records) |
| `Grelmicro047Warning` from `Retry`, `@retry`, `Fallback` or `@fallback` on a generator function, or from `CircuitBreaker` on a sync one | 0.46 | [Wrap the consumer](#0-46-generator-functions) |
| A `Grelmicro047Warning` on startup says a circuit breaker store raises `SettingsValidationError` without the `ho_round` column | 0.46 | [Add the column](#0-46-circuit-breaker-round) |
| `Grelmicro047Warning` that names a `datetime`, a `time`, a `None` key or a pydantic dataclass written as JSON | 0.46 | [Write plain JSON data](#0-46-json-writes) |
| `Grelmicro047Warning: A PostgresProvider with no command_timeout= stops waiting ...`, or the same for `socket_timeout=` on Redis or Valkey | 0.46 | [Set a timeout](#0-46-command-timeout) |

## 0.46

Do the upgrade in this order:

1.  Get to 0.45.9 first. Upgrade to 0.45.9 and deploy it to every replica.
    0.45.9 warns about every change that 0.46.0 makes, so you can find them
    while nothing breaks yet. Every replica must run 0.45.4 or later before
    any replica runs 0.46.0: [an idempotency record is written
    once](#0-46-idempotency-records).

2.  On 0.45.9, turn the 0.46 warnings into errors in your tests, with
    `filterwarnings = ["error::grelmicro.Grelmicro046Warning"]` in your
    pytest settings, and fix each failure. Also look at the startup logs of a
    running service: some warnings come from what the database holds, not
    from your code.

3.  Upgrade to 0.46.0. [The changes that raise](#0-46-raising) stop a
    component or the app at start, such as a store whose database holds only
    its old table: [pick the table names](#0-46-table-prefix) before the
    deploy.

    During a rolling deploy, replicas on 0.45.4 or later and on 0.46.0 can
    share the Redis rate limiter, the claims of cron tasks, the idempotency
    records, the Redis circuit breaker state and the outbox table. Some
    changes differ between the two versions while both run: a lock or
    schedule store [left at its default table name](#0-46-table-prefix), an
    outbox payload model [that takes its own
    topic](#0-46-outbox-subclass-topic), [a reused idempotency key with
    another body](#0-46-fingerprint-body) and [the order a job table keeps its
    ended jobs in](#0-46-job-end-order).

4.  Get ready for 0.47.0 now. Turn its warnings into errors in your tests:

    ```toml
    [tool.pytest.ini_options]
    filterwarnings = ["error::grelmicro.Grelmicro047Warning"]
    ```

    Each failure is a place that 0.47.0 changes. The filter does not catch
    [a log value pydantic_core writes differently](#0-46-log-json-values)
    or [a frozendict in a logfmt line](#0-46-logfmt-frozendict), which never
    raise, or what cannot warn at all: [a meter provider of your
    own](#0-46-meter-provider), [the outbox counters](#0-46-outbox-metrics)
    and [the keys of a named cache](#0-46-cache-names).

5.  Upgrade every replica to 0.46 before any replica runs 0.47.0. A 0.46
    replica deletes the keys 0.47.0 reads when it writes a named cache, and
    0.45.x never does. A replica left on 0.45.x while 0.47.0 runs then leaves
    0.47.0 reading values it replaced or deleted.

### Changes that do not raise {#0-46-silent}

- The Postgres and SQLite lock and schedule stores and the SQLite read-write lock store default to `grelmicro_locks`, `grelmicro_schedules` and `grelmicro_rwlocks`. On a database with neither table, they create the new one. With both tables there, they use the new one and warn with `SplitTablesWarning`. [Pick the table names](#0-46-table-prefix).
- An outbox payload model with no `__outbox_topic__` of its own takes its class name, not the topic of a parent. A parametrized generic model such as `Event[int]` takes `Event`. Its messages go to a new topic, and wait for a handler there. [Set the topic on the model](#0-46-outbox-subclass-topic).
- `IdempotentRequests` and `IdempotentRequestsMiddleware` answer `422` to a key reused with a different body, instead of the first response, and `413` to a body over `max_body_size`. [Choose the body check](#0-46-fingerprint-body).
- `Idempotency` stores one record per call. A replica still on 0.45.3 or earlier no longer replays what this version stored. [Upgrade from 0.45.4 or later](#0-46-idempotency-records).
- `Retry`, `@retry`, `Fallback` and `@fallback` on a generator function, and `CircuitBreaker` on a sync one, still wrap it and protect nothing, and now warn with `Grelmicro047Warning`. From 0.47.0 they raise `TypeError`. [Wrap the consumer](#0-46-generator-functions).
- A `LeaderElection(metadata=)` key that is not a Kubernetes annotation name still works on every backend but Kubernetes, and now warns with `Grelmicro047Warning`. From 0.47.0 it raises `SettingsValidationError`. [Rename the key](#0-46-metadata-keys).
- With a meter provider of your own installed before the app starts, `Metrics` still sets its own provider in its place while the app runs, and now warns with `Grelmicro047Warning`. From 0.47.0 it leaves yours in place. [Choose where metrics go](#0-46-meter-provider).
- A meter provider installed while the app runs is still dropped when the app stops, and now warns with `Grelmicro047Warning`. From 0.47.0 OpenTelemetry refuses it. [Install it before the app starts](#0-46-meter-provider).
- `micro.metrics.meter()` returns a grelmicro meter, not the SDK one, and two `create_counter("x")` calls on it return two objects. [Compare values, not objects](#0-46-metrics-meter).
- From 0.47.0, `metrics.get_meter_provider()` returns grelmicro's own provider, not an SDK `MeterProvider`. Nothing warns. [Read `micro.metrics.provider`](#0-46-meter-provider).
- From 0.47.0, OpenTelemetry refuses a meter provider installed between two runs of the app. Nothing warns. [Install it before the app starts](#0-46-meter-provider).
- A key in an `ExternalConfig` source that sets a field passed as a keyword argument still replaces it once the app opens, and now warns with `Grelmicro047Warning`. From 0.47.0 the keyword argument wins. [Keep one of the two](#0-46-keyword-over-file).
- A `GREL_FALLBACK_{NAME}_DEFAULT` key in an `ExternalConfig` source still applies as text, and now warns with `Grelmicro047Warning` when JSON reads it as another value. From 0.47.0 it is read as JSON. [Check the value](#0-46-mounted-json).
- A Postgres or SQLite job store adds an `end_order` column to its table on the first job call. Past a `max_kept_succeeded` or `max_kept_failed` cap, it keeps the jobs that ended last, as the memory and Redis stores do. With `auto_migrate=False`, a table without the column warns with `Grelmicro047Warning`. From 0.47.0 it raises `SettingsValidationError`. [Add the column](#0-46-job-end-order).
- A value in a JSON log record that pydantic_core writes differently, such as a `set`, `bytes` or a pydantic model, is still written as before, and now warns with `Grelmicro047Warning`. From 0.47.0 it takes the pydantic_core form. [Keep or take the pydantic_core form](#0-46-log-json-values).
- On Python 3.15, a `frozendict` value or error in a `logfmt` line is still written as its text, and now warns with `Grelmicro047Warning`. From 0.47.0 it is written in dot notation. [Log a dict](#0-46-logfmt-frozendict).
- `GREL_LOG_JSON_SERIALIZER=orjson` still writes the way `auto` does, and now warns with `OrjsonSerializerFutureWarning`, a `Grelmicro047Warning`. From 0.47.0 it raises `SettingsValidationError`. Remove the setting, or set `auto`.
- A key that the Postgres cache, rate limiter, circuit breaker or idempotency store keeps and that starts with the control characters U+001F U+001D is still stored as it is, and now warns with `Grelmicro047Warning`. From 0.47.0 it is stored under a form of its own. [Pick another key](#0-46-postgres-reserved-key).
- A Postgres rate limiter with `auto_migrate=False`, on a schema without the stored functions of this release, still calls the functions an earlier release installed, and now warns with `Grelmicro047Warning`. From 0.47.0 it raises. [Install the new functions](#0-46-postgres-functions).
- Two lock names that share one Kubernetes Lease still share it. An acquire under one name while the other holds the Lease now warns with `Grelmicro047Warning`. From 0.47.0 it raises `SettingsValidationError`. [Rename one of them](#0-46-shared-lease).
- `IdempotencyMiddleware` and `RateLimitMiddleware` still import, and now warn with `Grelmicro047Warning`. From 0.47.0 they raise `ImportError`. [Import the new names](#0-46-middleware-names).
- `TTLCache` with `maxsize` or `ttl` passed by position still works, and now warns with `Grelmicro047Warning`. From 0.47.0 it raises `TypeError`. [Pass them by keyword](#0-46-ttl-cache-keywords).
- `TTLCache.clear()` still removes every entry on its backend, and now warns with `Grelmicro047Warning` when that reaches more than the cache's own entries. From 0.47.0 a cache keeps its keys under its name and clears only its own entries, and caches with different names stop sharing entries, with no warning before. [Read what changes](#0-46-cache-names).
- A `LeaderElection` whose `worker` is set still holds its lease as that worker alone, and now warns with `Grelmicro047Warning`. From 0.47.0 it adds a suffix of its own process. [Leave the worker unset](#0-46-leader-worker).
- `JWTVerifier.jwks()` with no issuer still accepts any issuer, and now warns with `Grelmicro047Warning`. From 0.47.0 it raises `SettingsValidationError`. [Name the issuer](#0-46-jwks-issuer).
- A cron or interval task gated by a claim, and a job on a shared store, still take their name from their function without `name=`, and now warn with `Grelmicro047Warning`. From 0.47.0 they raise `SettingsValidationError`. [Name the task](#0-46-task-names).
- `Trace` and `Metrics` with `exporter="auto"` still export over HTTP when `OTEL_EXPORTER_OTLP_PROTOCOL` is `grpc`, and now warn with `Grelmicro047Warning`. From 0.47.0 they export over gRPC. [Name the exporter](#0-46-otlp-protocol).
- An `Outbox` still reads its table from `GREL_OUTBOX_TABLE`, and now warns with `Grelmicro047Warning`. From 0.47.0 it raises `SettingsValidationError`. [Name the table in code](#0-46-outbox-table).
- `Retry(name, backoff)` with `backoff` by position still works, and now warns with `Grelmicro047Warning`. From 0.47.0 it raises `TypeError`. [Pass `backoff=`](#0-46-retry-backoff).
- The `do_*` methods of `Lock`, `TaskLock` and the read-write lock modes still work, and now warn with `Grelmicro047Warning`. 0.47.0 removes them. [Use the public methods](#0-46-lock-do-methods).
- The outbox counters `grelmicro.outbox.published`, `delivered`, `retried` and `dead_lettered` still count, beside the new `grelmicro.outbox.publishes` and `grelmicro.outbox.deliveries`. 0.47.0 removes the old four, with no warning, since a metric cannot warn. [Move your dashboards](#0-46-outbox-metrics).
- A Postgres or SQLite circuit breaker adds a `ho_round` column to its table on start. With `auto_migrate=False`, a table without it warns with `Grelmicro047Warning`, and from 0.47.0 the store raises `SettingsValidationError` at start. [Add the column](#0-46-circuit-breaker-round).
- A `Shield` with a cache on a method that takes `self`, with no `cache_key=` or `key_template=`, still keys its copy as before, and now warns with `Grelmicro047Warning`. From 0.47.0 it raises `TypeError`. [Pass a key template](#0-46-shield-method-key).
- grelmicro writes JSON with `pydantic_core`: cached values, outbox payloads, job data, config values, health and error bodies. Cached values, health and error bodies hold text outside ASCII as UTF-8, not escaped. What a database or a config value stores stays in ASCII, as before. Every value an earlier release wrote reads back as before. The written text can differ where it reads back the same. A small float such as `1e-05` is written as `0.00001`, a DEL character is written as is, not escaped, and job arguments and results are written without spaces. An int with more than 4300 digits, which raised before, is now written.
- A UTC `datetime` or `time`, a UTC offset with seconds, a `None` dict key and a pydantic dataclass are still written as before, and now warn with `Grelmicro047Warning`. From 0.47.0 they are written as `pydantic_core` writes them. [Write plain JSON data](#0-46-json-writes).
- On Redis, a `ReadWriteLock` or gated cron task name that takes the key of another lock still works as before, and now warns with `Grelmicro047Warning` the first time it is used. From 0.47.0 the lock's acquire raises `LockAcquireError`, and the cron task records each fire as `coordination_error` and runs nothing. [Rename the lock or task](#0-46-colliding-names).
- A `RateLimiter` name that holds `:` still works, and now warns with `Grelmicro047Warning`. From 0.47.0 it raises `SettingsValidationError`. [Rename it](#0-46-rate-limiter-names).
- A `PostgresProvider` with no `command_timeout` still waits with no limit, and now warns with `Grelmicro047Warning`. So does a Redis or Valkey provider with no `socket_timeout` on a client library that sets none. From 0.47.0 they stop waiting after 30 and 5 seconds. [Set a timeout](#0-46-command-timeout).
- Request spans, `UvicornAccessFormatter` and uvicorn's WebSocket handshake lines record every query value as masked, on FastAPI too. [Read the name, not the value](#0-46-request-queries).
- `describe()` and `grelmicro check` show `***` for a value a custom type or serializer writes differently, and for a key no field declares. [Check what describe shows](#0-46-describe-values).
- A top-level log field whose name names a credential, such as `password`, `key` or `idempotency_key`, is written as `***`. Nothing warns. [Check your log searches](#0-46-log-credential-fields).

- FastAPI's `RateLimited(...)` without `trusted=` and without a `key=` of your own still works, and now warns with `Grelmicro047Warning`. From 0.47.0 it raises `TypeError`. [Pass `trusted=`](#0-46-route-rate-limit-trusted).

### Changes that raise {#0-46-raising}

- A `requires=` value that names no scope, such as `requires="clustr"` or `requires=""`, raises `SettingsValidationError`. [Name a scope](#0-46-unknown-requires).
- A Postgres table name too long for the names an adapter builds from it raises `SettingsValidationError`. [Pass a shorter name](#0-46-long-table-name).
- A lock, schedule or read-write lock store left at its default table name refuses to open with `SettingsValidationError` when its database holds only the old table, such as `locks`. [Pick the table names](#0-46-table-prefix).
- `@idempotent` or `@idem` on a `classmethod`, `staticmethod` or `property` object raises `TypeError` when decorating. Every call already failed. Put `@classmethod` above `@idempotent`.
- A `@cached` or `RateLimiter` template that converts a field with anything but `!r`, `!s` or `!a`, such as `{user_id!z}`, raises `ValueError` when decorating. Every call already failed.
- Importing the FastAPI integration on FastAPI older than 0.142.3 raises `DependencyVersionError`. Upgrade FastAPI.

### A `requires=` that names no scope raises {#0-46-unknown-requires}

`requires=` takes `"process"`, `"host"` or `"cluster"`, in any case. Any
other value raises `SettingsValidationError` at the line that built the
component, and the error names the value. 0.45 warned with
`Grelmicro046Warning` and passed over it. An empty value raises too, where
0.45 read it as the default.

```python
from grelmicro.coordination import Coordination

# Before: warned in 0.45, raises now
Coordination(redis, requires="clustr")

# After
Coordination(redis, requires="cluster")
```

### A Postgres table name too long for the names built from it raises {#0-46-long-table-name}

A Postgres adapter builds names from its table name, such as its indexes
and functions, and Postgres cuts each one at 63 bytes. A table name that
cuts one now raises `SettingsValidationError` where the adapter is built,
and the error names the longest table name it takes. The limits are in
[the 0.45 note](#0-45-long-table-name).

```python
from grelmicro.cache.postgres import PostgresCacheAdapter

# Before: warned in 0.45, raises now
PostgresCacheAdapter(table_name="orders_service_cache_entries_for_the_eu_region_v2")

# After
PostgresCacheAdapter(table_name="orders_cache_eu_v2")
```

A table already created under a long name keeps its data. Rename it in your
own migration, and drop the functions left under the old name.

### Default table names take the `grelmicro_` prefix {#0-46-table-prefix}

| Store | Default before 0.46.0 | Default now |
| --- | --- | --- |
| `PostgresLockAdapter`, `SQLiteLockAdapter` | `locks` | `grelmicro_locks` |
| `SQLiteReadWriteLockAdapter` | `rwlocks` | `grelmicro_rwlocks` |
| `PostgresScheduleAdapter`, `SQLiteScheduleAdapter` | `schedules` | `grelmicro_schedules` |

The SQLite read-write lock keeps its holders in `grelmicro_rwlocks_holders`.

A store left at its default checks the database when it opens:

- Only the old table exists: it refuses to open with
  `SettingsValidationError`. The message says to set `table_names="legacy"`
  or to rename the table.
- Both tables exist: it uses the new one and warns with
  `SplitTablesWarning`, naming the old one.
- Only the new table exists, or neither does: it uses the new one.

A provider with `table_names=` already set changes nothing. `"legacy"`
keeps the old names, and `"prefixed"` the new ones, with no check.

```python
from grelmicro import Grelmicro
from grelmicro.providers.postgres import PostgresProvider

# Before: refuses to open while only the old tables exist
micro = Grelmicro(uses=[PostgresProvider(url)])

# After: keeps the old tables
micro = Grelmicro(uses=[PostgresProvider(url, table_names="legacy")])
```

To move to the new names with your data, rename the tables in your own
migration, then leave `table_names` unset or set it to `"prefixed"`. On
SQLite, rename `rwlocks_holders` too.

During a rolling deploy, a replica still on 0.45 with no `table_names`
uses the old tables while the new replicas refuse to start. Set
`table_names="legacy"` on 0.45 before you upgrade, or rename the tables
once no 0.45 replica runs.

### An outbox payload model takes its own topic {#0-46-outbox-subclass-topic}

A payload model takes the `__outbox_topic__` set on itself, otherwise its
class name. A subclass no longer takes the topic of its parent or of a
mixin. A parametrized generic model such as `Event[int]` reads `Event`,
so with no topic on `Event` it takes `Event`, shared by every
parametrization.

```python
from pydantic import BaseModel


class OrderPlaced(BaseModel):
    __outbox_topic__ = "billing.order_placed"

    order_id: int


# Before: took "billing.order_placed" in 0.45, takes "OrderPlacedV2" now
class OrderPlacedV2(OrderPlaced):
    coupon: str


# After: keeps the parent's topic
class OrderPlacedV2(OrderPlaced):
    __outbox_topic__ = "billing.order_placed"

    coupon: str
```

For a parametrized generic model, publish a subclass that sets the topic
to keep one topic for each parametrization:

```python
from pydantic import BaseModel


class Event[T](BaseModel):
    value: T


# Before: Event[int] took "Event[int]" in 0.45, takes "Event" now
# After: keeps "Event[int]"
class IntEvent(Event[int]):
    __outbox_topic__ = "Event[int]"
```

Messages stored before the upgrade keep their topic, so they still reach
the handler of that topic. A message published under a new topic stays
pending until a handler for it runs, so deploy the handler first.

### A reused key with a different body is refused {#0-46-fingerprint-body}

`fingerprint_body` defaults to `True`. A key reused with a different body
gets `422`, as the
[Idempotency-Key header draft](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/)
asks, and a covered request with a body over `max_body_size` gets `413`.
A response stored before the upgrade carries no hash, so a reused key
replays it until it expires.

```python
from grelmicro import Grelmicro
from grelmicro.http import IdempotentRequests

# Before: replayed the first response to any body in 0.45
micro = Grelmicro(uses=[IdempotentRequests()])

# After: keeps the replay
micro = Grelmicro(uses=[IdempotentRequests(fingerprint_body=False)])
```

`IdempotentRequestsConfig(fingerprint_body=False)` and
`GREL_IDEMPOTENT_REQUESTS_FINGERPRINT_BODY=false` keep it too. To keep large
bodies running, raise `max_body_size`, or leave the route out with
`exclude=`.

### An idempotency record is written once {#0-46-idempotency-records}

Since 0.45.4, `Idempotency` stores a response and its fingerprint as one
record, and also wrote the two entries 0.45.3 reads. It now writes the
record alone, so the stored size per key halves. Entries stored by 0.45.3
are still read until they expire. Nothing changes in your code.

A replica still on 0.45.3 or earlier does not replay a response stored by
0.46, and runs the work again. Upgrade every replica to 0.45.4 or later
first, then to 0.46.

### A generator function warns in `Retry`, `Fallback` and `CircuitBreaker` {#0-46-generator-functions}

A generator function runs its body while it is iterated, not when it is
called. A pattern around the call wraps building the generator. An error
raised in the body escapes `Retry` with no retry and `Fallback` with no
fallback value, and `CircuitBreaker` counts a stream that fails as a
success. `Bulkhead`, `Timeout`, `RateLimiter`, `Shield` and
`Stack` already refuse one, and `CircuitBreaker` an async one.

`Retry`, `@retry`, `Fallback` and `@fallback` on a generator function, sync
or async, and `CircuitBreaker` on a sync one, now warn with
`Grelmicro047Warning` at the decorator. From 0.47.0 they raise `TypeError`.
Wrap the function that consumes the generator, or the call inside its body.

```python
from grelmicro.resilience import retry


# Before: warns, protects nothing, and raises TypeError from 0.47.0
@retry(when=ConnectionError)
async def rows():
    async for row in fetch_rows():
        yield row


# After: the retry wraps the work that can fail
@retry(when=ConnectionError)
async def load_rows() -> list[dict]:
    return [row async for row in fetch_rows()]
```

### A leader election metadata key outside the annotation rule warns {#0-46-metadata-keys}

The Kubernetes backend stores each metadata key as the `grelmicro.io/<key>`
annotation of its Lease. A key that is not an annotation name, such as
`pod name`, `deployment/region`, an empty key or one over 63 characters, fails
every acquire there, so the worker never leads. The other backends store it.

Such a key now warns with `Grelmicro047Warning` at the line that built the
election, on every backend, and the warning names the key. From 0.47.0 the same
line raises `SettingsValidationError`. A key takes 1 to 63 characters: letters,
digits, `-`, `_` and `.`, starting and ending with a letter or a digit.

```python
from grelmicro.coordination import LeaderElection

# Before: warns, and never leads on Kubernetes
LeaderElection("worker", metadata={"pod name": "web-1"})

# After: checked, and the same in 0.47.0
LeaderElection("worker", metadata={"pod_name": "web-1"})
```

### A meter provider of your own stays in place in 0.47.0 {#0-46-meter-provider}

Until 0.47.0, `Metrics` sets its own meter provider as the OpenTelemetry
global while the app runs, in place of any provider you installed, and puts
yours back when the app stops. From 0.47.0 it leaves a provider you installed
before the start in place, as OpenTelemetry expects. Meters that other
libraries take then record on your provider, and grelmicro's own metrics on
`Metrics`.

When it starts over a provider of yours, such as one that
`opentelemetry-instrument` or `OTEL_PYTHON_METER_PROVIDER` installed,
`Metrics` warns with `Grelmicro047Warning` once per process.

- To keep every metric on `Metrics`, install no meter provider of your own.
- To send the metrics of other libraries to your provider, keep it. The
  switch in 0.47.0 does that.

A provider installed while the app runs is dropped when the app stops, and
`Metrics` warns with `Grelmicro047Warning` then. From 0.47.0, OpenTelemetry
refuses it, and also one installed between two runs. Install it before the
app starts.

```python title="fragment"
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider

# Before: warns, dropped when the app stops, refused from 0.47.0
async with micro:
    metrics.set_meter_provider(MeterProvider())

# After: installed before the start, and kept in place from 0.47.0
metrics.set_meter_provider(MeterProvider())
async with micro:
    ...
```

From 0.47.0, `metrics.get_meter_provider()` returns grelmicro's own provider
while you installed none, not an SDK `MeterProvider`. Code that needs the SDK
provider reads `micro.metrics.provider`, now and after the switch.

### `micro.metrics.meter()` returns a grelmicro meter {#0-46-metrics-meter}

`micro.metrics.meter()` returns a grelmicro meter, not the SDK meter, so its
counters, histograms and gauges record in every later run of the same app,
and only in that app while another one runs beside it.
`micro.metrics.counter("x")` still returns the same instrument for each call
within one run. Two `create_counter("x")` calls on the meter return two
objects that record on the same counter, so compare their values, not the
objects. A bound method saved from an instrument, such as
`add = counter.add`, stays with the run it was saved in.

### A keyword argument wins over a file key in 0.47.0 {#0-46-keyword-over-file}

The [configuration page](config.md#how-a-value-is-resolved) puts a keyword
argument before a file read through `ExternalConfig`. Until 0.46, a key in the
file replaced the keyword argument when the app opened, with no warning.

Such a key now warns with `Grelmicro047Warning` once per component and field,
at the line that built the component. The warning names the field, the key and
the component. The file value still applies. A key that holds the same
value as the keyword argument warns nothing. From 0.47.0 the keyword argument
wins and the key is ignored for that field.

```python
from grelmicro import ExternalConfig, Grelmicro
from grelmicro.coordination import Lock

# Before: app.env holds GREL_LOCK_CART_LEASE_DURATION=30.
# Warns, and the lease is 30 seconds once the app opens.
# From 0.47.0 the lease stays 60 seconds.
lock = Lock("cart", lease_duration=60)

# After: the file sets the lease, the same in 0.47.0
lock = Lock("cart")

micro = Grelmicro(uses=[ExternalConfig("app.env")])
```

To keep the value in code, remove the key from the file instead.

A value counts as passed in code when the call writes it, by keyword or by position, or when the factory called names it, as `Retry.constant` names its backoff. A value a factory fills in for an argument you left out, such as the `attempts` of `Retry.exponential`, does not count.

Under a filter that turns `Grelmicro047Warning` into an error, the app fails
to open once every component has the file values. A reload in the background
logs the error and keeps polling.

### A mounted fallback default is read as JSON in 0.47.0 {#0-46-mounted-json}

The `GREL_FALLBACK_{NAME}_DEFAULT` variable is read as JSON. The same key in a
file read through `ExternalConfig` applies as the text it holds, so `false`
gives the text `"false"` from a file and the bool `False` from the
environment.

Such a key now warns with `Grelmicro047Warning` once, when JSON reads it as
another value. The text still applies. Text that is not JSON, such as
`sold out`, reads the same both ways and warns nothing. From 0.47.0 the key is
read as JSON, as the variable is.

```text
# app.env, read through ExternalConfig
GREL_FALLBACK_PRICES_DEFAULT=[]
```

Until 0.47.0 this key warns, and the default is the text `[]` once the app
opens. From 0.47.0 the default is an empty list. A key meant as text is written
as a JSON string from 0.47.0:

```text
# app.env, read through ExternalConfig: the default stays the text []
GREL_FALLBACK_PRICES_DEFAULT='"[]"'
```

A `.env` file strips one pair of quotes around a value, so the JSON quotes go
inside single quotes.

### Job tables take an `end_order` column {#0-46-job-end-order}

A Postgres or SQLite job store records the order jobs end in, and its
`max_kept_*` caps keep the jobs that ended last. With `auto_migrate` on, the
default, the store adds the column on its first job call. The column is
nullable with no default, so adding it rewrites no row and the table lock
stays short. On Postgres, the store also creates the sequence that numbers
the ends. On SQLite, it also creates the partial index
`<table>_end_order_idx`, which holds only the jobs ended since the upgrade.
Nothing else changes.

On Postgres, a table that already has the column, its sequence and every
index takes no table lock. Otherwise the migration waits at most 100
milliseconds for the table lock. While it waits, other reads and writes of
the table wait behind it, so they can be held up for that long. When the
lock is not granted, or a statement runs past the server's
`statement_timeout` or the provider's `command_timeout`, it tries twice more
after a short pause. After three tries, the store logs a warning and tries
again on a later job call. The wait starts at 5 seconds and doubles each
time, up to 10 minutes. Until then the store numbers its ends when another
replica already added the column. Otherwise it keeps the jobs with the
latest end time, as 0.45 did. No job call fails. A missing index is built
under a lock that holds up writes until the build ends.

On Postgres, the sequence has the same owner as the table. The role the
app connects as needs `USAGE` on that sequence, and `SELECT` and `UPDATE` on
the `end_order` column. The owner of the table and the members of that role
have them. Without it, the first job call warns with
`Grelmicro047Warning`, and the store keeps the jobs with the latest end
time, as 0.45 did. The warning gives the `GRANT` to run.

When the migration fails for another reason, for example a role that may not
change the table, the store logs the error and warns with
`Grelmicro047Warning`, with the SQL to run. It keeps the jobs with the
latest end time, as 0.45 did, and tries again on its next start. When the
migration stops for any other error, for example a connection that drops, the
store logs it the same way and tries again on a later job call, after a wait
that starts at 5 seconds and doubles up to 10 minutes. No job call fails.
When only an index fails, the store keeps the jobs that ended last
and logs the SQL that builds the index. When the store cannot even read the
table's schema, for example a role that may not read the catalog, it logs
the error and the SQL, keeps the jobs with the latest end time and tries
again later. That SQL names the table alone and first moves to the table's
schema, so run it on a connection that finds the table. With
`auto_migrate=False`, a read that fails is logged the same way, and the
store keeps the jobs with the latest end time. A job call reads the schema
again after about 5 seconds, then after a wait that doubles up to about 10
minutes, until a read succeeds. The store then takes the order the table
allows. On SQLite,
the migration runs in a transaction of its own, before the job call's. One
that fails on an existing table, for example under an authorizer that denies
`ALTER TABLE`, is rolled back. The store logs the error with the SQL to run,
warns with `Grelmicro047Warning` and keeps the jobs with the latest end
time. No job call fails. The logged SQL can run more than once. On SQLite it
adds the column only when the table lacks it.

With `auto_migrate=False`, a store on a table without the column warns once
with `Grelmicro047Warning` when it opens. A store entered before its
provider warns at its first job call instead. The warning reports the line
that built the store. Under a filter that turns it into an error, the open
fails, or that first job call does and the next ones run. The store then runs as before: its caps keep the jobs with
the latest end time, as 0.45 did. From 0.47.0 the store raises
`SettingsValidationError` on such a table. On Postgres the store also needs
the sequence, `USAGE` on it and `SELECT` and `UPDATE` on the column for
the role the app connects as. A store
without either warns the same way.

The warning holds the SQL for your table and the role the app connects as. Run it as one transaction, as written, so a replica never ends a job before the sequence is moved past the stored ends.
The SQL names the table in its schema, so the sequence goes where the table
is. For the default table in the `public` schema on Postgres, with
`app_role` for that role:

```sql
BEGIN;
ALTER TABLE public.grelmicro_jobs ADD COLUMN IF NOT EXISTS end_order BIGINT;
CREATE SEQUENCE IF NOT EXISTS public.grelmicro_jobs__end_order_seq;
DO $m$ BEGIN EXECUTE format('ALTER SEQUENCE %s OWNER TO %I',
    'public.grelmicro_jobs__end_order_seq', (SELECT pg_get_userbyid(relowner)
    FROM pg_class WHERE oid = 'public.grelmicro_jobs'::regclass)); END $m$;
ALTER SEQUENCE public.grelmicro_jobs__end_order_seq
    OWNED BY public.grelmicro_jobs.end_order;
SELECT setval('public.grelmicro_jobs__end_order_seq', max(end_order))
    FROM public.grelmicro_jobs HAVING max(end_order) >=
    (SELECT last_value FROM public.grelmicro_jobs__end_order_seq);
GRANT SELECT (end_order), UPDATE (end_order) ON public.grelmicro_jobs
    TO app_role;
GRANT USAGE ON SEQUENCE public.grelmicro_jobs__end_order_seq TO app_role;
COMMIT;
```

On SQLite:

```sql
ALTER TABLE grelmicro_jobs ADD COLUMN end_order INTEGER;
CREATE INDEX IF NOT EXISTS grelmicro_jobs_end_order_idx
    ON grelmicro_jobs (end_order) WHERE end_order IS NOT NULL;
```

No other index changes. A cap reads the ended jobs of one name and kind from
the index the table already has, and sorts those few by end order.

A store that runs without the column takes it up on its next start.

A job that ended before the upgrade, or on a replica still on 0.45 during a
rolling deploy, has no `end_order`. A cap counts it as older than every job
with one, and orders such jobs by their end time, as 0.45 did. So during a
rolling deploy, a cap may forget a job a 0.45 replica ended before an older
job a 0.46 replica ended. Move every
replica to 0.46, with the column, before any moves to 0.47.0.

### A log value pydantic_core writes differently takes its form in 0.47.0 {#0-46-log-json-values}

JSON log lines are written with pydantic_core, the serializer pydantic
uses. With `GREL_LOG_JSON_SERIALIZER` left at `auto`, every line is the one
0.45.7 wrote. A value pydantic_core writes differently keeps that form and
warns with `Grelmicro047Warning` once per kind of value. The warning names
the kind, such as `set`, and how pydantic_core writes it. From 0.47.0 the
value takes that form.

A log call must never lose its line, so the error filter
`error::grelmicro.Grelmicro047Warning` does not catch this warning: the line
is written as before and the warning is dropped. With the default filter, it
prints once per kind of value. To see it in a test run that uses the error
filter, run once with `-W default::grelmicro.Grelmicro047Warning`, or wrap the
first log call of that kind in `pytest.warns(Grelmicro047Warning)`.

| Value in `extra={...}` | Until 0.47.0 | From 0.47.0 |
|---|---|---|
| `{1, 2}` or a `frozenset` | `"{1, 2}"` | `[1,2]` |
| `deque([1, 2])`, with pydantic 2.14 or later | `"deque([1, 2])"` | `[1,2]` |
| `b"abc"` or a `bytearray` | `"b'abc'"` | `"abc"` |
| a pydantic model | its `repr` | its fields, with a `SecretStr` masked |
| a `None` dict key | `"null"` | `"None"` |
| a `Decimal`, a `Path`, a `timedelta` or an IP address | its `repr` | its text, such as `"1.5"` or `"PT1S"` |
| a `SecretStr`, a `SecretBytes`, a pydantic URL such as `AnyUrl`, or a `complex` | its `repr` | its text, such as `"**********"`, `"https://a.example/x"` or `"1+2j"` |
| any other type `pydantic_core` writes natively | its `repr` | as `pydantic_core` writes it |

A parser that reads the JSON fields reads the new forms as values. A
parser or an alert that matches the exact text of such a field, in Loki,
Elastic or Datadog for example, needs the new text.

- To take the new form now, log the value in it, such as `sorted(tags)`
  for a set or `model.model_dump(mode="json")` for a model.
- To keep the standard library's text after 0.47.0, set
  `GREL_LOG_JSON_SERIALIZER=stdlib`. It also writes `NaN`, escaped
  non-ASCII text and a `repr` for a `UUID`, as [the serializer
  table](logging/index.md#which-serializer-you-get) shows.

```python
import logging

logger = logging.getLogger(__name__)
tags = {"beta", "eu"}

# Before: warns, and writes ["beta","eu"] in place of "{'beta', 'eu'}" in 0.47.0
logger.info("signup", extra={"tags": tags})

# After: a JSON array now, the same in 0.47.0
logger.info("signup", extra={"tags": sorted(tags)})
```

### A `frozendict` in a `logfmt` line takes dot notation in 0.47.0 {#0-46-logfmt-frozendict}

On Python 3.15, `logfmt` writes a `frozendict` value, or a `frozendict`
`error`, as its text, such as `ctx="frozendict({'a': 1})"`. It warns with
`Grelmicro047Warning` once per process. From 0.47.0 it writes it in dot
notation, as it writes a dict: `ctx.a=1`.

A parser or an alert that matches the old text of such a field needs the
new keys. To take the new form now, log `dict(value)`.

```python
import logging

logger = logging.getLogger(__name__)
settings = frozendict(region="eu")

# Before: warns, and writes settings.region=eu in place of the text in 0.47.0
logger.info("start", extra={"settings": settings})

# After: dot notation now, the same in 0.47.0
logger.info("start", extra={"settings": dict(settings)})
```
### A Postgres key that starts with U+001F U+001D warns {#0-46-postgres-reserved-key}

Postgres text cannot hold the NUL character. The Postgres cache, rate
limiter, circuit breaker and idempotency store now keep a key with a NUL
as the two control characters U+001F U+001D and the key's SHA-256, as the
other backends take such a key.

A key of your own that already starts with those two characters is still
stored as it is in these stores, and warns with `Grelmicro047Warning`.
From 0.47.0 it is stored under a form of its own too. What the key names,
such as a cached value, a rate limit count, an idempotency record or a
circuit, then starts over once. Pick a key that starts with other
characters to keep it.

The Postgres outbox is not covered. It hands a message's topic, key and
dedup key back to its handler as they were given, so it keeps them as they
are and does not warn.

### Postgres rate limiter and circuit breaker functions {#0-46-postgres-functions}

The Postgres rate limiter and circuit breaker time a call that waited for
the key or breaker lock from when it gets the lock. The circuit breaker
also numbers each half-open round. Both ship as stored functions under
names no earlier release uses, next to the functions of earlier releases:

| Function | What it does |
| --- | --- |
| `<table>_tb_acquire_v2` | Token bucket acquire, timed after the key lock. Replaces `<table>_tb_acquire`. |
| `<table>_gcra_acquire_v2` | Sliding window acquire, timed after the key lock. Replaces `<table>_gcra_us_acquire`. |
| `<table>_cb_try_acquire_v3` | Takes the breaker lock, admits as `_cb_try_acquire_v2` does, and numbers a new half-open round. |
| `<table>_cb_transition_v3` | Takes the breaker lock, transitions as `_cb_transition_v2` does, and numbers a half-open round. |
| `<table>_cb_record_error_v3` | Takes the breaker lock, then records as `_cb_record_error_v2` does. |
| `<table>_cb_record_success_v3` | Takes the breaker lock, then records as `_cb_record_success_v2` does. |

A circuit breaker `_v2` function reads the clock when it is called, so
called by its `_v3` function once the lock is held, it times the call
from then. The `_v2` functions keep the bodies earlier releases install.

With `auto_migrate` on, the first start installs the new functions. A
replica on an earlier release that starts during a rolling deploy or a
rollback installs its own functions under their own names, which changes
nothing for replicas on this release. Both read and write the same rows
and take the same lock, so they never count a key or a circuit twice.

With `auto_migrate=False`, nothing installs the new functions. Until
0.47.0 a rate limiter that finds them missing calls the functions of the
earlier release, with their timing, and warns with `Grelmicro047Warning`.
From 0.47.0 it raises. A circuit breaker without its `_v3` functions warns
at start with the SQL to run, and calls its `_v2` functions. Start one
replica with `auto_migrate=True` once to install them.

The rate limiter functions of earlier releases stay in the database for
those replicas. Drop them once no replica runs an earlier release, here
with the default table name:

```sql
DROP FUNCTION IF EXISTS grelmicro_rate_limiter_tb_acquire, grelmicro_rate_limiter_gcra_us_acquire;
```

Keep the circuit breaker `_v2` functions: the `_v3` functions call them.

### Two names that share a Kubernetes Lease warn {#0-46-shared-lease}

On Kubernetes, a lock lives in a Lease named after the lock. The Lease name
is the lock name in lowercase, with each character other than a letter, a
digit or a hyphen turned into a hyphen, and repeated hyphens merged. So
`jobs:eu`, `jobs/eu`, `jobs.eu` and `Jobs-EU` all reach one Lease. Two locks
on one Lease exclude each other when they should not: while `Lock("jobs:eu")`
is held, `Lock("jobs/eu")` waits. Two leader elections on one Lease share a
single leader.

Each Lease now keeps the name of its holder, in the
`coordination.grelmicro.io/name` annotation. An acquire under another name
while the Lease is held warns with `Grelmicro047Warning` on the Kubernetes
backend. The warning names both names and the Lease they share. Every
replica reads the same Lease, so every replica warns the same, whatever
process took it first. A free or expired Lease never warns, so after you
rename one of the two locks, the other takes the Lease and writes its own
name. While one name holds the Lease, the other never acquires, renews,
releases or writes to it, also with the same worker, such as the pod name.
Only an acquire warns, so a release or a renewal under the same name never
warns. A Lease written by 0.45 has no annotation and warns nothing. The
next acquire that finds it free, or the next renewal of its holder, writes
it. The warning reports the first line outside grelmicro that acquired the
Lease, such as `async with lock:`. A leader election, an interval task and a
`from_thread` acquire take the Lease from the event loop, so their warning can
report a line inside `asyncio`. The names in the message still tell which ones to rename.
The same name on every replica warns nothing, and a name with a Lease of its
own warns nothing. From 0.47.0 an acquire under another name while the Lease
is held raises `SettingsValidationError`, where 0.46 warns. A warning turned
into an error does the same today. Unlike a name that reaches another lock's
Redis key, which raises where the lock is built, this one raises on acquire,
because the Lease name depends on the backend and its prefix. A leader
election acquires in its background task, so the error ends the election,
and `wait_for_leader()` and `lead()` raise a `CoordinationError` chained from
it. Any other error that ends an election keeps them waiting for a restart,
as in 0.45. A `Lock`, a `TaskLock` or a `ReadWriteLock` raises it
on acquire as is, not wrapped in `LockAcquireError`. A renewal raises
`LockNotOwnedError` chained from it, so the lease counts as lost at once.
Every other Lease name stays as it is.

Rename one of them. A renamed lock takes another Lease, so a replica on the
old name and one on the new name each hold their own lock. Stop every
replica on the old name before one on the new name starts.

```python
from grelmicro.coordination import LeaderElection

# Before: warns, both elections share the Lease leader-jobs-eu
LeaderElection("jobs:eu")
LeaderElection("jobs/eu")

# After: each election has a Lease of its own, the same in 0.47.0
LeaderElection("jobs:eu")
LeaderElection("batch:eu")
```

### Circuit breaker tables take a `ho_round` column {#0-46-circuit-breaker-round}

A circuit breaker stores a number for each half-open round. It changes
nothing yet: a probe still counts in the half-open round where it ends. From
0.47.0 a probe counts only in the round that admitted it, which needs the
number on every replica.

The numbers only grow, even across a close or a clock that steps back. With
`auto_migrate` on, the default, a Postgres or SQLite adapter adds the column
on start. The last number given out sits in a row named `grelmicro:round`,
which no sweep deletes. Redis and Valkey store a `ho_round` field in the
circuit's hash, and keep it alone in the hash once the circuit closes. The
memory backend keeps it in the process.

With `auto_migrate=False`, a store whose schema misses part of the change
warns once on start with `Grelmicro047Warning`, at the line that built it, and
runs as before. From 0.47.0 the same store raises `SettingsValidationError`
at start. The warning holds the SQL for your table. On Postgres, the store
needs the column and two new stored functions, which write the number. Run
the statements in this order. For the default table:

```sql
ALTER TABLE grelmicro_circuit_breaker ADD COLUMN IF NOT EXISTS ho_round BIGINT NOT NULL DEFAULT 0;
CREATE OR REPLACE FUNCTION grelmicro_circuit_breaker_cb_try_acquire_v3(
    p_name TEXT,
    p_capacity INT
) RETURNS BOOLEAN AS $$
DECLARE
    v_before TEXT;
    v_admitted BOOLEAN;
    v_round BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(
        hashtextextended(p_name, 7454129606571026802)
    );
    SELECT state INTO v_before FROM grelmicro_circuit_breaker WHERE name = p_name;
    v_admitted := grelmicro_circuit_breaker_cb_try_acquire_v2(p_name, p_capacity);
    IF v_before = 'OPEN' AND EXISTS (
        SELECT 1 FROM grelmicro_circuit_breaker
            WHERE name = p_name AND state = 'HALF_OPEN'
    ) THEN
        INSERT INTO grelmicro_circuit_breaker (name, state, ho_round)
            VALUES ('grelmicro:round', 'FORCED_CLOSED', (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint)
            ON CONFLICT (name) DO UPDATE
                SET ho_round = GREATEST(
                    grelmicro_circuit_breaker.ho_round + 1, EXCLUDED.ho_round
                )
            RETURNING ho_round INTO v_round;
        UPDATE grelmicro_circuit_breaker SET ho_round = v_round
            WHERE name = p_name;
    END IF;
    RETURN v_admitted;
END;
$$ LANGUAGE plpgsql;
CREATE OR REPLACE FUNCTION grelmicro_circuit_breaker_cb_transition_v3(
    p_name TEXT,
    p_desired TEXT,
    p_cool_down_us BIGINT
) RETURNS VOID AS $$
DECLARE
    v_round BIGINT;
BEGIN
    PERFORM grelmicro_circuit_breaker_cb_transition_v2(
        p_name, p_desired, p_cool_down_us
    );
    IF p_desired = 'HALF_OPEN' THEN
        INSERT INTO grelmicro_circuit_breaker (name, state, ho_round)
            VALUES ('grelmicro:round', 'FORCED_CLOSED', (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint)
            ON CONFLICT (name) DO UPDATE
                SET ho_round = GREATEST(
                    grelmicro_circuit_breaker.ho_round + 1, EXCLUDED.ho_round
                )
            RETURNING ho_round INTO v_round;
        UPDATE grelmicro_circuit_breaker SET ho_round = v_round
            WHERE name = p_name;
    END IF;
END;
$$ LANGUAGE plpgsql;
```

The functions 0.45 uses stay as they are. On SQLite:

```sql
ALTER TABLE grelmicro_circuit_breaker ADD COLUMN ho_round INTEGER NOT NULL DEFAULT 0;
```

A SQLite store takes up the column within a minute, with no restart. A
Postgres store takes up the change on its next start.

A 0.45 replica beside 0.46 ones keeps working. It leaves the number as it
is. Move every replica to 0.46 before any moves to 0.47.0.

### A Shield on a method without a key is refused in 0.47.0 {#0-46-shield-method-key}

A Shield with a cache builds a default key from the `repr()` of every
argument. On a method, that includes `self`, so the key depends on the
object's identity rather than on what identifies the result.

Such a method warns with `Grelmicro047Warning` once, at the line that
decorates it. When `reconfigure` adds the cache later, it warns at that call
instead. The warning names the method and offers a key template built from its
parameters. From 0.47.0 the same line raises `TypeError`. A method with
`key_template=` or `cache_key=` warns nothing, and a Shield with no cache
warns nothing.

```python
import httpx

from grelmicro.cache import TTLCache
from grelmicro.resilience import shield


# Before: warns, and raises TypeError in 0.47.0
class Accounts:
    def __init__(self, tenant: str) -> None:
        self.tenant = tenant

    @shield.api(when=httpx.TimeoutException, cache=TTLCache(ttl=300))
    async def load(self, account_id: int) -> dict:
        return {}


# After: keyed on the tenant and the account, the same in 0.47.0
class Accounts:
    def __init__(self, tenant: str) -> None:
        self.tenant = tenant

    @shield.api(
        when=httpx.TimeoutException,
        cache=TTLCache(ttl=300),
        key_template="account:{self.tenant}:{account_id}",
    )
    async def load(self, account_id: int) -> dict:
        return {}
```

Leave `{self.tenant}` out when the result is the same for every instance.

### A value written as JSON reads back differently in 0.47.0 {#0-46-json-writes}

grelmicro writes the JSON it stores and sends with `pydantic_core`, the
serializer pydantic uses. Four kinds of value would read back differently,
so 0.46 still writes them as before and warns with `Grelmicro047Warning` at
the line that wrote them. From 0.47.0 they are written as the table says.

| Value | Reads back in 0.46 | Reads back from 0.47.0 | What to do |
| --- | --- | --- | --- |
| A `datetime` or `time` at UTC | `"2026-01-02T00:00:00+00:00"` | `"2026-01-02T00:00:00Z"` | Compare it as a parsed `datetime`, or write `value.isoformat()` yourself to keep `+00:00` |
| A `datetime` or `time` whose UTC offset has seconds | the full offset, such as `+00:00:30` | the offset cut to whole minutes | Convert it to UTC before writing it |
| A `None` dict key | `"null"` | `"None"` | Use a str key |
| A pydantic dataclass | its fields by name, excluded fields included, computed fields left out | what its `model_dump_json()` writes | Write a dict of the fields you want |

A dataclass field named with a leading `_` is never written, in 0.46 and
after. The one exception is what a computed field or a serializer of a
pydantic object returns: from 0.47.0 it is written as pydantic writes it,
every field included. A value that warns nothing reads back the same in 0.47.0.
Until then, a value that warns also takes several times longer to write, so a
large list of rows with UTC times is worth changing first. To find every
place before upgrading, turn the warning into an error in your tests:

```toml
filterwarnings = ["error::grelmicro.Grelmicro047Warning"]
```

### A name that reaches another lock's Redis key warns {#0-46-colliding-names}

On Redis, each primitive stores under its own namespace, after the key
prefix of its adapter. That prefix depends on the provider `prefix` and on
whether the server is a Redis Cluster. Two names still share a key in these
cases:

| Name | Reaches | Where |
| --- | --- | --- |
| `ReadWriteLock("orders:r")`, `ReadWriteLock("orders:i")` | The readers or intents of `ReadWriteLock("orders")`, which add `:r` and `:i` after its key | Every Redis layout |
| A cron task named `lock:orders`, `tasklock:orders`, `fence:lock:orders`, `fence:tasklock:orders` or `rwlock:orders` | The key of that lock, because a gated cron task keeps its schedule under its bare name | A single server with no provider `prefix` |
| A cron task named `le_us:leader:orders` | The record of `LeaderElection("orders")` | Any server with no provider `prefix` |
| A cron task whose name holds `\|`, such as `semaphore:exports\|` | The key of `Semaphore("exports")` | Every layout warns. The key is shared on any server with no provider `prefix` |
| `Lock("x")` on `RedisLockAdapter(prefix="rwlock:")` | The state of `ReadWriteLock("lock:x")` | An adapter given its own `prefix`, on a single server with no provider `prefix` |
| `LeaderElection("main")` on `RedisLeaderElectionAdapter(prefix="lock:")` | The key of `Lock("le_us:leader:main")` | An adapter given its own `prefix`, on a single server with no provider `prefix` |

An adapter given its own `prefix` is compared with the other families'
default prefixes, so it can warn or miss.

Two locks on one key break each other, for example with a `WRONGTYPE` error
from Redis. Postgres, SQLite and the memory backends keep each name apart,
so no name warns there.

The Redis adapter checks each name the first time it builds its key, with
the prefix in effect then, so a provider shared by `Grelmicro()` counts. The
provider `prefix` is never read from the environment. Such a name warns with
`Grelmicro047Warning`, once per key. The warning points at the line that took
the lock. A cron task is run by the scheduler, so its warning names the task.
From 0.47.0 Redis refuses such a name. The lock's acquire raises
`LockAcquireError`, caused by `SettingsValidationError`. A gated cron task
records each fire as `coordination_error` and runs nothing. Every other key
stays where it is.

Rename the lock, or the task. A renamed lock takes another key, so a
replica on the old name and one on the new name each hold their own lock.
Stop every replica on the old name before one on the new name starts.

```python
from grelmicro.coordination import ReadWriteLock

# Before: warns on Redis, and shares the readers key of ReadWriteLock("orders")
ReadWriteLock("orders:r")

# After: reaches no other lock's key, and the same in 0.47.0
ReadWriteLock("orders-reader")
```

Full list: [Unreleased in the changelog](changelog.md#unreleased)

### A FastAPI route rate limit takes `trusted=` {#0-46-route-rate-limit-trusted}

FastAPI's `RateLimited(...)` meters the caller `trusted=` resolves, or an
address a middleware such as `ClientAddressMiddleware` resolved before it.
Without either, it meters nothing and logs it once. `RateLimitedRequests`
refuses the same setup where it is written, and so do Litestar's and
Starlette's `RateLimited(...)`.

Without `trusted=` and without a `key=` of your own, or with
`key=by_caller` or `key=by_claim(...)` and no `trusted=`, FastAPI's
`RateLimited(...)` now warns with `Grelmicro047Warning` at the line that
declared it. From 0.47.0 it raises `TypeError`. Pass the proxies you trust:

```python
from grelmicro.integrations.fastapi import RateLimited
from grelmicro.security import TrustedProxies

proxies = TrustedProxies(["10.0.0.0/8"])

# Before: warns, and raises TypeError from 0.47.0
limit = RateLimited(search)

# After: meters the caller in 0.46 and 0.47
limit = RateLimited(search, trusted=proxies)
```

An app that resolves the caller with `ClientAddressMiddleware` passes the
same proxies as `trusted=` too.

### Two middleware take the name of their component {#0-46-middleware-names}

Each HTTP middleware is named after the component that adds it, such as
`CachedResponsesMiddleware` for `CachedResponses`. Two did not, and are
renamed:

| Before | Now |
| --- | --- |
| `IdempotencyMiddleware` | `IdempotentRequestsMiddleware` |
| `RateLimitMiddleware` | `RateLimitedRequestsMiddleware` |

The old names still import from `grelmicro.http` and give the same class,
with the same arguments, and warn with `Grelmicro047Warning` at the line
that reads them. A star import still binds them, and warns once per name at
its line. From 0.47.0 they raise `ImportError`, and a star import no longer
binds them.

The new names do not exist in 0.45.x, so the import moves with the upgrade
to 0.46.0, in the same change. By contrast, `name=` on a cron or interval
task and on a job already works on 0.45.9, so [the task
names](#0-46-task-names) can be set before the upgrade.

```python
# Before: warns, and raises ImportError from 0.47.0
from grelmicro.http import IdempotencyMiddleware, RateLimitMiddleware

# After: the same classes
from grelmicro.http import (
    IdempotentRequestsMiddleware,
    RateLimitedRequestsMiddleware,
)
```

### `TTLCache` takes `maxsize` and `ttl` by keyword in 0.47.0 {#0-46-ttl-cache-keywords}

Every pattern takes its name first, such as `Lock("cart")`. `TTLCache` took
`maxsize` and `ttl` first, so `TTLCache("sessions")` fails. From 0.47.0 it
takes only its name by position, and `maxsize`, `ttl` and the rest by keyword.

A `TTLCache` built with `maxsize` or `ttl` by position still works, and now
warns with `Grelmicro047Warning` at the line that built it. From 0.47.0 the
same line raises `TypeError`. Pass them by keyword, which works the same in
0.46 and 0.47:

```python
from grelmicro.cache import TTLCache

# Before: warns, and raises TypeError from 0.47.0
cache = TTLCache(128, 60, name="sessions")

# After: the same cache in 0.46 and 0.47
cache = TTLCache(maxsize=128, ttl=60, name="sessions")
```

`micro.cache.ttl()` and `TTLCache.from_config()` already take them by keyword
and change nothing.

### A cache keeps its keys under its name in 0.47.0 {#0-46-cache-names}

Until 0.47.0 the `name` of a `TTLCache` only labels its metrics. Every cache on
one backend shares one keyspace, so two caches with different names read and
overwrite each other's keys. `clear()` removes every entry on the backend: the
entries of other caches, the records of an `Idempotency`, the responses
`CachedResponses` keeps, and on Redis or Postgres the entries of other
processes. An `Idempotency` whose record is gone runs the request again.

From 0.47.0 a cache keeps its keys under its name, and its `clear()` removes
only its own entries. A `clear()` on a backend another cache or store uses, or
one shared beyond the process, now warns with `Grelmicro047Warning` once per
cache, at the line of your code that called it.

Two caches with different names on one backend warn nothing, since a name per
cache is what the guide recommends. Two things change for them at the upgrade,
with no warning before:

- Each named cache starts empty once, since its keys move. A cache that holds
  data no loader can rebuild, such as sessions kept only in the cache, loses
  it then.
- Caches with different names no longer share entries. Code that writes
  through one name and reads through another must give both the same name.

During a rolling deploy, replicas on 0.46 and on 0.47.0 read different keys
for a named cache. Each `set`, `set_many`, `get_or_set`, `delete` and
`delete_many` on 0.46 also deletes the key 0.47.0 reads: a delete in the same
backend call, a set in the call that follows its write. So no 0.47.0 replica
keeps reading a value a 0.46 replica replaced or deleted. 0.47.0 is planned
to do the same for the key of 0.46 until 0.48.0, so that a write on either
version reaches both. Tags keep their keys, so `delete_tags` on either
version reaches both copies. Two cases still read an old value until it
expires:

- A replica that loads a value while another replica on the other version
  writes it can store what it loaded after that write.
- `clear()` on 0.47.0 removes only the entries 0.47.0 wrote.

During the deploy, remove entries with `delete_many` or `delete_tags`, which
reach both versions. To empty a cache, call `clear()` once after the last 0.46
replica stops.

A cache left at the name `default` is not affected.

`Idempotency` and `CachedResponses` keep the keys they store today. Their keys
already carry their own name, so they never warn, and across the upgrade every
record they stored is still found: no request runs twice. A `TTLCache` you pass
to them as `cache=` counts as theirs.

```python title="fragment"
from grelmicro.cache import TTLCache

# Until 0.47.0: one keyspace, so "42" is the same entry in both
users = TTLCache(name="users")
orders = TTLCache(name="orders")

# To keep sharing the entries in 0.47.0: give both one name
users = TTLCache(name="shared")
orders = TTLCache(name="shared")

# Warns: removes the entries of every cache on the backend
await users.clear()

# Remove only your own entries now, instead of clear()
await users.delete_many(["42", "43"])
await users.delete_tags("user")
```

### A leader election adds a suffix to its worker in 0.47.0 {#0-46-leader-worker}

A `LeaderElection` holds its lease as its `worker`. Set it to one value for
every replica, as a Deployment does with `GREL_LEADERELECTION_WORKER=web`, and
every replica is the same holder: each reads the lease as its own, and all of
them lead at once. A pre-fork server already gets a suffix per child.

A worker set in code, in a `LeaderElectionConfig` or from the environment now
warns with `Grelmicro047Warning` once, at the line that built the election.
From 0.47.0 the lease is held as `{worker}.<suffix>`, with a suffix of its own
process, so no two processes share a holder. A worker unique to each pod, such
as the pod name, still works, and its holder gains the suffix. A restarted
process then waits for the lease to expire before it leads again, rather than
taking it back at once.

In Kubernetes, a worker equal to the pod's own hostname is the pod name, when
Kubernetes generated it. It is unique to the pod, so it does not warn. A
Deployment that sets `spec.hostname` gives every pod that one hostname, so a
worker set to it still warns, unless it ends like a generated name, such as
`worker-1`. Never set the worker to a shared `spec.hostname`.

`Lock`, `ReadWriteLock` and `TaskLock` add an identity of their own task to the
worker already, so two replicas with one worker never share a lock. They do
not warn and do not change.

```python
from grelmicro.coordination import LeaderElection

# Before: every replica given "web" leads
LeaderElection("scheduler", worker="web")

# After: an identity of its own, the same in 0.47.0
election = LeaderElection("scheduler")
holder = election.record.holder if election.record else None
```

### A key set verifier names its issuer in 0.47.0 {#0-46-jwks-issuer}

`audience=` is required, but an issuer left out leaves the `iss` claim
unchecked. A verifier on a published key set then accepts a token from any
issuer that key set signs for. Some identity providers publish one key set for
all their tenants, so a token issued in another tenant passes. RFC 8725 asks a
verifier to check the issuer.

A `JWTVerifier.jwks()`, or a `from_config` with a `JWKSConfig`, that names no
issuer in code, in the config or in `GREL_JWTVERIFIER_ISSUER` now warns with
`Grelmicro047Warning` once, at the line that built it. From 0.47.0 the same line
raises `SettingsValidationError`. Keys held in code (`JWTVerifier.keys()`) and
`JWTVerifier.discover()`, which always checks the issuer it discovered, are not
affected.

```python
from grelmicro.security import JWTVerifier

# Before: warns, and accepts any issuer the key set signs for
JWTVerifier.jwks("https://idp.example.com/jwks", audience="orders-api")

# After: checked, and the same in 0.47.0
JWTVerifier.jwks(
    "https://idp.example.com/jwks",
    audience="orders-api",
    issuer="https://idp.example.com/",
)

# Or keep accepting any issuer, on purpose
JWTVerifier.jwks("https://idp.example.com/jwks", audience="orders-api", issuer=[])
```

### A task with a stored key takes `name=` in 0.47.0 {#0-46-task-names}

A task without `name=` is named after its function, such as
`app.reports:send_report`. For some tasks that name is a key other workers
read:

- the claim of an interval task gated by `"claim"`, a `TaskLock` without a
  name or a `LeaderElection`
- the schedule of a cron task gated by `"claim"`
- the stored jobs of a `Job` on a store shared beyond the process, such as
  Redis, Postgres or SQLite

Moving or renaming the function changes that key. During a rolling deploy the
old and the new code then claim under different keys and both run, and jobs
stored under the old name wait for code that no longer serves them.

Such a task now warns with `Grelmicro047Warning` once, at the line that built
it: a task when it is built, a job when it starts. From 0.47.0 the same line
raises `SettingsValidationError`. An ungated task, a cron task gated by a
`LeaderElection`, an interval task gated by a named `TaskLock` and a job on a
store in the process are not affected.

A cron task and a job keep their key when you pass the name they have today,
which the warning prints. An interval task keeps its claim under a key built
from its function name, so a `name=` moves its claim to a key of that name.
Two workers that run the old and the new code can then each claim the same
interval once, during the deploy only.

```python
from grelmicro.task import Tasks

tasks = Tasks()


# Before: warns, and named after where the function lives
@tasks.every(interval=60, gate="claim")
async def send_report() -> None: ...


# After: the name stays when the function moves
@tasks.every(interval=60, gate="claim", name="send-report")
async def send_report_named() -> None: ...


# A cron task keeps its key with the name the warning prints
@tasks.cron("0 2 * * *", gate="claim", name="app.reports:nightly")
async def nightly() -> None: ...
```

### `exporter="auto"` follows the OTLP protocol in 0.47.0 {#0-46-otlp-protocol}

With an OTLP endpoint set, `exporter="auto"` exports over HTTP. It does so even
when `OTEL_EXPORTER_OTLP_PROTOCOL`, or `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` and
`OTEL_EXPORTER_OTLP_METRICS_PROTOCOL` for one signal, is `grpc`. A collector
that listens only for gRPC then receives no span and no metric.

`Trace` and `Metrics` in that case now warn with `Grelmicro047Warning` once,
when they start, at the line that built them. From 0.47.0 `auto` exports over
gRPC when the variable says `grpc`. An exporter you name, and `auto` with no
endpoint, are not affected.

```python
from grelmicro.metrics import Metrics
from grelmicro.trace import Trace

# Keep exporting over HTTP
trace = Trace(exporter="otlp-http")

# Or export over gRPC now, as 0.47.0 does for auto
metrics = Metrics(exporter="otlp-grpc")
```

### An outbox names its table in code in 0.47.0 {#0-46-outbox-table}

An `Outbox` reads its table from `GREL_OUTBOX_TABLE`, or from
`GREL_OUTBOX_{NAME}_TABLE` for a named outbox, when `table=` is not passed. The
table holds the messages it stages. A replica given another value writes its
messages to a table the other relays never read, so they are never delivered.
Settings that name stored data stay in code.

An outbox that takes its table from the environment now warns with
`Grelmicro047Warning` once, at the line that built it. From 0.47.0 the same
line raises `SettingsValidationError`. An outbox with `table=` in code, or one
built with `Outbox.from_config`, is not affected.

```python
from grelmicro.outbox import Outbox
from grelmicro.providers.postgres import PostgresProvider

# Before: the table came from GREL_OUTBOX_TABLE=orders_outbox
outbox = Outbox(PostgresProvider())

# After: the same table, named in code. Remove GREL_OUTBOX_TABLE.
outbox = Outbox(PostgresProvider(), table="orders_outbox")
```

### `Retry` takes `backoff` by keyword in 0.47.0 {#0-46-retry-backoff}

Every resilience pattern takes only its name by position, except `Retry`, which
also takes `backoff` as its second argument. A `Retry` given `backoff` by
position now warns with `Grelmicro047Warning`, at the line that built it. From
0.47.0 `backoff` is keyword-only, so the same line raises `TypeError`.

```python
from grelmicro.resilience import ConstantBackoff, Retry

# Before: warns
retry = Retry("payments", ConstantBackoff(delay=1.0), when=ValueError)

# After: the same policy, and the same in 0.47.0
retry = Retry("payments", backoff=ConstantBackoff(delay=1.0), when=ValueError)
```

### The `do_*` lock methods are removed in 0.47.0 {#0-46-lock-do-methods}

`Lock`, `TaskLock` and the `read` and `write` modes of a `ReadWriteLock` had
public methods named `do_*`, such as `Lock.do_acquire` and `TaskLock.do_exit`.
They are internal steps of the public methods, and skip their checks and their
bookkeeping: a lock taken with `do_acquire` is not known as held by the task
that took it.

Each `do_*` method now warns with `Grelmicro047Warning`, at the line that called
it, and 0.47.0 removes them. Use the public methods.

A subclass that overrides a `do_*` method is still called in 0.46, and warns
once at its class statement. From 0.47.0 the override is no longer called.
Override the public method and call `super()` instead.

```python
from grelmicro.coordination import Lock

lock = Lock("report")


async def report() -> None:
    # Before: warns, and the lock does not know this task holds it
    # await lock.do_acquire(token, duration=lease)

    # After
    async with lock:
        ...
```

### The outbox counters merge into two in 0.47.0 {#0-46-outbox-metrics}

An `Outbox` counts on four counters per topic: `grelmicro.outbox.published`,
`grelmicro.outbox.delivered`, `grelmicro.outbox.retried` and
`grelmicro.outbox.dead_lettered`. They carry no outbox name and no
`grelmicro.outcome`, unlike every other grelmicro metric. Two outboxes then add
up on one series, and a query on `grelmicro.outcome` misses the outbox.

0.46 also sends two counters that follow the
[naming rule](metrics.md#how-every-metric-is-named), each with `grelmicro.outbox.name`,
`grelmicro.outbox.topic` and `grelmicro.outcome`:

| Old counter | New counter and outcome |
|---|---|
| `grelmicro.outbox.published` | `grelmicro.outbox.publishes`, `success` |
| `grelmicro.outbox.delivered` | `grelmicro.outbox.deliveries`, `success` |
| `grelmicro.outbox.retried` | `grelmicro.outbox.deliveries`, `grelmicro.outbox.next="retry"` |
| `grelmicro.outbox.dead_lettered` | `grelmicro.outbox.deliveries`, `grelmicro.outbox.next="dead"` |

A handler that raised counts as `error`, with `error.type`, so the query on
`grelmicro.outcome="error"` that finds a failure anywhere in grelmicro finds an
outbox failure. A handler that raised `Retry` counts as `deferred`, and one that
raised `Cancel` as `discarded`.

0.47.0 removes the old four. A metric cannot warn, so move your dashboards and
alerts to the new counters before you upgrade.

```promql
# Before
rate(grelmicro_outbox_dead_lettered_total[5m])

# After
rate(grelmicro_outbox_deliveries_total{grelmicro_outbox_next="dead"}[5m])
```
### A rate limiter name holding `:` warns {#0-46-rate-limiter-names}

A rate limiter stores each bucket under its name, a `:` and the key. A name
that holds `:` therefore shares buckets with the limiter named before it: the
key `login:victim` on the limiter `api` spends what the limiter `api:login`
grants `victim`. A caller who picks its own key can use up another caller's
budget on the other limiter.

Such a name now warns with `Grelmicro047Warning` at the line that built the
limiter, on every backend. From 0.47.0 it raises `SettingsValidationError`.
A name without `:`, such as `api-login`, `api.login` or `api/login`, warns
nothing.

```python
from grelmicro.resilience import RateLimiter

# Before: warns, and raises SettingsValidationError from 0.47.0
login = RateLimiter.sliding_window("api:login", limit=5, window=60)

# After: buckets of its own in 0.46 and 0.47
login = RateLimiter.sliding_window("api-login", limit=5, window=60)
```

A renamed limiter starts with empty buckets, so each caller gets a full budget
once, when the deploy lands.

### A query value no longer shows on a span or a uvicorn line {#0-46-request-queries}

A request span on FastAPI, Starlette or Litestar records `url.query` with each
name kept and every value `REDACTED`. `UvicornAccessFormatter` and uvicorn's
WebSocket handshake lines write `***` for each value, as `AccessLog` does. A
query part with no value, such as `?debug=`, or whose name holds anything but
letters, digits, `_`, `.`, `-` and brackets, is masked whole.

```text
Before: url.query = "page=2&sort=name"
After:  url.query = "page=REDACTED&sort=REDACTED"
```

A dashboard, alert or log search that reads a query value finds only the
name. Read the value where the app handles the request, and log it there if
you need it.

### describe() shows `***` for a value it cannot tie to its field {#0-46-describe-values}

`describe()` and `grelmicro check` show a config value only when it is what
the declared field it is written under holds. A custom type whose dump
differs, a serializer that writes another value, and a key no field declares
show as `***`. A field whose name holds a credential word, such as
`token_endpoint` or `cookie_name`, shows `***` unless it is a `bool` or a
`Literal`, or an `int` or `float` whose name starts with a flag word such as
`max_` or ends in a word such as `_count`, `_ttl`, `_id`, `_url` or `_name`. Read the
value from the config object when you need it. Declare a field that holds a credential as a secret type, such as
`SecretStr`.

### A provider with no command timeout warns {#0-46-command-timeout}

A call to a server that stops answering waits as long as the client allows.
With no command timeout, a frozen Postgres holds a lock, a cache read, a rate
limit and an `Outbox.publish`, with the transaction around it, with no limit,
even inside an `asyncio.timeout` of your own. From 0.47.0 each provider stops
waiting after a default timeout and raises `TimeoutError`:

| Provider | Setting | Default from 0.47.0 | Warns in 0.46 when |
|---|---|---|---|
| `PostgresProvider` | `command_timeout`, `POSTGRES_COMMAND_TIMEOUT` | 30 s | it is set nowhere |
| `RedisProvider` | `socket_timeout`, `REDIS_SOCKET_TIMEOUT`, `?socket_timeout=` | 5 s | it is set nowhere and redis-py is older than 8 |
| `ValkeyProvider` | `socket_timeout`, `VALKEY_SOCKET_TIMEOUT`, `?socket_timeout=` | 5 s | it is set nowhere and valkey-py is older than 6.1 |

redis-py 8 and valkey-py 6.1 already wait 5 seconds for a reply, so their
providers do not change and do not warn. A provider built with
`from_client()` keeps the timeouts of your client and does not warn.

A provider left without one now warns with `Grelmicro047Warning` at the line
that built it. Set the timeout your slowest call needs, which works the same
in 0.46 and 0.47:

```python
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.redis import RedisProvider

# Before: warns, and stops waiting after 30 s from 0.47.0
postgres = PostgresProvider("postgresql://localhost/app")

# After: the same provider in 0.46 and 0.47
postgres = PostgresProvider("postgresql://localhost/app", command_timeout=5)
redis = RedisProvider("redis://localhost:6379/0", socket_timeout=2, connect_timeout=1)
```

Or set `POSTGRES_COMMAND_TIMEOUT=5` and `REDIS_SOCKET_TIMEOUT=2` in the
environment. Pass `command_timeout=None` or `socket_timeout=None` to keep
waiting with no limit.

Two things to check before you pick a value:

- A Postgres store that migrates its table at startup waits for another
  replica that migrates the same table. With a `command_timeout` shorter than
  that wait, the startup raises `TimeoutError`, as it will with the 30 s
  default of 0.47.0 when a migration takes longer.
- A Redis call that times out may still have run on the server. A client that
  retries, such as the Cluster client, then runs the write again, up to 10
  more times with redis-py 8 and 3 more with redis-py 7. See
  [Timeouts](providers/redis.md#timeouts).

### A log field named after a credential is written as `***` {#0-46-log-credential-fields}

A top-level log field whose name names a credential is written as `***`, on
every backend and in every format. The name is read by the rule
`describe()` masks config fields by. Nested values, the message and
exception text are written as given.

```text
Before: {"user":"ada","api_key":"sk-live-123","msg":"login"}
After:  {"user":"ada","api_key":"***","msg":"login"}
```

Some fields that hold no credential are masked too, such as `key`,
`idempotency_key`, `api_lock_key` and text under `prompt_tokens`.
`lock_key`, `cache_key`, `token_type`, `auth_method` and a number under a
name such as `prompt_tokens` keep their value. A dashboard, alert or log search
that reads a masked field finds `***`. Rename the field, such as
`cache_entry` or `lock_name`, or set
`GREL_LOG_CREDENTIAL_MASKING_ENABLED=false` to write every field as before. See [Credentials in
fields](logging/index.md#credentials-in-fields).

## 0.45

### Changes that do not raise {#0-45-silent}

- `LogConfig.format` reads back in lowercase, such as `"json"`, and defaults to `"auto"`. A comparison with an uppercase name, such as `config.format == "JSON"`, is now false, with no warning. [Compare with the lowercase name](#0-45-log-format-lowercase).
- A misspelled `requires=` value, such as `requires="clustr"`, still turns the backend scope check off for that component, and now warns with `Grelmicro046Warning`. From 0.46.0 it raises `SettingsValidationError`. [Name a scope](#0-45-unknown-requires).
- Reading `EnvLoadDefaultWarning` no longer warns. Grelmicro never emits it, so a filter on it matches nothing. [Filter on `EnvLoadOffWarning`](#0-45-env-load-default-warning).
- A Postgres table name too long for the names an adapter builds from it still works as before, and now warns with `Grelmicro046Warning`. From 0.46.0 it raises `SettingsValidationError`. [Pass a shorter name](#0-45-long-table-name).
- A Postgres or SQLite lock or schedule adapter, or a SQLite read-write lock adapter, left at its default table name still uses that table, and now warns with `Grelmicro046Warning`. From 0.46.0 the default takes the `grelmicro_` prefix. [Pick the table names](#0-45-table-prefix).
- An outbox payload model that inherits `__outbox_topic__` from a parent still takes the parent's topic, and now warns with `Grelmicro046Warning`. From 0.46.0 it takes its class name. [Set the topic on the model](#0-45-outbox-subclass-topic).
- A parametrized generic outbox payload model such as `Event[int]`, with no `__outbox_topic__`, still takes the topic `Event[int]`, and now warns with `Grelmicro046Warning`. From 0.46.0 it takes `Event`. [Set the topic on the model](#0-45-outbox-subclass-topic).
- `IdempotentRequests` and `IdempotencyMiddleware` with `fingerprint_body` left out still replay the first response to a key reused with a different body, and now warn with `Grelmicro046Warning`. From 0.46.0 they answer `422`, and `413` to a body over `max_body_size`. [Choose the body check](#0-45-fingerprint-body).
- From 0.45.9, `safe_url` and every other place that shows a URL mask a query from its first credential to its end. [Read what is shown](#0-45-9-safe-url).

### Changes that raise {#0-45-raising}

- A task that fails at start or at stop makes `async with Tasks(...)` raise its own error in an `ExceptionGroup`, not `CancelledError`. [Catch the task's own error](#0-45-task-errors).
- `gate-backend` fails `grelmicro check` and `micro.describe()` in `staging` and `production`. [Give each gated task a backend](#0-45-gate-backend).
- `HealthChecks(provider_checks=None)` and `HealthChecks.from_config(provider_checks=None)` raise `SettingsValidationError`. [Pass `"off"` or omit the argument](#0-45-provider-checks-none).
- A name that `grelmicro.integrations.fastapi`, `grelmicro.integrations.starlette` or `grelmicro.integrations.litestar` only imported in 0.43, such as `RateLimiter`, raises `AttributeError`. So do `AdmissionError` from `grelmicro.security.bans` and `GrelmicroError` from `grelmicro.security.jwt`. [Import it from its home](#0-45-moved-names).
- A value annotated `LogFormat` in uppercase, such as `"JSON"`, fails the type checker. [Spell the format in lowercase](#0-45-log-format-lowercase).
- From 0.45.9, a Sentinel URL with a query, a fragment, or an `@` after its hosts is refused. [Fix the Sentinel URL](#0-45-9-sentinel-url).
- From 0.45.9, a provider raises `SettingsValidationError` in the cases that still raised pydantic's or the driver's own error. [Catch the base error](#0-45-9-provider-errors).
- From 0.45.9, `anyio` 4.14.2 is the oldest supported version, and three extras have a new one too. [Raise the pin](#0-45-9-minimum-versions).

### A log format reads back in lowercase {#0-45-log-format-lowercase}

`LogConfig.format` reads back as `"json"`, `"logfmt"`, `"text"`, `"pretty"`
or `"auto"`, and the default is `"auto"`. Input still matches in any case, so
`format="JSON"` and `GREL_LOG_FORMAT=JSON` keep working. A custom loguru
template reads back as written.

A comparison with an uppercase name is now false, and nothing warns. 0.44
warned at each such comparison.

```python
from grelmicro.log import configure

config = configure(format="json")

# Before: true in 0.44, false from 0.45.0
if config.format == "JSON":
    ...

# After
if config.format == "json":
    ...
```

`model_dump()` and `dict_config()` write the lowercase name too. A dump
saved by 0.44 with `"JSON"` still loads.

`LogFormat` lists the lowercase names only. A value annotated `LogFormat`
in uppercase fails the type checker. Spell it in lowercase, and drop the
uppercase cases from a `match` on a `LogFormat`:

```python
from grelmicro.log import LogFormat

# Before
fmt: LogFormat = "JSON"

# After
fmt: LogFormat = "json"
```

`config.format` is a plain `str`, so `type(config.format) is str` holds.

### A failed task raises its own error {#0-45-task-errors}

A task that fails while `Tasks` starts or stops makes `async with Tasks(...)`
raise that task's error in an `ExceptionGroup`. 0.44 raised `CancelledError`,
which hid the error. A failed start also stops the tasks already running.

```python title="fragment"
# Before
try:
    async with tasks:
        ...
except asyncio.CancelledError:
    ...

# After
try:
    async with tasks:
        ...
except* ConnectionError:
    ...
```

### A `requires=` that names no scope warns {#0-45-unknown-requires}

`requires=` takes `"process"`, `"host"` or `"cluster"`, in any case. Any
other value warns with `Grelmicro046Warning` at the line that built the
component, and the warning names the value. The check still passes over it,
so the component starts on any backend. An empty value reads as the default.
From 0.46.0 the same line raises `SettingsValidationError`.

```python
from grelmicro.coordination import Coordination

# Before: warns, and the backend scope check is off
Coordination(redis, requires="clustr")

# After: checked, and the same in 0.46.0
Coordination(redis, requires="cluster")
```

`Coordination`, `Outbox`, `Cache`, `RateLimiterComponent`,
`CircuitBreakerComponent`, `Idempotency`, `IdempotentRequests` and
`@tasks.job` all take `requires=` and all warn the same way.

### A Postgres table name too long for the names built from it warns {#0-45-long-table-name}

Postgres cuts an identifier at 63 bytes. A Postgres adapter builds names
from its table name, such as its indexes and functions, so a long table
name cuts them. Two names can then be cut to one. The second index is left
out, or the second function replaces the first, with no error. A table
name that cuts a name built from it now warns with `Grelmicro046Warning`
at the line that built the adapter. The warning names the longest table
name the adapter takes. The adapter still works as before. From 0.46.0 the
same line raises `SettingsValidationError`.

| Adapter | Longest table name |
| --- | --- |
| `PostgresCacheAdapter(table_name=)` | 48 |
| `PostgresOutboxAdapter(table=)` and `create_table_sql()` | 53 |
| `PostgresRateLimiterAdapter(table_name=)` | 47 |
| `PostgresCircuitBreakerAdapter(table_name=)` | 42 |
| `PostgresReadWriteLockAdapter(table_name=)` | 46 |
| `PostgresLeaderElectionAdapter(table_name=)` | 40 |

`PostgresLockAdapter` and `PostgresScheduleAdapter` build no name from
their table name, so they take any table name as before.

```python
from grelmicro.cache.postgres import PostgresCacheAdapter

# Before: warns, and Postgres cuts the names built from it
PostgresCacheAdapter(table_name="orders_service_cache_entries_for_the_eu_region_v2")

# After: every name stays whole, and the same in 0.46.0
PostgresCacheAdapter(table_name="orders_cache_eu_v2")
```

A table already created under a long name keeps its indexes and
functions. Rename the table in your own migration before 0.46.0. The
adapter creates its functions again under the new name, so drop the ones
left under the old name.

### `gate-backend` fails in `staging` and `production` {#0-45-gate-backend}

A task gated with `"claim"`, a `LeaderElection` or a `TaskLock` claims each
fire through a backend. With none to resolve, every fire runs nothing. In
`staging` and `production`, `grelmicro check` now reports it as `FAIL` and
exits non-zero, and `micro.describe().ok` is `False`. In any other tier it
stays a warning. The running app is not affected. 0.44 warned with
`Grelmicro045Warning` instead.

Register a `Coordination` that holds the backend, or pass `backend=` to the
task:

```python
from grelmicro import Grelmicro
from grelmicro.coordination import Coordination
from grelmicro.task import Tasks

tasks = Tasks()


@tasks.every(interval=60, gate="claim")
async def purge() -> None: ...


# Before: fails grelmicro check in production
micro = Grelmicro(uses=[tasks], environment="production")

# After
micro = Grelmicro(uses=[Coordination(redis), tasks], environment="production")
```

See [`gate-backend`](diagnostics.md#gate-backend).

### `provider_checks=None` raises {#0-45-provider-checks-none}

`HealthChecks(provider_checks=None)` and
`HealthChecks.from_config(provider_checks=None)` raise
`SettingsValidationError`, like any value that names no mode. 0.44 read
`None` as `"report"` and warned with `Grelmicro045Warning`.

```python
from grelmicro.health import HealthChecks

# Before: read as "report"
HealthChecks(provider_checks=None)

# After
HealthChecks()  # "report"
HealthChecks(provider_checks="off")  # no provider checks
```

### `EnvLoadDefaultWarning` matches nothing {#0-45-env-load-default-warning}

Grelmicro no longer emits `EnvLoadDefaultWarning`, and reading it no longer
warns. It stays importable, so a `filterwarnings` entry that names it keeps
loading, but it matches nothing. Filter on `EnvLoadOffWarning`, the category
that reports a `GREL_*` variable left unread:

```toml
# Before
filterwarnings = ["ignore::grelmicro.EnvLoadDefaultWarning"]

# After
filterwarnings = ["ignore::grelmicro.EnvLoadOffWarning"]
```

### Names an integration module only imported are gone {#0-45-moved-names}

`grelmicro.integrations.fastapi`, `grelmicro.integrations.starlette` and
`grelmicro.integrations.litestar` serve only the names they list. A name they
only imported in 0.43, such as `RateLimiter` or `ErrorResponses`, raises
`AttributeError`, and `from ... import` raises `ImportError`. 0.44 served it
with `Grelmicro045Warning`, and the warning named its home. The same holds for
`AdmissionError` from `grelmicro.security.bans` and `GrelmicroError` from
`grelmicro.security.jwt`.

```python
# Before
from grelmicro.integrations.fastapi import RateLimiter
from grelmicro.security.bans import AdmissionError

# After
from grelmicro.errors import AdmissionError
from grelmicro.resilience import RateLimiter
```

mypy and ty report each import of a name that is gone. To find them before
you upgrade, run the 0.44 code once with
`-W error::grelmicro.Grelmicro045Warning`.

| Name | Import it from |
| --- | --- |
| `ErrorResponses`, `PreconditionRequiredError`, `RateLimitMiddleware`, `AuthenticatedRequestsMiddleware`, `RouteDeclaration`, `check_freshness`, `merge_headers` | `grelmicro.http` |
| `RateLimiter`, `RateLimitExceededError` | `grelmicro.resilience` |
| `JWTClaims`, `Principal`, `TrustedProxies`, `VerifiedToken` | `grelmicro.security` |
| `Metrics` | `grelmicro.metrics` |
| `Trace` | `grelmicro.trace` |
| `AdmissionError`, `GrelmicroError` | `grelmicro.errors` |

Every other name was private, such as `spend` or `gate_routes`, and has no
public home.
### Default table names take the `grelmicro_` prefix in 0.46.0 {#0-45-table-prefix}

From 0.46.0, these adapters default to `grelmicro_` plus their current
table name, so their tables sit beside the other grelmicro tables. While
the default is left, the adapter warns with `Grelmicro046Warning` when it
opens. It still uses the current table.

| Adapter | Default until 0.46.0 | Default from 0.46.0 |
| --- | --- | --- |
| `PostgresLockAdapter`, `SQLiteLockAdapter` | `locks` | `grelmicro_locks` |
| `SQLiteReadWriteLockAdapter` | `rwlocks` | `grelmicro_rwlocks` |
| `PostgresScheduleAdapter`, `SQLiteScheduleAdapter` | `schedules` | `grelmicro_schedules` |

Every other adapter already has the prefix and keeps its default, such as
`grelmicro_rate_limiter` and `grelmicro_circuit_breaker`.
`PostgresReadWriteLockAdapter` already defaults to `grelmicro_rwlocks`.
`SQLiteReadWriteLockAdapter` keeps its holders in a side table named after
its table, so `rwlocks_holders` becomes `grelmicro_rwlocks_holders`.

Choose once on the provider with `table_names=`. Every adapter the
provider builds follows it, and either value silences the warning.

- `"legacy"` keeps the current names, now and after 0.46.0.
- `"prefixed"` adopts the new names now, so the switch in 0.46.0 changes
  nothing. Each adapter starts on an empty table.

A provider listed on its own builds a lock and a schedule store even when
the app uses neither, so the warning shows up anyway. With nothing stored
in them, `"prefixed"` loses nothing. The warning reports the line that
listed the provider, such as `Grelmicro(uses=[...])`.

```python
from grelmicro import Grelmicro
from grelmicro.providers.postgres import PostgresProvider

# Before: each adapter warns, and moves to its new table in 0.46.0
micro = Grelmicro(uses=[PostgresProvider(url)])

# After: keeps the current tables, the same in 0.46.0
micro = Grelmicro(uses=[PostgresProvider(url, table_names="legacy")])
```

`SQLiteProvider` takes the same argument, and so do `PostgresConfig` and
`SQLiteConfig`. It is never read from the environment. An adapter that
builds its own provider keeps the current name and warns, so pass it
`table_name=`. A `table_name=` passed to an adapter wins over
`table_names=`.

To move to the new names with your data, rename the tables in your own
migration before 0.46.0, then set `table_names="prefixed"`. On SQLite,
the read-write lock names its side table after its table, so rename
`rwlocks_holders` too.

From 0.46.0, an adapter left at its default checks the database when it
opens:

- Only the old table exists: the adapter refuses to start with
  `SettingsValidationError`. The message says to set
  `table_names="legacy"` or rename the table.
- Both tables exist: the adapter uses the new one and warns, naming the
  old one.
- Only the new table exists, or neither does: the adapter uses the new one.

A rolling deploy to 0.46.0 with the old table still in use would split
replicas across two tables. Two replicas could hold the same lock, a
schedule could fire twice, and a rate limit could let twice as much
through. Setting `table_names=` before you upgrade avoids all of it.

On 0.45, an adapter left at its default also warns when it opens on the
old table while the new one exists, such as after a rollback from 0.46.
The warning names both tables, and says replicas may be split across them.
The adapter checks this when it creates its table, so an adapter built
with `auto_migrate=False` skips the check.

During a rolling deploy from 0.44, set `table_names="prefixed"` only once
no 0.44 replica runs. Until then the replicas would use different tables.

### An outbox payload model takes its class name in 0.46.0 {#0-45-outbox-subclass-topic}

A payload model takes its outbox topic from `__outbox_topic__`, otherwise
from its class name. Until 0.46.0, a subclass with no `__outbox_topic__` of
its own takes the topic of its parent. Its messages then reach the parent's
handler, decoded as the parent model, and it can have no handler of its own.

Such a model warns with `Grelmicro046Warning` at each line that registers
a handler for it or publishes it. The warning names the model, the topic
and the parent. From 0.46.0 the model takes its class name.

```python
from pydantic import BaseModel


class OrderPlaced(BaseModel):
    __outbox_topic__ = "billing.order_placed"

    order_id: int


# Before: warns, and takes "OrderPlacedV2" in 0.46.0
class OrderPlacedV2(OrderPlaced):
    coupon: str


# After: keeps the topic, the same in 0.46.0
class OrderPlacedV2(OrderPlaced):
    __outbox_topic__ = "billing.order_placed"

    coupon: str
```

Set `__outbox_topic__ = "OrderPlacedV2"` instead to give the model a topic
and a handler of its own now.

A parent that is not a model warns the same way, such as a mixin that only
sets `__outbox_topic__`. Every model built on it shares one topic, so set
`__outbox_topic__` on each model.

A parametrized generic model such as `Event[int]` is checked as `Event`. It
warns when `Event` inherits its topic, and the warning names `Event`, the
topic it takes from 0.46.0.

A parametrized generic model with no `__outbox_topic__` on `Event` or a
parent is stored under `Event[int]` today. From 0.46.0 it takes `Event`, so
`Event[int]` and `Event[str]` share one topic. It warns with
`Grelmicro046Warning` the same way. Set `__outbox_topic__` on `Event` to pick
one topic for every parametrization now. To keep a topic for each
parametrization, publish a subclass that sets it.

```python
from pydantic import BaseModel


# Before: warns, and Event[int] takes "Event" in 0.46.0
class Event[T](BaseModel):
    value: T


# After: keeps the topic, the same in 0.46.0
class IntEvent(Event[int]):
    __outbox_topic__ = "Event[int]"
```

Messages already stored keep their topic, so they still reach the parent's
handler, in 0.45 and after the switch. A message published under the new
topic stays pending until a handler for that topic runs, so deploy the
handler before the model that publishes under it.

### A reused key with a different body is refused in 0.46.0 {#0-45-fingerprint-body}

Until 0.46.0, `fingerprint_body` defaults to `False`. A key reused with a
different body then replays the first response, so the second request is
never run and the client is told it succeeded. From 0.46.0 it defaults to
`True`, and that request gets `422`, as the
[Idempotency-Key header draft](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/)
asks.

Left out, `IdempotentRequests` warns with `Grelmicro046Warning` where it is
built, and so does an `IdempotencyMiddleware` added by hand. Either value
silences the warning.

- `fingerprint_body=True` adopts the check now, so the switch in 0.46.0
  changes nothing.
- `fingerprint_body=False` keeps the replay, now and after 0.46.0.

```python
from grelmicro import Grelmicro
from grelmicro.http import IdempotentRequests

# Before: warns, and answers 422 to a reused key with a new body in 0.46.0
micro = Grelmicro(uses=[IdempotentRequests()])

# After: checks the body now, the same in 0.46.0
micro = Grelmicro(uses=[IdempotentRequests(fingerprint_body=True)])
```

`IdempotentRequestsConfig(fingerprint_body=...)` and
`GREL_IDEMPOTENT_REQUESTS_FINGERPRINT_BODY` silence it too.

The check buffers the request body before the handler runs, up to
`max_body_size`. From 0.46.0, a covered route sent a larger body answers
`413` instead of running the handler. To keep large bodies running, raise
`max_body_size`, keep the check off with `fingerprint_body=False`, or leave
the route out with `exclude=`.

```python
from grelmicro.http import IdempotentRequests

# Checks the body everywhere except the upload routes
IdempotentRequests(fingerprint_body=True, exclude=("/uploads/*",))
```

A response stored before the check was on carries no hash, so a reused key
replays it until it expires.

### A Sentinel URL holds hosts, a name and an index {#0-45-9-sentinel-url}

From 0.45.9, only the master name and the database index can follow the hosts
of a `redis+sentinel://` or `valkey+sentinel://` URL. One with a `?` query, a
`#` fragment or an `@` there raises `SettingsValidationError` when the provider
is built.

Before, it depended on where the `?` or the `#` stood:

- After the master name, the text was read as part of the name.
- Between the hosts and the `/`, the text was dropped and the URL worked.
- After the database index, the URL was already refused.

```python
from grelmicro.providers.redis import RedisProvider

# Before: looked for a master named "mymaster?db=1"
RedisProvider("redis+sentinel://h1:26379/mymaster?db=1")

# After
RedisProvider("redis+sentinel://h1:26379/mymaster/1")
```

A master name that holds one of these characters goes to the factory:

```python
RedisProvider.sentinel(sentinels=[("h1", 26379)], service_name="cache@eu")
```

### A provider raises `SettingsValidationError` for a bad URL {#0-45-9-provider-errors}

From 0.45.9, these cases raise `SettingsValidationError`, like every other bad
setting:

| Case | Before |
|---|---|
| Separate settings such as `REDIS_HOST` and `REDIS_PASSWORD` that make no valid URL | `pydantic.ValidationError` |
| A Redis or Valkey URL the client library cannot read, or one with an invalid port | `ValueError` |
| A Postgres URL that asyncpg cannot read, when the provider opens | `ValueError` |

`SettingsValidationError` is a `ValueError`, so `except ValueError` keeps
working. Replace `except ValidationError`:

```python
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.redis import RedisProvider

try:
    provider = RedisProvider()
except SettingsValidationError:
    ...
```

### `safe_url` masks a query to its end {#0-45-9-safe-url}

From 0.45.9, `safe_url`, `repr()` and the other places that show a URL mask a
query or a fragment from its first credential to its end:
`?token=abc&region=eu` shows as `?token=***`. The rest of a URL shows as you
wrote it. When several hosts each carry a password, only the last host shows.

The connection does not change. Update a test or a log filter that compares
the shown text.

### Newer minimum versions {#0-45-9-minimum-versions}

From 0.45.9, grelmicro needs these versions, because older ones have known
security advisories:

| Installed with | Needs |
|---|---|
| `grelmicro` | `anyio` 4.14.2 |
| `grelmicro[yaml]` | `pyyaml` 6.0.5 |
| `grelmicro[opentelemetry]` | OpenTelemetry API, SDK and OTLP exporters 1.45.2, Prometheus exporter 0.66b2 |
| `grelmicro[instrumentation]` | OpenTelemetry instrumentations 0.66b2 |

An application that pins an older version of one of them does not resolve.
Raise the pin.

Full list: [0.45.0 in the changelog](changelog.md#0450-2026-11-24)

## 0.44

### Changes that do not raise {#0-44-silent}

- A mode field such as `MetricsConfig.exporter` or `LogConfig.level` reads back as a plain `str`, not as its old enum member. `==`, `str()` and the JSON dump are unchanged. [Compare with the string](#0-44-mode-strings).
- A `HealthChecks` with no `provider_checks=` beside a Provider shows each Provider in `/healthz` as a non-critical `provider:{short_name}` check. `/readyz` is unchanged. [Pick a mode](#0-44-provider-checks).
- A `HealthChecks` with no `provider_checks=`, entered with `async with` inside an open app rather than listed in `uses=`, now registers a check for each Provider on that app. [Pick a mode](#0-44-provider-checks).
- Under `micro.fake()`, a `HealthChecks` with no `provider_checks=` now shows one `provider:memory` check for the fake's store, whichever Provider the app lists. [Pick a mode](#0-44-provider-checks).
- `LogConfig.format` still reads back in uppercase, such as `"JSON"`. Comparing it with a format name now warns with `Grelmicro045Warning`. From 0.45.0 it reads back in lowercase, such as `"json"`. [Compare in any case](#0-44-log-format-case).
- The built-in log formats are spelled in lowercase. Type checkers still accept `LogFormat` values in uppercase, such as `"JSON"`, until 0.45.0. [Compare in any case](#0-44-log-format-case).
- `HealthChecks(provider_checks=None)` now means `"report"` (0.43: none) and warns with `Grelmicro045Warning`. It is removed in 0.45.0. [Omit the argument for `"report"`, or pass `"off"` to register none](#0-44-provider-checks).
- `@cached(lock="host")` and `lock="cluster"` are checked when the app opens. A fold with no `Coordination`, or one whose lock backend falls short, now warns with `BackendScopeWarning` on startup, in `staging` and `production` too. A miss behaves as in 0.43. [Register a `Coordination`](#0-44-cached-lock-scope).
- A `GREL_*` variable such as `GREL_OPS_PORT`, set while `GREL_ENV_LOAD` is unset, is now read. 0.43 ignored it and warned with `EnvLoadDefaultWarning`. [Set `GREL_ENV_LOAD=0` to keep it unread](#0-44-env-load-default).
- `EnvLoadDefaultWarning` is no longer emitted. Reading it warns with `Grelmicro045Warning`, and it is removed in 0.45.0. [Filter on `EnvLoadOffWarning`](#0-44-env-load-default).
- A name that `grelmicro.integrations.fastapi`, `grelmicro.integrations.starlette` or `grelmicro.integrations.litestar` only imported in 0.43, such as `RateLimiter` or `ErrorResponses`, still imports and now warns with `Grelmicro045Warning`. It leaves the module in 0.45.0. Import it from the module the warning names, such as `grelmicro.resilience`. `AdmissionError` from `grelmicro.security.bans` and `GrelmicroError` from `grelmicro.security.jwt` work the same way. Import them from `grelmicro.errors`.
- `gate-backend` stays a warning in `staging` and `production`. It says the check fails there from 0.45.0 and warns with `Grelmicro045Warning`. [Give each gated task a backend](diagnostics.md#gate-backend).

### Changes that raise {#0-44-raising}

- `MetricsExporterType`, `TraceExporterType`, `TraceProcessorType`, `TraceSamplerType`, `LogLevelType`, `LogFormatType`, `LogBackendType` and `LogSerializerType` are removed. [Pass the string](#0-44-mode-strings).
- `.value` and `.name` on a mode field raise `AttributeError`. [Compare with the string](#0-44-mode-strings).
- `HealthChecks(auto_health=)` and `HealthChecks.from_config(auto_health=)` raise `TypeError`. [Pass `provider_checks=`](#0-44-provider-checks).
- `GREL_ENVIRONMENT=Production`, or any tier in another case, declares that tier and no longer warns. In `staging` and `production` an unmet backend scope then raises `BackendScopeError` at startup. [Check the 0.43 warning](#0-43-environment-case).
- A `GREL_*` variable with an invalid value, such as `GREL_OPS_PORT=abc`, raises `SettingsValidationError` when the component is built, since the variable is now read. [Fix the variable or set `GREL_ENV_LOAD=0`](#0-44-env-load-default).

### A mode field is a plain string {#0-44-mode-strings}

The mode enums are gone. Pass the string and compare with the string. A
choice still matches in any case.

```python
from grelmicro.metrics import Metrics
from grelmicro.metrics.config import MetricsConfig

# Before
from grelmicro.metrics import MetricsExporterType

Metrics(exporter=MetricsExporterType.PROMETHEUS)
MetricsConfig().exporter.value == "auto"

# After
Metrics(exporter="prometheus")
MetricsConfig().exporter == "auto"
```

To annotate a value of your own, use the type that
[replaces each enum](#0-43-mode-strings), such as `MetricsExporter`.

### `provider_checks` defaults to `"report"` {#0-44-provider-checks}

`HealthChecks()` registers a non-critical check for each Provider on the app.
A down backend shows in `/healthz` and leaves `/readyz` at 200. The
`auto_health=` argument is gone.

```python
from grelmicro.health import HealthChecks

# Before
HealthChecks(auto_health=True)
HealthChecks(auto_health=False)
HealthChecks()  # no provider checks
HealthChecks(provider_checks=None)  # no provider checks

# After
HealthChecks(provider_checks="require")
HealthChecks(provider_checks="off")
HealthChecks(provider_checks="off")  # keeps no provider checks
HealthChecks(provider_checks="off")  # keeps no provider checks
```

`provider_checks=None` now means `"report"` and warns with
`Grelmicro045Warning`. It is removed in 0.45.0. Omit the argument for
`"report"`, or pass `provider_checks="off"` to register none.

### A log format is spelled in lowercase {#0-44-log-format-case}

The built-in formats are spelled `auto`, `json`, `logfmt`, `text` and
`pretty`. Input still matches in any case, so `format="JSON"` and
`GREL_LOG_FORMAT=JSON` keep working.

`LogConfig.format` reads back as `"JSON"` in 0.44 and as `"json"` from
0.45.0. A comparison with a format name, such as `config.format == "JSON"`,
warns. Compare in any case, and the code works in both releases:

```python
from grelmicro.log import configure

config = configure(format="json")

# Before: warns, and turns false in 0.45.0
if config.format == "JSON":
    ...

# After
if config.format.lower() == "json":
    ...
```

A custom loguru template reads back as written and never warns.

`config.format` is a `str` subclass in 0.44, so `isinstance(config.format, str)`
holds but `type(config.format) is str` does not. From 0.45.0 it is a plain `str`.

`LogFormat` lists both spellings until 0.45.0, so a value annotated
`LogFormat` such as `"JSON"` still passes the type checker. An exhaustive
`match` on a `LogFormat` that ends in `assert_never` now needs the lowercase
cases too:

```python
from typing import assert_never

from grelmicro.log import LogFormat


def describe(value: LogFormat) -> str:
    match value:
        case "JSON" | "json":
            return "one JSON object per line"
        case "LOGFMT" | "logfmt":
            return "key=value pairs"
        case "TEXT" | "text" | "PRETTY" | "pretty" | "AUTO" | "auto":
            return "for humans"
        case _:
            assert_never(value)
```

### `@cached(lock=...)` is checked on startup {#0-44-cached-lock-scope}

`@cached(lock="host")` and `lock="cluster"` fold misses through the lock
backend of the app's `Coordination`. The backend check now reads that lock
backend when the app opens, not on the first miss. `micro.describe()` and
`grelmicro check` report it as `backend-scope`.

A fold with no `Coordination`, or one whose lock backend reaches less far
than `lock`, warns with `BackendScopeWarning` on startup. That holds with no
tier declared and in `staging` and `production`. A miss behaves as in 0.43.
With no `Coordination` it raises `OutOfContextError`. With a lock backend that
falls short, it raises `BackendScopeError` in `staging` and `production`, and
warns and computes the value with no tier declared.

Any app opened in the process reports a decorated fold, and `lock="process"`
or a `Coordination` that reaches far enough silences it. Register a
`Coordination` that reaches far enough:

```python
# Before: warns on startup, raises OutOfContextError on a miss
micro = Grelmicro(uses=[Cache(redis)])

# After
micro = Grelmicro(uses=[Cache(redis), Coordination(redis)])
```

Or pass `lock="process"` to fold misses in each process only.

### `GREL_*` variables are read by default {#0-44-env-load-default}

Every `GREL_*` field is read unless `GREL_ENV_LOAD=0`. A variable set while
`GREL_ENV_LOAD` is unset now applies, with no warning. An app that already set
`GREL_ENV_LOAD=1` or `GREL_ENV_LOAD=0` behaves as in 0.43.

```sh
# 0.43: warns, GREL_OPS_PORT is not read
# 0.44: GREL_OPS_PORT is read
GREL_OPS_PORT=9100

# Keep ignoring every GREL_* field, in 0.43 and 0.44
GREL_ENV_LOAD=0
```

A variable with an invalid value, such as `GREL_OPS_PORT=abc`, now raises
`SettingsValidationError` when the component is built. Fix the value, or unset
the variable.

`env_load=False` on one component keeps its fields unread. A keyword argument
still beats the variable. Provider variables such as `POSTGRES_URL` are read
as before.

`GREL_ENV_LOAD=0` still reports each variable it leaves unread, with
`EnvLoadOffWarning`. Filter on that category, not on `EnvLoadDefaultWarning`:

```toml
# Before
filterwarnings = ["ignore::grelmicro.EnvLoadDefaultWarning"]

# After
filterwarnings = ["ignore::grelmicro.EnvLoadOffWarning"]
```

Full list: [0.44.0 in the changelog](changelog.md#0440-2026-10-27)


## 0.43

### Changes that do not raise {#0-43-silent}

- A mode field such as `MetricsConfig.exporter` or `LogConfig.level` still reads back as its enum member, which equals the string. From 0.44.0 it reads back as a plain `str`, so `.value`, `.name` and `is` against a member stop working. `.value` and `.name` now warn with `GrelmicroFutureWarning`. [Compare with the string](#0-43-mode-strings).
- `MetricsExporterType`, `TraceExporterType`, `TraceProcessorType`, `TraceSamplerType`, `LogLevelType`, `LogFormatType`, `LogBackendType` and `LogSerializerType` warn with `GrelmicroFutureWarning` and are removed in 0.44.0. Type checkers report them as deprecated. [Pass the string](#0-43-mode-strings).
- `GREL_ENVIRONMENT=Production`, or any tier in another case, still reads as undeclared and now also warns with `GrelmicroFutureWarning`. From 0.44.0 it declares that tier. [Spell the tier in lowercase](#0-43-environment-case).
- A `GREL_*` variable such as `GREL_OPS_PORT`, set while `GREL_ENV_LOAD` is unset, is still not read and now warns with `EnvLoadDefaultWarning`, a `GrelmicroFutureWarning` that is also an `EnvLoadOffWarning`, so a filter on `EnvLoadOffWarning` still silences it. From 0.44.0 it is read. [Set `GREL_ENV_LOAD`](#0-43-env-load-default).
- `HealthChecks(auto_health=True)` and `auto_health=False` still work and now warn with `GrelmicroFutureWarning`, and type checkers report them as deprecated. `auto_health=` is removed in 0.44.0. [Pass `provider_checks=`](#0-43-provider-checks).
- A `HealthChecks` with no `provider_checks=` beside a Provider still registers no provider checks, and now warns with `GrelmicroFutureWarning` on startup. From 0.44.0 it shows each Provider in `/healthz`. [Pass `provider_checks=`](#0-43-provider-checks).
- A choice in another case is accepted where it used to be refused, such as `requires="Cluster"`, `lock="Process"`, `gate="Claim"` or `environment="Production"`. [Nothing to change](#0-43-mode-strings).

### A mode is a string {#0-43-mode-strings}

An argument that picks a mode takes a string, matched in any case. The
enum each one took before still works in 0.43 and warns.

```python
from grelmicro.log import configure
from grelmicro.metrics import Metrics

# Before
from grelmicro.log import LogBackendType, LogFormatType
from grelmicro.metrics import MetricsExporterType

Metrics(exporter=MetricsExporterType.PROMETHEUS)
configure(backend=LogBackendType.LOGURU, format=LogFormatType.JSON)

# After
Metrics(exporter="prometheus")
configure(backend="loguru", format="json")
```

Until 0.44.0 a field reads back as the old enum member, which equals the
string. Compare with the string, `config.exporter == "prometheus"`, and the
code keeps working when the field becomes a plain `str`. To annotate a value
of your own, use the type that replaces each enum:

| Before | After |
| --- | --- |
| `grelmicro.metrics.MetricsExporterType` | `grelmicro.metrics.MetricsExporter` |
| `grelmicro.trace.TraceExporterType` | `grelmicro.trace.TraceExporter` |
| `grelmicro.trace.TraceProcessorType` | `grelmicro.trace.TraceProcessor` |
| `grelmicro.trace.TraceSamplerType` | `grelmicro.trace.TraceSampler` |
| `grelmicro.log.LogLevelType` | `grelmicro.types.LogLevel` |
| `grelmicro.log.LogFormatType` | `grelmicro.log.LogFormat` |
| `grelmicro.log.LogBackendType` | `grelmicro.log.LogBackend` |
| `grelmicro.log.LogSerializerType` | `grelmicro.log.LogSerializer` |

`GREL_LOG_LEVEL=info` still reads as `INFO`. Every other choice now matches in
any case too, such as `requires=`, `lock=`, `gate=` and `environment=`.
`GREL_ENVIRONMENT` is the exception until 0.44.0, see below.

### A tier in another case warns {#0-43-environment-case}

`GREL_ENVIRONMENT=Production` reads as undeclared, as before, and now also
warns with `GrelmicroFutureWarning`. From 0.44.0 it declares `production`.
In `staging` and `production` an unmet backend scope then raises
`BackendScopeError` at startup, so check the warning before upgrading.
The `environment=` argument already matches in any case: it used to raise
on `"Production"`, so accepting it changes no app that started.

```sh
# Before: warns, reads as undeclared
GREL_ENVIRONMENT=Production

# After: declares the tier now, and the same in 0.44.0
GREL_ENVIRONMENT=production
```

### `GREL_*` variables are read by default from 0.44.0 {#0-43-env-load-default}

A `GREL_*` variable set while `GREL_ENV_LOAD` is unset is not read, as
before, and now warns with `EnvLoadDefaultWarning` once per variable. From
0.44.0 every `GREL_*` field is read by default, so that variable then applies.
Set `GREL_ENV_LOAD` to choose now, and the warning stops:

```sh
# Before: warns, GREL_OPS_PORT is not read
GREL_OPS_PORT=9100

# Read it now, the same as 0.44.0
GREL_ENV_LOAD=1
GREL_OPS_PORT=9100

# Or keep ignoring every GREL_* field, in 0.43 and 0.44.0
GREL_ENV_LOAD=0
```

`env_load=True` or `env_load=False` on one component chooses for that
component only. Provider variables such as `POSTGRES_URL` are read as before.

### `auto_health` is renamed to `provider_checks` {#0-43-provider-checks}

`HealthChecks(provider_checks=)` picks the check registered for each Provider on
the app. `"report"` shows it in `/healthz` and leaves `/readyz` alone,
`"require"` fails `/readyz` while the backend is down, and `"off"` registers
none. `auto_health=` still works in 0.43, warns, and is removed in 0.44.0.

```python
from grelmicro.health import HealthChecks

# Before
HealthChecks(auto_health=True)
HealthChecks(auto_health=False)

# After
HealthChecks(provider_checks="require")
HealthChecks(provider_checks="off")
```

Left unset, `provider_checks=` registers nothing, as before, and warns on startup
when the app has a Provider it would check. From 0.44.0 it defaults to
`"report"`. Pass `provider_checks="off"` to keep the current behavior, or
`provider_checks="report"` to show each Provider in `/healthz` now.

Full list: [0.43.0 in the changelog](changelog.md#0430-2026-10-25)

## 0.42

### Changes that do not raise {#0-42-silent}

- A `cron` task with no `gate=` runs each fire on every worker. [Pass `gate="claim"`](#0-42-task-gate).
- A gated task with no backend reports a coordination error and runs nothing. [Register a `Coordination`](#0-42-task-gate).
- Sliding window limits and lockouts start empty, and a caller gets up to twice its limit while 0.41 and 0.42 workers overlap. [Keep the overlap short](#0-42-rolling-deploy).
- Redis leader election and a task with a derived lock name do not see a 0.41 worker. [Stop every 0.41 worker first](#0-42-rolling-deploy).
- `keep_delivered=1` keeps outbox rows for one second, not for good. [Write `None`](#0-42-durations).
- `TTLCache.get_or_set` folds concurrent misses in one process, not across replicas. [Pass `lock="cluster"`](#0-42-fold-scope).
- `CachedResponses` folds concurrent misses in one process, not across replicas. [Pass `lock="cluster"`](#0-42-idempotency-lock).
- The response cache, idempotency and conditional requests answer at the route. A URL no route answers is neither cached nor replayed. [Declare the route](#0-42-answered-at-route).
- A cache, idempotency or conditional middleware added by hand reads no route. [Register the component](#0-42-hand-added).
- An integration without the route hooks declares no route. [Ship both hooks](#0-42-route-hooks).
- The `grelmicro.lock.renewals` metric is now `grelmicro.lock.extensions`. [Follow the `extend()` rename](#0-42-lock-extend).
- A task named after a function whose name is not a valid lock name locks under a `task-` name, which is also its metric label. [Update the lock name](#0-42-lock-names).
- The default idempotency key follows the checks each route declares. More routes stop replaying across callers, and a FastAPI route with only grelmicro's own dependencies now replays. [Pass a key function](changelog.md#0420-2026-10-19).
- A Litestar handler with a guard, a dependency, a hook or middleware is never cached. [Nothing to change](changelog.md#0420-2026-10-19).
- On FastAPI, `http.server.duration` in milliseconds becomes `http.server.request.duration` in seconds, and the body size metrics are gone. FastAPI records the request spans and metrics itself. [Read `http.server.request.duration`, in seconds](changelog.md#0420-2026-10-19).
- On FastAPI, `OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_*` and `OTEL_SEMCONV_STABILITY_OPT_IN` no longer apply to requests. [Remove the variables](changelog.md#0420-2026-10-19).
- An access log added by hand names no route. A request answered before routing, such as a cached response, records a span with no route. [Register it with `micro.install(app)`](changelog.md#0420-2026-10-19).
- A token with no `sub`, a `typ` other than `JWT`, `JOSE` or `at+jwt`, or a `cnf` claim is rejected. A `malformed` token no longer counts toward a ban. [Issue tokens with `sub` and a plain `typ`](changelog.md#0420-2026-10-19).
- `grelmicro check` and `micro.describe(app)` list the routes the integration declares, so some rows change name, split per method or disappear. [Nothing to change](changelog.md#0420-2026-10-19).
- In 0.42.0 and 0.42.1, `GREL_CIRCUITBREAKER_{NAME}_IGNORE_EXCEPTIONS` and `GREL_SHIELD_{NAME}_TIMEOUT_ERRORS` are ignored without an error. From 0.42.2 they raise. [Rename the variable to `_WHEN`](#0-42-when).
- In 0.42.0 and 0.42.1, `GREL_IDEMPOTENT_REQUESTS_WAIT_TIMEOUT` and `GREL_IDEMPOTENT_REQUESTS_{NAME}_WAIT_TIMEOUT` are ignored without an error. From 0.42.2 they raise. [Rename the variable to `_MAX_WAIT`](#0-42-max-wait).
- A `HEAD` is answered from the stored `GET` only on a route that answers both, and a `HEAD` route of its own runs its handler. [Declare the route](#0-42-answered-at-route).
- With `Trace` or `Metrics` registered, FastAPI no longer exports anything itself, and its log records are not exported. [Export through `Trace` and `Metrics`](changelog.md#0420-2026-10-19).
- On FastAPI, a request span follows the semantic conventions 1.44 instead of 1.11. It has `fastapi.dependencies`, `fastapi.endpoint` and `fastapi.serialization` children instead of `send` and `receive`, and a WebSocket span is named like `WS /ws/{room}`. [Update trace queries](changelog.md#0420-2026-10-19).
- On FastAPI, the access record names the route FastAPI's own request span names, for a slash redirect, a frontend route, a mounted app, a `Host` route and a prefix a proxy stripped. [Update log filters](changelog.md#0420-2026-10-19).
- On a plain Starlette app, `http.route` carries the route template in the access log and security events. [Update log filters](changelog.md#0420-2026-10-19).
- `grelmicro check`, `micro.describe(app)` and `CachedResponses` match an `include=` URL one path segment per parameter, whatever its converter, so `/items/abc` names `/items/{item_id:int}`. [Check the `include=` patterns](changelog.md#0420-2026-10-19).
- `ClientBannedError` is an `AdmissionError` carrying `retry_after`, and `ErrorResponses` answers it `429` with a `Retry-After` header. [Catch it as an `AdmissionError`](changelog.md#0420-2026-10-19).
- From 0.42.1, on Starlette, a route under a `Mount` names every mount, such as `/mm/r/a` instead of `/mm/a`. [Update route filters](changelog.md#0421-2026-10-19).

### Changes that raise {#0-42-raising}

- A float duration is refused, and `every(seconds=...)` and `misfire_grace_seconds=` are renamed. [Pass whole seconds or a `timedelta`](#0-42-durations).
- `every` and `cron` refuse `lock=` and `leader=`, and a `TaskLock` gate that holds for less than the interval is refused. [Pass `gate=`](#0-42-task-gate).
- `ignore_exceptions=`, `timeout_errors=` and the bare `@shield` are gone, and a Shield requires `when=`. [Pass `when=`](#0-42-when).
- A Shield refuses to build while `GREL_SHIELD_{NAME}_PROFILE` or `GREL_SHIELD_PROFILE` is set. [Choose the preset in code](#0-42-shield-profile-env).
- From 0.42.2, with env reads on, `GREL_CIRCUITBREAKER_{NAME}_IGNORE_EXCEPTIONS` and `GREL_SHIELD_{NAME}_TIMEOUT_ERRORS` raise `SettingsValidationError`, at construction and on a reload. [Rename the variable to `_WHEN`](#0-42-when).
- From 0.42.2, with env reads on, `GREL_IDEMPOTENT_REQUESTS_WAIT_TIMEOUT` and `GREL_IDEMPOTENT_REQUESTS_{NAME}_WAIT_TIMEOUT` raise `SettingsValidationError`, at construction and on a reload. [Rename the variable to `_MAX_WAIT`](#0-42-max-wait).
- `metrics_router` no longer imports from `grelmicro.metrics`. [Import from `grelmicro.integrations.fastapi`](#0-42-metrics-router-moved).
- The `document_*` functions are removed. [Register the component](#0-42-document-functions).
- `CachedResponsesMiddleware(policies=...)` is removed. [Drop it](#0-42-hand-added).
- `CacheError` is removed. [Delete the `except CacheError:` block](#0-42-cache-error).
- `lock=` refuses `"local"`, `True` and `False`, and `"host"` or `"cluster"` with no lock backend raises `OutOfContextError`. [Name the fold scope](#0-42-fold-scope).
- `wait_timeout=` is renamed `max_wait=`, and `BulkheadConfig(max_wait=None)` is refused. [Pass `max_wait=`](#0-42-max-wait).
- `Idempotency` and `IdempotentRequests` with no lock backend raise `BackendScopeError` in `staging` and `production`. [Register a lock backend](#0-42-idempotency-lock).
- `TaskLock.refresh()` is renamed `extend()`, and a failed extension raises `LockExtendError`. [Follow the `extend()` rename](#0-42-lock-extend).
- A string passed to `key=` raises `TypeError`, and `key_maker=` is gone. [Pass `key_template=` or `key=`](#0-42-key-function).
- A `TaskLock` with no name raises when entered, and an invalid lock or task name is refused. [Update the lock name](#0-42-lock-names).
- Provider methods end in `_backend`, and a custom `Provider` with the old names fails at class definition. [Call `lock_backend()`](#0-42-backend-names).
- grelmicro needs Python 3.14, FastAPI 0.142.1, Starlette 1.7 and higher dependency floors. [Upgrade Python and the dependencies](changelog.md#0420-2026-10-19).
- The JWT API changes: `JWTKey.pem()`, `.secret()` and `.jwk()` build a key, `JWTVerifier.keys()` and `.jwks()` build a verifier, `audience` is required, and `JWKSVerifier`, `bans=` and `client=` are gone. [Use the new factories](changelog.md#0420-2026-10-19).
- A pattern holding a backend of its own goes through the backend check, and `IdempotentRequests` refuses a memory `Cache` in `production`. [Register a shared backend or pass `requires="process"`](changelog.md#0420-2026-10-19).
- `CachedResponse()` on a route that runs a check of its own fails install. [Drop `CachedResponse()` from that route](changelog.md#0420-2026-10-19).
- From 0.42.1, `Grelmicro(uses=[p1, p2])` raises `AmbiguousProviderError` when the app opens, not at construction, and `micro.use(p1)` then `micro.use(p2)` raises it too. A component of a kind a provider default holds raises `ComponentAlreadyRegisteredError` once the defaults are registered. [Name the component for each kind](changelog.md#0421-2026-10-19).

### A stored duration is whole seconds or a `timedelta` {#0-42-durations}

A lease, a TTL, a task schedule and a circuit breaker reset timeout
take whole seconds as an `int`, or a `timedelta`. A float is refused,
`60.0` included. Each config reads the value back as a `timedelta`.

```python
from datetime import timedelta

from grelmicro.coordination import Lock

# Before
tasks.every(seconds=0.5)
tasks.cron("0 * * * *", misfire_grace_seconds=600)
Lock("cart", lease_duration=0.5)

# After
tasks.every(interval=timedelta(milliseconds=500))
tasks.cron("0 * * * *", gate="claim", misfire_grace=600)
Lock("cart", lease_duration=timedelta(milliseconds=500))
```

From an environment variable, a duration reads whole seconds (`"60"`) or an
ISO 8601 duration (`"PT0.5S"`). A decimal such as `"0.5"` is refused. A method
or decorator argument, such as `cached(ttl=...)`, refuses text.

What moved:

- **Task**: `every(seconds=...)` is now `every(interval=...)`, and cron
  `misfire_grace_seconds` is now `misfire_grace`. The old names are gone.
- **Coordination**: `lease_duration` on `Lock`, `ReadWriteLock`,
  `LeaderElection` and `TaskLock`, `renew_deadline` on `LeaderElection`, and
  `min_hold_duration` on `TaskLock`.
- **Cache**: `TTLCacheConfig.ttl`, `Cache.ttl`, `cached(ttl, stale_ttl)`, and
  the `ttl` and `stale_ttl` of `TTLCache.set`, `.get_or_set` and `.set_many`.
- **HTTP**: `IdempotencyConfig.ttl`, `CachedResponsesConfig.ttl` and its
  per-path `include` TTLs, and `CachedResponse(ttl)`.
- **Rate limiter**: the sliding window `window`.
- **Circuit breaker**: `reset_timeout` on `CircuitBreaker.consecutive_count`
  and `ConsecutiveCountConfig`.
- **Security**: `ClientBans` `window` and `duration`, and `JWTVerifier` `ttl` and `cache_ttl` (`0` still turns the cache off).
- **Outbox**: `lease_duration`, `keep_delivered` and `purge(older_than=...)`.
  `keep_delivered` takes no bool. Write `0` for `False` (delete on delivery)
  and `None` for `True` (keep for good). `keep_delivered=1` now means one
  second, where it used to become `True` and keep rows for good. From an
  environment variable, write `0` or `none`. Bool spellings such as `"true"`
  are refused, and `"1"` means one second too. `purge(older_than=0)` purges
  every delivered and dead row.
- **Log and health**: `DuplicateFilter` `ttl`, and `HealthChecks` `cache_ttl` (`0` still turns the cache off).

A backend of your own takes each lease, TTL or cool-down as a `timedelta`: the
`LockBackend`, `ReadWriteLockBackend`, `LeaderElectionBackend` and
`CacheBackend` protocols, `CircuitBreakerStrategy.transition(cool_down)`, and
`LeaderRecord.lease_duration`. An `OutboxBackend` takes `claim(lease=...)` as
a `timedelta`, and `purge` takes `older_than` as a `timedelta` instead of
`before_seconds`.

Redis leader election stores its record under new `le_us:` keys, so a leader
on the previous version is not seen. Upgrade every worker at once, as
[State and rolling deploys](#0-42-rolling-deploy) explains.

### State and rolling deploys {#0-42-rolling-deploy}

Four kinds of stored state move to new keys in 0.42. During a rolling or
blue/green deploy, old and new workers share the backend, but each version
reads and writes only its own keys.

| State | 0.41 | 0.42 | While both versions run |
|---|---|---|---|
| Sliding window rate limit, on Redis, Postgres and SQLite | keys under `gcra:`, Postgres `<table>_gcra_*` functions | keys under `gcra_us:`, Postgres `<table>_gcra_us_*` functions | Each version counts on its own, so a caller gets up to twice the limit. A caller locked out on 0.41 starts with a full budget on 0.42. |
| Redis leader election | record under `<name>` | record under `le_us:<name>` | Each version elects its own leader. |
| An interval task whose function name is not a valid lock name | lock named `__main__:job` | lock named `task-__main__:job`, see [lock names](#0-42-lock-names) | The task runs once per version. |
| A cached response on a route that declares its protection | key without the route's protection | key under the route's protection | Each such response is cached again, and each version serves its own copies. |

A token bucket keeps its keys.

For leader election and an interval task with a derived lock name, stop every
0.41 worker before the first 0.42 worker starts.

For a sliding window, the doubled budget lasts as long as the overlap. grelmicro
ships no migration for the old counts, because they count a different unit. If
a sliding window guards a security budget, such as failed sign-ins, expect
every lockout to clear at the upgrade and keep the overlap short. The old Redis
keys expire on their own within one window. The old Postgres and SQLite rows
stay, as do the old Postgres functions. Once no 0.41 worker runs, you can
delete them. With the default table and an empty `prefix`:

```sql
DELETE FROM grelmicro_rate_limiter WHERE substr(key, 1, 5) = 'gcra:';
```

With a `prefix`, put it before `gcra:` and count the whole string, such as
`substr(key, 1, 9) = 'app:gcra:'`. Avoid `LIKE`, where a `_` in the prefix
matches any character.

### One `gate=` for which workers run a task {#0-42-task-gate}

`every` and `cron` take `gate=` instead of `lock=` and `leader=`, and both run on
every worker by default. A cron task used to claim each fire whenever a
`Coordination` component was wired. Pass `gate="claim"` to keep that:

```python
# Before
@tasks.every(seconds=3600, lock=TaskLock(lease_duration=7200))
@tasks.every(seconds=60, leader=election)
@tasks.cron("0 3 * * *")

# After
@tasks.every(interval=3600, gate="claim")
@tasks.every(interval=60, gate=election)
@tasks.cron("0 3 * * *", gate="claim")
```

`gate="claim"` holds the claim for the whole interval, which the old
`lock=TaskLock(...)` did not: its one-second hold let replicas with offset
timers each run their own tick. A `TaskLock` you still pass as the gate needs a
`min_hold_duration` of at least `interval`.

A gated task with no backend reports a coordination error on every fire
instead of running on every worker. Register a `Coordination` component, or
drop the gate when every worker should run it.

In 0.42.0, a cron task with no `gate=` runs each fire on every worker and
nothing reports it. Pass `gate="claim"` to keep one worker per fire. From
0.42.1, such a task warns [`ungated-cron`](diagnostics.md#ungated-cron) when it
starts beside a schedule backend. Pass `gate=None` to keep every worker on
purpose.

### Every resilience pattern takes `when=` {#0-42-when}

`CircuitBreaker` and `Shield` name the errors they react to with `when=`, like
`Retry` and `Fallback`. It takes an exception class, a tuple of classes, a
predicate or a `Match`.

A breaker's `when=` names the errors that count as failures, and every
`Exception` counts by default. An error you ignored becomes an exclusion:

```python
# Before
CircuitBreaker.consecutive_count("payments", ignore_exceptions=ValidationError)

# After
CircuitBreaker.consecutive_count(
    "payments", when=Match.not_exception(ValidationError)
)
```

A Shield's `when=` names the errors that count as transient, and it is
required. `TimeoutError` still always counts:

```python
# Before
@shield.api(timeout_errors=(httpx.TimeoutException,))
async def fetch(url: str) -> bytes: ...


# After
@shield.api(when=httpx.TimeoutException)
async def fetch(url: str) -> bytes: ...
```

The bare `@shield` is gone, because it had no way to take `when=`. Name a
preset and the errors instead:

```python
# Before
@shield
async def ping() -> None: ...


# After
@shield.api(when=TimeoutError)
async def ping() -> None: ...
```

The same rename applies to `ConsecutiveCountConfig`, the Shield profile
configs and the environment: `GREL_CIRCUITBREAKER_{NAME}_IGNORE_EXCEPTIONS`
and `GREL_SHIELD_{NAME}_TIMEOUT_ERRORS` become `GREL_CIRCUITBREAKER_{NAME}_WHEN`
and `GREL_SHIELD_{NAME}_WHEN`. An ignore list in the environment cannot be
written as an exclusion, so list the errors that count as failures instead.
Name each by its full path, such as `builtins.ValueError` or
`httpx.HTTPError`.

### The environment no longer picks a Shield preset {#0-42-shield-profile-env}

`GREL_SHIELD_{NAME}_PROFILE` and `GREL_SHIELD_PROFILE` are no longer read. With
environment reads on, a Shield refuses to build while either is set, so a preset
never changes in silence. The environment tunes a Shield's values, and code
chooses its preset. A bare `Shield(...)` builds `api`. Remove the variable and
name the preset it used to pick:

```python
# Before: GREL_SHIELD_DB_PROFILE=internal
db = Shield("db", when=TimeoutError)

# After
db = Shield.internal("db", when=TimeoutError)
```

The decorators follow the same rule: write `@shield.internal(...)` or
`@shield.slow(...)`. `GREL_SHIELD_{NAME}_WHEN` and
`GREL_SHIELD_{NAME}_MAX_RATE` still tune the preset code chose. A `PROFILE` key
in a mounted ConfigMap or Secret is refused the same way: the Shield keeps its
running config and a warning names the key.

### `metrics_router` moved to `grelmicro.integrations.fastapi` {#0-42-metrics-router-moved}

`metrics_router` builds a FastAPI router, so it now sits next to `health_router`:

```python
# Before
from grelmicro.metrics import metrics_router

# After
from grelmicro.integrations.fastapi import metrics_router
```

`metrics_asgi` stays in `grelmicro.metrics`, since it needs no framework.

### The `document_*` functions are removed {#0-42-document-functions}

`document_idempotency`, `document_conditional_requests` and `document_rate_limited_requests` are gone from `grelmicro.integrations.fastapi`. A registered component needs nothing: `micro.install(app)` describes it in the OpenAPI schema on FastAPI and Litestar.

A middleware you added by hand and documented with one of them is registered as its component instead, with the same options:

```python
# Before
app.add_middleware(IdempotencyMiddleware, idempotency=Idempotency("http"))
document_idempotency(app)

# After
micro = Grelmicro(uses=[cache, IdempotentRequests()])
micro.install(app)
```

### A third-party integration declares its routes {#0-42-route-hooks}

This is for authors of an integration published through the
`grelmicro.integrations` entry point. The response cache, idempotency and
conditional requests decide per route, once the framework routed the request,
from the declarations the integration hands them. `grelmicro check` and
`micro.describe(app)` list the routes those declarations name. An integration
without the hooks declares no route, and `grelmicro check` warns
`routes-not-declared`.

Ship both hooks in the integration module, built from one function so they
cannot disagree:

```python
from grelmicro.http import RouteDeclaration


def route_declarations(app):
    return [_declare(route) for route in app.routes]


def install_route_gate(app, gate):
    for route in app.routes:
        route.app = gate(route.app, _declare(route))


def _declare(route):
    return RouteDeclaration(
        route.path,
        methods=frozenset(route.methods),
        anonymous=route.anonymous,
        scopes=frozenset(route.scopes),
    )
```

`install_route_gate` replaces what the router dispatches to with the app the
gate returns. [Declare the routes](architecture/plugins.md#declare-the-routes)
lists every field and rule.

### The cache, idempotency and conditional requests answer at the route {#0-42-answered-at-route}

`CachedResponses`, `IdempotentRequests` and `ConditionalRequests` run at the route on every app.

- A URL no route answers is neither cached nor replayed, such as the `200` of a not-found handler of your own. Declare a route for what has to be cached or replayed.
- A `HEAD` is read from the stored `GET` only on a route that answers both.
- `require_precondition=` and `require_key=True` answer `428` and `400` only on a route that takes the request. An unknown URL gets `404`, and a method the route does not take gets `405`.
- An `include=` pattern never caches a route under middleware on a mount, a router or a mounted app. Declare `CachedResponse()` on such a route when its response is the same for every caller.

The rate limit still counts every request in front of the router.

### A middleware added by hand reads no route {#0-42-hand-added}

`CachedResponsesMiddleware`, `IdempotencyMiddleware` and `ConditionalRequestsMiddleware` added by hand no longer read the app's routes. Each one decides from its own `include=` and `exclude=` and the request headers. A request carrying `Authorization` or `Cookie` still skips the cache and the default idempotency key, and a response setting a cookie is still not stored. A route's own checks, such as an authentication dependency or middleware on a mount that reads a tenant header, are not seen there, and neither is its `CachedResponse()`. Register the component, which reads them:

```python
# Before
app.add_middleware(
    CachedResponsesMiddleware, cache=TTLCache(), include={"/products/*": 60}
)

# After
micro = Grelmicro(uses=[..., CachedResponses(include={"/products/*": 60})])
micro.install(app)
```

Or keep it added by hand and leave such routes out of `include=`. `CachedResponsesMiddleware(policies=...)` is removed, so drop it.

### `CacheError` is removed {#0-42-cache-error}

Nothing raised `CacheError`, so an `except CacheError:` block never ran. Delete it. A backend failure reaches the caller as the backend's own error, such as `redis.exceptions.ConnectionError`.

### `lock=` names how far misses fold {#0-42-fold-scope}

`@cached` and `TTLCache.get_or_set` take the same `lock=`, a backend scope:

| Before | After |
|---|---|
| `@cached(cache, lock="local")` | `@cached(cache, lock="process")`, the default |
| `@cached(cache, lock=True)` | `@cached(cache, lock="cluster")` |
| `@cached(cache, lock=False)` | `@cached(cache, lock=None)` |
| `cache.get_or_set(key, factory)` | `cache.get_or_set(key, factory, lock="cluster")` to keep folding across replicas |

`"host"` and `"cluster"` fold through the lock backend of the app's `Coordination`. Register one, or the call raises `OutOfContextError`. A lock backend that reaches less far than the scope is refused in `staging` and `production`, like `requires=`.

### `max_wait=` bounds every wait to get in {#0-42-max-wait}

Idempotency spells its wait the way the bulkhead and the rate limiter do:

| Before | After |
|---|---|
| `async with idem(key, wait_timeout=5)` | `async with idem(key, max_wait=5)` |
| `idem.run(key, fn, wait_timeout=5)` | `idem.run(key, fn, max_wait=5)` |
| `IdempotentRequests(wait_timeout=5)` | `IdempotentRequests(max_wait=5)` |
| `GREL_IDEMPOTENT_REQUESTS_WAIT_TIMEOUT` | `GREL_IDEMPOTENT_REQUESTS_MAX_WAIT` |
| `BulkheadConfig(max_wait=None)` | `BulkheadConfig(max_wait=0)`, the default |

A lock keeps `timeout=` on `acquire()` and `hold()`.

### Idempotency checks its lock, and `CachedResponses` names its fold {#0-42-idempotency-lock}

A duplicate request waits on a lock so it runs once. Without a lock backend that lock holds in one process only, and a duplicate on another replica runs again. The backend check now says so, like it does for the cache. Register a lock backend, or say one replica is all you run:

```python
micro = Grelmicro(uses=[Cache(redis), Coordination(redis), IdempotentRequests()])
# or
micro = Grelmicro(uses=[Cache(redis), IdempotentRequests(requires="process")])
```

`CachedResponses` folds concurrent misses in the process by default, like `@cached`. Pass `CachedResponses(lock="cluster")` to fold them through the lock backend, as it did whenever one existed.

### Extend a lease with `extend()` {#0-42-lock-extend}

`TaskLock.refresh()` is now `TaskLock.extend()`, like `Lock` and
`ReadWriteLock`:

```python title="fragment"
# Before
await task_lock.refresh()

# After
await task_lock.extend()
```

A backend failure while extending a lease raises `LockExtendError`, on every
lock and when a task gate extends its claim. `Lock` and `ReadWriteLock` raised
`LockAcquireError` there, and `TaskLock` raised `LockReleaseError`.
`except LockBackendError` catches every backend failure.

A lost lease still raises `LockNotOwnedError`, which is no longer a
`LockReleaseError` or a `LockBackendError`. Code that used
`except LockReleaseError` to also catch a lost lease adds
`except LockNotOwnedError`.

The `grelmicro.lock.renewals` metric is now `grelmicro.lock.extensions`.
Switch dashboards and alerts on the old name to the new one.

### `key=` is always a function {#0-42-key-function}

`key=` now takes the function deriving the key, everywhere. `key_maker=` is
gone. `@cached` and `@limiter` take a template string as `key_template=`, and a
string passed to `key=` raises `TypeError`:

```python
# Before
@cached(cache, key="user:{user_id}")
@cached(cache, key_maker=lambda func, args, kwargs: f"user:{args[0]}")
@limiter(key="user:{user_id}")
@limiter(key_maker=lambda func, args, kwargs: f"user:{args[0]}")
IdempotentRequests(key_maker=tenant_key)

# After
@cached(cache, key_template="user:{user_id}")
@cached(cache, key=lambda func, args, kwargs: f"user:{args[0]}")
@limiter(key_template="user:{user_id}")
@limiter(key=lambda func, args, kwargs: f"user:{args[0]}")
IdempotentRequests(key=tenant_key)
```

`IdempotencyMiddleware(key_maker=...)` is `IdempotencyMiddleware(key=...)` the
same way. `IdempotencyKeyMakerError` is renamed `IdempotencyKeyFunctionError`.

### A `TaskLock` needs a name {#0-42-lock-names}

`TaskLock()` has no name by default. As the `gate` of a task it takes the task
name, as before. Used on its own, it raises `SettingsValidationError` when
entered. Pass the name it used to share:

```python title="fragment"
# Before
task_lock = TaskLock()

# After
task_lock = TaskLock("cleanup")
```

A gate named `TaskLock("default")` keeps that name instead of taking the task
name. Drop the name to have it take the task name.

`TaskLock`, `LeaderElection` and a gated task's `name=` follow the `Lock` rule:
a letter or digit, then letters, digits and `._:/-`, up to 200 characters.
Rename one that does not, such as `name="daily report"` to
`name="daily-report"`. A gated task's `name=` cannot start with `task-` either.

A task named after its function, whose name is not a valid lock name, locks
under a derived name. In a script run directly, `__main__:job` locks under
`task-__main__:job`. That is also its gate log label and its
`grelmicro.lock.name` metric label, so update dashboards that filter on the
old one. Workers on the previous version lock it under the old key and do not
block the new ones, so upgrade every worker running such a task at once, as
[State and rolling deploys](#0-42-rolling-deploy) explains.

### Provider methods end in `_backend` {#0-42-backend-names}

A provider method that builds a backend now says so. `Coordination` takes and
exposes its backends under the same names:

| Before | After |
|---|---|
| `provider.lock()` | `provider.lock_backend()` |
| `provider.readwritelock()` | `provider.readwritelock_backend()` |
| `provider.leaderelection()` | `provider.leaderelection_backend()` |
| `provider.schedule()` | `provider.schedule_backend()` |
| `provider.cache()` | `provider.cache_backend()` |
| `provider.outbox()` | `provider.outbox_backend()` |
| `provider.ratelimiter()` | `provider.ratelimiter_backend()` |
| `provider.circuitbreaker()` | `provider.circuitbreaker_backend()` |
| `coordination.rwlock_backend` | `coordination.readwritelock_backend` |
| `coordination.election_backend` | `coordination.leaderelection_backend` |
| `Coordination(rwlock=...)` | `Coordination(readwritelock=...)` |
| `Coordination(election=...)` | `Coordination(leaderelection=...)` |
| `grelmicro.coordination.election.adapters` | `grelmicro.coordination.leaderelection.adapters` |

```python title="fragment"
# Before
leader = LeaderElection("worker", backend=redis.leaderelection())

# After
leader = LeaderElection("worker", backend=redis.leaderelection_backend())
```

A custom `Provider` renames the methods it overrides the same way, such as
`def lock_backend(self, **kwargs)`. A subclass that still defines `lock()`
without `lock_backend()` fails when the class is defined, naming the rename.
Component methods are unchanged: `micro.coordination.lock("cart")` still
returns a `Lock`, and `coordination.lock_backend` and
`coordination.schedule_backend` keep their names.

A plugin that ships a leader election adapter registers it under the
`grelmicro.coordination.leaderelection.adapters` entry-point group.

Full list: [0.42.0](changelog.md#0420-2026-10-19) and [0.42.1](changelog.md#0421-2026-10-19) in the changelog

## 0.41

### Changes that do not raise {#0-41-silent}

- Metric labels gain the `grelmicro.` prefix, and some metrics change name. A dashboard or an alert on the old names goes blank. [Update the queries](#0-41-metric-names).
- `/livez`, `/readyz`, `/healthz` and `/metrics` leave the OpenAPI schema. [Pass `include_in_schema=True`](#0-41-health-openapi).
- JSON logs use orjson when it is installed, which renders some values differently. [Pin the serializer](#0-41-json-serializer).
- An idempotent request carrying `Authorization` or `Cookie`, on an authenticated Starlette scope, or to a FastAPI route with dependencies runs the app every time. Entries stored before 0.41 are not read. [Pass a key function](#0-41-idempotency-bypass).
- Uvicorn's own lines move from stderr to the stream the app writes to. [Turn the pass off](#0-41-uvicorn-stream).
- A decorator on an object with an async `__call__` now applies to the call. [Nothing to change](#0-41-async-callable-objects).
- A `cached(ttl=...)` decorator applied to several functions builds one cache per function. [Pass a `TTLCache` to share one](changelog.md#0410-2026-09-12).
- `CachedResponses(vary_by_query=None)` keys on the whole query string, whatever the environment says. [Leave it unset to read the environment](changelog.md#0410-2026-09-12).
- `IdempotencyMiddleware` answers `400`, `409`, `413` and `422` as `application/problem+json`. A client reading `detail` still finds it. [Nothing to change](changelog.md#0410-2026-09-12).
- An `Idempotency-Key` holding a byte outside printable ASCII is answered `400`. [Send printable ASCII keys](changelog.md#0410-2026-09-12).
- A problem detail never carries the exception message, and every error response carries `Cache-Control: no-store`. [Nothing to change](changelog.md#0410-2026-09-12).
- Access logs keep query parameter names but mask every value. [Nothing to change](changelog.md#0410-2026-09-12).
- A bounded lock acquire that runs out raises `LockTimeoutError` and answers `503`, not `500`. `except TimeoutError` still catches it. [Nothing to change](changelog.md#0410-2026-09-12).
- `Timeout` raises `DeadlineExceededError`, which `except TimeoutError` still catches. [Nothing to change](changelog.md#0410-2026-09-12).
- `TaskRouter(tasks=[...])` and `Tasks(tasks=[...])` copy the list they are given. [Add tasks to the router, not the list](changelog.md#0410-2026-09-12).
- A `Bulkhead`'s `uses=` answers before `micro.fake()` and `micro.override(...)`. [Build the bulkhead with the test backends](changelog.md#0410-2026-09-12).

### Changes that raise {#0-41-raising}

- `GrelmicroMiddleware` imports from `grelmicro`, and `IdempotencyMiddleware` and `StoredResponse` from `grelmicro.http`. [Change the imports](changelog.md#0410-2026-09-12).
- The `fastapi` extra needs FastAPI 0.137 or later. [Upgrade FastAPI](changelog.md#0410-2026-09-12).
- A grelmicro decorator refuses a function a registrar such as `@tasks.every` already holds. [Put the registering decorator on top](changelog.md#0410-2026-09-12).
- `IdempotentRequests` takes `ttl=`, `namespace=` and `cache=` instead of an `Idempotency`, and `key_header=` instead of `header=`. [Pass `ttl=` and `key_header=`](changelog.md#0410-2026-09-12).
- `CachedResponses`, `ConditionalRequests`, `IdempotentRequests`, `RateLimitedRequests` and `AccessLog` raise `SettingsValidationError` for a bad value, not `TypeError` or `ValueError`. [Catch `SettingsValidationError`](changelog.md#0410-2026-09-12).
- `CachedResponses(include=...)` refuses a pattern for a path that answers no `GET`. [Point the pattern at a `GET` route](changelog.md#0410-2026-09-12).
- `max_body_size=0`, a bare string for `methods=` or `require_precondition=`, and `bytes` for a header name are refused. [Pass a positive size, a tuple and a `str`](changelog.md#0410-2026-09-12).
- `AccessLogMiddleware` no longer carries `include`, `exclude`, `quiet`, `query` and `user_agent` as attributes. [Read them from the `AccessLog` component](changelog.md#0410-2026-09-12).
- A `Bulkhead` refuses two Components claiming one `(kind, name)` in `uses=`. [List each kind once](changelog.md#0410-2026-09-12).
- Every `Match` argument error is a `ValueError` at construction. [Catch `ValueError`](changelog.md#0410-2026-09-12).
- A shield's `timeout_errors=` refuses a `BaseException`-only type, a set and a generator. [Pass a tuple of `Exception` classes](changelog.md#0410-2026-09-12).
- A custom `CircuitBreakerStrategy` has to implement `abandon()`. [Implement `abandon()`](changelog.md#0410-2026-09-12).
- The Postgres circuit breaker recreates three stored functions on start. [Keep `auto_migrate` on or apply the change yourself](changelog.md#0410-2026-09-12).
- `Lock.do_thread_*` take the thread's identity. [Use `lock.from_thread`](changelog.md#0410-2026-09-12).

### Metric names and labels {#0-41-metric-names}

Every metric attribute grelmicro sets carries the `grelmicro.` prefix.
`outcome`, `result` and `decision` become one attribute, `grelmicro.outcome`.
`task.name`, `check.name`, `retry.name`, `circuit_breaker.name`,
`bulkhead.name`, `timeout.name`, `rate_limiter.name`, `idempotency.name` and
`topic` gain the prefix too. `error.type` is unchanged.

A query on an old label matches nothing and raises no error. Prometheus writes
the dots as underscores, so the `task_name` label becomes `grelmicro_task_name`.

Some metrics change name or meaning:

| 0.40 | 0.41 |
|---|---|
| `grelmicro.bulkhead.rejections` | `grelmicro.bulkhead.calls`, `grelmicro.outcome` is `admitted` or `rejected` |
| `grelmicro.rate_limiter.decisions`, `decision` is `allowed` or `limited` | `grelmicro.rate_limiter.calls`, `grelmicro.outcome` is `admitted` or `rejected` |
| `grelmicro.circuit_breaker.transitions` with `from` and `to` | the same metric with `grelmicro.circuit_breaker.previous_state` and `grelmicro.circuit_breaker.state` |
| `grelmicro.retry.attempts`, one point per run | one point per attempt |

```promql
# Before
rate(grelmicro_rate_limiter_decisions_total{decision="limited"}[5m])

# After
rate(grelmicro_rate_limiter_calls_total{grelmicro_outcome="rejected"}[5m])
```

`grelmicro.task.duration` and `grelmicro.retry.duration` carry
`grelmicro.outcome`. `grelmicro.cache.operations`, `.stale_serves`,
`.early_refreshes` and `grelmicro.shield.cache_writes` carry the instance name,
so two caches report two series. [Metrics](metrics.md) lists every name.

### Health and metrics routes leave the OpenAPI schema {#0-41-health-openapi}

`health_router()` keeps `/livez`, `/readyz` and `/healthz` out of the OpenAPI
schema, and `metrics_router()` keeps `/metrics` out. The routes answer as
before. Only the schema changes, so a contract diff or a generated client sees
them go. Pass `include_in_schema=True` to publish them:

```python
# Before: published by default
app.include_router(health_router())
app.include_router(metrics_router())

# After
app.include_router(health_router(include_in_schema=True))
app.include_router(metrics_router(include_in_schema=True))
```

A published route is described as what it sends. `/livez` and `/readyz` carry
no content, and `/metrics` carries Prometheus text. Both used to read as JSON.

### JSON logs use orjson when it is installed {#0-41-json-serializer}

`GREL_LOG_JSON_SERIALIZER` defaults to `auto`, where it was `stdlib`. `auto`
uses orjson when it is installed and the standard library when it is not.
`grelmicro[standard]` installs orjson. This reverses 0.35.1, which kept
`stdlib` and did not pick orjson just because it was installed.

The two write some values differently. orjson writes a `UUID`, an `Enum` and a
dataclass as their value, and non-ASCII text as UTF-8. The standard library
writes their `repr` and escapes non-ASCII text. With orjson, `NaN` and
`Infinity` become `null`. A parser or an alert matching
the exact text of such a field can stop matching. Pin the serializer to keep
the 0.40 output:

```bash
GREL_LOG_JSON_SERIALIZER=stdlib
```

The variable applies with `GREL_ENV_LOAD` on. In code, pass
`configure(json_serializer="stdlib")`. [Which serializer you
get](logging/index.md#which-serializer-you-get) compares the two.

### An authenticated request is never replayed {#0-41-idempotency-bypass}

Without a key function of your own, the default idempotency key no longer
replays a response across callers. These requests skip idempotency and run the
app every time:

- a request carrying `Authorization` or `Cookie`
- a request on an authenticated Starlette scope
- a FastAPI route with dependencies, such as authentication that reads a custom header

A required key is still checked first, so `require_key=True` still answers
`400` without one. To replay authenticated requests, fold the caller's identity
into a key function, as [Keys are scoped per
route](http/idempotency.md#keys-are-scoped-per-route) shows. In 0.41 it is
`key_maker=`, and from 0.42 it is `key=`.

The built-in key moves to a new `v3:` format, so 0.41 does not read an entry an
older version stored. A request a client retries across the upgrade runs again.
A key function of your own keeps its keys.

From 0.42, the default key follows the checks each route declares, and a
FastAPI route with only grelmicro's own dependencies replays again.

### Uvicorn writes to the app's stream {#0-41-uvicorn-stream}

`configure()` moves uvicorn's own lines from `sys.stderr` to the stream the
rest of the process writes to. A shell redirect such as `2>` that kept
uvicorn's startup and error lines apart no longer catches them. A handler
already pointed elsewhere keeps its stream, and a `FileHandler` keeps its file.
Pass `configure(uvicorn_enabled=False)` to leave uvicorn's logging alone.

### Decorators read an async callable object as async {#0-41-async-callable-objects}

Every decorator now reads an object whose `__call__` is async as async.
Before, `inspect.iscoroutinefunction` reported `False` for one, so the
decorator built its sync wrapper. That wrapper called the object, took
the coroutine it returned as the result, and returned. The body ran
later, when your code awaited that coroutine, outside the policy.

```python
class Client:
    async def __call__(self, order_id: str) -> Order:
        ...


fetch = retry(when=ConnectionError, attempts=3)(Client())
```

The retry above made **one** attempt, not three, and the first failure
reached the caller with no backoff and no budget.

Each decorator showed it differently, which is why the symptom table
above lists four rows:

- `@retry` and `@fallback` returned without engaging, silently. `@measure`
  and `@instrument` timed the creation of the coroutine rather than the
  call, so a slow body recorded almost no time and a failing one recorded
  no error.
- `@timeout`, `@bulkhead` and `@shield` refused the object at decoration,
  with a `TypeError` saying they only decorate async functions.
- `@cached(ttl=...)` refused it too, with its own wording: `supports
  async functions only`. `@cached` on a `TTLCache` you passed did not
  refuse, and raised `AttributeError: '...' object has no attribute
  '__qualname__'` instead.
- `CircuitBreaker` raised `EventLoopDeadlockError`, because the sync path
  it took is the one meant for a worker thread and it saw the event loop
  on the other side. That error is a `BaseException`, so an
  `except Exception` around the call did not catch it.

Nothing in your code has to change. A decorator applied to a plain
async function, which is how nearly everyone writes this, was never
affected.

The behaviour of a running deployment changes only where the failure was
silent, because the loud ones stopped the app from starting at all.
So look at `@retry`, `@fallback`, `@measure` and `@instrument` on a
callable object: a retry that never fired starts firing, and a call that
recorded no time starts recording it.

Full list: [0.41.0 in the changelog](changelog.md#0410-2026-09-12)

## 0.40

### Changes that do not raise {#0-40-silent}

- An error no longer quotes the value it rejected, an unknown timezone name included. It names a close match instead. [Nothing to change](changelog.md#0400-2026-08-18).

### Changes that raise {#0-40-raising}

- The per-module `*SettingsValidationError` classes are gone, and `Fallback`, `Shield`, `TTLCache`, `cached()`, `TrustedProxies` and `ExternalConfig` raise `SettingsValidationError`. [Catch the base error](#0-40-one-settings-error).
- `Grelmicro(environment=...)` refuses a value outside the four tiers. [Name a real tier](#0-40-environment-validated).
- A bad `Match` argument or `when=` raises `ValueError`, not `TypeError`. [Catch `ValueError`](#0-40-match-value-error).
- `RedisProviderConfigError` and `PostgresProviderConfigError` are removed. [Catch the base error](#0-40-provider-errors).

### One error for every bad configuration value {#0-40-one-settings-error}

A bad configuration value raises `SettingsValidationError`, whichever pattern
or component you built. The ten per-module subclasses are gone:
`CacheSettingsValidationError`, `CoordinationSettingsValidationError`,
`HealthSettingsValidationError`, `IdempotencySettingsValidationError`,
`LogSettingsValidationError`, `MetricsSettingsValidationError`,
`OutboxSettingsValidationError`, `ResilienceSettingsValidationError`,
`TaskSettingsValidationError`, and `TraceSettingsValidationError`.

Catch the base error, which every one of them already subclassed:

```python
# Before
from grelmicro.log import Log, LogSettingsValidationError

try:
    Log(level="NOPE")
except LogSettingsValidationError:
    ...

# After
from grelmicro import SettingsValidationError

try:
    Log(level="NOPE")
except SettingsValidationError:
    ...
```

`except ValueError` and `except GrelmicroError` keep working unchanged.

The same applies to `cached()`, `TrustedProxies`, and `ExternalConfig`, which
raised a bare `ValueError` or `TypeError`. `cached(ttl=-1)` already raised
`SettingsValidationError` while `lock=`, `early=`, and `stale_ttl=` did not, so
one call had two contracts.

A refused *name* moved the same way: a bad `Lock` name, an adapter
`table_name`, or a Redis `prefix` that cannot survive a cluster. The name is
still repeated in the message, since it is a literal you wrote in code rather
than a value read from a variable.

`Fallback`, `Shield`, and `TTLCache` used to let pydantic's `ValidationError`
through instead, so they now raise `SettingsValidationError` too. If you catch
`ValidationError` around one of those, catch `SettingsValidationError`. It
subclasses `ValueError`, which `ValidationError` also is, so an
`except ValueError` around either keeps working.

That change closes a leak: pydantic attaches the rejected input to its error,
so an invalid value read from the environment used to reach the traceback.
Errors now carry the variable name and the reason, never the value.

### An unknown environment is refused {#0-40-environment-validated}

`Grelmicro(environment=...)` stored whatever it was given. A value outside the
four tiers was accepted in silence, and the backend check then ran as if no tier
had been declared, which is the check that refuses a memory backend in
production. It now raises:

```python
# Before: accepted, and the backend check quietly went soft
Grelmicro(environment="prod")

# After
Grelmicro(environment="production")
```

The four tiers are `development`, `test`, `staging`, and `production`.
`GREL_ENVIRONMENT` already warned on an unknown value, so this makes the two
doors agree.

### A bad `Match` argument raises `ValueError` {#0-40-match-value-error}

`Match.exception()` and `Match.exception_cause()` raised `TypeError` when an
argument was not an exception class, and when they got no argument at all.
`Match.exception_message()` raised `TypeError` when it got both `contains=`
and `regex=`, or neither. `when=` raised `TypeError` for a value that was not
a `Match`, an exception class, a tuple of them, or a callable. They raise
`ValueError` now, and so do `Match.predicate()` for a non-callable and
`Match.exception_message()` for a `contains=` that is not a string or a
`regex=` that is neither a string nor a compiled pattern:

```python
# Before
try:
    Match.exception(ValueError, "nope")
except TypeError:
    ...

# After
try:
    Match.exception(ValueError, "nope")
except ValueError:
    ...
```

pydantic converts only `ValueError` and `AssertionError` into a validation
error, so the old `TypeError` escaped `except SettingsValidationError` and
`except ValueError` alike when the same value arrived through
`GREL_RETRY_{NAME}_WHEN`. One empty entry in a mounted ConfigMap was enough to
abort a whole reload cycle.

### The provider error subclasses are gone {#0-40-provider-errors}

`RedisProviderConfigError` and `PostgresProviderConfigError` are removed. A
provider raises `SettingsValidationError`, like every other class:

```python
# Before
from grelmicro.providers.redis import RedisProvider, RedisProviderConfigError

try:
    RedisProvider("anything://localhost:6379")
except RedisProviderConfigError:
    ...

# After
from grelmicro import SettingsValidationError
from grelmicro.providers.redis import RedisProvider

try:
    RedisProvider("anything://localhost:6379")
except SettingsValidationError:
    ...
```

They were the last two per-module subclasses, left behind when the other ten
went. `except ValueError` and `except GrelmicroError` keep working unchanged.

Full list: [0.40.0 in the changelog](changelog.md#0400-2026-08-18)

## 0.39

### Changes that do not raise {#0-39-silent}

- A filter, a level or a handler on the `grelmicro.clientip` logger stops matching. [Rename the logger](#0-39-clientip-moved).
- With `GREL_ENV_LOAD` on, `CircuitBreaker`, `RateLimiter` and the `Shield` factories read their `GREL_*` variables at construction. A variable they ignored now applies. [Check the `GREL_*` variables](changelog.md#0390-2026-08-16).

### Changes that raise {#0-39-raising}

- `grelmicro.clientip` no longer imports. [Import from `grelmicro.security`](#0-39-clientip-moved).
- A named `CircuitBreaker`, `RateLimiter` or `Shield` refuses at startup a variable for an algorithm the code does not run. [Remove the other algorithm's variable](changelog.md#0390-2026-08-16).
- `CircuitBreaker` takes no positional config, `RateLimiter` has no bare constructor, and nine patterns lose `config=`. [Use `from_config` or a factory](changelog.md#0390-2026-08-16).
- A bad value raises `SettingsValidationError` instead of `pydantic.ValidationError`. [Catch `SettingsValidationError`](changelog.md#0390-2026-08-16).

### `grelmicro.clientip` moved to `grelmicro.security` {#0-39-clientip-moved}

Client IP resolution is one of the checks a service runs on an inbound
request, so it now lives with them. The names and their behaviour are
unchanged. Rename the import:

```python
# Before
from grelmicro.clientip import TrustedProxies, resolve_client_address

# After
from grelmicro.security import TrustedProxies, resolve_client_address
```

The logger moved with it, from `grelmicro.clientip` to
`grelmicro.security.clientip`. A filter, a level, or a handler attached to the
old name stops matching, and silently, because nothing logs on that name any
more. Rename it wherever your logging config names it.

Full list: [0.39.0 in the changelog](changelog.md#0390-2026-08-16)

## 0.38

### Changes that do not raise {#0-38-silent}

- A variable under the bare `GREL_{PATTERN}_` prefix applies to every instance, not only the default one. [Name the default instance](#0-38-bare-prefix).

### Changes that raise {#0-38-raising}

None.

### A bare variable reaches every instance {#0-38-bare-prefix}

`GREL_LOCK_LEASE_DURATION=60` used to configure `Lock("default")` alone. It now
sets the lease of every `Lock` that does not set its own
`GREL_LOCK_{NAME}_LEASE_DURATION`. Every pattern reads its bare prefix the same
way. To keep a value on the default instance only, name it:

```bash
# Before
GREL_LOCK_LEASE_DURATION=60

# After
GREL_LOCK_DEFAULT_LEASE_DURATION=60
```

Full list: [0.38.0 in the changelog](changelog.md#0380-2026-08-15)

## 0.37

### Changes that do not raise {#0-37-silent}

None.

### Changes that raise {#0-37-raising}

- `RateLimiterRegistry` and `CircuitBreakerRegistry` are renamed, and `health_router(registry=...)` takes `component=`. [Rename to `Component`](#0-37-registry-renamed).
- From 0.37.1, a provider URL is checked on every path, so a URL a client library accepted can be refused at construction. [Fix the URL](#0-37-1-url-validation).

### `Registry` classes are now `Component` {#0-37-registry-renamed}

`RateLimiterRegistry` is `RateLimiterComponent` and `CircuitBreakerRegistry`
is `CircuitBreakerComponent`. Neither ever registered anything: each wraps
one backend. Rename the import and the call:

```python
# Before
from grelmicro import Grelmicro
from grelmicro.resilience import CircuitBreakerRegistry, RateLimiterRegistry

micro = Grelmicro(
    uses=[RateLimiterRegistry(redis), CircuitBreakerRegistry(redis)]
)


# After
from grelmicro.resilience import CircuitBreakerComponent, RateLimiterComponent

micro = Grelmicro(
    uses=[RateLimiterComponent(redis), CircuitBreakerComponent(redis)]
)
```

Most wiring needs neither name. `Grelmicro(uses=[redis])` registers a
component for every kind the provider serves, so name the class only for a
second instance or for `micro.override(...)`.

`health_router(registry=...)` is now `health_router(component=...)`, matching
`metrics_router(component=...)`:

```python
# Before
app.include_router(health_router(registry=health))

# After
app.include_router(health_router(component=health))
```

### A provider URL is validated on every path {#0-37-1-url-validation}

From 0.37.1, a URL passed to a provider constructor is checked against the
same type as one read from the environment. Both paths accept the same URLs
and raise the same error, so a URL the client library used to accept can now
be refused where it used to connect:

```python
# Before: redis-py accepted the authority and connected to h1 alone
RedisProvider("redis+sentinel://h1:26379,/mymaster")

# After
# SettingsValidationError: Could not validate settings:
# - url: Input should be a valid URL, empty host
```

The message names what is wrong with the URL. Fix the URL, most often a
trailing comma in a multi-host authority, a missing host, or a port that is
not a number.

Nothing else moves: `redis://`, `rediss://`, `unix://`, `redis+sentinel://`,
`redis+cluster://`, the four `valkey` spellings, and every Postgres scheme
including the SQLAlchemy driver forms are all accepted as before.

Full list: [0.37.0](changelog.md#0370-2026-08-11) and [0.37.1](changelog.md#0371-2026-08-13) in the changelog

## 0.36

### Changes that do not raise {#0-36-silent}

None.

### Changes that raise {#0-36-raising}

- `LogTimeZoneType` is removed. [Use `TimeZoneName`](#0-36-timezone-type).
- A timezone abbreviation such as `CEST` is refused where the value is read. [Name the zone](#0-36-timezone-abbreviation).
- Starting `Tasks` twice raises `TaskStartOperationError` instead of `TaskAddOperationError`. [Catch `TaskStartOperationError`](changelog.md#0360-2026-08-09).
- A negative `Tasks(shutdown_timeout=...)` raises `TaskSettingsValidationError` instead of a plain `ValueError`. It still subclasses `ValueError`. [Catch `ValueError`](changelog.md#0360-2026-08-09).

### `LogTimeZoneType` is gone {#0-36-timezone-type}

Use [`TimeZoneName`](reference/types.md) from `grelmicro.types`, which every
component that takes a timezone now shares:

```python
# Before
from grelmicro.log import LogTimeZoneType

# After
from grelmicro.types import TimeZoneName
```

### A timezone abbreviation no longer validates {#0-36-timezone-abbreviation}

`GREL_LOG_TIMEZONE=CEST` used to validate and then fail later, because
`zoneinfo` has no such zone. It now raises `SettingsValidationError:
unknown timezone name` where the value is read. The message does not repeat
the value, so the variable name is what locates it. Abbreviations such as
`CEST`, `PST`, `PDT`, `EDT`, `BST`, and `JST` are daylight saving variants,
not zones, and pinning one would freeze the offset year-round. Name the zone
instead:

```bash
# Before
GREL_LOG_TIMEZONE=CEST

# After
GREL_LOG_TIMEZONE=Europe/Zurich
```

Real zone names that look like abbreviations keep working, starting with the
default `UTC`, and including `CET`, `EET`, `GMT`, `EST`, `MST`, and `HST`.

Full list: [0.36.0 in the changelog](changelog.md#0360-2026-08-09)

## 0.35

### Changes that do not raise {#0-35-silent}

- A passing `/healthz` check leaves out `error`, and a check with no details leaves out `details`. [Read an absent `error` as a pass](#0-35-healthz-fields).
- Listing a Component no longer turns off every provider default. [Drop the workaround](#0-35-per-kind-defaults).
- `REDIS_PASSWORD` beside a `REDIS_URL` is used, where it was dropped. [Set `REDIS_URL` and `REDIS_PASSWORD`](#0-35-redis-password).
- From 0.35.1, uvicorn's own lines follow your log format. [Update the parser or turn it off](#0-35-1-uvicorn-format).
- From 0.35.1, a `GREL_*` variable set without `GREL_ENV_LOAD` warns `GrelmicroConfigWarning`. It raises only under `-W error`. [Fix the configuration](#0-35-1-config-warning).

### Changes that raise {#0-35-raising}

- A Redis or Valkey URL that carries credentials is refused beside a separate password. [Keep the password in one place](#0-35-redis-password).

### `/healthz` leaves out empty fields {#0-35-healthz-fields}

A passing check no longer carries `error`, and a check with no details no
longer carries `details`:

```diff
-{"status": "ok", "critical": true, "error": null}
+{"status": "ok", "critical": true}
```

A consumer that reads `error` on every check treats it as absent:

```python
error = check.get("error")  # None when the check passed
if error is not None:
    alert(name, error)
```

A failing check still carries `error`, and every entry still carries `status`
and `critical`.

### A Component claims only its own kind {#0-35-per-kind-defaults}

Listing any Component used to turn every provider default off. An app that
added a `HealthChecks` lost its cache and its locks with no warning. Now a
Component claims its own kind and the Provider fills the rest. A Component of a
kind no Provider serves, such as `HealthChecks`, `Log` or `Trace`, claims
nothing. Two or more Providers still fill no defaults.

A Provider listed on its own fills every kind it serves that no listed
Component claims: `Coordination`, `Cache`, `RateLimiterComponent` and
`CircuitBreakerComponent`. This holds next to other Components too. With
`uses=[redis, tasks, health]` the app gets a Redis `Coordination`, so a lock,
and the duplicate-request check of `Idempotency`, go through Redis.

To keep a kind off, pass the Provider only to the Components you want:

```python
micro = Grelmicro(uses=[Cache(redis), tasks, health])
```

If you listed every component only to work around that, the short form works:

```python
micro = Grelmicro(uses=[redis, tasks, health])
```

### A Redis password beside the URL is used {#0-35-redis-password}

`REDIS_PASSWORD` next to a `REDIS_URL` was read and then dropped, so the client
connected without it. It now authenticates. `redis+sentinel://` and
`redis+cluster://` are accepted from the environment and from `RedisConfig`,
the multi-host form included:

```bash
REDIS_URL=redis+sentinel://a:26379,b:26379/mymaster/0
REDIS_PASSWORD=...
```

A URL that already carries credentials, beside a separate `REDIS_PASSWORD`, now
raises. Keep the password in one place. The same applies to `VALKEY_*`.

### Uvicorn's lines follow your log format {#0-35-1-uvicorn-format}

From 0.35.1, `configure()` applies your format to uvicorn's loggers. A line
that looked like this:

```text
INFO:     127.0.0.1:54321 - "POST /orders HTTP/1.1" 200 OK
```

now carries a timestamp, a level field and structured request fields, like
the rest of the app. Update a pipeline that parses uvicorn's plain format, or
keep the old lines:

```python
configure(uvicorn_enabled=False)
```

### An ignored `GREL_*` variable warns {#0-35-1-config-warning}

From 0.35.1, a `GREL_*` variable set without `GREL_ENV_LOAD` warns
`GrelmicroConfigWarning`. A suite run with `-W error`, or pytest with
`filterwarnings = error`, fails on it. Fix the configuration:

```bash
GREL_ENV_LOAD=1
```

Or pass the value in code, which never needs the flag. To keep the warning
visible without failing the build, filter the category:

```toml
filterwarnings = ["error", "ignore::grelmicro.GrelmicroConfigWarning"]
```

Full list: [0.35.0](changelog.md#0350-2026-08-05) and [0.35.1](changelog.md#0351-2026-08-06) in the changelog

## 0.34

### Changes that do not raise {#0-34-silent}

- `grelmicro.task.runs` counts every fire, so its total grows with the number of workers. [Filter on the outcome](#0-34-task-run-outcomes).

### Changes that raise {#0-34-raising}

- `@cached` on a method without a key raises `TypeError` at decoration. [Name the key](#0-34-cached-method-key).

### `@cached` on a method needs an explicit key {#0-34-cached-method-key}

Decorating a method without `key=` or `key_maker=` now raises `TypeError` at
decoration time, so the failure lands at import rather than on a request.

The default key is the `repr()` of every argument, and on a method the first
one is `self`. That read two ways, both wrong. Two instances whose `repr()`
matched shared one entry, so a call on one returned the other's value. An
instance using the default `repr()` carried a memory address, so its key
changed on every restart and the entry was never found again.

Name what identifies the entry and leave `self` out:

```python
# Before
class Repo:
    @cached(cache)
    async def load(self, user_id: int) -> User: ...


# After
class Repo:
    @cached(cache, key="repo:{user_id}")
    async def load(self, user_id: int) -> User: ...
```

When the result does depend on instance state, fold that state into the key:

```python
@cached(cache, key="repo:{self.region}:{user_id}")
async def load(self, user_id: int) -> User: ...
```

A `staticmethod` and a `classmethod` are untouched. Neither receives an
instance, so their default key was already sound.

Entries written before the upgrade are not reachable under the new key, so
expect one cold period for the functions you change.

### Task run totals count every fire {#0-34-task-run-outcomes}

`grelmicro.task.runs` now counts every fire, not only the fires that ran
the body. A fire a peer took counts as `skipped`, a fire dropped past its
grace budget as `missed`, and a fire that never got there because
coordination failed as `coordination_error`.

That makes the bare total larger. On a fleet of N workers sharing a lock
it is now roughly N times the number of fires, because the N-1 workers
that stand down each count their fire.

If a chart or an alert reads the total as "how often does my task run",
filter it:

```promql
# Before
rate(grelmicro_task_runs_total[5m])

# After
rate(grelmicro_task_runs_total{grelmicro_outcome="success"}[5m])
```

The values keep the meanings they had. The label itself was renamed from
`outcome` to `grelmicro_outcome` in a later release, and the query above
already carries the new spelling.

Full list: [0.34.0 in the changelog](changelog.md#0340-2026-08-02)

## 0.33

### Changes that do not raise {#0-33-silent}

None.

### Changes that raise {#0-33-raising}

None.

Full list: [0.33.0 in the changelog](changelog.md#0330-2026-07-31)

## 0.32

### Changes that do not raise {#0-32-silent}

- `url` and `endpoint` fields read back as `SecretUrl`, and each `headers` value as `SecretStr`. [Call `.get_secret_value()`](#0-32-secret-urls).
- From 0.32.2, an open circuit on Postgres or SQLite closes once after the upgrade. [Nothing to change](#0-32-2-circuit-breaker-state).

### Changes that raise {#0-32-raising}

- `SQLiteLockAdapter` and `SQLiteScheduleAdapter` take `provider=`, not a path. [Pass `provider=`](#0-32-sqlite-provider).

### SQLite adapters take a provider, not a path {#0-32-sqlite-provider}

`SQLiteLockAdapter` and `SQLiteScheduleAdapter` now take `provider=`, like
every other SQLite adapter.

```python
# Before
SQLiteLockAdapter("app.db")

# After
SQLiteLockAdapter(provider=SQLiteProvider("app.db"))
```

Better still, pass the provider to the component and let it build both:

```python
sqlite = SQLiteProvider("app.db")
micro = Grelmicro(uses=[Coordination(sqlite)])
```

That also shares one connection across every component on the same file,
where the old form opened its own.

A missing path raises `SettingsValidationError`, as every configuration
failure does since 0.40.

### URL and header fields hide their credentials {#0-32-secret-urls}

`url` on `PostgresConfig` and `RedisConfig`, and `endpoint` on `TraceConfig`
and `MetricsConfig`, are now `SecretUrl`. Each `headers` value on
`TraceConfig` and `MetricsConfig` is now a `SecretStr`.

Passing a plain string still works. Only reading the value back changes:

```python
# Before
dsn = config.url

# After
dsn = config.url.get_secret_value()
```

Nothing changes on the wire. The point is that `repr()`, `model_dump()` and
a `ValidationError` no longer carry the password.

### An open circuit closes once {#0-32-2-circuit-breaker-state}

From 0.32.2, circuit breakers reclaim their stored state instead of keeping it
forever. Rows written before 0.32.2 carry no activity timestamp, so an
already-open circuit on Postgres or SQLite reads as expired the first time
the new code touches it and starts again from `CLOSED`.

This happens once, on the first call after the upgrade. Circuits held open
by `isolate()` are unaffected.

Full list: [0.32.0](changelog.md#0320-2026-07-28) and [0.32.2](changelog.md#0322-2026-07-28) in the changelog

## 0.31

### Changes that do not raise {#0-31-silent}

- Credential fields read back as `SecretStr`. [Call `.get_secret_value()`](#0-31-secret-credentials).
- `Metrics()` with no endpoint exports nothing, where it sent to `localhost:4318`. [Set an endpoint](#0-31-metrics-auto-exporter).

### Changes that raise {#0-31-raising}

None.

### Credential fields hide their value {#0-31-secret-credentials}

`basic_auth_password` on `TraceConfig` and `MetricsConfig`, and `password` on
`PostgresConfig` and `RedisConfig`, are now `SecretStr`. Same shape as the
0.32 change above: passing a plain string still works, reading it back needs
`.get_secret_value()`.

### `Metrics()` no longer defaults to localhost {#0-31-metrics-auto-exporter}

`Metrics()` now defaults to the `auto` exporter. With an endpoint configured
it exports over OTLP HTTP. Without one it auto-disables into a true no-op,
where it previously fell back to `localhost:4318`.

**This one fails quietly.** If you relied on the implicit localhost default,
metrics simply stop arriving and nothing raises. Set the endpoint
explicitly:

```python
Metrics(endpoint="http://localhost:4318")
```

Or from the environment, `GREL_METRICS_ENDPOINT`.

The upside is that you can now register `Metrics()` unconditionally: an
auto-disabled `Metrics` installs no provider and never conflicts with a
second app.

Full list: [0.31.0 in the changelog](changelog.md#0310-2026-07-27)

## 0.30

### Changes that do not raise {#0-30-silent}

None.

### Changes that raise {#0-30-raising}

- `Operation.response` is now a `result()` method. [Use `result()`](#0-30-operation-result).

### `Operation.response` became `result()` {#0-30-operation-result}

The idempotency `Operation.response` attribute is now a `result()` method,
typed as the stored type so a replay branch returns it without a cast.

```python title="fragment"
async with idem(key) as op:
    if op.replayed:
        return op.result()  # was: op.response
    ...
```

It is valid **only** on a replay. Calling it on a first execution raises
`IdempotencyStateError`, so keep it behind `if op.replayed:`.

Full list: [0.30.0 in the changelog](changelog.md#0300-2026-07-18)

## About deprecation

A change in behavior or a rename warns for one minor release before it lands. The warning ships in one minor, such as `0.43.0`, and the change in the next, such as `0.44.0`. A patch release never adds a warning.

**A changed default** warns with `GrelmicroFutureWarning` while you leave the
argument at its default. The message names the release that switches it, the
argument that keeps today's behavior, and the argument that adopts the new one.
Pass either argument and the warning stops. Your code then behaves the same
before and after the switch.

**A renamed name** ships beside the old one. The old name warns with
`GrelmicroFutureWarning` for one minor release and is removed in the next.

The changelog lists the warning under **Deprecated** in the release that adds
it, and the switch under **Breaking** in the release that makes it. Each
breaking release has a note on this page.

To fail your tests on each announced change they run, promote the warning to
an error:

```toml
[tool.pytest.ini_options]
filterwarnings = ["error::grelmicro.GrelmicroFutureWarning"]
```

Each switching release also has its own category, such as
`Grelmicro046Warning` for the changes that land in 0.46.0. Filter on it to
catch one release's changes and leave the others alone:

```toml
[tool.pytest.ini_options]
filterwarnings = ["error::grelmicro.Grelmicro046Warning"]
```
