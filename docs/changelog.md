# Changelog

## Unreleased

### Breaking
* 💥 A `requires=` value that names no scope, such as `requires="clustr"` or an empty one, raises `SettingsValidationError` on every component and on `@tasks.job`. The error names the value. Pass a scope, such as `requires="cluster"`. ([#1286](https://github.com/grelinfo/grelmicro/issues/1286))
* 💥 A Postgres table name too long for the names an adapter builds from it raises `SettingsValidationError` on the cache, outbox, rate limiter, circuit breaker, read-write lock and leader election adapters. The error names the longest table name the adapter takes. Pass a shorter `table_name=`, or `table=` for the outbox. ([#1298](https://github.com/grelinfo/grelmicro/issues/1298))
* 💥 The Postgres and SQLite lock and schedule stores and the SQLite read-write lock store default to `grelmicro_locks`, `grelmicro_schedules` and `grelmicro_rwlocks`. Left at its default, a store whose database holds only its old table refuses to open with `SettingsValidationError`. One that finds both tables uses the new one and warns with `SplitTablesWarning`. Pass `table_names="legacy"` to the provider to keep the old names. ([#1152](https://github.com/grelinfo/grelmicro/issues/1152))
* 💥 An outbox payload model with no `__outbox_topic__` of its own takes its class name as its topic, not the topic of a parent or a mixin. A parametrized generic model such as `Event[int]` takes the topic of `Event`, so every parametrization shares one. ([#1313](https://github.com/grelinfo/grelmicro/issues/1313))
* 💥 `IdempotentRequests` and `IdempotentRequestsMiddleware` default to `fingerprint_body=True`. A key reused with a different body gets `422` instead of the first response, and a request body over `max_body_size` gets `413`. Pass `fingerprint_body=False` to keep the replay. ([#1349](https://github.com/grelinfo/grelmicro/pull/1349))
* 💥 Request spans on FastAPI, Starlette and Litestar, `UvicornAccessFormatter` and uvicorn's WebSocket handshake lines record every query value as masked and keep each name, as `AccessLog` writes it. A query part with no value, or whose name holds anything but letters, digits, `_`, `.`, `-` and brackets, is masked whole, in `AccessLog` too. A URL with a password inside the path is redacted on each of them. A dashboard or alert that reads a query value from a span or a uvicorn line no longer finds it. See the [migration guide](migration.md#0-46-request-queries).
* 💥 `Grelmicro.describe()` and `grelmicro check` show a config value only when it is what the declared field it is written under holds, and that field holds no credential. A value a custom type or serializer writes differently, and a key no field declares, show as `***`. See the [migration guide](migration.md#0-46-describe-values).
* 💥 The FastAPI integration needs FastAPI 0.142.3 or later. Importing it on an earlier release raises `DependencyVersionError`, which names the floor.
* 💥 A Redis or Valkey URL timeout, `?socket_timeout=` or `?socket_connect_timeout=`, that is empty, not a positive finite number, or set twice raises `SettingsValidationError` when the provider is built. Before, a plain `redis://` URL passed it to the client: an empty one was ignored, a repeated one used its first value, and `-1` or `nan` reached the client. A `redis+cluster://` URL ignored its timeouts, so one with a bad timeout built too. Set each timeout once, to the seconds to wait. See [Redis and Valkey](providers/redis.md#timeouts). ([#1611](https://github.com/grelinfo/grelmicro/issues/1611))
* 💥 The `fastapi` extra allows FastAPI below 0.168.5. From 0.168.5, FastAPI builds the routes of an included router on demand, and `micro.install(app)` raised `AttributeError` on an app that includes a router and uses `AuthenticatedRequests`, `CachedResponses`, `IdempotentRequests` or `ConditionalRequests`, or imports `AuthenticatedRequests`, `RateLimitedRequests`, `Anonymous` or `RateLimited`. Importing the FastAPI integration on FastAPI 0.168.5 or later raises `DependencyVersionError`, which names the range grelmicro runs on. This holds without the `fastapi` extra too, even on an app with no router. An app that requires FastAPI 0.168.5 or later and installs `grelmicro[fastapi]` gets grelmicro 0.45.10 from pip and uv. With `grelmicro[fastapi]>=0.46.0`, pip and uv refuse to resolve it instead. ([#1638](https://github.com/grelinfo/grelmicro/issues/1638))
* 💥 grelmicro needs Pydantic 2.14.0 or later, and the `postgres` extra needs asyncpg 0.32.0 or later. They are the first releases with Python 3.15 wheels. On Python 3.15 an older release builds from source, and Pydantic 2.12.4 fails to build. ([#1640](https://github.com/grelinfo/grelmicro/issues/1640))

### Added
* ✨ `Semaphore` in `grelmicro.coordination` holds up to `limit` permits at once across every replica on Redis, Valkey, Postgres or SQLite, with the waits and errors of `Lock`. A permit is a lease that renews with `extend()` or `hold(auto_extend=True)` and comes back when its holder dies. It is 🧪 Experimental. On Postgres it creates the table `grelmicro_semaphores` and the function `grelmicro_semaphores_acquire_v1`, and on SQLite the table, at the first permit call. An app that takes no semaphore gets neither, so upgrading adds nothing to the database of an app that only locks. On Redis its key ends with `|`, which no lock, read-write lock or leader election name can hold. A gated cron task name that holds `|` warns, as the entry on colliding coordination names says. See [Semaphore](coordination/semaphore.md). ([#985](https://github.com/grelinfo/grelmicro/issues/985))
* ✨ `CircuitBreaker.failure_rate(...)` and `FailureRateConfig` open a circuit when the share of failed calls over the last `window` reaches `failure_rate`, once the window holds `minimum_calls` calls. A success between two failures resets nothing, so mixed traffic that keeps a consecutive-count breaker closed opens it. It runs on the memory, Redis, Valkey, Postgres and SQLite backends, with the state shared as for consecutive-count. Postgres and SQLite add a nullable `fr_window` column on start. With `auto_migrate=False`, a failure-rate breaker raises `SettingsValidationError` with the SQL to run. Consecutive-count circuits store what they stored before. `CircuitBreaker.config` is now typed as the `ConsecutiveCountConfig | FailureRateConfig` union, as `RateLimiter.config` is: a type checker wants `isinstance(cb.config, ConsecutiveCountConfig)` before `cb.config.error_threshold`. ([#978](https://github.com/grelinfo/grelmicro/issues/978))
* ✨ The outbox runs on SQLite, for an app on one host: `Outbox(SQLiteProvider("app.db"), requires="host")`. `publish` joins your transaction on an `aiosqlite` connection or a SQLAlchemy `AsyncSession`, and the processes that share the file claim disjoint batches with a lease. SQLite has no commit signal, so the relay wakes on `poll_interval` only. ([#1238](https://github.com/grelinfo/grelmicro/issues/1238))
* ✨ `Tasks` and `TaskRouter` take `routers=[...]`, the same as calling `include_router` for each, as `Outbox` and `OutboxRouter` already do. ([#1310](https://github.com/grelinfo/grelmicro/issues/1310))
* ✨ `check_freshness(version, last_modified=...)` puts `Last-Modified` on a read and answers `If-Modified-Since` with `304`. `check_precondition(version, last_modified=...)` answers `If-Unmodified-Since` with `412`. An entity tag the client sends decides first, as RFC 9110 orders it, and a naive `datetime` raises `ValueError`. The OpenAPI schema lists both headers. ([#785](https://github.com/grelinfo/grelmicro/issues/785))
* ✨ Every HTTP concern has a per-route form on FastAPI, Litestar and Starlette. Litestar gains `CachedResponse()` and `Idempotent()` as `opt` mappings and `RateLimited(...)` as handler middleware. Starlette gains the `@Anonymous()`, `@CachedResponse(...)`, `@RateLimited(...)` and `@Idempotent(...)` decorators. FastAPI gains `Idempotent()`. `Idempotent(required=True)` covers a route `IdempotentRequests` does not name and requires its key, and never relaxes `require_key=True`. The OpenAPI schema lists the key on such a route, and the `429` on a route with a rate limit of its own. Litestar's and Starlette's `RateLimited(...)` raise `TypeError` without `trusted=` and without a `key=` of your own, and with `key=by_caller` or `key=by_claim(...)` without `trusted=`, as `RateLimitedRequests` does. ([#1361](https://github.com/grelinfo/grelmicro/issues/1361))
* ✨ `ConditionalRequired()` declares on a Litestar handler, as a guard, and on a Starlette endpoint, as a decorator, that a write without `If-Match` or `If-None-Match` is answered `428`. The OpenAPI schema marks `If-Match` required on that Litestar route, as on FastAPI. ([#1050](https://github.com/grelinfo/grelmicro/issues/1050))
* ✨ `forget_observables()` in `grelmicro.testing` drops the observable instruments created between two runs, so a test's callbacks never run in the next test. ([#1502](https://github.com/grelinfo/grelmicro/pull/1502))
* ✨ `RedisProvider` and `ValkeyProvider` take `socket_timeout=` and `connect_timeout=`, also read from `REDIS_SOCKET_TIMEOUT` and `REDIS_CONNECT_TIMEOUT`, or `VALKEY_*` for Valkey, and from `RedisConfig`. `RedisProvider.sentinel()` and `RedisProvider.cluster()` take them too. A call to a server that stops answering raises `TimeoutError` after `socket_timeout` seconds. Left unset, the client library's default applies as before. A timeout set both in the URL and beside it raises `SettingsValidationError`, and so does one that is not a positive number, or a bool. `RedisConfig` and `ValkeyConfig` refuse a bool with pydantic's `ValidationError`. See [Redis and Valkey](providers/redis.md#timeouts). ([#1611](https://github.com/grelinfo/grelmicro/issues/1611))
* ✨ `GREL_LOG_CREDENTIAL_MASKING_ENABLED=true`, or `configure(credential_masking_enabled=True)`, writes `***` for a top-level log field whose name names a credential, such as `password`, `api_key` or `session_id`, on every backend and in every format, by the rule `describe()` masks config fields by. It is off by default. The field keeps its name, and a line with no such field is written byte for byte as with masking off. A `bool`, `None`, a count such as `max_tokens`, `prompt_tokens` or `api_tokens` but not `secret_tokens`, `lock_key`, `cache_key`, `token_type` and `auth_method` keep their value. The rule also masks fields that hold no credential, such as `code`, `key` and `event_key`. Nested values, the message, its arguments and exception text are written as given. See [Credentials in fields](logging/index.md#credentials-in-fields). ([#1571](https://github.com/grelinfo/grelmicro/issues/1571))

### Changed
* ♻️ `include_router` on `Tasks` and `TaskRouter` refuses a router that is the router itself or one that includes it, with `TaskRouterError`. Before, the app failed to start with `RecursionError`. ([#1310](https://github.com/grelinfo/grelmicro/issues/1310))
* ♻️ `@idempotent` and an `Idempotency` used as `@idem` refuse a `classmethod`, `staticmethod` or `property` object with `TypeError` when they decorate it. Before, every call failed. Put `@classmethod` above `@idempotent`. ([#1360](https://github.com/grelinfo/grelmicro/issues/1360))
* ♻️ `@cached` and `RateLimiter` refuse a key or tag template that converts a field with anything but `!r`, `!s` or `!a`, such as `{user_id!z}`, when they decorate. Before, every call failed. A positional field nested in a format spec is refused with the whole template quoted. ([#1358](https://github.com/grelinfo/grelmicro/issues/1358))
* ♻️ `Idempotency` writes one record per call, and no longer the two entries 0.45.3 reads, so the stored size per key halves. Records stored by 0.45.3 are still read. A replica still on 0.45.3 does not replay a response stored by this version, so upgrade every replica to 0.45.4 or later first. ([#1490](https://github.com/grelinfo/grelmicro/pull/1490))
* ⚡️ JSON log lines are written with `pydantic_core` on every backend, and each line stays the one 0.45.7 wrote. A small flat record takes about a third less time to write. A record that holds a long list of dicts takes longer than before. `GREL_LOG_JSON_SERIALIZER=stdlib` keeps the standard library. ([#1563](https://github.com/grelinfo/grelmicro/pull/1563))
* ⚡️ `RedisCacheAdapter.delete_many` deletes up to 600 adapter keys in one round trip, not one per key. A bigger batch takes one round trip per 600 adapter keys. Each round trip is atomic, and the batch is not. `TTLCache.delete_many` deletes 5 adapter keys per cache key on a named cache, so one round trip covers 120 cache keys, and 2 on the cache named `default`, so 300. A `TTLCache.delete` takes one round trip instead of two. See the [migration guide](migration.md#0-46-cache-names).
* ♻️ grelmicro writes JSON with `pydantic_core`, the serializer pydantic uses: cached values, outbox payloads, job arguments, context and results, config values, health and error bodies, and the protected resource metadata. Cached values, health and error bodies hold text outside ASCII as UTF-8, not escaped. What a database or a config value stores stays in ASCII, as before. Every value an earlier release wrote reads back as before. The written text can differ where it reads back the same. A small float such as `1e-05` is written as `0.00001`, a DEL character is written as is, not escaped, and job arguments and results are written without spaces. An int with more than 4300 digits, which raised before, is now written. ([#1543](https://github.com/grelinfo/grelmicro/issues/1543))
* ♻️ One rule reads a name as a credential's in `describe()` and in a URL parameter. A name that holds a credential word is one, whatever words come before or after it, such as `secret_id`, `use_token` or `token_endpoint`. Words run together, plurals, numbers and any case count, such as `accessToken`, `dbpassword`, `tokens` and `api_keys`. It also reads `authorization`, `seed`, `pin`, `pepper`, `hmac`, `csrf`, `session`, `kubeconfig`, one-time and recovery codes such as `device_code`, sign-in links, service accounts, webhook URLs and connection strings. A config field of type `int` or `float` shows its value when its name starts with a flag word such as `max_`, or ends in a word such as `_count`, `_ttl`, `_id`, `_url`, `_name` or `_type`, as `max_tokens` and `token_ttl` do, and a `bool` or `Literal` field shows whatever its name. `oauth` is a credential word, and `oauth_issuer` and `oauth_endpoint` show. `author`, `primary_key` and `foreign_key` show. A field read from an alias, a validation alias, an alias path or an alias choice whose name reads as a credential is masked.
* ♻️ `describe()` masks a credential in config text with no scheme, such as `app:...@db:5432`, `/callback?code=...`, `password=...`, `password: ...`, `--password ...`, `--spring.datasource.password ...`, `mysql -p...`, `redis-cli -a ...` or `sshpass -p ...`. A `password=` value runs to the next space, as libpq reads it, and a quoted one to its closing quote. In a URL query, the other parameters still show.
* ♻️ A Slack, Discord or Microsoft Teams webhook URL, a Slack trigger or workflow URL and a Telegram bot URL show their host and mask their path, wherever grelmicro redacts a URL. The host is read in any case, with a port, a trailing dot, fullwidth letters or an encoded dot. The path is read decoded, in any case, and with no empty or dot segments. In config text, the URL may have no scheme or use backslashes.
* ♻️ `describe()` reads each URL in config text from where it starts, so a plain URL in a sentence shows as written, and a webhook URL after another URL, inside a query value or in a list masks its path. An address with no password, such as an email, shows as written, unless a `:` earlier in the text could start its password. A `user:password@host` masks its password and shows the words before it. Config text is read in time that grows with its length.
* ♻️ `describe()` masks the password argument of `mysqldump`, `mysqladmin`, `mysqlimport`, `mariadb`, `mariadb-dump`, `valkey-cli -a`, `keydb-cli -a`, `mongosh -p`, `mongo -p`, `docker login -p`, `podman login -p`, `sqlcmd -P`, `az login -p`, `lftp -u`, `smbclient -U`, the `ldapsearch` family's `-w` and `htpasswd -b`. It masks a Redis `requirepass` or `masterauth` value on a config line, after `--` or after `CONFIG SET`, and shows the word in a sentence.
* ♻️ `SettingsValidationError` shows a fixed reason in place of the validator's message for a field that holds a credential, by its type, its name or its value. The field is found under its name, its alias, its validation alias, an alias path or an alias choice. Every other message still has the rejected value removed. A message that then still repeats eight characters or more of the value, in any case, escaped or encoded, is withheld.

### Deprecated
* 🗑️ A `PostgresProvider` with no `command_timeout` in code or `POSTGRES_COMMAND_TIMEOUT` warns with `Grelmicro047Warning` where it is built. So does a `RedisProvider` or `ValkeyProvider` with no `socket_timeout` in code, the URL or the environment, on redis-py before 8 or valkey-py before 6.1, which wait for a reply with no limit. From 0.47.0 a Postgres call stops waiting after 30 seconds, and a Redis or Valkey reply after 5 seconds, as redis-py 8 already does. Pass `command_timeout=None` or `socket_timeout=None` to keep no limit. See the [migration guide](migration.md#0-46-command-timeout). ([#1611](https://github.com/grelinfo/grelmicro/issues/1611))
* 🗑️ FastAPI's `RateLimited(...)` without `trusted=` and without a `key=` of your own, or with `key=by_caller` or `key=by_claim(...)` without `trusted=`, warns with `Grelmicro047Warning` at the line that declared it. A call without a verified caller is metered only by an address a middleware resolved before it, and otherwise not at all. From 0.47.0 it raises `TypeError`, as Litestar's and Starlette's `RateLimited(...)` and `RateLimitedRequests` do. Pass `trusted=`. See the [migration guide](migration.md#0-46-route-rate-limit-trusted).
* 🗑️ `IdempotencyMiddleware` and `RateLimitMiddleware` are renamed to `IdempotentRequestsMiddleware` and `RateLimitedRequestsMiddleware`, after the components that add them, as `CachedResponsesMiddleware` is. The old names still import from `grelmicro.http` and give the same class, and warn with `Grelmicro047Warning` at the line that reads them. A star import still binds them and warns once per name. From 0.47.0 they raise `ImportError`. Import the new names. ([#1362](https://github.com/grelinfo/grelmicro/issues/1362))
* 🗑️ `TTLCache` with `maxsize` or `ttl` passed by position, such as `TTLCache(128, 60)`, works as before and warns with `Grelmicro047Warning` at the line that built it. From 0.47.0 `TTLCache` takes only its name by position, like every other pattern, and such a call raises `TypeError`. Pass `maxsize=` and `ttl=` by keyword. See the [migration guide](migration.md#0-46-ttl-cache-keywords). ([#1362](https://github.com/grelinfo/grelmicro/issues/1362))
* 🗑️ A `RateLimiter` name that holds `:`, such as `api:login`, warns with `Grelmicro047Warning` at the line that built the limiter, on every backend. Its buckets are shared with a limiter named before the `:`: the key `login:x` on `api` meters what the key `x` meters on `api:login`. From 0.47.0 it raises `SettingsValidationError`. Rename it, such as `api-login`. See the [migration guide](migration.md#0-46-rate-limiter-names).
* 🗑️ A Postgres rate limiter with `auto_migrate=False`, on a schema that lacks the stored functions of this release, warns with `Grelmicro047Warning` and calls the functions an earlier release installed. Those time an acquire that waited for the key lock from when it arrived. From 0.47.0 it raises. Start one replica with `auto_migrate=True` to install them. See the [migration guide](migration.md#0-46-postgres-functions).
* 🗑️ A key that the Postgres cache, rate limiter, circuit breaker or idempotency store keeps and that starts with the control characters U+001F U+001D warns with `Grelmicro047Warning`. From 0.47.0 it is stored under a form of its own, so what it names, such as a cached value, a rate limit count, an idempotency record or a circuit, starts over once. Pick a key that starts with other characters to keep it. The Postgres outbox keeps its keys as they are, so it does not warn. See the [migration guide](migration.md#0-46-postgres-reserved-key).
* 🗑️ `Retry`, `@retry`, `Fallback` and `@fallback` warn with `Grelmicro047Warning` where they decorate a generator function, sync or async. So does `CircuitBreaker` on a sync generator function. Its body runs while it is iterated, so an error raised there escapes `Retry` with no retry and `Fallback` with no fallback value, and `CircuitBreaker` counts a stream that fails as a success. From 0.47.0 they raise `TypeError`. Wrap the function that consumes it, or the call inside the body. ([#1359](https://github.com/grelinfo/grelmicro/issues/1359))
* 🗑️ A `LeaderElection(metadata=)` key that is not a Kubernetes annotation name, such as `pod name`, `deployment/region`, an empty key or one over 63 characters, warns with `Grelmicro047Warning` when the election is built, on every backend. The Kubernetes backend fails every acquire on such a key, so the worker never leads there. From 0.47.0 it raises `SettingsValidationError`. ([#1455](https://github.com/grelinfo/grelmicro/issues/1455))
* 🗑️ `Metrics` warns with `Grelmicro047Warning` when it starts over a meter provider of your own, or stops after one was installed while it ran. From 0.47.0 it leaves yours in place and OpenTelemetry refuses one installed later. ([#1502](https://github.com/grelinfo/grelmicro/pull/1502))
* 🗑️ A key in an `ExternalConfig` source that sets a field passed as a keyword argument still replaces it once the app opens, and now warns with `Grelmicro047Warning` once per component and field, at the line that built the component. From 0.47.0 the keyword argument wins, as the configuration page says. Remove the key or the keyword argument. ([#1568](https://github.com/grelinfo/grelmicro/issues/1568))
* 🗑️ A `GREL_FALLBACK_{NAME}_DEFAULT` key in an `ExternalConfig` source still applies as the text it holds, and now warns with `Grelmicro047Warning` once when JSON reads it as another value. From 0.47.0 the key is read as JSON, as the variable is: `false` applies as the bool and `[1, 2]` as a list. Text that is not JSON applies as text in both. ([#1568](https://github.com/grelinfo/grelmicro/issues/1568))
* 🗑️ A Postgres or SQLite job store adds an `end_order` column to its job table on its first job call. The column is nullable, so adding it rewrites no row. On Postgres the store also creates a sequence for it, and on SQLite the partial index `<table>_end_order_idx`. With `auto_migrate=False`, a table without the column warns once with `Grelmicro047Warning` when the store opens, or at its first job call when it opens before its provider, and the warning gives the SQL to run. On Postgres, so does a missing sequence, or an app role without `USAGE` on it or without `SELECT` and `UPDATE` on the column, with `auto_migrate` on or off. The store then keeps the jobs with the latest end time, as 0.45 did. From 0.47.0 it raises `SettingsValidationError`. See the [migration guide](migration.md#0-46-job-end-order). ([#1370](https://github.com/grelinfo/grelmicro/issues/1370))
* 🗑️ A value in a JSON log record that `pydantic_core` writes differently, such as a `set`, `bytes`, a pydantic model, a `SecretStr`, a pydantic URL or a `None` dict key, is still written as before and warns with `Grelmicro047Warning` once per kind. From 0.47.0 it takes the `pydantic_core` form, such as a JSON array for a `set`. `GREL_LOG_JSON_SERIALIZER=stdlib` keeps the standard library's text. ([#1563](https://github.com/grelinfo/grelmicro/pull/1563))
* 🗑️ On Python 3.15, a `frozendict` value or error in a `logfmt` line is still written as its text, and now warns with `Grelmicro047Warning` once per process. From 0.47.0 it is written in dot notation, as a dict is. Log `dict(value)` to take that form now. See the [migration guide](migration.md#0-46-logfmt-frozendict).
* 🗑️ `GREL_LOG_JSON_SERIALIZER=orjson` warns with `OrjsonSerializerFutureWarning`, both a `Grelmicro047Warning` and an `OrjsonSerializerWarning`, so a filter on either matches it. From 0.47.0 the value raises `SettingsValidationError`. ([#1563](https://github.com/grelinfo/grelmicro/pull/1563))
* 🗑️ Two lock names that share one Kubernetes Lease warn with `Grelmicro047Warning`, such as `jobs:eu` and `jobs/eu`, which both become `jobs-eu`. The Lease keeps the name of its holder, so an acquire under another name while the Lease is held warns on every replica, from any process. A free or expired Lease never warns. While one of them holds the Lease, the other never acquires, renews or releases it, also with the same worker, so only one of two leader elections on one Lease leads. The warning names both names and the Lease. From 0.47.0 such an acquire raises `SettingsValidationError`, so it ends a leader election, and every other Lease name stays as it is. Rename one of them. ([#1454](https://github.com/grelinfo/grelmicro/issues/1454))
* 🗑️ `TTLCache.clear()` warns with `Grelmicro047Warning` once per cache when it removes more than the cache's own entries: on a backend another cache, an `Idempotency` or `CachedResponses` uses, or one shared with other processes, such as Redis. From 0.47.0 a cache keeps its keys under its name and its `clear()` removes only its own entries. Call `delete_many` or `delete_tags` to remove only your own entries now. Two caches with different names on one backend share their keys until then and warn nothing. From 0.47.0 they no longer share entries, and each named cache starts empty once at the upgrade, since its keys move. During a rolling deploy, each write of a named cache on 0.46 also deletes the copy a 0.47.0 replica reads, so a `set` or a `delete` reaches both versions. Two cases still read an old value until it expires: a load racing a write on the other version, and `clear()` on 0.47.0, which removes only what 0.47.0 wrote. Upgrade every replica to 0.46 before any runs 0.47.0. `Idempotency` and `CachedResponses` keep their keys, so no stored record is lost and no request runs twice across the upgrade. See the [migration guide](migration.md#0-46-cache-names).
* 🗑️ A `LeaderElection` whose `worker` is set, in code, in a config or from `GREL_LEADERELECTION_WORKER`, warns with `Grelmicro047Warning` once, where it is built. It holds its lease as that worker alone, so replicas given the same value are one holder and all lead at once. From 0.47.0 it holds the lease as the worker plus a suffix of its own process. Leave `worker` unset to take an identity of its own now. In Kubernetes, a worker equal to the pod name Kubernetes generated, which is the pod's hostname, does not warn. A hostname set with `spec.hostname`, the same for every pod, still warns, unless it ends like a generated name, such as `worker-1`. Never set the worker to a shared `spec.hostname`. A lock, a read-write lock and a task lock already add an identity of their own task, so they are not affected. See the [migration guide](migration.md#0-46-leader-worker).
* 🗑️ `JWTVerifier.jwks()`, and `JWTVerifier.from_config` with a `JWKSConfig`, warn with `Grelmicro047Warning` once, where the verifier is built, when no issuer is set in code, in the config or in `GREL_JWTVERIFIER_ISSUER`. Such a verifier accepts a token from any issuer the key set signs for, such as another tenant of a key set many tenants share. From 0.47.0 it raises `SettingsValidationError`, the way a missing `audience=` does. Pass `issuer=` the issuer your tokens name, or `issuer=[]` to keep accepting any. Keys held in code and `JWTVerifier.discover()` are not affected. See the [migration guide](migration.md#0-46-jwks-issuer).
* 🗑️ A cron or interval task gated by a claim, a `TaskLock` without a name or a `LeaderElection`, warns with `Grelmicro047Warning` once, where it is built, when it has no `name=`. A `Job` without `name=` on a store shared beyond the process warns the same way when it starts. Their name is a stored key taken from where the function lives, so moving or renaming the function changes it, and during a rolling deploy the old and the new code claim under different keys. From 0.47.0 they raise `SettingsValidationError` without `name=`. Pass `name=`. On a cron task or a job, the name the warning prints keeps today's key. On an interval task, adding `name=` moves its claim once, so during that deploy it can run once on two workers. See the [migration guide](migration.md#0-46-task-names).
* 🗑️ `Trace` and `Metrics` left at `exporter="auto"` warn with `Grelmicro047Warning` once, when they start, at the line that built them, when they export to an OTLP endpoint and `OTEL_EXPORTER_OTLP_PROTOCOL`, or the variable of their signal, is `grpc`. `auto` exports over HTTP whatever that variable says, so a collector that only speaks gRPC receives nothing. From 0.47.0 `auto` follows it. Pass `exporter="otlp-http"` to keep HTTP or `exporter="otlp-grpc"` to adopt gRPC now. See the [migration guide](migration.md#0-46-otlp-protocol).
* 🗑️ An `Outbox` that takes its table from `GREL_OUTBOX_TABLE`, or `GREL_OUTBOX_{NAME}_TABLE`, warns with `Grelmicro047Warning` once, where it is built. The table holds the staged messages, so a replica given another value writes to a table the other relays never read. From 0.47.0 the variable raises `SettingsValidationError`. Pass `table=` in code and remove the variable. See the [migration guide](migration.md#0-46-outbox-table).
* 🗑️ `Retry(name, backoff)` with `backoff` passed by position warns with `Grelmicro047Warning`, at the line that built the policy. Every other pattern takes only its name by position. From 0.47.0 `backoff` is keyword-only, so passing it by position raises `TypeError`. Pass `backoff=`. See the [migration guide](migration.md#0-46-retry-backoff).
* 🗑️ The `do_*` methods of `Lock`, `TaskLock` and the read and write modes of `ReadWriteLock`, such as `Lock.do_acquire`, warn with `Grelmicro047Warning` and are removed in 0.47.0. They are internal steps, public by mistake, and skip the checks and the bookkeeping of the public methods. A subclass that overrides a `do_*` method is still called, and warns at its class. Use `acquire()`, `release()` and the other public methods. See the [migration guide](migration.md#0-46-lock-do-methods).
* 🗑️ An `Outbox` also counts on `grelmicro.outbox.publishes` and `grelmicro.outbox.deliveries`, which carry `grelmicro.outbox.name` and `grelmicro.outcome`, so two outboxes can be told apart and a dead letter shows in an outcome query. A delivery whose handler raised counts as `error` with `error.type`, so the outcome query that finds a failure anywhere in grelmicro finds it, and `grelmicro.outbox.next` says whether the message is tried again (`retry`) or moved to the dead state (`dead`). A message reclaimed past `max_attempts` after a crash counts as `error` with `error.type` set to `max_attempts_exceeded`. A retry the handler asks for with `Retry` counts as `deferred`, and a `Cancel` as `discarded`. A `publish` whose staging raises counts as `error` too. The counters `grelmicro.outbox.published`, `delivered`, `retried` and `dead_lettered` still count as before, and 0.47.0 removes them. A metric cannot warn, so move dashboards and alerts now. See the [migration guide](migration.md#0-46-outbox-metrics).
* 🗑️ A circuit breaker stores a number for each half-open round, in a `ho_round` column on Postgres and SQLite and a `ho_round` field on Redis and Valkey. A probe still counts in the half-open round where it ends. A Postgres or SQLite store adds the column on start, and Postgres adds two stored functions that write it. With `auto_migrate=False`, a schema that misses either warns once with `Grelmicro047Warning`, at the line that built the store, and the warning gives the SQL to run. From 0.47.0 such a store raises `SettingsValidationError` at start, and a probe counts only in the round that admitted it. See the [migration guide](migration.md#0-46-circuit-breaker-round). ([#1553](https://github.com/grelinfo/grelmicro/issues/1553))
* 🗑️ A `Shield` with a cache on a method that takes `self`, with no `cache_key=` or `key_template=`, warns with `Grelmicro047Warning` when it decorates the method, or when `reconfigure` adds the cache later. Its default key depends on the object's identity. From 0.47.0 it raises `TypeError`. ([#1357](https://github.com/grelinfo/grelmicro/issues/1357))
* 🗑️ A UTC `datetime` or `time`, a UTC offset with seconds, a `None` dict key and a pydantic dataclass are written to JSON as before and warn with `Grelmicro047Warning`. From 0.47.0 they are written as `pydantic_core` writes them: `Z` for UTC, the offset cut to whole minutes, `"None"` for the key, and the dataclass as its `model_dump_json()`. A dataclass field named with a leading `_` is never written, except in what a computed field or a serializer of a pydantic object returns, which is written as pydantic writes it. ([#1543](https://github.com/grelinfo/grelmicro/issues/1543))
* 🗑️ On Redis, a coordination name that takes the key of another lock warns with `Grelmicro047Warning` the first time its adapter uses it, once per key. That is a `ReadWriteLock` name ending in `:r` or `:i`, on every layout. With no provider `prefix`, it is also a gated cron task named after another lock's key: `lock:orders`, `tasklock:orders`, `fence:lock:orders`, `fence:tasklock:orders` or `rwlock:orders` on a single server, and `le_us:leader:orders` on a single server or a cluster. A gated cron task name that holds `|` warns on every layout, since every `Semaphore` key ends with `|`. A `Lock` or `LeaderElection` adapter given its own `prefix` can also take another lock's key. Such an adapter is compared with the other families' default prefixes, so it can warn or miss. Such a name shares state with the other lock. From 0.47.0 Redis refuses such a name: the lock's acquire raises `LockAcquireError`, caused by `SettingsValidationError`, and a gated cron task records each fire as `coordination_error` and runs nothing. No other backend warns, and every key stays where it is. Rename the lock or task. ([#1454](https://github.com/grelinfo/grelmicro/issues/1454))

### Fixed
* 🐛 A release that runs to its end after its caller was cancelled, and then fails, is read and logged once as a warning that names what it released, on a lock, task lock, read-write lock, semaphore or leader election, such as `release of lock 'cart' failed after its caller was cancelled: LockReleaseError (cause: TimeoutError)`. Before, asyncio reported it as `Task exception was never retrieved` with a traceback and no lock name. ([#1614](https://github.com/grelinfo/grelmicro/issues/1614))
* 🐛 A `key=` of your own that returns `None`, with no `trusted=`, logs a warning once per limiter that the request went through unmetered, on `RateLimitedRequests` and on a route's `RateLimited(...)` with FastAPI, Litestar and Starlette. `None` still leaves the request unmetered. A key that calls `by_caller` or `by_claim(...)` itself never falls back to the address, so the warning names the key and says to pass either as `key=` with `trusted=`.
* 🐛 A warning that warns once raises again on the next use when a filter turns it into an error: `TTLCache.clear()`, a keyword argument a config source replaced on reload, a mounted key read as JSON in 0.47.0, a variable `GREL_ENV_LOAD=0` leaves unread, an unknown environment, a pattern whose backend falls short, the `Metrics` changes and a job named after its function. Before, only the first use raised: a second `clear()` on a shared backend removed every entry, and later reloads replaced the keyword in silence. The warning for a log value and the one for a leader election that never ran still never raise, so a log call or a task loop never fails on them.
* 🐛 On Postgres, a circuit breaker opened by `transition()` or by an outcome recorded outside a call, while another call held the breaker, counts its cool-down from when it opened. Before, it counted from when it was asked to open, so the circuit let a probe through early. `_cb_record_error_v3` and `_cb_record_success_v3` now take the breaker lock before they call their `_v2` function, as `_cb_try_acquire_v3` and `_cb_transition_v3` do. With `auto_migrate=False`, the fix applies once these functions are installed. The `_v2` functions keep the bodies earlier releases install, so a replica on an earlier release that installs them again during a rolling deploy changes nothing.
* 🐛 On Postgres, a cache key or tag, a rate limiter key, an idempotency key and the key of a keyed circuit breaker can hold a NUL character, as on the other backends. Before, such a key raised a database error.
* 🐛 On Postgres, a rate limiter acquire that waits for another acquire of the same key is timed when it runs. Before, it was timed from when it arrived, so a later request on that key could get through early. The fix ships as new functions, `<table>_tb_acquire_v2` and `<table>_gcra_acquire_v2`, so a replica on an earlier release that starts during a rolling deploy or a rollback keeps its own functions and cannot put the old timing back. Both share the same rows and the same key lock. [Install the new functions](migration.md#0-46-postgres-functions).
* 🐛 Every Postgres store starts on an app role that does not own the schema, once the owner has created it. Before, `Coordination(provider)` failed on such a role with `permission denied for schema public`, or with `must be owner of function grelmicro_rwlocks_acquire_read_v2` when the role could create. A store still runs each statement, and skips one Postgres refuses for a missing right when the object is already in place as this release defines it. A missing or outdated object still raises the Postgres error, with a note that holds the SQL the owner has to run. The lock, read-write lock, leader election, schedule, semaphore, cache, outbox, idempotency, rate limiter and circuit breaker stores are fixed. The job store already ran no DDL on a table that had everything. See [Postgres](providers/postgres.md#run-on-an-app-role-that-does-not-own-the-schema).
* 🐛 A meter taken from a provider object kept from before the start, and a counter, histogram or gauge from `micro.metrics`, records in every later run of the app, not only the first. ([#1502](https://github.com/grelinfo/grelmicro/pull/1502))
* 🐛 Past a `max_kept_succeeded` or `max_kept_failed` cap, a Postgres or SQLite job store keeps the jobs that ended last, as the memory and Redis stores do. Before, it kept the job submitted last among jobs that ended in the same clock tick. ([#1370](https://github.com/grelinfo/grelmicro/issues/1370))
* 🐛 A heartbeat on a SQLite job store that ends jobs with different caps applies each cap in the order the jobs ended. Before, the cap of an older job could forget a newer one. ([#1370](https://github.com/grelinfo/grelmicro/issues/1370))
* 🐛 A `submit` that retries or reuses the id of a job that just ran out of time, on a Postgres, Redis or Valkey job store with `max_kept_failed=0`, stores a new job, as the memory and SQLite stores do. Before, Postgres returned the failed job it had just forgotten and did not start the new one, and both refused another owner or function reusing the id.
* 🐛 A cron task with a `gate` records no `skipped` fire when the wall clock steps back or runs slow while it waits. Before, it woke before the fire, saw the fire before as already claimed and recorded it as skipped in `last_fire` and `grelmicro.task.runs`.
* 🐛 On Postgres, a job owner or a job id passed to `get` or `cancel` can hold a NUL character, as on the other backends, and so can a schedule name and a lock, read-write lock or leader election token. A job error with a NUL is stored with U+FFFD in its place. Before, each raised a database error, and a job whose error held a NUL stayed running until its lease ran out.
* 🐛 On Postgres, a `ReadWriteLock` read or write acquire, a downgrade and a `LeaderElection` acquire or renewal that waits for another call on the same name counts its lease from when it runs, and judges expiry then. Before, they counted from when they arrived, so a lease shorter than the wait was already over when the call returned, and a lease that ran out during the wait still blocked it. The fixed functions take new names, created at the next start with `auto_migrate`, so a replica still on an older version keeps its own functions and never brings the old timing back.
* 🐛 A task fire whose lock is lost before its body starts is recorded as a coordination error in `grelmicro.task.runs` and `last_fire`, and its log line says so. It was logged as a lease that ran out while the body ran, and never counted. ([#1454](https://github.com/grelinfo/grelmicro/issues/1454))
* 🐛 A heartbeat on a Redis job store that names one overdue job twice says why it ended in both replies. Before, only the first reply said `Job lost`, unlike the other stores.
* 🐛 Past a `max_kept_failed` cap, a Redis job store that ends several jobs submitted at the same time keeps the one submitted last, as the other stores do. Before, a heartbeat ended them in heartbeat order and the sweep in job id order. A job stored by an earlier version keeps the old order.
* 🐛 On Python 3.15, the `text` and `pretty` formats show the type, message and stack of a `frozendict` error. Before, they left the error out of the line.
* 🐛 On Kubernetes, a leader election takes over an expired Lease that a 0.45 leader wrote with a `LeaderElection(metadata=)` key named `readers` or `intents`. Before, a JSON value of such a key could read as the readers of a read-write lock and keep every new leader out. A Lease whose only grelmicro metadata is both keys still reads as a read-write lock.
* 🐛 A Postgres job store that starts on a new database while its reads of the schema time out creates its table at the next job call after one that found no table. Before, every job call failed with `UndefinedTableError` until the next migration round, about 5 seconds later.
* 🐛 An `ExternalConfig` key that replaces a keyword argument warns however its letters are cased, as it applies. Before, a key with a letter whose uppercase form is not the usual one, such as the Kelvin sign for `k`, applied with no warning. ([#1568](https://github.com/grelinfo/grelmicro/issues/1568))
* 🐛 The `logfmt`, `text` and `pretty` formats write a value that claims to be a dict but cannot be read as one, such as `Mock(spec=dict)`, as its text. Before, such an `error` lost the line in all three formats, and such a value lost it in `logfmt`. A proxy that forwards to a dict is still written as that dict.
* 🐛 A `TaskLock` that resolves no backend counts an `error` attempt in `grelmicro.lock.attempts`, as a `Lock` does.
* 🐛 A Postgres job store whose `<table>__end_order_seq` name is a sequence another column owns, such as one of another table, leaves it to that column. It keeps the old order and warns as for a name another relation takes. Before, the migration moved the sequence to the job table. ([#1370](https://github.com/grelinfo/grelmicro/issues/1370))
* 🐛 A SQLite job store runs where another object has the name of its `<table>_end_order_idx` index, such as a table or an index of another table. It keeps `end_order` without that index and logs the name to free, with the SQL to run. Before, a table of that name failed every job call, and an index of another table was taken for its own. ([#1370](https://github.com/grelinfo/grelmicro/issues/1370))
* 🐛 `@cached`, `@idempotent`, `@instrument`, a cached `Shield` on a method, the Starlette `Authenticated()` and a bare class in `uses=` accept a function whose type hints name a class defined later in the module. Before, on Python 3.14, they evaluated the hints at decoration time and the import failed with `NameError`. They read only the parameter names, so a hint is never evaluated.
* 🐛 A `redis+cluster://` URL applies its `?socket_timeout=` and `?socket_connect_timeout=` to every node. Before, the Cluster client ignored them and kept the client library's defaults. ([#1611](https://github.com/grelinfo/grelmicro/issues/1611))

### Docs
* 📝 The Redis and Valkey page says the client gets no timeout from grelmicro and shows how to set one in the URL, and the Postgres page recommends `command_timeout` in production ([#1619](https://github.com/grelinfo/grelmicro/issues/1619)). The Kubernetes page says each Pod judges Lease expiry by its own clock ([#1617](https://github.com/grelinfo/grelmicro/issues/1617)). The Coming-from pages say the outbox also stores in SQLite ([#1618](https://github.com/grelinfo/grelmicro/issues/1618)).
* 📝 The Wiring page says how `describe()` reads a credential name, and what masking covers in `describe()`, request spans, the access log, uvicorn's lines and settings errors. It says to declare a field that holds a credential as a secret type, and to send a credential in a header or the request body, never in the URL path or query.
* 📝 The quick start says that Python 3.13 or older installs 0.41, and the logging page installs `loguru` by name, as no extra pulls it in. Each page with Redis or PostgreSQL examples says once what to install and start. The cache, Wiring and Frameworks examples run as pasted, with their sample names defined and no `uses=[...]` placeholder. ([#1584](https://github.com/grelinfo/grelmicro/pull/1584))
* 📝 The outbox pages no longer say that keying a handler on `message.id` with `@idempotent` makes it exactly-once. They say what an idempotency key passed to an external API, `@idempotent` and `Idempotency.run_within` each guarantee when a message is delivered again. ([#1584](https://github.com/grelinfo/grelmicro/pull/1584))

### Internal
* ✅ The snippet tests run every inline example on the pages, after the one above it when it has no import, with the network refused. A block that needs the page around it is labelled `fragment`, and the few that cannot run are listed with the reason. ([#1584](https://github.com/grelinfo/grelmicro/pull/1584))

## 0.45.10 - 2026-12-27

### Fixed
* 🐛 A `Shield` call that succeeds returns its result when its cache key cannot be built, as when `cache_key=` or `key_template=` reads an attribute the argument lacks, or an argument's `repr()` raises. The failed write is counted on `grelmicro.shield.cache_writes` and logged like any other. On give-up, such a key counts as a failed cache read and the fallback still answers. Before, the caller got the key error for a call that had already run.
* 🐛 An `async def` factory on `@fallback`, a `Fallback` policy or an `async with falling_back(...)` block is awaited, so an async function falls back to the factory's value. Before, the caller got an unawaited coroutine.
* 🐛 The SQLite cache reads and deletes a batch of any size. Before, `get_many`, `delete_many` or a `TTLCache` `set_many` or `delete_many` with more than about 16000 keys failed with `too many SQL variables`.
* 🐛 `CachedResponse()` on a FastAPI route whose path `AuthenticatedRequests(exclude=...)` names installs and answers from the cache. Before, `micro.install(app)` refused it as a route that requires a caller.
* 🐛 The liveness watchdog exits only when the event loop leaves a beat unanswered for `stall_timeout`. Before, a watchdog thread that a busy machine woke late read its own delay as a stalled loop and exited a healthy worker. ([#958](https://github.com/grelinfo/grelmicro/issues/958))
* 🐛 A `MemoryLeaderElectionAdapter` lease runs out on the monotonic clock. Before, it read the system clock, so a clock step could end every lease at once or keep a stopped leader's lease live. ([#958](https://github.com/grelinfo/grelmicro/issues/958))
* 🐛 A cron task with no `gate` runs each fire once when the wall clock steps back or runs slow while it waits, such as after an NTP correction or a VM resume. Before, it woke before the fire, ran the previous fire's body a second time, then ran the fire.
* 🐛 A FastStream app wired with `micro.install(app)` stops cleanly when `app.run()` ends, such as on Ctrl+C, and its components still see `Grelmicro.current()` while they close. Before, every stop raised `ValueError` about a `ContextVar` token created in a different `Context`, because FastStream runs the startup hooks in a child task.
* 🐛 `@cached`, `@idempotent`, `@instrument`, the Starlette `Authenticated()` and a bare class in `uses=` accept a function whose type hints name a class defined later in the module. Before, on Python 3.14, they evaluated the hints at decoration time and the import failed with `NameError`. They read only the parameter names, so a hint is never evaluated.
* 🐛 A Kubernetes `ReadWriteLock` lets many readers release at once. A release, an intent withdrawal or a downgrade retries a 409 Conflict on its Lease for 5 seconds, with a short random pause. Before, it gave up after 5 tries, so with 16 readers some releases raised `LockReleaseError` and their lease blocked writers until it expired.
* 🐛 On Postgres, a cache key or tag and a rate limiter key can hold a NUL character, as on the other backends. Before, Postgres refused such a key with a database error, so the cache or rate limiter call failed. A key without a NUL keeps the row it has.

### Security
* 🔒 A request span records `url.query` with `REDACTED` for `token`, `code`, `password`, `api_key` and every other parameter the access log reads as a credential, and for a value that carries a credential itself, such as `redirect=/fr/bienvenue?code=...`, raw or percent-encoded, or after a `;`. Other values stay readable, such as `filter=status:open`. Before, it did so only for the parameters the OpenTelemetry conventions name, such as `X-Amz-Signature`.
* 🔒 `UvicornAccessFormatter` masks a credential in the query of `full_path` and `msg`, such as `token`, `code` or a `redirect` value that carries one, with the same rules as `redact_url`. Before, it wrote the query as uvicorn passed it.
* 🔒 `UvicornFormatter` and `UvicornAccessFormatter` mask a credential in the query of uvicorn's WebSocket handshake lines, accepted or refused, such as `/ws?token=...`. Before, they wrote the path as uvicorn passed it.
* 🔒 An `X-Forwarded-For` longer than `TrustedProxies(max_header_bytes=)` is read from its last `max_header_bytes`, keeping its rightmost entries, as a header over `max_entries` is. Before, the whole header was dropped and the request resolved to the trusted proxy, so the rate limiter and `ClientBans` left it out.
* 🔒 `Grelmicro.describe()` and `grelmicro check` mask a credential in a component config also when the config writes its field under an alias, in a nested config, a list or a mapping, and when a serializer writes a secret type in clear. A config whose serializer writes no mapping reports no settings. Before, such a value showed as written.

### Internal
* 👷 `just verify-release` checks a version published less than 3 days ago. Before, the 3-day `exclude-newer` cutoff hid that version from the install step, so the check failed right after a release.

## 0.45.9 - 2026-12-24

### Changed
* ♻️ A URL shows as you wrote it, with only its credentials masked. When several hosts each name a password, only the last host stays readable. An encoded `host:port` followed later by an encoded `@`, as in a sign-in URL with `redirect_uri` and `login_hint`, is masked too, because it can be a user and a password. Only the display changes. A query or a fragment is masked from its first credential to its end, so `?token=abc&region=eu` shows as `?token=***`. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* ♻️ When separate settings such as `REDIS_HOST` and `REDIS_PASSWORD` make no valid URL, the provider raises `SettingsValidationError`, as for every other setting. Before, it raised pydantic's `ValidationError`. Both are a `ValueError`. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* ♻️ A Sentinel URL is refused when it has an `@` after its hosts, because it is a password with an unescaped `/`. A master name that holds an `@` still works with `RedisProvider.sentinel(service_name=...)`. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* ♻️ A Sentinel URL with a `?` query or a `#` fragment is refused. Before, the text after the master name was read as part of the name. Between the hosts and the `/` it was dropped and the URL worked. After the database index it was already refused. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* ♻️ `RedisProvider` and `ValkeyProvider` raise `SettingsValidationError` for a URL redis-py cannot read or an invalid port. Before, they raised `ValueError`. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* ♻️ When asyncpg cannot read a Postgres URL, opening the provider raises `SettingsValidationError`. Before, it raised asyncpg's own `ValueError`. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))

### Fixed
* 🐛 `RedisProvider`, `ValkeyProvider` and `PostgresProvider` connect with a password set on its own that holds `#`, `/`, `?` or `,`. Before, they refused to start, or read the password wrong. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* 🐛 A comma in the password of a Redis or Valkey URL, and of a Postgres URL with one `@`, is part of the password. Before, `redis://app:,secret@cache` connected with no password. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* 🐛 A comma in the query of a Cluster URL no longer starts another host. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* 🐛 When a Postgres or SQLite job store sweeps several overdue jobs of one function, each job applies its own `max_kept_succeeded` or `max_kept_failed`, oldest submitted first, as the memory and Redis stores do. Before, the cap of an older job could forget a newer one. ([#1370](https://github.com/grelinfo/grelmicro/issues/1370))
* 🐛 A heartbeat that finds several overdue jobs ends them in the order they were submitted on the memory, Redis and Valkey job stores. Before, `max_kept_failed` could keep an older job and forget a newer one. ([#1370](https://github.com/grelinfo/grelmicro/issues/1370))
* 🐛 An interval task with a `TaskLock` claim and a synchronous body keeps the claim until the body returns, also when the task is cancelled. Before, another worker could start the task while the body still ran. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* 🐛 A JSON log record that holds itself keeps its line, with the repeat written as `{...}`, `[...]` or the class name and `(...)`. An `Enum` or a dataclass that holds a dict with a key JSON has no form for keeps its line too. Before, the line was lost. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))

### Security
* 🔒 A URL never shows a part of its password, even when the password holds a reserved character that is not percent-encoded. A credential in a query stays masked when its `=` is percent-encoded, and when it is an encoded URL whose password holds a raw `#`, `?`, `&` or `=`. This covers `safe_url`, `repr()`, `SecretUrl`, the `repr()` of config models, `grelmicro check` with its lists and maps, the errors of the providers, and the messages and request logs of `JWTVerifier` and `OAuthClient`. A password set on its own never appears in a startup error. See the [advisory](https://github.com/grelinfo/grelmicro/security/advisories/GHSA-x69m-gvxq-f4c6). ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* 🔒 grelmicro requires `anyio` 4.14.2, and its `opentelemetry` and `instrumentation` extras require OpenTelemetry 1.45.2 (0.66b2 for the beta packages). The older versions it allowed have known advisories: [GHSA-82r6-8w77-94w6](https://github.com/advisories/GHSA-82r6-8w77-94w6) and [GHSA-5p39-cfhj-2xmp](https://github.com/advisories/GHSA-5p39-cfhj-2xmp) in `anyio`, [GHSA-xcq7-p3pf-p88h](https://github.com/advisories/GHSA-xcq7-p3pf-p88h) and [GHSA-mf5v-w3w3-f6cg](https://github.com/advisories/GHSA-mf5v-w3w3-f6cg) in `opentelemetry-api`, and [GHSA-6469-8p9h-mmvm](https://github.com/advisories/GHSA-6469-8p9h-mmvm) in `opentelemetry-exporter-otlp-proto-http`, which turned TLS verification off when the certificate variable was empty. An application that already runs newer versions is not affected. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))
* 🔒 The `yaml` extra requires PyYAML 6.0.5. Older versions take very long to read some small YAML files: [GHSA-q489-h3j7-j39m](https://github.com/advisories/GHSA-q489-h3j7-j39m). ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))

### Internal
* 👷 The release audit fails when a declared minimum or a locked Python or Rust package has a known advisory, and when it cannot ask. The docs build requires `mkdocs-material` 9.7.7 and `pygments` 2.20.0. ([#1578](https://github.com/grelinfo/grelmicro/pull/1578))

## 0.45.8 - 2026-12-18

### Changed
* ♻️ grelmicro reads JSON with `pydantic_core`, the parser pydantic uses: cached values, outbox payloads, jobs, coordination records, config files and JSON in the environment. Every value reads as before, including a lone surrogate escape an earlier release wrote. A JWKS, an OpenID metadata document or a token response is still read as UTF-8, UTF-16 or UTF-32, with or without a byte order mark. One that `pydantic_core` refuses, such as one with a lone surrogate escape or nested deeper than 200 levels, reads as before. ([#1555](https://github.com/grelinfo/grelmicro/pull/1555))
* ♻️ `JWTVerifier` reads a token's claims with `pydantic_core`, the JSON parser pydantic uses, so a claim reads as your pydantic models read it. An integer claim larger than 64 bits stays an exact `int`, where it became a float before. A token whose signed payload is a JSON array is refused as `malformed`. ([#1552](https://github.com/grelinfo/grelmicro/pull/1552))
* ⬆️ `grelmicro[jwt]` requires `grelmicro-core` 0.1.7, which checks the claims grelmicro reads with `pydantic_core`. ([#1552](https://github.com/grelinfo/grelmicro/pull/1552))

### Internal
* 👷 The nightly and release runs install the newly released `grelmicro-core` right away, where the three-day waiting period for new packages refused it. ([#1567](https://github.com/grelinfo/grelmicro/pull/1567))

## 0.45.7 - 2026-12-17

### Added
* ✨ `OrjsonSerializerWarning`, with the `orjson-serializer` diagnostic, warns when `GREL_LOG_JSON_SERIALIZER=orjson` is set, which grelmicro no longer uses. ([#1548](https://github.com/grelinfo/grelmicro/pull/1548))

### Changed
* ♻️ Without orjson, `GREL_LOG_JSON_SERIALIZER=auto`, the default, writes a JSON log record the way orjson did: UTF-8 text, `null` for a NaN or infinite float, a `UUID` as its text, a `date` or `time` in ISO 8601, an `Enum` as its value and a dataclass as its public fields, leaving out a field named with a leading `_`. A service that logged through orjson sees the same lines. Set `GREL_LOG_JSON_SERIALIZER=stdlib` to keep the standard library's own text. ([#1548](https://github.com/grelinfo/grelmicro/pull/1548))
* ♻️ A pattern, a component that takes `reconfigure` and a `TTLCache` return themselves from `copy.copy` and `copy.deepcopy`. A copy shares their state and follows their live reconfiguration. Before, a copy split the state, or raised `TypeError` on a backend that holds a lock. Build a new instance to get an independent one. ([#1539](https://github.com/grelinfo/grelmicro/pull/1539))
* ⬆️ `grelmicro[jwt]` requires `grelmicro-core` 0.1.6, built with PyO3 0.30.1, jsonwebtoken 12.0.0, aws-lc-rs 1.20.0 and serde_json 1.0.157. serde_json 1.0.157 clears three advisories that a dependency scanner reports on the wheel. None of them is reachable from grelmicro. ([#1540](https://github.com/grelinfo/grelmicro/pull/1540), [#1549](https://github.com/grelinfo/grelmicro/pull/1549))

### Fixed
* 🐛 On Litestar, a `RateLimitMiddleware` declared on a router builds and meters the limiter it was given. Before, the app failed to build with `cannot pickle '_thread.lock' object`. ([#1539](https://github.com/grelinfo/grelmicro/pull/1539))
* 🐛 On Litestar, a `CachedResponsesMiddleware` declared on a router, or on a handler or controller under one, stores in the cache it was given. Before, it stored in a copy, so clearing that cache left the router serving what it held. ([#1539](https://github.com/grelinfo/grelmicro/pull/1539))
* 🐛 Without orjson, the cache, the outbox, the health endpoints and the error bodies write a NaN or infinite float as `null`, as they did with orjson. Before, they wrote `NaN`, which is not JSON, so a Postgres outbox refused the payload. ([#1541](https://github.com/grelinfo/grelmicro/pull/1541))
* 🐛 Without orjson, `JsonSerializer`, the outbox and the health endpoints write a `UUID`, an `Enum`, a `date`, a `time` and the public fields of a dataclass as orjson did, and a `TTLCache` with no serializer writes a `UUID` and an `Enum`. Before, they raised `TypeError`. ([#1548](https://github.com/grelinfo/grelmicro/pull/1548))
* 🐛 Without orjson, a JSON log record keyed by a value JSON has no key for, such as a `UUID`, is written with the key as text. Before, structlog raised and the other backends dropped the record. ([#1548](https://github.com/grelinfo/grelmicro/pull/1548))
* 🐛 A rejection raised at a route of a mounted FastAPI or Starlette app, such as a `RateLimited` refusal or a failed `check_precondition`, answers its status in the registered format, as on the app it is mounted in. Before, it answered `500`. ([#1538](https://github.com/grelinfo/grelmicro/pull/1538))

### Security
* 🔒 `JWTVerifier` refuses as `malformed` a token whose `crit` header lists a parameter grelmicro does not understand, or whose `b64` header is not `true`, as [RFC 7515](https://www.rfc-editor.org/rfc/rfc7515#section-4.1.11) requires. Only `"crit": ["b64"]` with `"b64": true` passes. Before, it accepted such a token. `unverified_header` still reads it. ([#1549](https://github.com/grelinfo/grelmicro/pull/1549))
* 🔒 grelmicro no longer uses orjson, which has [unpatched advisories](https://osv.dev/list?ecosystem=PyPI&q=orjson): heap overflows in `dumps()` and a key mix-up in `loads()`. The cache `JsonSerializer`, the outbox and the other JSON helpers use the standard library `json` module. JSON logs use it too. `GREL_LOG_JSON_SERIALIZER=orjson` is still accepted, warns `OrjsonSerializerWarning`, and writes the way orjson did, with the standard library. The `standard` and `structlog` extras no longer install orjson. Upgrading does not uninstall it: remove it unless your own code uses it. ([#1541](https://github.com/grelinfo/grelmicro/pull/1541), [#1548](https://github.com/grelinfo/grelmicro/pull/1548))
* 🔒 With orjson installed, a cached value or an outbox payload keyed by a number is stored with a string key instead of raising `TypeError`. A JSON config file, a JSON value in the environment and a fallback default read `NaN` and `Infinity` as floats, as they do without orjson. ([#1541](https://github.com/grelinfo/grelmicro/pull/1541), [#1548](https://github.com/grelinfo/grelmicro/pull/1548))

### Internal
* ⬆️ The type checks and tests run on OpenTelemetry 1.46 and its new `opentelemetry.logs` module, with FastAPI 0.165.2 and the other development dependencies updated. ([#1542](https://github.com/grelinfo/grelmicro/pull/1542))

## 0.45.6 - 2026-12-15

### Added
* ✨ `@idempotent` and `Shield` take `key_template="charge:{idempotency_key}"`, the key template `@cached` and `@limiter` take, rendered from the call's arguments and checked when decorating. ([#1523](https://github.com/grelinfo/grelmicro/pull/1523))
* ✨ `RateLimitedRequests(key=by_caller)` meters each caller `AuthenticatedRequests` verified, by issuer and subject, and `key=by_claim("tenant_id")` by a claim such as the client or the tenant. A request without a verified caller is metered by its address. The same keys work on `RateLimitMiddleware` and FastAPI's `RateLimited`. ([#1526](https://github.com/grelinfo/grelmicro/pull/1526))

### Changed
* ♻️ `FileConfigAdapter` raises `PermissionError` when it cannot read an entry it listed, such as a directory it can list but not enter, as documented. Before, it read the directory as empty, so a config key could win over a secret it never read. ([#1519](https://github.com/grelinfo/grelmicro/pull/1519))
* 📝 In the capability matrix, `ReadWriteLock` is Preview on every backend CI runs it on. So are Litestar, `Stack`, `AccessLog`, `OpsServer`, `JWTVerifier`, `ClientBans`, `CachedResponses`, `ConditionalRequests`, `RateLimitedRequests` and `ErrorResponses`, now 3 months after they shipped. The last changes table counts the serious fixes of 0.45.2 to 0.45.5. ([#1256](https://github.com/grelinfo/grelmicro/issues/1256))
* ♻️ A named `RateLimiter` refuses at construction a variable of the other algorithm spelled in lowercase or mixed case, like it refuses the uppercase one. Such a variable was ignored before. ([#1520](https://github.com/grelinfo/grelmicro/pull/1520))

### Fixed
* 🐛 FastAPI's `RateLimited()` names the route template in its log messages, never the raw path a client sent. ([#1526](https://github.com/grelinfo/grelmicro/pull/1526))
* 🐛 On SQLite, a sliding window `RateLimiter` reads the clock once its acquire holds the write lock. An acquire that waited for the lock no longer stores an older time, so the next acquire is not admitted early. ([#1514](https://github.com/grelinfo/grelmicro/pull/1514))

### Docs
* 📝 [Versions and upgrades](versioning.md#fixes-land-on-the-newest-release) and the security policy say that a fix, a security fix included, ships only in the next release, and how a service pinned to an older minor gets a security fix. ([#1249](https://github.com/grelinfo/grelmicro/issues/1249))

### Internal
* 👷 The changelog cut, `check`, `notes` and the release audit read the changelog through one parser that skips fenced blocks and refuses a duplicate section, a stray entry or a version that is not X.Y.Z. The audit fails a patch that adds a warning, a minor that removes a name no release warned about, a missing baseline tag, a nightly that is not green and a dry run of another version. ([#1515](https://github.com/grelinfo/grelmicro/pull/1515))
* ✅ The lease tests of tasks, locks and leader election run on the virtual clock, the checker reads the database in one snapshot, and new tests cover the Sentinel options, a Litestar HEAD replay and the cron leader replay. The benchmarks give each access log request its own scope. ([#1513](https://github.com/grelinfo/grelmicro/pull/1513), [#1517](https://github.com/grelinfo/grelmicro/pull/1517), [#1521](https://github.com/grelinfo/grelmicro/pull/1521), [#1527](https://github.com/grelinfo/grelmicro/pull/1527), [#1529](https://github.com/grelinfo/grelmicro/pull/1529), [#1531](https://github.com/grelinfo/grelmicro/pull/1531), [#1532](https://github.com/grelinfo/grelmicro/pull/1532), [#1534](https://github.com/grelinfo/grelmicro/pull/1534))

## 0.45.5 - 2026-12-09

### Changed
* ♻️ Calling a provider method or `Coordination` attribute renamed in 0.42, such as `lock()`, raises an `AttributeError` that names the new name and links the migration guide. ([#1509](https://github.com/grelinfo/grelmicro/pull/1509))
* ♻️ A framework older than its extra allows raises a `DependencyVersionError` that says to add the extra to your dependencies, such as `grelmicro[fastapi]`, and the framework pages say each integration needs its extra. ([#1509](https://github.com/grelinfo/grelmicro/pull/1509))

### Fixed
* 🐛 Meters and instruments a library took from OpenTelemetry before `Metrics` started record during the run, and stop recording when it stops, unless a meter provider of your own was installed first. Before, they recorded nothing. Their series now appear in exports, and their observable callbacks run at each collection. ([#1497](https://github.com/grelinfo/grelmicro/pull/1497), [#1501](https://github.com/grelinfo/grelmicro/pull/1501))
* 🐛 A `CircuitBreaker` counts an outcome only in the round that admitted the call. In half-open, a call admitted while closed no longer frees a probe slot, closes or reopens the circuit, or moves the consecutive counters, so more calls are rejected while the probes run. A probe error after the circuit closed no longer reopens it. ([#1499](https://github.com/grelinfo/grelmicro/pull/1499))

### Internal
* ✅ New tests cover a lock extended after its lease expired with no other holder, the span and metric names of nested Litestar mounts, and a release cut dated the day of the last release. ([#1496](https://github.com/grelinfo/grelmicro/pull/1496), [#1498](https://github.com/grelinfo/grelmicro/pull/1498), [#1500](https://github.com/grelinfo/grelmicro/pull/1500))

## 0.45.4 - 2026-12-08

### Added
* ✨ On Postgres, an idempotency record can join your own transaction. `Idempotency("orders", backend=postgres.idempotency_backend())` takes your connection in `within(conn, key)` and `run_within(conn, key, factory)`, so the work and its record commit together or not at all. A duplicate waits for the first transaction on any replica, then replays or runs. ([#1468](https://github.com/grelinfo/grelmicro/pull/1468))
* ✨ `IdempotentRequests(postgres, key=route_scoped)` stores the record of each request in the request's own Postgres transaction, committed before the first byte of the response. The endpoint takes the connection through `TransactionConnection` on FastAPI, or `transaction_connection(request)` on Litestar and Starlette. A raise or a `5xx` rolls back, so a retry runs again. ([#1485](https://github.com/grelinfo/grelmicro/pull/1485))
* ✨ `IdempotentRequests` and `IdempotencyMiddleware` take `max_response_size`, the largest response held for storage, apart from the request body cap `max_body_size` it defaults to. A larger response is sent and not stored, or rolls back with a Postgres source. ([#1485](https://github.com/grelinfo/grelmicro/pull/1485))
* ✨ `postgres.idempotency_backend(cleanup_interval=...)` sets the seconds between two cleanups of expired records, one minute by default, and `None` turns the cleanup off. ([#1492](https://github.com/grelinfo/grelmicro/pull/1492))

### Changed
* 📝 `Idempotency` is Preview on Redis, Valkey, Postgres and SQLite in the capability matrix, as it now runs end to end on each of them in CI. ([#1488](https://github.com/grelinfo/grelmicro/pull/1488))
* ♻️ An `Idempotency` record lives under its own cache key, so deleting the response key yourself through a cache you share with it no longer forgets the replay. Until 0.46, each call also writes the two entries 0.45.3 reads, so the stored size per key doubles. ([#1490](https://github.com/grelinfo/grelmicro/pull/1490))

### Fixed
* 🐛 `Idempotency` stores a response and its fingerprint as one record, so a replay never pairs the fingerprint of one run with the response of another. Records stored by 0.45.3 are still read, and replicas still on 0.45.3 replay what this version stored. ([#1490](https://github.com/grelinfo/grelmicro/pull/1490))

### Internal
* ✅ A test that starts a container without the `integration` mark fails at once, and the Sentinel tests check the password without pinning the other redis-py options. ([#1489](https://github.com/grelinfo/grelmicro/pull/1489), [#1483](https://github.com/grelinfo/grelmicro/pull/1483))
* ⬆️ The development lock takes filelock 4.3.2, which clears its security alerts. Installs of grelmicro are not affected. ([#1486](https://github.com/grelinfo/grelmicro/pull/1486))

## 0.45.3 - 2026-12-07

### Added
* ✨ `grelmicro.shield.cache_reads` counts the cache reads a `Shield` makes on give-up, with the same attributes as `grelmicro.shield.cache_writes`, so a store that stopped answering shows up even when a fallback hides the error. ([#1472](https://github.com/grelinfo/grelmicro/pull/1472))

### Changed
* ♻️ `@cached` refuses a `key_template` or tag template that cannot render, such as a positional field or a name the function does not take, when it decorates. Before, every call failed. ([#1475](https://github.com/grelinfo/grelmicro/pull/1475))
* ♻️ `CircuitBreaker` refuses an async generator function when it wraps it, as `Bulkhead`, `Timeout`, `RateLimiter`, `Shield` and `Stack` already do. Before, every call failed. ([#1475](https://github.com/grelinfo/grelmicro/pull/1475))
* ♻️ An `Idempotency` used as `@idem` on a function raises a `TypeError` that points at `@idempotent(idem, key=...)`. Before, the first call failed. ([#1475](https://github.com/grelinfo/grelmicro/pull/1475))
* ♻️ Under a Starlette app over nested Litestar apps, the route template keeps every mount, an ASGI mount included. Span names, the `http.route` label and `route_template(scope)` change for that nesting. Cache, idempotency and rate limit keys do not. ([#1474](https://github.com/grelinfo/grelmicro/pull/1474))

### Fixed
* 🐛 A Postgres job list never shows a job as `running` past its lease or `max_run`. It lists it as `failed`, as SQLite and memory do. ([#1473](https://github.com/grelinfo/grelmicro/pull/1473))
* 🐛 A rate limit reconfigured below the cost a request spends says so once for each cost and quota, without a traceback, instead of on every request. ([#1472](https://github.com/grelinfo/grelmicro/pull/1472))

### Security
* 🔒 A configuration model that refuses a value keeps that value out of every part of its `ValidationError`, `errors()` and `json()` included, not only its text. This covers `JWTKey`, `JWTPolicy`, `MetricsConfig`, `TraceConfig`, `OAuthClientConfig`, `PostgresConfig`, `RedisConfig` and `ValkeyConfig`. ([#1482](https://github.com/grelinfo/grelmicro/pull/1482))

### Internal
* ✅ Fourteen fixes from the 0.45.2 audit get a test that fails on 0.45.1. ([#1479](https://github.com/grelinfo/grelmicro/pull/1479))
* 👷 The release audit fails entries left under Unreleased, a 💥 entry outside Breaking, a dirty tree, a commit that is not main and a version already tagged on GitHub. It keeps the date of a cut merged the next day, reports every check when one input is malformed, passes a new optional keyword argument, and matches a switched deprecation by its full name. ([#1477](https://github.com/grelinfo/grelmicro/pull/1477))
* ✅ The Sentinel test checks the password without pinning the other redis-py options. ([#1478](https://github.com/grelinfo/grelmicro/pull/1478))

## 0.45.2 - 2026-12-06

### Changed
* ♻️ A Redis or Valkey cache with no prefix, on a standalone or Sentinel server, keeps its keys under `cache:`. A value stored straight through the adapter under another key is not found after the upgrade. A value whose `TTLCache` key starts with `tag:` or `rtag:` is not found either, under any prefix. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* ♻️ Redis and Valkey cache tags move to new keys. `delete_tags` still reaches the entries 0.45.1 tagged. During a rolling upgrade, a 0.45.1 replica does not delete the tagged entries of a 0.45.2 replica, so they can be served until they expire. A 0.45.2 replica can delete a newer entry that a 0.45.1 replica wrote without the tag. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* ♻️ A `TTLCache` or `Idempotency` key that ends in `\x1fst`, `\x1fxf` or `\x1ffp` moves to a new key, and so does a `TTLCache` key that starts with `fp\x1f`. A record stored under one is not found after the upgrade. On a standalone or Sentinel Redis or Valkey server with no prefix, neither is a `TTLCache` key that starts with `\x1f`. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* ♻️ `Idempotency` stores a fingerprint under a new key, and still checks the ones 0.45.1 stored. During a rolling upgrade, a 0.45.1 replica does not check the fingerprint of a record that a 0.45.2 replica stored. ([#1452](https://github.com/grelinfo/grelmicro/pull/1452))
* ♻️ `Lock.extend` and `TaskLock.extend` raise `LockNotOwnedError` when the lease was lost, and auto-extend cancels the body. Before, they could report success. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* ♻️ A lock name that ends in a newline is refused. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* ♻️ A Kubernetes read-write lock raises a backend error when a release or a downgrade keeps losing write conflicts. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* ♻️ The `transitions` of a leader count a graceful handover, instead of starting again at 0. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* ♻️ An `Idempotency-Key` padded with anything but spaces and tabs answers `400`. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* ♻️ `check_precondition` answers `412` to a write whose `If-Match` and `If-None-Match` both match. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* ♻️ A cached GET with `If-Match` or `If-Unmodified-Since` runs the handler. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* ♻️ An empty `HEAD` body, or a `206` without an `ETag` of its own, gets no `ETag` computed from its body. An `ETag` recorded with `check_freshness` is still sent. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* ♻️ On Litestar, `install_middleware` refuses a `flood=` limit passed to the app, as `micro.install(app)` does. ([#1452](https://github.com/grelinfo/grelmicro/pull/1452))
* ♻️ The outbox stores a payload model under its aliases. Rows stored before still decode. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* ♻️ `PostgresProvider.from_engine` refuses an engine with a `StaticPool` or an `AssertionPool`. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* ♻️ A Postgres or SQLite provider built with `from_client(..., own=True)` cannot be opened again after it closed. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* ♻️ On Redis Cluster, a store prefix whose first hash tag is empty, such as `{}{app}`, is refused. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* ♻️ A missing loguru or structlog raises `DependencyNotFoundError`, which is an `ImportError`. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* ♻️ The `text` log format writes the stack on the lines after the error. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* ♻️ A value in a `.env` file loses one pair of matching quotes only. `PASS=abc'` now reads `abc'`, where it read `abc`. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* ♻️ A YAML config file that does not parse raises an error that is both a `ValueError` and a `yaml.YAMLError`, and names the line and column only. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* ♻️ A `Shield` `max_rate` below the lowest rate of its profile is refused when the config is built, instead of when the Shield starts. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* ♻️ A SQLite job table name that SQLite reserves, such as `select`, is refused when the store is built, instead of on its first query. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* ♻️ The `text` log format indents each line of a stack by four spaces. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* ♻️ A JWKS or OAuth token request asks for an uncompressed body. A response in an encoding other than `gzip` or `deflate` is refused. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* ♻️ Some cached results are computed again once after the upgrade: `@cached` on a `functools.partial`, `CachedResponses` entries that vary on a header, and `Shield` caches. A `Shield` serves no cached copy on give-up until its next success. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))

### Fixed
* 🐛 `Trace(instrument=True)` skips a library instrumentor whose package is not installed, instead of logging an ERROR at every start. An app on `RedisProvider` without valkey-py no longer logs `ValkeyInstrumentor only instruments "valkey >= 6.0.0"`. ([#1393](https://github.com/grelinfo/grelmicro/issues/1393))
* 🐛 `Trace(instrument=True)` leaves alone a library instrumentor the app attached itself. Shutdown no longer removes it. ([#1408](https://github.com/grelinfo/grelmicro/issues/1408))
* 🐛 `clear()` on a Redis or Valkey cache with no prefix deletes the cache keys only. Before, it deleted every key in the database, locks and jobs included. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* 🐛 `clear()` and `delete_tags` stay within the prefix of their own cache on Redis, SQLite and Postgres. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* 🐛 A Redis tag set expires with its entries, and no longer shares a key with a value. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* 🐛 `@cached` keys a `SecretStr`, `SecretBytes` or `Secret` argument on its value, instead of one key for all. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* 🐛 `TTLCache` drops an older stale copy when a value is overwritten, and stays under `maxsize`. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* 🐛 A SQLite cache write cancelled while its transaction begins leaves the connection usable. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* 🐛 Closing a `@cached` async generator waits for the cleanup of the producer. ([#1450](https://github.com/grelinfo/grelmicro/pull/1450))
* 🐛 `Lock.extend` no longer takes back an expired lease that another worker held in between. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* 🐛 Only one thread enters a `TaskLock.from_thread`. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* 🐛 Closing a Kubernetes lock adapter leaves the read-write state of other locks alone. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* 🐛 A cancelled acquire of a `Lock`, `ReadWriteLock` or `TaskLock` releases the lease the backend already granted. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* 🐛 A lock timeout ends at its deadline, instead of up to one `retry_interval` later. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* 🐛 A `ReadWriteLock` guard counts its expiry from the request, so it never outlives its lease. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* 🐛 A `TaskLock` lets its own instance back in once its hold ran out. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* 🐛 A Postgres or SQLite adapter closes a provider it owns when its setup or cleanup fails. ([#1459](https://github.com/grelinfo/grelmicro/pull/1459))
* 🐛 A streamed response no longer holds up the other reads of its key in `CachedResponses`. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* 🐛 A health check that raises `CancelledError` is reported as failed, instead of answering `500` or stopping liveness. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* 🐛 A sync health check that outlives its timeout runs one call at a time, and callers that wait share one run. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* 🐛 `Liveness` arms the forced exit before it logs a stall or stops the process. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* 🐛 A `304` keeps `Set-Cookie` and the other headers that do not describe the body. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* 🐛 Conditional requests read an entity tag that holds a comma, and let the `ETag` of the handler decide. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* 🐛 A response start without `headers` no longer answers `500`. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* 🐛 `OpsServer` keeps to `shutdown_timeout` for a connection accepted as shutdown begins. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* 🐛 A TMF error body renders a numeric `loc` and an `errors` mapping. ([#1451](https://github.com/grelinfo/grelmicro/pull/1451))
* 🐛 On Litestar, idempotent requests work when the app passes `GrelmicroMiddleware` to `Litestar(middleware=[...])`. Before, they answered `500`. ([#1452](https://github.com/grelinfo/grelmicro/pull/1452))
* 🐛 FastStream tracing works with a broker subclass of your own. ([#1452](https://github.com/grelinfo/grelmicro/pull/1452))
* 🐛 A Litestar app mounted in a mounted Litestar app keeps every mount in its route template. ([#1452](https://github.com/grelinfo/grelmicro/pull/1452))
* 🐛 `Idempotency` keeps a fingerprint apart from any caller key, and stores with the `ttl` its call started with. `max_wait` bounds only the wait for a call in flight. ([#1452](https://github.com/grelinfo/grelmicro/pull/1452))
* 🐛 The OpenAPI schema keeps `HTTPValidationError` while a reusable response points at it. ([#1452](https://github.com/grelinfo/grelmicro/pull/1452))
* 🐛 A request span that fails to start no longer leaves the active request count raised. ([#1452](https://github.com/grelinfo/grelmicro/pull/1452))
* 🐛 The `text` and `pretty` loguru formats write a message that holds braces, and a refused format keeps the earlier sinks. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 Structlog logs an exception object passed as `exc_info=`, and a logger already in use follows a second `configure()`. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 The `text` log format shows the exception, its stack and the trace ids. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 The `otlp-grpc` metrics exporter works with `basic_auth`, which also keeps `OTEL_EXPORTER_OTLP_HEADERS`. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 The Prometheus exporter stays off the default registry. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 The outbox delivers aliased, strict and `Json[...]` payload models, and retries a `ValidationError` raised in a handler. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 The outbox counts `delay` from the publish call, and `purge` ages a dead message from when it was dead-lettered. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 Outbox shutdown keeps to `shutdown_timeout` when the database hangs. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 An argument passed to a provider wins over the environment when the host comes from the environment. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 `RedisProvider` applies `password=` to a `unix://` URL and accepts IPv6 Sentinel and Cluster hosts. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 `ValkeyProvider` closes its Sentinel connections on exit. ([#1453](https://github.com/grelinfo/grelmicro/pull/1453))
* 🐛 A circuit breaker call under a timeout or a cancel returns at once while the backend hangs. A cancelled probe gives its slot back. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A circuit breaker or rate limiter follows the backend of an override block or of the next app. Outside any app, it keeps the backend it was last bound to. An app that registers no backend for it raises. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A per-key circuit that a caller still holds after eviction follows `reconfigure`, and keying from many threads keeps the map whole. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A Postgres circuit breaker keeps counting successes at the integer limit. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A SQLite circuit breaker or rate limiter write cancelled while it waits for the write lock leaves no transaction open. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A Postgres or SQLite circuit breaker or rate limiter closes a provider it owns when its setup fails. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A token bucket with a capacity past 2**31 works on every backend, and a Postgres rate limiter `reset` waits for an acquire in flight on the key. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A sliding window refusal reports what is left, and `wait` keeps to a `max_wait` shorter than its poll interval. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 The memory token bucket evicts a key only once its own limiter has refilled it. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A `Bulkhead` owner waits for the calls it lent before it closes, also one that started as it began to close, and a reconfigure that keeps `max_concurrent` keeps the permits held. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 An exponential or Fibonacci backoff far past its cap stays at `max_delay`. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 `Retry` reports a non-retryable exception in its metrics, and its block form reports a run like the decorator, also one ended by an exception it does not retry. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A sync interval or cron task keeps its lock until the thread of a cancelled body ends. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A cron task in the repeated hour of a clock change compares instants, so it never fires twice. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A job submit or claim answered during a forced stop gives its slots back, and a start answered late keeps to `max_run`. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 Every exporter sends header names in lowercase. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 Shutdown keeps to its timeout when the default executor is busy or a call is stuck. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A span records a propagated exception once, and a span that fails to start leaves no fields behind. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 Overlapping external config reloads keep the newest values, and a `git://` source and a `Path` source resolve to the right adapter. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A kind-wide environment default is parsed as JSON, and an instance default wins over it. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 A component built from the environment accepts its declared config class on `reconfigure`. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 Overlapping `micro.override(...)` blocks restore the original component, and a failed startup of the global app holds its slot until it unwinds. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🐛 `VirtualClock` refuses NaN and a start that is not finite, and re-entering one clock restores the previous one. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))

### Security
* 🔒 `Shield` keys a `SecretStr`, `SecretBytes` or `Secret` argument on its value, also inside a tuple, list, dict or Pydantic model and its extra fields, and keys on the function it runs and the arguments a `functools.partial` binds. A give-up never serves one caller, or one function, the cached value of another. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 `@cached` keys a `functools.partial` on the arguments it binds. Two partials of one function no longer share entries. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 `@cached` on a method bound to an instance, with the default key on a shared cache, logs a warning: two instances share every entry. Pass `key=` or `key_template=`. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 `CachedResponses` keys a varied header by its name, so two `Vary` orders, or a renamed header, never serve each other's entries. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 The `text` and `logfmt` log formats escape line breaks and control characters in the source, the message, the fields and the error, so no logged text can start a line of its own. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 A rejected `SecretUrl` shows a redacted input in the validation error. An input that is not a URL is hidden whole. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 A URL password that holds a `/` is masked, and a nested DSN masks whatever its user name holds. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 A YAML config file that does not parse keeps its text out of the error, and a failed external config reload logs the error type only. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 `JWTKey`, `JWTPolicy` and a refused `Shield` key keep their input out of the validation error. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 A compressed JWKS or OAuth token response is decoded within `max_bytes`, so a small body cannot grow past the limit. One with data after its end, or cut off early, is refused. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 `OAuthClient` refuses a token endpoint that is not a valid `https` URL, and an access token that cannot be sent as a header value. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 A `Content-Length`, a client IP port or a path port of thousands of digits is read without building a huge integer. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 On FastAPI, `health_router(show_details=Security(dep, scopes=[...]))` keeps the scopes. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 Request spans redact every sensitive query parameter that the OpenTelemetry conventions name. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 The rate limiter fail-open warning, the `@cached` refresh failure warning and the `Shield` cache warnings name no key. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))
* 🔒 `micro.describe()` reports a cache or idempotency on the paths that authentication leaves out. ([#1469](https://github.com/grelinfo/grelmicro/pull/1469))

## 0.45.1 - 2026-11-25

### Fixed
* 🐛 Listing one owner's jobs on Postgres or SQLite ends only the overdue jobs on the page it reads and leaves the rest to the sweep, so a large backlog no longer makes one long transaction. A Postgres list no longer shows a job as `running` past its lease or `max_run`. ([#1370](https://github.com/grelinfo/grelmicro/issues/1370))
* 🐛 The `Grelmicro046Warning` of a Postgres or SQLite lock, read-write lock or schedule store left at its default table name reports the line that built the store, such as `Grelmicro(uses=[...])`, instead of a line in Python's `contextlib`. A warning filter for your own module now matches it. So does the warning that the old and the new table both exist. ([#1383](https://github.com/grelinfo/grelmicro/issues/1383))
* 🐛 `Bulkhead`, `Timeout`, `RateLimiter`, `Shield` and `Stack` refuse a generator function with a `TypeError` that says why: its body runs while it is iterated, so they would only wrap building the generator. Before, all but `Stack` said they only decorate async functions. ([#1380](https://github.com/grelinfo/grelmicro/pull/1380))

## 0.45.0 - 2026-11-24

### Breaking
* 💥 grelmicro needs pydantic-settings 2.16.3, which no longer reads a secret file that links outside `secrets_dir`. ([#1378](https://github.com/grelinfo/grelmicro/pull/1378))
* 💥 `LogConfig.format` reads back in lowercase, such as `"json"`, and defaults to `"auto"`. Input still matches in any case. `LogFormat` no longer lists the uppercase spellings. ([#1195](https://github.com/grelinfo/grelmicro/issues/1195))
* 💥 `gate-backend` fails `grelmicro check` and `micro.describe()` in `staging` and `production`. The running app is not affected. ([#1195](https://github.com/grelinfo/grelmicro/issues/1195))
* 💥 `HealthChecks(provider_checks=None)` and `HealthChecks.from_config(provider_checks=None)` raise `SettingsValidationError`. Pass `provider_checks="off"` to register no provider checks, or omit the argument for `"report"`. ([#1195](https://github.com/grelinfo/grelmicro/issues/1195))
* 💥 The names `grelmicro.integrations.fastapi`, `grelmicro.integrations.starlette` and `grelmicro.integrations.litestar` only imported in 0.43, such as `RateLimiter`, raise `AttributeError`. So do `AdmissionError` from `grelmicro.security.bans` and `GrelmicroError` from `grelmicro.security.jwt`. Import each one from its home, such as `grelmicro.resilience` or `grelmicro.errors`. ([#1195](https://github.com/grelinfo/grelmicro/issues/1195))

### Added
* ✨ `@tasks.job` runs work on demand, once per submit, and reports its progress, status and JSON result to each poll. Each call names the job's owner, so a caller only reads and cancels their own jobs, and `for_owner(owner).list()` pages through them, newest first, so a page finds its jobs again after a reload. It is Experimental. ([#1233](https://github.com/grelinfo/grelmicro/pull/1233), [#1275](https://github.com/grelinfo/grelmicro/pull/1275), [#1281](https://github.com/grelinfo/grelmicro/pull/1281), [#1260](https://github.com/grelinfo/grelmicro/issues/1260))
* ✨ Jobs run on Redis, Valkey and Postgres, so any replica takes a submit, runs the job, and answers a poll or a cancel. On SQLite, the processes on one host share them: pass `requires="host"` to the job and its `Coordination`. A job finds its store through the app, so a provider in `uses=` is all it takes, and it keeps running through a store outage shorter than 30 seconds. ([#1287](https://github.com/grelinfo/grelmicro/pull/1287), [#1270](https://github.com/grelinfo/grelmicro/issues/1270), [#1266](https://github.com/grelinfo/grelmicro/issues/1266), [#1269](https://github.com/grelinfo/grelmicro/issues/1269), [#1284](https://github.com/grelinfo/grelmicro/pull/1284))
* ✨ In `production` and `staging`, an app with a job and no shared store refuses to start with `BackendScopeError`. Pass `requires="process"` to run one replica on purpose. ([#1287](https://github.com/grelinfo/grelmicro/pull/1287))
* ✨ `@tasks.job(max_run=...)` bounds how long a job runs, and the job then ends `failed` with the error `"Job not finished in time"`. `max_kept_succeeded=` and `max_kept_failed=` cap how many finished jobs of a function stay readable, forgetting the one that finished first. ([#1261](https://github.com/grelinfo/grelmicro/issues/1261), [#1235](https://github.com/grelinfo/grelmicro/issues/1235))
* ✨ `RedisProvider(prefix=...)` and `ValkeyProvider(prefix=...)` put one namespace before the keys of every store they build. The lock, read-write lock, schedule, cache and job stores add their kind after it, such as `myapp:lock:`. The default is empty, so no key changes. ([#1293](https://github.com/grelinfo/grelmicro/pull/1293))
* ✨ An `OutboxRouter` declares outbox handlers in a feature module and needs no provider. Include it with `Outbox(..., routers=[...])` or `outbox.include_router(router)`. ([#1311](https://github.com/grelinfo/grelmicro/issues/1311))
* ✨ `PostgresProvider(table_names=...)` and `SQLiteProvider(table_names=...)` pick the default table names of the lock, read-write lock and schedule stores they build: `"legacy"` keeps the current names and `"prefixed"` gives each `grelmicro_` plus its current name, such as `grelmicro_locks`. `PostgresConfig` and `SQLiteConfig` take it too. It is never read from the environment. ([#1152](https://github.com/grelinfo/grelmicro/issues/1152))
* ✨ An app with no declared environment logs a warning at startup that the production checks are off. Set `GREL_ENVIRONMENT` or pass `Grelmicro(environment=...)`. ([#1326](https://github.com/grelinfo/grelmicro/issues/1326), [#1332](https://github.com/grelinfo/grelmicro/issues/1332))

### Deprecated
* 🗑️ `EnvLoadDefaultWarning` and `Grelmicro045Warning` stay importable, so a warning filter that names them keeps loading. Grelmicro emits neither, and reading `EnvLoadDefaultWarning` no longer warns. Filter on `EnvLoadOffWarning`. ([#1195](https://github.com/grelinfo/grelmicro/issues/1195))
* 🗑️ A misspelled `requires=` value, such as `requires="clustr"`, warns with `Grelmicro046Warning` on every component and on `@tasks.job`. The warning names the value. The backend scope check passes over it until 0.46.0, then it raises `SettingsValidationError`. Pass `"process"`, `"host"` or `"cluster"`. ([#1286](https://github.com/grelinfo/grelmicro/issues/1286))
* 🗑️ A Postgres table name too long for the names an adapter builds from it, such as its indexes and functions, warns with `Grelmicro046Warning` on the cache, outbox, rate limiter, circuit breaker, read-write lock and leader election adapters. Postgres cuts those names at 63 bytes, so one can be left out or replace another with no error. The warning names the longest table name the adapter takes. From 0.46.0 it raises `SettingsValidationError`. ([#1298](https://github.com/grelinfo/grelmicro/issues/1298))
* 🗑️ A Postgres or SQLite lock or schedule adapter, or a SQLite read-write lock adapter, left at its default table name warns with `Grelmicro046Warning` when it opens. From 0.46.0 each default is `grelmicro_` plus its current name: `grelmicro_locks`, `grelmicro_rwlocks` and `grelmicro_schedules`. Set `table_names="legacy"` on `PostgresProvider` or `SQLiteProvider` to keep the current names, or `"prefixed"` to adopt the new ones now. Such an adapter also warns when its new table already exists beside the old one, since replicas may then be split across the two. ([#1152](https://github.com/grelinfo/grelmicro/issues/1152))
* 🗑️ An outbox payload model that inherits `__outbox_topic__` from a parent warns with `Grelmicro046Warning` where a handler is registered for it or it is published. It keeps the parent's topic until 0.46.0, then takes its class name. A parametrized generic model such as `Event[int]` with no `__outbox_topic__` warns the same way, since from 0.46.0 it takes `Event`, shared by every parametrization. Set `__outbox_topic__` on the model itself to choose its topic. ([#1313](https://github.com/grelinfo/grelmicro/issues/1313))
* 🗑️ `IdempotentRequests` and `IdempotencyMiddleware` with `fingerprint_body` left out warn with `Grelmicro046Warning`. From 0.46.0 it defaults to `True`, so a key reused with a different body gets `422` instead of the first response, and a body over `max_body_size` gets `413`. Pass `fingerprint_body=True` to adopt it now, or `False` to keep the replay. ([#1349](https://github.com/grelinfo/grelmicro/pull/1349))

### Fixed
* 🐛 `@instrument`, the outbox consumer span and the OAuth client span reach the tracer provider installed when the span starts. Before, they kept going to the first provider they met, so an app started again in the same process, such as one app per test, lost them to a provider already shut down. ([#1365](https://github.com/grelinfo/grelmicro/pull/1365))
* 🐛 On FastAPI 0.164 and later, a frontend route under an included router answers its caller again instead of `401` for every request. ([#1350](https://github.com/grelinfo/grelmicro/pull/1350))
* 🐛 On FastAPI 0.164 and later, `max_body_size` on the app or a router no longer stops `IdempotentRequests` from replaying or `CachedResponses(include=...)` from caching. ([#1350](https://github.com/grelinfo/grelmicro/pull/1350))
* 🐛 A task that fails at start or at stop makes `async with Tasks(...)` raise its own error in an `ExceptionGroup`, not `CancelledError`. A failed start also stops the tasks already running. ([#1283](https://github.com/grelinfo/grelmicro/pull/1283))
* 🐛 mypy and ty report an import of a name a grelmicro module does not have, such as `from grelmicro.cache import Lock`, instead of typing it as `object`. ([#1316](https://github.com/grelinfo/grelmicro/pull/1316))
* 🐛 `micro.providers`, `micro.describe()` and `grelmicro check` list a provider passed only to a component, such as `Outbox(PostgresProvider(...))`, before the app opens. ([#1328](https://github.com/grelinfo/grelmicro/issues/1328))
* 🐛 An app on a bare `RedisProvider` or `ValkeyProvider` with a cluster URL starts instead of raising. On Cluster, the cache, lock, read-write lock and job stores put their keys under a hash tag of their own, such as `{lock}:`, when no prefix carries one. A prefix with a tag keeps its keys as they are. ([#1293](https://github.com/grelinfo/grelmicro/pull/1293))
* 🐛 A duration of the wrong type, such as `ttl=1.5`, names that type in its error: `ttl must be an int of whole seconds or a timedelta, got float`. ([#1345](https://github.com/grelinfo/grelmicro/pull/1345))
* 🐛 A git install, such as `uv add "grelmicro @ git+https://github.com/grelinfo/grelmicro@main"`, reports its version, such as `0.44.3.dev58+g238f669e`, instead of `0.0.0.dev0`. ([#1348](https://github.com/grelinfo/grelmicro/pull/1348))
* 🐛 `CachedResponses` answers a read it stores as soon as the handler's body is complete, so a background task no longer delays the caller or the requests waiting for the same response. A background task that fails no longer turns the handler's `200` into a `500`, and the response stays stored. ([#1355](https://github.com/grelinfo/grelmicro/pull/1355))

### Docs
* 📝 The [outbox FastAPI examples](outbox/producer.md#fastapi) declare their transaction dependency with `scope="function"`, so the write and the message commit before the response is sent. [Idempotency](idempotency/index.md#what-is-and-is-not-guaranteed) says to commit inside the block, since a commit after it can fail once the success is stored. ([#1353](https://github.com/grelinfo/grelmicro/pull/1353))
* 📝 [Versions and upgrades](versioning.md) says that a release's warning filter catches only the affected code your tests run, and that a misspelled class name stops pytest. ([#1327](https://github.com/grelinfo/grelmicro/issues/1327))
* 📝 From `1.0`, an Experimental feature is the one exception to "nothing breaks before `2.0`". It can break in a minor, and it always warns first. ([#1254](https://github.com/grelinfo/grelmicro/pull/1254))
* 📝 The capability matrix gives each feature a maturity level: Experimental, Preview or Stable, with the last break and serious bug fix behind it. ([#1252](https://github.com/grelinfo/grelmicro/pull/1252))
* 📝 The 0.35 migration note says that a Provider listed on its own fills its kinds next to other Components, and how to keep a kind off. ([#1207](https://github.com/grelinfo/grelmicro/issues/1207))

### Internal
* ✅ `TaskLock` runs on real Redis, Valkey, Postgres and Kubernetes in CI, and its row on the capability matrix moves to Preview there. ([#1255](https://github.com/grelinfo/grelmicro/pull/1255))
* ✅ `Lock`, `ReadWriteLock`, `TaskLock`, `LeaderElection`, `@tasks.cron`, `Job`, `TTLCache`, `RateLimiter` and `CircuitBreaker` run on a real Redis Cluster and Valkey Cluster in CI. On the capability matrix, their Redis Cluster cells move to Preview, except `ReadWriteLock` and `Job`, which are new. ([#1240](https://github.com/grelinfo/grelmicro/issues/1240), [#1271](https://github.com/grelinfo/grelmicro/issues/1271))
* ✅ `Lock` and `Job` run on a real Redis Sentinel in CI, through a failover that promotes a replica. On the capability matrix, `Lock` on Redis Sentinel moves to Preview. ([#1241](https://github.com/grelinfo/grelmicro/issues/1241), [#1272](https://github.com/grelinfo/grelmicro/issues/1272))
* ✅ `Lock`, `ReadWriteLock`, `LeaderElection`, `@tasks.cron`, `TTLCache`, `RateLimiter` and `CircuitBreaker` run on a real Valkey server in CI. On the capability matrix, the Valkey cells of `LeaderElection`, `@tasks.cron`, `TTLCache`, `RateLimiter` and `CircuitBreaker` move to Preview. ([#1242](https://github.com/grelinfo/grelmicro/issues/1242))

## 0.44.2 - 2026-10-30

### Changed
* ⚡️ `import grelmicro` loads its public names on first use, and a task with no gate loads no coordination pattern. A `Tasks()` service with no app loads 30 grelmicro modules instead of 56. ([#1206](https://github.com/grelinfo/grelmicro/pull/1206))

### Fixed
* 🐛 URL redaction no longer lets a credential through when it is percent-encoded three or more times, written as `user:password@host` without a scheme inside a nested URL, or placed after a second `#` in the fragment. ([#1221](https://github.com/grelinfo/grelmicro/pull/1221))
* 🐛 A redacted URL with an international host shows the host in ASCII instead of garbling it. ([#1221](https://github.com/grelinfo/grelmicro/pull/1221))
* 🐛 `WriteGuard.downgrade()` called from a task other than the one holding the write lock raises `LockNotOwnedError` instead of leaking the read lease. ([#1220](https://github.com/grelinfo/grelmicro/pull/1220))
* 🐛 `Bulkhead.to_thread()` with `max_workers`, and a sync `@cached` function under `lock="cluster"` or `early=`, run with the caller's context variables, so their log records keep their context fields. ([#1212](https://github.com/grelinfo/grelmicro/pull/1212), [#1214](https://github.com/grelinfo/grelmicro/pull/1214))
* 🐛 A response to a request whose client left before its body arrived is not stored by idempotency, so the retry runs the handler instead of replaying an answer to a request that never arrived. ([#1227](https://github.com/grelinfo/grelmicro/pull/1227))
* 🐛 A `RateLimited(key=...)` route no longer warns when the key function returns `None`, and the warning for a caller nobody resolved no longer blames `trusted=` when it is set. ([#1225](https://github.com/grelinfo/grelmicro/pull/1225))

### Security
* 🔒 On Litestar, idempotent replay and the response cache never hand one caller another caller's response. A user without `is_authenticated` or a credential without `scopes`, as Litestar authentication sets them, counts as a caller, and a response is not stored when authentication behind the middleware set its caller. ([#1224](https://github.com/grelinfo/grelmicro/pull/1224))
* 🔒 The built-in idempotency key moves to a `v4:` format on every framework, so a retry that crosses the upgrade runs the handler once more. ([#1224](https://github.com/grelinfo/grelmicro/pull/1224))

### Internal
* ✅ New tests pin more than 400 behaviors that mutation testing found unchecked in JWT verification, JWKS fetching, URL redaction, request paths, the read-write lock, cron tasks, and the authentication, idempotency, rate limit and conditional request middleware. ([#1217](https://github.com/grelinfo/grelmicro/pull/1217), [#1218](https://github.com/grelinfo/grelmicro/pull/1218), [#1219](https://github.com/grelinfo/grelmicro/pull/1219), [#1220](https://github.com/grelinfo/grelmicro/pull/1220), [#1221](https://github.com/grelinfo/grelmicro/pull/1221), [#1226](https://github.com/grelinfo/grelmicro/pull/1226))
* ✅ Eight tests no longer depend on timing, test order or random inputs. A hung test fails within ten minutes instead of blocking the run. ([#1215](https://github.com/grelinfo/grelmicro/pull/1215), [#1216](https://github.com/grelinfo/grelmicro/pull/1216), [#1222](https://github.com/grelinfo/grelmicro/pull/1222), [#1229](https://github.com/grelinfo/grelmicro/pull/1229), [#1230](https://github.com/grelinfo/grelmicro/pull/1230))
* 👷 The release audit tracks the two `grelmicro.security` import paths 0.45.0 retires, and a test fails when a change is declared but left out of it. ([#1213](https://github.com/grelinfo/grelmicro/pull/1213))

## 0.44.1 - 2026-10-27

### Fixed
* 🐛 `lock.hold(auto_extend=True)` cancels the body before it logs the lost lease, so writing the warning no longer delays the cancel. The warning text is unchanged. ([#1197](https://github.com/grelinfo/grelmicro/pull/1197))
* 🐛 The 0.45 `gate-backend` warning says only a gated task with no backend is affected, and the running app is not. ([#1200](https://github.com/grelinfo/grelmicro/pull/1200))

### Docs
* 📝 [Versions and upgrades](versioning.md) says what each release may change: a patch never breaks, a minor may, a changed default warns at least 4 weeks before it switches, and up to three Python versions stay supported. ([#1200](https://github.com/grelinfo/grelmicro/pull/1200))

### Internal
* 👷 `just release-audit` fails a patch with a Breaking or Deprecated entry, a changed default that switches less than 4 weeks after its first warning, and a Python floor raised in a patch or above the newest supported Python minus two. ([#1200](https://github.com/grelinfo/grelmicro/pull/1200))
* 👷 CI uploads test results with `codecov/codecov-action` and `report_type: test_results`, replacing the deprecated `codecov/test-results-action` that ran on Node 20. ([#1196](https://github.com/grelinfo/grelmicro/pull/1196))
* ✅ The signer and JWT property tests run with no Hypothesis deadline, so a cold first signature under load no longer fails them. ([#1205](https://github.com/grelinfo/grelmicro/pull/1205))

## 0.44.0 - 2026-10-27

### Breaking
* 💥 A mode field such as `MetricsConfig.exporter` reads back as a plain `str`, not as its old enum member. `.value` and `.name` raise `AttributeError`. Compare it with the string. ([#1175](https://github.com/grelinfo/grelmicro/pull/1175))
* 💥 `MetricsExporterType`, `TraceExporterType`, `TraceProcessorType`, `TraceSamplerType`, `LogLevelType`, `LogFormatType`, `LogBackendType` and `LogSerializerType` are removed. Pass the string instead. ([#1175](https://github.com/grelinfo/grelmicro/pull/1175))
* 💥 `GREL_ENVIRONMENT` matches the tier in any case, so `GREL_ENVIRONMENT=Production` declares `production` with no warning. ([#1176](https://github.com/grelinfo/grelmicro/pull/1176))
* 💥 `HealthChecks()` with no `provider_checks=` defaults to `"report"`. Each Provider on the app shows as a non-critical `provider:{short_name}` check in `/healthz`, and `/readyz` stays up while it is down. Pass `provider_checks="off"` to register none. ([#1180](https://github.com/grelinfo/grelmicro/pull/1180))
* 💥 `HealthChecks(auto_health=)` and `HealthChecks.from_config(auto_health=)` are removed and raise `TypeError`. Pass `provider_checks="require"` or `provider_checks="off"`. ([#1180](https://github.com/grelinfo/grelmicro/pull/1180))
* 💥 A `GREL_*` variable is read by default. A variable set while `GREL_ENV_LOAD` is unset now applies, with no warning. Set `GREL_ENV_LOAD=0` or pass `env_load=False` to keep it unread. ([#1183](https://github.com/grelinfo/grelmicro/pull/1183))

### Added
* ✨ `micro.describe()` names the bare Provider each default component came from in `ComponentReport.default_of`, by its short name such as `"redis"`. `grelmicro check` adds `(provider default)` to the line, or `(default of redis)` when the line names another provider or none. ([#1169](https://github.com/grelinfo/grelmicro/pull/1169), [#1188](https://github.com/grelinfo/grelmicro/pull/1188))
* ✨ Each switching release has its own `GrelmicroFutureWarning` subclass, such as `Grelmicro045Warning` for every change that lands in 0.45.0. `filterwarnings = ["error::grelmicro.Grelmicro045Warning"]` fails a test suite on those changes only. ([#1174](https://github.com/grelinfo/grelmicro/pull/1174), [#1178](https://github.com/grelinfo/grelmicro/pull/1178))

### Changed
* ⚡️ `grelmicro.http` and the Starlette integration no longer load the JWT verifier or pydantic-settings at import. ([#1167](https://github.com/grelinfo/grelmicro/pull/1167))
* ⚡️ `Grelmicro(uses=[...])` checks a backend against the first-party backend kinds without importing their packages. A Tasks app no longer loads `grelmicro.outbox`. ([#1166](https://github.com/grelinfo/grelmicro/pull/1166))
* ⚡️ The Starlette integration loads authentication, error responses and route gates only when the app uses them. A Starlette app with `Tasks` loads 30 fewer grelmicro modules. ([#1170](https://github.com/grelinfo/grelmicro/pull/1170))
* ⚡️ The FastAPI integration loads authentication, route rate limits, conditional requests, the response cache and the metrics router only when the app uses them. Importing it no longer loads the JWT verifier or pydantic-settings. A FastAPI app with `Tasks` loads 36 fewer grelmicro modules. ([#1173](https://github.com/grelinfo/grelmicro/pull/1173))
* ⚡️ The Litestar integration loads authentication, error responses and route gates only when the app uses them. Importing it loads 57 fewer grelmicro modules. A Litestar app with `Tasks` loads 21 fewer. ([#1177](https://github.com/grelinfo/grelmicro/pull/1177))
* ✨ `micro.describe()`, `grelmicro check` and the app on startup report a `@cached(lock="host")` or `lock="cluster"` fold with no `Coordination`, or one whose lock backend falls short, and warn with `BackendScopeWarning`, in `staging` and `production` too. Any app opened in the process reports a decorated fold, and `lock="process"` or a `Coordination` that reaches far enough silences it. A miss behaves as before. ([#1182](https://github.com/grelinfo/grelmicro/pull/1182), [#1188](https://github.com/grelinfo/grelmicro/pull/1188))

### Deprecated
* 🗑️ `EnvLoadDefaultWarning` is no longer emitted. Reading it warns with `Grelmicro045Warning`, and it is removed in 0.45.0. Type checkers report it as deprecated. Filter on `EnvLoadOffWarning` instead. ([#1183](https://github.com/grelinfo/grelmicro/pull/1183))
* 🗑️ The log formats are spelled `auto`, `json`, `logfmt`, `text` and `pretty`, and still match in any case. `LogConfig.format` reads back in uppercase until 0.45.0, then in lowercase. Comparing it with a format name warns with `Grelmicro045Warning`. Type checkers accept `LogFormat` values in uppercase until 0.45.0. ([#1181](https://github.com/grelinfo/grelmicro/pull/1181))
* 🗑️ `HealthChecks(provider_checks=None)` and `HealthChecks.from_config(provider_checks=None)` read as `"report"`, where 0.43 registered no provider checks, and warn with `Grelmicro045Warning`. `None` is removed in 0.45.0. Type checkers report it as deprecated. Omit the argument for `"report"`, or pass `provider_checks="off"` to register none. ([#1186](https://github.com/grelinfo/grelmicro/pull/1186), [#1188](https://github.com/grelinfo/grelmicro/pull/1188))
* 🗑️ `grelmicro.integrations.fastapi`, `grelmicro.integrations.starlette` and `grelmicro.integrations.litestar` still serve the names they only imported in 0.43, such as `RateLimiter`, and warn with `Grelmicro045Warning`. Those names leave the modules in 0.45.0. Import each one from the module the warning names. `AdmissionError` from `grelmicro.security.bans` and `GrelmicroError` from `grelmicro.security.jwt` do the same, and import from `grelmicro.errors`. ([#1186](https://github.com/grelinfo/grelmicro/pull/1186), [#1188](https://github.com/grelinfo/grelmicro/pull/1188), [#1190](https://github.com/grelinfo/grelmicro/pull/1190))
* 🗑️ `gate-backend` in `grelmicro check` and `micro.describe()` stays a warning in `staging` and `production`, says it fails there from 0.45.0, and warns with `Grelmicro045Warning` at the `micro.describe()` line. Register a `Coordination` with a lock or schedule backend, or pass `backend=` to the task. ([#1186](https://github.com/grelinfo/grelmicro/pull/1186), [#1188](https://github.com/grelinfo/grelmicro/pull/1188))

### Fixed
* 🐛 The `BackendScopeError` for `Idempotency` or `IdempotentRequests` with no lock backend says to register a `Coordination` with a Redis, Valkey, Postgres or Kubernetes provider, not to use one of those backends. ([#1168](https://github.com/grelinfo/grelmicro/pull/1168))
* 🐛 `micro.fake()` on an app that lists a `MemoryProvider` registers one `provider:memory` check and no longer logs that it is already registered. ([#1185](https://github.com/grelinfo/grelmicro/pull/1185))

### Docs
* 📝 The wiring guide shows how to serve only some kinds of a provider by listing its components instead of the bare provider. ([#1169](https://github.com/grelinfo/grelmicro/pull/1169))
* 📝 The README and docs tagline is back to "Async-first toolkit. Microservice patterns inside." and the comparison page names no single framework. ([#1165](https://github.com/grelinfo/grelmicro/pull/1165))
* 📝 The old URLs of moved and removed docs pages, such as `/reference/clientip/`, redirect to the page that replaced them. ([#1187](https://github.com/grelinfo/grelmicro/pull/1187))

### Internal
* 👷 Pull request CI runs the unit tests on every supported Python, 3.14 and 3.15. The slow and integration tiers stay on 3.14 there and run on both nightly and before a release. ([#1172](https://github.com/grelinfo/grelmicro/pull/1172))
* ✅ The multiprocess test harness serves its shared state over localhost TCP, so those tests run inside a sandbox that refuses Unix socket binds. ([#1171](https://github.com/grelinfo/grelmicro/pull/1171))
* 👷 `just release-audit <version>` prints one report to read before a release: changelog policy, public API diff, due deprecations and CI health. ([#1179](https://github.com/grelinfo/grelmicro/pull/1179))

## 0.43.1 - 2026-10-25

Re-cut of 0.43.0, which never reached PyPI. A memory budget test failed the release run on Python 3.15, so publishing was skipped. The 0.43.0 tag is immutable, so its changes ship here. See [0.43.0](#0430-2026-10-25) for them.

### Fixed
* 🐛 On Python 3.15, a circuit breaker no longer loads its `consecutive_count` algorithm module when grelmicro starts, the same as on 3.14. ([#1163](https://github.com/grelinfo/grelmicro/pull/1163))

## 0.43.0 - 2026-10-25

### Added
* ✨ `micro.describe()` lists the scheduled tasks in `AppReport.tasks`, each a `TaskReport` with its schedule, gate, claim name and backend. `grelmicro check` text output gains a `Tasks` block when a task is registered. ([#1155](https://github.com/grelinfo/grelmicro/pull/1155))
* ✨ A cron or interval task in `tasks.tasks` has a read-only `gate` that returns the gate it was built with, the same `LeaderElection` or `TaskLock` object included. ([#1155](https://github.com/grelinfo/grelmicro/pull/1155))
* ✨ `grelmicro check` warns with `gate-backend` on a gated task that resolves no backend to claim through, and with `leader-not-running` on a task gated on an election no `Tasks` holds. `gate-backend` fails in `staging` and `production` from 0.44.0. ([#1155](https://github.com/grelinfo/grelmicro/pull/1155))
* ✨ `lock.hold(timeout=..., auto_extend=True)` extends the lease while the body runs. When the lease is lost, the body is cancelled and the `async with` raises `LockNotOwnedError`. ([#1149](https://github.com/grelinfo/grelmicro/pull/1149))
* ✨ `SQLiteLeaderElectionAdapter` runs leader election on SQLite, so `gate=LeaderElection(...)` works on a `SQLiteProvider`. Moving to Postgres or Redis changes the provider line only. ([#1148](https://github.com/grelinfo/grelmicro/pull/1148))
* ✨ `SQLiteProvider(synchronous="normal")` and `SQLITE_SYNCHRONOUS=normal` commit faster. A power cut or OS crash can roll back the last commits. The default keeps SQLite's `full` mode. ([#1154](https://github.com/grelinfo/grelmicro/pull/1154))
* ✨ `HealthChecks(provider_checks=)` picks the check registered for each Provider: `"report"` shows it in `/healthz` only, `"require"` fails `/readyz` while the backend is down, and `"off"` registers none. ([#1146](https://github.com/grelinfo/grelmicro/pull/1146))
* ✨ `OpsServer(enabled=False)` and `GREL_OPS_ENABLED=false` switch the ops server off. It binds no port, and `health-not-served` says it is switched off. ([#1142](https://github.com/grelinfo/grelmicro/pull/1142))
* ✨ `HealthChecks.add_circuitbreaker` reports a circuit breaker as a `circuitbreaker:{name}` check. An open breaker fails it with the seconds until the next probe, and it is non-critical by default. ([#1137](https://github.com/grelinfo/grelmicro/pull/1137))
* ✨ `GrelmicroFutureWarning` warns one minor release before a default changes or a name is removed. Choosing the value explicitly, or switching to the new name, silences it. ([#1123](https://github.com/grelinfo/grelmicro/issues/1123))

### Changed
* ⚡️ `grelmicro.log` no longer loads `grelmicro.resilience` at import. A `RateLimitFilter` loads its token bucket when it is built. ([#1127](https://github.com/grelinfo/grelmicro/issues/1127))
* ⚡️ grelmicro packages load most public names on first access, not at import. A FastAPI app with `Tasks` loads 24 fewer modules and about 1.1 MB less, and a Redis app with a rate limiter and a circuit breaker 16 fewer and about 1.2 MB less. ([#1133](https://github.com/grelinfo/grelmicro/pull/1133))
* ✨ `TTLCache()` with no serializer stores JSON values such as a `float`, a `str` or a `dict`, not only `bytes`. Bytes are still stored raw. ([#1125](https://github.com/grelinfo/grelmicro/issues/1125))
* ⚡️ `import grelmicro` no longer loads `grelmicro.metrics`, `grelmicro.trace` and most of `grelmicro.health`. Their names load on first use, which saves 24 modules, about 1.9 MB and 10 ms. ([#1127](https://github.com/grelinfo/grelmicro/issues/1127))
* ✨ A config field that picks a mode takes a string, such as `Metrics(exporter="prometheus")`, matched in any case. ([#1136](https://github.com/grelinfo/grelmicro/pull/1136))
* ✨ `environment=`, `requires=`, `lock=`, the backoff `jitter`, the log filter `key_mode`, the circuit breaker `log_level`, `gate=`, and the OAuth `method=` and `audience=` match their choices in any case. ([#1136](https://github.com/grelinfo/grelmicro/pull/1136))

### Deprecated
* 🗑️ A mode field such as `MetricsConfig.exporter` reads back as its old enum member until 0.44.0, then as a plain `str`. Its `.value` and `.name` warn with `GrelmicroFutureWarning`. Compare it with the string. ([#1139](https://github.com/grelinfo/grelmicro/pull/1139))
* 🗑️ `MetricsExporterType`, `TraceExporterType`, `TraceProcessorType`, `TraceSamplerType`, `LogLevelType`, `LogFormatType`, `LogBackendType` and `LogSerializerType` warn with `GrelmicroFutureWarning` and are removed in 0.44.0. Type checkers report them as deprecated. Pass the string instead. ([#1136](https://github.com/grelinfo/grelmicro/pull/1136))
* 🗑️ `GREL_ENVIRONMENT=Production`, or any tier in another case, warns with `GrelmicroFutureWarning`. It reads as undeclared until 0.44.0, then as that tier. ([#1136](https://github.com/grelinfo/grelmicro/pull/1136))
* 🗑️ A `GREL_*` variable set while `GREL_ENV_LOAD` is unset warns with `EnvLoadDefaultWarning`, a `GrelmicroFutureWarning` that a filter on `EnvLoadOffWarning` still silences. It is not read until 0.44.0, then read by default. Set `GREL_ENV_LOAD=1` or `GREL_ENV_LOAD=0` to choose now. ([#1145](https://github.com/grelinfo/grelmicro/pull/1145))
* 🗑️ `HealthChecks(auto_health=True)` and `auto_health=False` warn with `GrelmicroFutureWarning` and are removed in 0.44.0. Type checkers report them as deprecated. Pass `provider_checks="require"` or `provider_checks="off"` instead. ([#1146](https://github.com/grelinfo/grelmicro/pull/1146))
* 🗑️ `HealthChecks()` with no `provider_checks=` warns with `GrelmicroFutureWarning` when the app opens beside a Provider. From 0.44.0 it defaults to `"report"`. Pass `provider_checks=` to choose now. ([#1146](https://github.com/grelinfo/grelmicro/pull/1146))

### Docs
* 📝 Health, Metrics, Deployment and the FastAPI reference recommend `OpsServer` for the probes and `/metrics`, next to a web app too. `health_router()` and `metrics_router()` stay as the app-port alternative, with what they expose. ([#1132](https://github.com/grelinfo/grelmicro/pull/1132))
* 📝 Deployment explains how to secure the ops endpoints: what `/healthz` and `/metrics` reveal, why `127.0.0.1` breaks probes and scrapes, and how to keep the port private on Kubernetes, Docker and behind a reverse proxy. ([#1132](https://github.com/grelinfo/grelmicro/pull/1132))
* 📝 Contributing and the migration page state what a patch and a minor may ship. A deprecation warns in one minor and switches in the next, never in a patch. ([#1128](https://github.com/grelinfo/grelmicro/pull/1128))

### Internal
* ✅ `benchmarks/memory_benchmark.py` measures the modules and memory three reference apps load, and a test pins which grelmicro packages each one loads. ([#1127](https://github.com/grelinfo/grelmicro/issues/1127))
* ✅ The tests set the root path on the test client, not with the deprecated `FastAPI(root_path=...)`, and no longer silence its warning. ([#1140](https://github.com/grelinfo/grelmicro/pull/1140))

## 0.42.7 - 2026-10-24

### Fixed
* 🐛 A Kubernetes service link such as `REDIS_PORT=tcp://...`, set for a Service named `redis`, is ignored instead of crashing startup with a port parse error. The same holds for `GREL_OPS_PORT` and every other port variable. A value of that shape that Kubernetes did not set fails with an error naming the variable. ([#1147](https://github.com/grelinfo/grelmicro/pull/1147))

## 0.42.6 - 2026-10-23

### Fixed
* 🐛 Two `SQLiteProvider`s on one file no longer block each other with `database is locked`, in one process or across services. A file already in WAL opens without switching it again, and a file SQLite keeps out of WAL logs a warning. ([#1138](https://github.com/grelinfo/grelmicro/pull/1138))

## 0.42.5 - 2026-10-23

### Changed
* ⬆️ grelmicro and `grelmicro-core` support Python 3.15. `grelmicro[jwt]` requires `grelmicro-core` 0.1.5, which ships wheels for 3.15 and the free-threaded 3.15t. ([#1112](https://github.com/grelinfo/grelmicro/pull/1112))
* ⚡️ `import grelmicro` loads pydantic-settings only when a config first reads the environment, which saves 36 modules, about 1.7 MB and 10 ms. ([#1122](https://github.com/grelinfo/grelmicro/pull/1122))

### Fixed
* 🐛 A claimed task's first fire and an outbox message waiting at startup find their backends open. `Tasks` and `Outbox` open after every other item in `uses=`, whatever order it is listed in, so the first run no longer fails with `no such table` on SQLite and Postgres. ([#1113](https://github.com/grelinfo/grelmicro/pull/1113))

### Docs
* 📝 The installation guide warns that Python 3.13 or older installs 0.41.x and states the supported Python window. ([#1110](https://github.com/grelinfo/grelmicro/pull/1110))
* 📝 A new page, Coming from APScheduler, slowapi or aioredlock, maps each library to grelmicro and says what changes on more than one replica. ([#1116](https://github.com/grelinfo/grelmicro/pull/1116))
* 📝 The README opens with what grelmicro keeps correct on more than one replica, and says Python 3.14+. ([#1111](https://github.com/grelinfo/grelmicro/pull/1111))
* 📝 The comparison page opens with the multi-replica case, compares the task scheduler with APScheduler, and shows `micro.install(app)` as the lifecycle. ([#1111](https://github.com/grelinfo/grelmicro/pull/1111))
* 📝 The benchmark numbers are measured again on CPython 3.14, and the JWT speed claim links its measurements and script. ([#1111](https://github.com/grelinfo/grelmicro/pull/1111))
* 📝 The PyPI page links the changelog. ([#1111](https://github.com/grelinfo/grelmicro/pull/1111))

### Internal
* 🐛 `benchmarks/ratelimiter_benchmark.py` runs again with a sliding window the config accepts. ([#1111](https://github.com/grelinfo/grelmicro/pull/1111))

## 0.42.4 - 2026-10-22

### Changed
* ⬆️ `grelmicro[jwt]` requires `grelmicro-core` 0.1.4, built with PyO3 0.29.3 and aws-lc-rs 1.18.2. ([#1108](https://github.com/grelinfo/grelmicro/pull/1108))

### Internal
* ⬆️ Every locked dependency is on its latest release, certifi 2026.10.19 among them. Tests run on FastAPI 0.159 and Starlette 1.9. ([#1108](https://github.com/grelinfo/grelmicro/pull/1108))

## 0.42.3 - 2026-10-21

### Added
* ✨ `route_template(scope)` in `grelmicro.http` returns the route template a request reached. ([#1080](https://github.com/grelinfo/grelmicro/issues/1080))

### Fixed
* 🐛 On Litestar 2.25, routes gated by `micro.install(app)` answer again instead of 500. ([#1101](https://github.com/grelinfo/grelmicro/issues/1101))

## 0.42.2 - 2026-10-20

### Fixed
* 🐛 With env reads on, `GREL_CIRCUITBREAKER_{NAME}_IGNORE_EXCEPTIONS`, `GREL_SHIELD_{NAME}_TIMEOUT_ERRORS` and `GREL_IDEMPOTENT_REQUESTS_{NAME}_WAIT_TIMEOUT` raise `SettingsValidationError` naming the variable that replaces them, instead of being ignored. ([#1095](https://github.com/grelinfo/grelmicro/issues/1095))

### Docs
* 📝 Each minor's migration notes open with the changes that do not raise, then those that raise, and 0.33, 0.35, 0.38 and 0.41 have notes. ([#1082](https://github.com/grelinfo/grelmicro/issues/1082))
* 📝 The 0.42 migration notes say what a rolling deploy sees while rate limits, leader election, derived task locks and cached responses move keys. ([#1083](https://github.com/grelinfo/grelmicro/issues/1083))
* 📝 A worked third-party integration for a small framework, `examples/third-party-integration/`, with tests that serve, refuse and cache its declared routes. ([#1052](https://github.com/grelinfo/grelmicro/issues/1052))

### Internal
* ✅ A test fails when a `💥` entry sits outside `### Breaking`. ([#1082](https://github.com/grelinfo/grelmicro/issues/1082))
* 👷 The GitHub release becomes Latest only once PyPI has the version. ([#1084](https://github.com/grelinfo/grelmicro/issues/1084))
* ♻️ Each integration says how its router reads the path, and the gate names no framework scope key. ([#1056](https://github.com/grelinfo/grelmicro/issues/1056))

## 0.42.1 - 2026-10-19

### Breaking
* 💥 On Starlette, a route under a `Mount` or a `Host` whose app is a `Mount` names every mount, such as `/mm/r/a` instead of `/mm/a`. ([#1070](https://github.com/grelinfo/grelmicro/issues/1070))
* 💥 On Starlette, a `Mount` or a `Host` whose app is a `Route` names that route, such as `/t/{tenant}/items/{n}` instead of `/t/{tenant}/{path}`, or `/items/{n}` instead of none under a `Host`. ([#1070](https://github.com/grelinfo/grelmicro/issues/1070))
* 💥 `micro.use(p1)` then `micro.use(p2)` with no component raises `AmbiguousProviderError`, as `uses=[p1, p2]` does. ([#1078](https://github.com/grelinfo/grelmicro/issues/1078))
* 💥 `Grelmicro(uses=[p1, p2])` raises `AmbiguousProviderError` when the app opens or first reads its components, not at construction. ([#1078](https://github.com/grelinfo/grelmicro/issues/1078))
* 💥 A Provider registers its default components when the app opens or first reads its components. A component of a kind a default holds raises `ComponentAlreadyRegisteredError` after that. ([#1078](https://github.com/grelinfo/grelmicro/issues/1078))

### Added
* ✨ A cron task with no `gate=` beside a schedule backend warns `UngatedCronWarning`. Pass `gate="claim"` or `gate=None` to silence it. ([#1076](https://github.com/grelinfo/grelmicro/issues/1076))

### Fixed
* 🐛 Importing the FastAPI or Starlette integration with a framework older than its extra's floor raises `DependencyVersionError`, naming the extra to install. ([#1077](https://github.com/grelinfo/grelmicro/issues/1077))
* 🐛 `micro.use(component)` after `micro.use(provider)` replaces the provider's default for that kind instead of raising `ComponentAlreadyRegisteredError`. ([#1078](https://github.com/grelinfo/grelmicro/issues/1078))
* 🐛 Litestar's `app.openapi_schema` documents the security, headers and refusals grelmicro adds, from `install` on. ([#1071](https://github.com/grelinfo/grelmicro/issues/1071))
* 🐛 A Litestar route registered after `install` is described. ([#1071](https://github.com/grelinfo/grelmicro/issues/1071))
* 🐛 On Litestar, each component describes only the responses of the components registered before it, so `IdempotentRequests` registered before `AuthenticatedRequests` no longer lists `Idempotent-Replayed` on the `401`. ([#1071](https://github.com/grelinfo/grelmicro/issues/1071))

## 0.42.0 - 2026-10-19

### Breaking
* 💥 On an app without authentication, a URL no route answers is neither cached nor replayed. ([#1055](https://github.com/grelinfo/grelmicro/issues/1055))
* 💥 On an app without authentication, `ConditionalRequests` runs at the route, so an unknown URL gets `404` and a method the route does not take gets `405`, not `428`. ([#1055](https://github.com/grelinfo/grelmicro/issues/1055))
* 💥 On an app without authentication, `IdempotentRequests(require_key=True)` answers an unknown URL `404` and a method the route does not take `405`, not `400`. ([#1055](https://github.com/grelinfo/grelmicro/issues/1055))
* 💥 An `include=` pattern never caches a route under middleware on a mount, a router, a mounted app or the app itself, such as Starlette's `AuthenticationMiddleware`, unless the route declares `CachedResponse()`. ([#1055](https://github.com/grelinfo/grelmicro/issues/1055))
* 💥 A `HEAD` is answered from the stored `GET` only on a route that answers both, and a `HEAD` route of its own runs its handler. ([#1055](https://github.com/grelinfo/grelmicro/issues/1055))
* 💥 A cache, idempotency or conditional middleware added by hand decides from its patterns and the request headers alone, not from the routes. ([#1065](https://github.com/grelinfo/grelmicro/issues/1065))
* 💥 `CachedResponsesMiddleware(policies=...)` is removed. ([#1065](https://github.com/grelinfo/grelmicro/issues/1065))
* 💥 `grelmicro check` and `micro.describe(app)` list the routes the app's integration declares. ([#1053](https://github.com/grelinfo/grelmicro/issues/1053))
* 💥 A Litestar row names the path as its router does, such as `/items/{item_id}` for `/items/{item_id:int}`. ([#1053](https://github.com/grelinfo/grelmicro/issues/1053))
* 💥 An `HTTPEndpoint` route without `methods=` gets one row per method it answers. ([#1053](https://github.com/grelinfo/grelmicro/issues/1053))
* 💥 Routes under a mount the integration gates as one route, such as a router of a class of your own or a mount of a mount, get no row. ([#1053](https://github.com/grelinfo/grelmicro/issues/1053))
* 💥 `grelmicro check`, `micro.describe(app)` and `CachedResponses` match an `include=` URL one path segment per parameter, whatever its converter, so `/items/abc` names `/items/{item_id:int}`. ([#1053](https://github.com/grelinfo/grelmicro/issues/1053))
* 💥 `document_idempotency`, `document_conditional_requests` and `document_rate_limited_requests` are removed from `grelmicro.integrations.fastapi`. Register the component and `micro.install(app)` describes it. ([#1020](https://github.com/grelinfo/grelmicro/issues/1020))
* 💥 `IdempotentRequests`, `ConditionalRequests` and `RateLimitedRequests` lose `document_openapi()`, and `IdempotentRequests` loses `refresh_routes()` and `route_is_gated()`. `micro.install(app)` describes and routes them. ([#1020](https://github.com/grelinfo/grelmicro/issues/1020), [#1065](https://github.com/grelinfo/grelmicro/issues/1065))
* 💥 The default idempotency key follows the checks each route declares. Starlette route, router or mount middleware, a mounted app of another framework, and Litestar guards, dependencies, hooks and middleware stop replay across callers. A FastAPI route with only grelmicro's own dependencies now replays. ([#919](https://github.com/grelinfo/grelmicro/issues/919))
* 💥 `CachedResponses` reads what each route declares instead of walking the routes. ([#918](https://github.com/grelinfo/grelmicro/issues/918))
* 💥 A Litestar handler with a guard, a dependency, a hook or middleware is never cached. ([#918](https://github.com/grelinfo/grelmicro/issues/918))
* 💥 `CachedResponse()` on a route that runs a check of its own, such as a FastAPI dependency that is not grelmicro's, fails install naming the route as `GET /path`. One declared on a router leaves such a read uncached. ([#915](https://github.com/grelinfo/grelmicro/issues/915), [#918](https://github.com/grelinfo/grelmicro/issues/918))
* 💥 Middleware of a mounted Starlette or FastAPI app is a check for the routes under it, so the default idempotency key never replays across callers there. ([#918](https://github.com/grelinfo/grelmicro/issues/918))
* 💥 `Idempotency` and `IdempotentRequests` without a lock backend, or on one that reaches less far than `requires`, go through the backend check: `BackendScopeError` in `staging` and `production`, a warning when no environment is declared. A duplicate on another replica used to run again with no sign. Register a `Coordination` or pass `requires="process"`. ([#1034](https://github.com/grelinfo/grelmicro/issues/1034))
* 💥 `CachedResponses` takes `lock=` like `@cached`, `"process"` by default, instead of folding across replicas whenever a lock backend exists. Pass `lock="cluster"` to keep that. ([#1034](https://github.com/grelinfo/grelmicro/issues/1034))
* 💥 A duplicate's wait is bounded with `max_wait=`, the word `Bulkhead` and `RateLimiter` use. `wait_timeout=` on an `Idempotency` call, `run()`, `IdempotentRequests` and `IdempotencyMiddleware`, the config field and `GREL_IDEMPOTENT_REQUESTS_*WAIT_TIMEOUT` are renamed. ([#1035](https://github.com/grelinfo/grelmicro/issues/1035))
* 💥 `BulkheadConfig.max_wait` defaults to `0.0` and refuses `None`, which read as no limit everywhere else. The bulkhead still fails fast by default. ([#1035](https://github.com/grelinfo/grelmicro/issues/1035))
* 💥 `CacheError` is removed. Nothing raised it, so an `except CacheError:` never ran. ([#883](https://github.com/grelinfo/grelmicro/issues/883))
* 💥 `@cached(lock=...)` takes how far concurrent misses fold: `"process"` (default), `"host"`, `"cluster"` or `None`. `"local"` becomes `"process"`, `True` becomes `"cluster"` and `False` becomes `None`. ([#883](https://github.com/grelinfo/grelmicro/issues/883))
* 💥 `TTLCache.get_or_set` folds concurrent misses in the process by default, like `@cached`. Pass `lock="cluster"` to fold them through the lock backend. ([#883](https://github.com/grelinfo/grelmicro/issues/883))
* 💥 `lock="host"` or `lock="cluster"` with no lock backend raises `OutOfContextError` instead of folding in the process. With `@cached(ttl=...)` it raises `SettingsValidationError`. ([#883](https://github.com/grelinfo/grelmicro/issues/883))
* 💥 `metrics_router` moved from `grelmicro.metrics` to `grelmicro.integrations.fastapi`, next to `health_router`. ([#979](https://github.com/grelinfo/grelmicro/pull/979))
* 💥 `@cached` and `@limiter` take their key template as `key_template=`, like `key_template="user:{user_id}"`. A string passed to `key=` raises `TypeError`. ([#998](https://github.com/grelinfo/grelmicro/issues/998))
* 💥 `@cached(key_maker=...)` and `@limiter(key_maker=...)` are renamed `key=`. The function still receives `(func, args, kwargs)`. ([#998](https://github.com/grelinfo/grelmicro/issues/998))
* 💥 `IdempotentRequests(key_maker=...)` and `IdempotencyMiddleware(key_maker=...)` are renamed `key=`. ([#998](https://github.com/grelinfo/grelmicro/issues/998))
* 💥 `IdempotencyKeyMakerError` is renamed `IdempotencyKeyFunctionError`. ([#998](https://github.com/grelinfo/grelmicro/issues/998))
* 💥 On FastAPI, FastAPI itself records the request spans and metrics. They follow the OpenTelemetry semantic conventions 1.44 instead of 1.11. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 💥 On FastAPI, `http.server.duration` in milliseconds becomes `http.server.request.duration` in seconds. The request and response body size metrics are gone. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 💥 On FastAPI, a request span has `fastapi.dependencies`, `fastapi.endpoint` and `fastapi.serialization` children instead of `send` and `receive`. A WebSocket span is named like `WS /ws/{room}`. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 💥 On FastAPI, `OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_*` and `OTEL_SEMCONV_STABILITY_OPT_IN` no longer apply to requests. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 💥 With `Trace` or `Metrics` registered, FastAPI no longer exports anything itself. Its log records are not exported. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 💥 FastAPI 0.142.1, OpenTelemetry API 1.45, the OpenTelemetry SDK and exporters 1.44, and the instrumentations 0.65b0 are the new floors. `opentelemetry-instrumentation-fastapi` leaves the `instrumentation` extra. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 💥 grelmicro and `grelmicro-core` require Python 3.14. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 💥 On every framework, an access log added by hand, without `micro.install(app)`, names no route. ([#1021](https://github.com/grelinfo/grelmicro/issues/1021), [#1022](https://github.com/grelinfo/grelmicro/issues/1022))
* 💥 A request answered before routing, such as a cached response, an idempotent replay or a CORS preflight, records a request span with no route on every framework, also under a mount. Its access record names the route it would reach. ([#1023](https://github.com/grelinfo/grelmicro/issues/1023), [#1022](https://github.com/grelinfo/grelmicro/issues/1022))
* 💥 On FastAPI, the access record names the route FastAPI's own request span names, for a slash redirect, a frontend route, a mounted app, a `Host` route and a prefix a proxy stripped too. ([#1022](https://github.com/grelinfo/grelmicro/issues/1022))
* 💥 Starlette 1.7 is the new floor. On a plain Starlette app, `http.route` carries the route template in the access log and security events. ([#956](https://github.com/grelinfo/grelmicro/pull/956))
* 💥 Raise the dependency floors: Pydantic 2.12.4, pydantic-settings 2.12.0, FastDepends 3.0.5, lightkube 1.0, redis 6.0, asyncpg 0.31, orjson 3.11.1, uvloop 0.23.0 and PyYAML 6.0.3. `grelmicro[jwt]` needs `grelmicro-core` 0.1.3. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 💥 A sliding window counts time in whole microseconds, on every backend, so each decision is exact. Its stored state moves to new keys (`gcra_us:`) and new Postgres functions, so limits start empty after the upgrade. A slot is its window divided by the limit, truncated to the microsecond, and a window that gives each request less than a microsecond is refused. ([#957](https://github.com/grelinfo/grelmicro/pull/957))
* 💥 A sliding window `window` takes whole seconds or a `timedelta`, up to 100 years. A float is refused. Write `window=timedelta(milliseconds=500)` for a window under a second. It reads back as a `timedelta`, and dumps to JSON as ISO 8601 in days and smaller units (`"PT1M"` not `60`, `"P400D"`). From text it reads `"60"` or an ISO 8601 duration such as `"PT0.5S"`, never years or months. ([#957](https://github.com/grelinfo/grelmicro/pull/957), [#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `Lock`, `ReadWriteLock`, `LeaderElection` and `TaskLock` take their leases as whole seconds or a `timedelta`. A float is refused. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 The coordination backend protocols take each lease as a `timedelta`, and `LeaderRecord.lease_duration` is a `timedelta`. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 Redis leader election stores its record in whole microseconds under new `le_us:` keys, so a leader on the previous version is not seen. Upgrade every worker at once. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `TTLCache`, `Cache.ttl` and `@cached` take `ttl` and `stale_ttl` as whole seconds or a `timedelta`, up to 100 years. A float is refused. `TTLCacheConfig.ttl` reads back as a `timedelta`. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 The cache backend protocol takes each TTL as a `timedelta`. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `Idempotency`, `IdempotentRequests`, `CachedResponses`, its `include` lifetimes and `CachedResponse` take `ttl` as whole seconds or a `timedelta`, up to 100 years. A float is refused. Each config reads it back as a `timedelta`. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `every(seconds=...)` is renamed `every(interval=...)`. It takes whole seconds or a `timedelta`, up to 100 years. A float is refused. Write `interval=timedelta(milliseconds=500)` for an interval under a second. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 Cron `misfire_grace_seconds` is renamed `misfire_grace`. It takes whole seconds or a `timedelta`, up to 100 years. A float is refused. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `CircuitBreaker.consecutive_count` and `ConsecutiveCountConfig` take `reset_timeout` as whole seconds or a `timedelta`, up to 100 years. A float is refused. `ConsecutiveCountConfig.reset_timeout` reads back as a `timedelta`. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `CircuitBreakerStrategy.transition` takes `cool_down` as a `timedelta`. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `ClientBans` takes `window` and `duration` as whole seconds or a `timedelta`, up to 100 years. A float is refused. `ClientBansConfig` reads both back as a `timedelta`. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `JWTVerifier` takes `ttl` and `cache_ttl` as whole seconds or a `timedelta`, up to 100 years. A float is refused. `cache_ttl=0` still turns the cache off. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `Outbox` takes `lease_duration` and `purge(older_than=...)` as whole seconds or a `timedelta`, up to 100 years. A float is refused. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `keep_delivered` takes a duration, `0` to delete on delivery or `None` to keep forever. A bool is refused. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 The outbox backend protocol takes `claim(lease=...)` as a `timedelta`, and `purge(before_seconds=...)` becomes `purge(older_than=...)`, a `timedelta`. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `DuplicateFilter` takes `ttl` as whole seconds or a `timedelta`, up to 100 years. A float is refused. `DuplicateFilterConfig` reads it back as a `timedelta`, and `none` from text means no time limit. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `HealthChecks` takes `cache_ttl` as whole seconds or a `timedelta`, up to 100 years. A float is refused. `cache_ttl=0` still turns the cache off. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 💥 `CircuitBreaker.consecutive_count` and `ConsecutiveCountConfig` take `when=` instead of `ignore_exceptions=`. It names the errors that count as failures, every `Exception` by default, and any other outcome counts as a success. ([#996](https://github.com/grelinfo/grelmicro/issues/996))
* 💥 `Shield`, its presets and its profile configs take `when=` instead of `timeout_errors=`, and it is required. `TimeoutError` always counts as transient. ([#996](https://github.com/grelinfo/grelmicro/issues/996))
* 💥 The bare `@shield` is removed. Write `@shield.api(when=...)`. ([#996](https://github.com/grelinfo/grelmicro/issues/996))
* 💥 `GREL_CIRCUITBREAKER_{NAME}_IGNORE_EXCEPTIONS` and `GREL_SHIELD_{NAME}_TIMEOUT_ERRORS` become `GREL_CIRCUITBREAKER_{NAME}_WHEN` and `GREL_SHIELD_{NAME}_WHEN`. ([#996](https://github.com/grelinfo/grelmicro/issues/996))
* 💥 `TaskLock.refresh()` is renamed `TaskLock.extend()`, like `Lock` and `ReadWriteLock`. ([#997](https://github.com/grelinfo/grelmicro/issues/997))
* 💥 A backend failure while extending a lease raises the new `LockExtendError` on `Lock`, `ReadWriteLock` and `TaskLock`. ([#997](https://github.com/grelinfo/grelmicro/issues/997))
* 💥 `LockNotOwnedError` is a `CoordinationError`, no longer a `LockReleaseError` or a `LockBackendError`. Catch it by name where `except LockReleaseError` caught a lost lease. ([#997](https://github.com/grelinfo/grelmicro/issues/997))
* 💥 The `grelmicro.lock.renewals` metric is renamed `grelmicro.lock.extensions`, with the unit `{extension}`. ([#997](https://github.com/grelinfo/grelmicro/issues/997))
* 💥 `GREL_SHIELD_{NAME}_PROFILE` and `GREL_SHIELD_PROFILE` are no longer read. A Shield refuses to build while either is set, and a live reload refuses a mounted `PROFILE` key. Choose the preset in code with `Shield.internal`, `Shield.api` or `Shield.slow`. ([#1002](https://github.com/grelinfo/grelmicro/issues/1002))
* 💥 `TaskLock()` has no name by default, instead of `"default"`. As the `gate` of a task it takes the task name. Used on its own it raises `SettingsValidationError` when entered, so two unnamed locks never share one. A `TaskLock("default")` gate keeps that name. ([#1001](https://github.com/grelinfo/grelmicro/issues/1001))
* 💥 A task `name=` that a gate locks under cannot start with `task-`, which is reserved for the lock names of tasks named after their function. ([#1001](https://github.com/grelinfo/grelmicro/issues/1001))
* 💥 `TaskLock` and `LeaderElection` refuse a name that is not a valid lock name, like `Lock`. A task whose automatic name is not one, such as `__main__:job` in a script run directly, locks under `task-__main__:job`. That is also its gate log label and its `grelmicro.lock.name` metric label, so update dashboards that filter on the old one, and upgrade every worker running such a task at once. ([#1001](https://github.com/grelinfo/grelmicro/issues/1001))
* 💥 Every provider method that builds a backend ends in `_backend`: `lock_backend()`, `readwritelock_backend()`, `leaderelection_backend()`, `schedule_backend()`, `cache_backend()`, `outbox_backend()`, `ratelimiter_backend()` and `circuitbreaker_backend()`. ([#1000](https://github.com/grelinfo/grelmicro/issues/1000))
* 💥 `Coordination` spells read-write lock and leader election in full: the `readwritelock=` and `leaderelection=` keywords, and the `readwritelock_backend` and `leaderelection_backend` properties. ([#1000](https://github.com/grelinfo/grelmicro/issues/1000))
* 💥 A custom `Provider` that defines `lock()`, `cache()` or another pattern name without the matching `_backend()` factory fails at class definition, naming the rename. ([#1000](https://github.com/grelinfo/grelmicro/issues/1000))
* 💥 Leader election adapters register under the `grelmicro.coordination.leaderelection.adapters` entry-point group. ([#1000](https://github.com/grelinfo/grelmicro/issues/1000))
* 💥 `every` and `cron` take one `gate=` saying which workers run a task: `None`, `"claim"` for one worker per interval or fire, or a `LeaderElection`. `every` also takes a tuned `TaskLock`. `lock=` and `leader=` are gone. ([#879](https://github.com/grelinfo/grelmicro/issues/879))
* 💥 `cron` runs on every worker by default, as `every` does. Pass `gate="claim"` to keep running each fire once across the fleet. ([#879](https://github.com/grelinfo/grelmicro/issues/879))
* 💥 A gated task with no schedule or lock backend reports a coordination error and runs nothing, instead of running on every worker. ([#879](https://github.com/grelinfo/grelmicro/issues/879))
* 💥 A `TaskLock` gate whose `min_hold_duration` is shorter than the interval is refused, at construction and on `reconfigure`, and so is one already gating another task. A leader election passed as `sync=` is refused too. ([#879](https://github.com/grelinfo/grelmicro/issues/879))
* 💥 `sub` is always required, as `exp` is, so a token with no subject, a `null` one or one that is not a string is rejected with `missing-claim` and every verified caller has a subject to be keyed by. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* 💥 A token declaring a `typ` other than `JWT`, `JOSE` or `at+jwt` is rejected with `type`, so a DPoP proof or a logout token signed by the same keys no longer passes as an access token. `token_type="at+jwt"` requires the RFC 9068 type. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 A token carrying a `cnf` claim is rejected with `binding`, because nothing checks the proof of possession it depends on. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 The `subject` rejection reason is gone. No policy ever set a subject, so nothing produced it. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `JWTKey.pem()`, `JWTKey.secret()` and `JWTKey.jwk()` build a key, and `JWTKey.from_jwk()` is gone. A secret goes with an `HS*` algorithm and nothing else, so a PEM can no longer be read as an HMAC secret, and a secret shorter than its hash output is refused, as RFC 7518 requires. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `JWTVerifier.keys()` builds a verifier from keys you hold, and `JWTVerifier.from_config()` builds one from a config that is already whole. `JWTVerifier(config)` is gone, and `JWTConfig` is now `JWTKeysConfig`. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `audience` is required. Name the audience your tokens carry, or pass `audience=None` to answer to none, which refuses any token that names one. An empty list is refused, because it says neither. `audience` and `issuer` also take a single string. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `JWKSVerifier` is gone. `JWTVerifier.jwks(url, audience=...)` builds the same verifier, and `JWTVerifier.from_config()` takes a `JWKSConfig` too. A verifier built from keys you hold answers `ready`, `stale` and `refresh` as well, so code written against one takes the other. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `JWKSUnavailableError` is now `SigningKeysUnavailableError`, and verifying before any key set has loaded raises it instead of `OutOfContextError`. `JWKSFetcher` is now `Fetcher`, and `unverified_header` answers before any key set loads. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `bans=` and `client=` are gone from `JWTVerifier`. Ban callers with a `ClientBans` beside the verifier: check `banned()` before verifying, and `record()` a rejection after. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `ClientBans(failures=..., window=..., duration=...)` takes its settings as keywords, and `ClientBans.from_config()` takes a `ClientBansConfig`. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `ClientBannedError` is an `AdmissionError` carrying `retry_after`, and `ClientBans.banned_for()` says how long a ban has left. `ErrorResponses` answers it with `429`, the `client-banned` type and a `Retry-After` header. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `malformed` no longer counts toward a ban. It is refused before any signature is checked, and a legitimate client presenting an opaque token lands there. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `unverified_header(token)` is a function, and the verifier method is gone. It reads no key, so it never needed a verifier. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `JWTClaims.raw` is now `JWTClaims.claims`, the name `Principal` reads the claim set by. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 `JWTClaims.claims` is read-only all the way down: a nested object is a read-only mapping and an array is a tuple, and `JWTClaims.audience` is a tuple when a token names several audiences. A cached claim set is shared by every request presenting the token, so a handler can no longer change what a later one is authorized as. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 💥 A `Lock`, `TaskLock`, `ReadWriteLock`, `LeaderElection` or gated `@cron` holding a backend of its own is checked against the backend scope too. The next app to open reports it, and `check_backends()` does as well. Register its backend as `Coordination(lock=backend, requires="process")` to declare a per-process lock. ([#880](https://github.com/grelinfo/grelmicro/issues/880))
* 💥 `IdempotentRequests` and `Idempotency` require scope `cluster` and are checked against the `Cache` they store through, so a memory `Cache` refuses to start in `production`. Pass `requires="process"` to declare a single-process deployment. ([#880](https://github.com/grelinfo/grelmicro/issues/880))
* 💥 `Cache`, `Coordination`, `Outbox`, `RateLimiterComponent` and `CircuitBreakerComponent` refuse a first argument that is neither a Provider nor one of their backends, and name the component a backend of another kind belongs to. ([#880](https://github.com/grelinfo/grelmicro/issues/880))

### Added
* ✨ `grelmicro check` and `micro.describe(app)` warn `routes-not-declared` when a component acting per endpoint is registered and the app's integration serves HTTP without `route_declarations`. ([#1053](https://github.com/grelinfo/grelmicro/issues/1053))
* ✨ With `AuthenticatedRequests`, `micro.install(app)` raises `MiddlewarePlacementError` for an integration without `install_middleware`, and warns `RoutesNotDeclaredWarning` for one without `install_route_gate`, where every route outside `exclude=` answers `401` to a request without a credential. ([#1054](https://github.com/grelinfo/grelmicro/issues/1054))
* ✨ `CachedResponse(shared=True)` serves one stored response to every caller a route requiring a caller admits, a credential included. With `AuthenticatedRequests`, a route requiring a caller needs it to be cached. ([#918](https://github.com/grelinfo/grelmicro/issues/918))
* ✨ Install refuses `shared=True` on an `Anonymous()` route, on a router, an include or the app, and on a handler taking the caller as a parameter. A stored response is keyed by what its route requires. ([#918](https://github.com/grelinfo/grelmicro/issues/918))
* ✨ A Litestar app publishes the same `429`, `Idempotency-Key` and precondition headers in its OpenAPI schema as the same FastAPI app. ([#1020](https://github.com/grelinfo/grelmicro/issues/1020))
* ✨ `RouteDeclaration.precondition_required` says a route answers `428` to a request carrying neither `If-Match` nor `If-None-Match`. FastAPI sets it from `ConditionalRequired`. ([#1020](https://github.com/grelinfo/grelmicro/issues/1020))
* ✨ A registered `HealthChecks` that no `health_router()`, `health_asgi()` or `OpsServer` serves warns `HealthNotServedWarning` once the app opens, and `describe()` reports it. Quiet in `development` and `test`. ([#1033](https://github.com/grelinfo/grelmicro/issues/1033))
* ✨ `async with lock.hold(timeout=5) as held:` waits at most `timeout` seconds for the lock, then holds it for the body. `ReadWriteLock.read`, `ReadWriteLock.write` and every `from_thread` adapter have it too. ([#1032](https://github.com/grelinfo/grelmicro/issues/1032))
* ✨ `JWTVerifier.from_config` takes `name=` like `keys`, `jwks` and `discover`, and `JWTVerifier.name` returns it. ([#999](https://github.com/grelinfo/grelmicro/issues/999))
* ✨ `Trace.from_config` takes `instrument=`, and `Shield.from_config` takes `time_source=` and `random_source=`, like their constructors. ([#999](https://github.com/grelinfo/grelmicro/issues/999))
* ✨ `HealthChecks(liveness=Liveness(...))` catches a stuck worker in every deployment. A loop watchdog and critical checks marked `liveness=True` make it exit, so whatever runs it starts another. `HealthChecks.is_alive` says whether the last round passed. ([#983](https://github.com/grelinfo/grelmicro/issues/983))
* ✨ `FakeVerifier` and `fake_claims` in `grelmicro.testing` stand in for a `JWTVerifier` in a test: each token is a name for the claims it carries. ([#981](https://github.com/grelinfo/grelmicro/pull/981))
* ✨ Starlette and Litestar requests get the request span and the HTTP server metrics FastAPI records, exported by `Trace` and `Metrics`. ([#964](https://github.com/grelinfo/grelmicro/issues/964))
* ✨ `Trace(instrument=...)` takes `"starlette"` and `"litestar"`, and `OTEL_PYTHON_STARLETTE_EXCLUDED_URLS` and `OTEL_PYTHON_LITESTAR_EXCLUDED_URLS` leave URLs out. ([#964](https://github.com/grelinfo/grelmicro/issues/964))
* ✨ A FastAPI app mounted under a Starlette app is one request span, named by its full route. ([#964](https://github.com/grelinfo/grelmicro/issues/964))
* ✨ `Metrics` exports `http.server.request.duration` and `http.server.active_requests` for every FastAPI request, with or without `Trace`. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* ✨ `OTEL_SEMCONV_EXCEPTION_SIGNAL_OPT_IN=logs` keeps an unhandled exception off the FastAPI request span. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* ✨ `RateLimitedRequests(flood=...)` limits every request before routing, a URL no route answers included, with a budget of its own. A request a route refuses spends no route limit. ([#943](https://github.com/grelinfo/grelmicro/issues/943))
* ✨ The FastAPI integration ships `install_route_gate(app, gate)` and `route_declarations(app)`. ([#915](https://github.com/grelinfo/grelmicro/issues/915))
* ✨ On FastAPI, a route is gated under each include with what that include adds, and so are frontend routes, websocket routes and the routes an include copies. ([#915](https://github.com/grelinfo/grelmicro/issues/915))
* ✨ On FastAPI, a route added after install, to the app or to a router it includes, is gated as it lands. ([#915](https://github.com/grelinfo/grelmicro/issues/915))
* ✨ A FastAPI app mounted under a Starlette app is gated route by route, and its `Anonymous()` routes serve a caller with no credential. ([#915](https://github.com/grelinfo/grelmicro/issues/915))
* ✨ A mounted app's own middleware runs for a request without a credential when the app holds an `Anonymous()` route, and its CORS middleware answers a preflight. ([#915](https://github.com/grelinfo/grelmicro/issues/915))
* ✨ With `AuthenticatedRequests`, a URL or a method no route answers gets the `401` of a protected route, and the rate limit, the response cache, idempotency and conditional requests run once the route admitted the request. ([#915](https://github.com/grelinfo/grelmicro/issues/915), [#916](https://github.com/grelinfo/grelmicro/issues/916))
* ✨ The Litestar integration ships `install_route_gate(app, gate)` and `route_declarations(app)`. ([#916](https://github.com/grelinfo/grelmicro/issues/916))
* ✨ On Litestar, each handler is gated per method. ([#916](https://github.com/grelinfo/grelmicro/issues/916))
* ✨ On Litestar, a handler registered after install is gated as it lands. ([#916](https://github.com/grelinfo/grelmicro/issues/916))
* ✨ On Litestar, authentication passed to `Litestar(middleware=[...])` checks each handler's declaration and runs the rate limit, the cache and idempotency once it admitted the request. ([#916](https://github.com/grelinfo/grelmicro/issues/916))
* ✨ `gate(..., name=...)` names a refusal from the request. ([#916](https://github.com/grelinfo/grelmicro/issues/916))
* ✨ Gating an app a gate already returned counts its declarations again and returns it unchanged. ([#916](https://github.com/grelinfo/grelmicro/issues/916))
* ✨ `Gate` in `grelmicro.http` types the gate an integration's `install_route_gate(app, gate)` receives. `gate(app, *declarations, name=None, door=False)` returns the app the router dispatches to, and picks the declaration by the request's method. ([#916](https://github.com/grelinfo/grelmicro/issues/916))
* ✨ `RouteDeclaration` says what a route requires, and an integration declares its routes with `install_route_gate(app, gate)` and `route_declarations(app)`, which `micro.install(app)` feature-detects. A listed route without a gate stops the app from starting. The Starlette integration ships both. ([#914](https://github.com/grelinfo/grelmicro/issues/914))
* ✨ On Starlette, a route added through the app or any of its routers is gated as it lands, and a route list, a mount's app or a router's default assigned later is gated before it serves. ([#914](https://github.com/grelinfo/grelmicro/issues/914))
* ✨ `micro.fake()` works on an app that `install` opens: enter it before the test client starts. The Providers only faked components used stay closed, so the suite connects to nothing and `/readyz` does not probe them, and `fake(keep=[provider])` opens one for real. ([#881](https://github.com/grelinfo/grelmicro/issues/881))
* ✨ `Coordination(MemoryLockAdapter())` puts a backend in the slot it serves, as `Coordination(lock=...)` does. ([#880](https://github.com/grelinfo/grelmicro/issues/880))
* ✨ A task gated on a `LeaderElection` that has not run for a lease duration warns once with `LeaderNotRunningWarning` and a log record, naming the task, the election and `tasks.add_task(election)`. Such an election never becomes leader, so every fire of the task was skipped with nothing logged. ([#878](https://github.com/grelinfo/grelmicro/pull/878))
* ✨ `OAuthClient` gets the tokens a service calls other APIs with: `ClientCredentials` for the service itself and `TokenExchange` for the user it is serving, cached, refreshed before they expire, and sent through `auth()` with `httpx`. The service authenticates with a secret, a private key signed in the compiled core, or a workload identity token read from a file. `OAuthClientConfig`, `ClientCredentialsConfig` and `TokenExchangeConfig` hold the settings, `ClientAuth` the client authentication, `AccessToken` the token, and `ClientRejectedError` and `TokenUnavailableError` the failures. ([#859](https://github.com/grelinfo/grelmicro/issues/859))
* ✨ `CurrentToken` hands a FastAPI handler the `VerifiedToken` that verified, and `current_token(request)` does the same on Starlette and Litestar, so a call made for the user exchanges the token that was checked. ([#859](https://github.com/grelinfo/grelmicro/issues/859))
* ✨ Authentication writes a security event for every refusal and every ban on `grelmicro.security.events`, and `grelmicro.authentication.attempts`, `grelmicro.authorization.refusals`, `grelmicro.client_bans.started` and `grelmicro.client_bans.active` count them. `AuthenticatedRequests(enduser=True)` names the caller on the server span. ([#873](https://github.com/grelinfo/grelmicro/pull/873))
* ✨ `AccessLog(enduser=True)` writes who called as `enduser.id`, the subject of an authenticated caller, so one record says who asked for what and what they got. Off by default, because a subject can be personal data. ([#872](https://github.com/grelinfo/grelmicro/pull/872))
* ✨ `AuthenticatedRequests(resource=...)` publishes the service's protected resource metadata (RFC 9728) and adds `resource_metadata` to every bearer challenge, so a client that discovers authorization at runtime, such as an MCP client, finds the authorization server from the service's URL alone. ([#857](https://github.com/grelinfo/grelmicro/issues/857))
* ✨ `AuthenticatedRequests(check=...)` checks every verified caller before the app sees it, cached tokens and websocket handshakes included. Return `None` to refuse a revoked token with `401` and the new `revoked` reason, or return your own user object for every route to read. ([#858](https://github.com/grelinfo/grelmicro/issues/858))
* ✨ `micro.install(app)` refuses a route requiring a scope that is not an OAuth scope token, and a route in `exclude` that requires scopes. A route in `exclude` that requires a caller and no scope installs and answers `401`. A route declaring `Anonymous()` that requires a caller fails with `TypeError` when it is added. ([#839](https://github.com/grelinfo/grelmicro/issues/839), [#917](https://github.com/grelinfo/grelmicro/issues/917))
* ✨ Starlette endpoints require scopes with `@Authenticated(scopes=[...])`, on a function, an `HTTPEndpoint` method or a websocket, answering `401` or `403` with the challenge. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* ✨ `grelmicro check`, `micro.describe(app)` and the OpenAPI schema read each route's authentication from its declaration: `authenticated` with its scopes in alphabetical order, or `anonymous`. A route it authenticates claims no cached or replayed response, and an `Anonymous()` route stays cacheable and replayable. ([#839](https://github.com/grelinfo/grelmicro/issues/839), [#917](https://github.com/grelinfo/grelmicro/issues/917))
* ✨ Litestar handlers declare how they are authenticated: `opt=Anonymous()` makes the credential optional on one, and `guards=[Authenticated(scopes=[...])]` answers `401` or `403` with the challenge. `Anonymous()` is Litestar's own `exclude_from_auth` key, so a handler written for Litestar's authentication middleware is public too. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* ✨ `AuthenticatedRequests` describes itself in the FastAPI and Litestar OpenAPI schema: its security scheme, the scopes each route declares, and the `401`, `403` and `429` it answers. `openapi=False` leaves the schema alone. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* ✨ FastAPI routes declare how they are authenticated: `CurrentPrincipal` and `Claims` hand a handler the verified caller, `Authenticated(scopes=[...])`, built on `fastapi.Security`, answers `403` for a missing scope, and `Anonymous()` makes the credential optional on a route, verifying a token that is sent, with `OptionalPrincipal` handing the handler the caller or `None`. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* ✨ `AuthenticatedRequests(verifier, exclude=...)` authenticates every request and websocket handshake with a bearer token, and puts the verified caller in `request.user` and `request.auth`. `AuthenticatedRequestsConfig` holds its settings, and `AuthenticatedRequestsMiddleware` is the same for a hand-built stack. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* ✨ An `exclude=` prefix that ends inside a path segment, such as `/public*`, is refused. Write `/public/*` or the exact path `/public`. ([#922](https://github.com/grelinfo/grelmicro/issues/922))
* ✨ `ErrorResponses` renders authentication refusals with their RFC 6750 `WWW-Authenticate` challenges: `AuthenticationRequiredError` and `TokenRejectedError` answer `401`, `AmbiguousCredentialsError` `400` and `InsufficientScopeError` `403`. `SigningKeysUnavailableError` answers `503`. The `401` names no scope, and the `403` names the missing ones in alphabetical order. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* ✨ `JWTVerifier.discover(issuer, audience=...)` finds the JWKS URL in the issuer's RFC 8414 authorization server metadata or OpenID Connect discovery document, so one URL configures a verifier. The document must name the issuer exactly and an `https` key set, and it is read again once per `ttl`. While the metadata cannot be fetched, the key set it last named is still refreshed. `DiscoveryConfig` is the config it builds. ([#849](https://github.com/grelinfo/grelmicro/issues/849))
* ✨ `Principal` is the caller a handler reads, whatever proved who it is, and `JWTClaims` satisfies it. A verified token also answers `is_authenticated`, `identity` and `display_name`, which Starlette reads off `request.user`. A caller is authenticated only when its `is_authenticated` is `True`. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* ✨ `scopes` is read from `scope`, then `scp`, as a space-separated string or an array of strings, so Microsoft Entra ID and Okta tokens both grant their scopes. `scope_claims` names other claims. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* ✨ `JWTVerifier` and `ClientBans` read their settings from the environment and from `ExternalConfig`, under `GREL_JWTVERIFIER_` and `GREL_CLIENTBANS_`. `name=` addresses a second one. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* ✨ `JWTVerifier` is an async context manager. `async with verifier:` loads the keys before the first request and refreshes them in the background every `retry_interval`. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* ✨ `TokenRejectedError.reason` is a `TokenRejectedReason`, one member per way a token fails. Each member compares equal to the string it names, so `error.reason == "expired"` keeps working, and a tag the module does not know reads as `INVALID`. `TokenRejectedError.subject` names the `sub` of a token whose signature verified. ([#850](https://github.com/grelinfo/grelmicro/issues/850))

### Fixed
* 🐛 `python -m grelmicro check` exits `2` and names the error when the app module raises while it imports, instead of printing a traceback and exiting `1`. ([#1068](https://github.com/grelinfo/grelmicro/pull/1068))
* 🐛 A route under a mount of a router's bound `app` no longer reads as cached by an `include=` pattern in `grelmicro check`, which never caches it. ([#1053](https://github.com/grelinfo/grelmicro/issues/1053))
* 🐛 A FastAPI route declaring `CachedResponse()` under `app.mount("/b", router.app)` is cached. ([#1053](https://github.com/grelinfo/grelmicro/issues/1053))
* 🐛 A path under a mounted app, such as `/static/a.css` no longer warns in `grelmicro check`. ([#1053](https://github.com/grelinfo/grelmicro/issues/1053))
* 🐛 A pattern naming a read that runs checks of its own, a FastAPI security scheme included, leaves it uncached instead of failing install. ([#918](https://github.com/grelinfo/grelmicro/issues/918))
* 🐛 `app.dependency_overrides` no longer changes what is cached. ([#918](https://github.com/grelinfo/grelmicro/issues/918))
* 🐛 A `POST` route injecting `ConditionalRequired`, or named in `require_precondition`, marks `If-Match` required in the OpenAPI schema with its `412` and `428`. ([#1020](https://github.com/grelinfo/grelmicro/issues/1020))
* 🐛 A `Lock`, `ReadWriteLock` or `TaskLock` release finishes on the backend when its task is cancelled, so a client disconnect or a shutdown no longer leaves the lease held until it expires. A release the backend never answers gives up after `lease_duration`, and so does a `TaskLock` extend. ([#883](https://github.com/grelinfo/grelmicro/issues/883))
* 🐛 A `ReadWriteLock` writer cancelled while it waits withdraws its intent, even when cancelled again, so readers no longer wait for the intent to expire. ([#883](https://github.com/grelinfo/grelmicro/issues/883))
* 🐛 The `grelmicro.lock.holders` gauge drops when a task is cancelled while it releases its lock. ([#883](https://github.com/grelinfo/grelmicro/issues/883))
* 🐛 `RateLimitedRequests` built with no limiter, or with neither `trusted=` nor `key=`, raises an error that names it and says how to fix the call. ([#883](https://github.com/grelinfo/grelmicro/issues/883))
* 🐛 A cache miss or a `CachedResponses` request folding through a lock backend that fails still runs and logs the failure, and one that outlived its lock returns what it stored instead of raising `LockNotOwnedError`. ([#883](https://github.com/grelinfo/grelmicro/issues/883))
* 🐛 `IdempotentRequests(env_load=...)` decides whether its TTL is read from `GREL_IDEMPOTENCY_HTTP_TTL`, and `IdempotentRequests.from_config` reads no variable for it. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 🐛 A Postgres lock is held for every worker whatever its session time zone, so a worker in another zone no longer takes a held lock. Setup converts the lock table once. Run every worker in the same session time zone while upgrading, since a live lease written in another zone shifts by the difference. ([#992](https://github.com/grelinfo/grelmicro/pull/992))
* 🐛 A lease is never shorter than asked. Redis rounds a lock lease up to the millisecond and keeps a leader lease to the microsecond. SQLite holds a lease to the millisecond, not up to two seconds longer. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 🐛 An open circuit never probes before its reset timeout ends. Redis, Postgres and SQLite compare it in whole microseconds, and Redis keeps a circuit opened with a longer `cool_down` for all of it. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 🐛 A cache entry is never kept shorter than its TTL. Redis rounds a TTL up to the millisecond, so a TTL under a millisecond is stored instead of failing the write. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 🐛 A ban is never shorter than its `duration`, and a cached token and a key set are never kept past their setting. Each is timed in whole nanoseconds, not float seconds. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 🐛 `JWTVerifier` refuses a `timeout` or `retry_interval` that is not a finite number when they are built. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 🐛 `DuplicateFilter` lets a repeated record through once its key has been silent for `ttl`, timed in whole nanoseconds. A key silent for exactly `ttl` was still dropped until the next sweep. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 🐛 `HealthChecks` refuses a `timeout` that is not a finite number of seconds above zero, or is a bool, as its default and on each check. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 🐛 `Liveness` refuses an `interval`, `stall_timeout` or `shutdown_timeout` that is not a finite number above zero. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 🐛 `add_context` in a request or message handler adds its fields to the handler's log records. It did nothing unless the handler opened a span. ([#973](https://github.com/grelinfo/grelmicro/issues/973))
* 🐛 On a Litestar app without middleware of its own, a raised `HTTPException`, or an exception the app maps to a response with a handler, is stored and replayed by idempotency, and carries the `RateLimit` fields. ([#945](https://github.com/grelinfo/grelmicro/issues/945))
* 🐛 A request under a Starlette mount records the mount template in `http.route` in the access log and security events, not the values in its path. ([#969](https://github.com/grelinfo/grelmicro/issues/969))
* 🐛 A request to an app mounted under FastAPI, to an ASGI app mounted in Litestar, to an app wrapped in middleware under a mount, or to an app mounted in an installed Litestar app records the mount template in `http.route` in the access log and security events, as the request spans do. ([#969](https://github.com/grelinfo/grelmicro/issues/969))
* 🐛 On Starlette and Litestar, the access log and security events name the route the request span names, a prefix a proxy stripped included. A request through two installed apps writes one access record. ([#1021](https://github.com/grelinfo/grelmicro/issues/1021))
* 🐛 `Trace` leaves a framework's own OpenTelemetry instrumentor out of its library sweep only when `micro.install(app)` wired an app of that framework. ([#968](https://github.com/grelinfo/grelmicro/pull/968))
* 🐛 A FastAPI app with an OTLP endpoint in the environment no longer sets up a second exporter beside grelmicro's. `OTEL_EXPORTER_OTLP_PROTOCOL=grpc` and `OTEL_TRACES_EXPORTER=console` no longer fail its startup. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 🐛 The published floors install and work. pydantic-settings 2.5 failed at import, the Redis instrumentation crashed before 0.54b0, and Pydantic 2.12.0 to 2.12.3 read some environment variables in the wrong order and percent-encoded URL credentials. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* 🐛 A sliding window refuses a request that arrives before its slot. With 10 per second, an 11th request was admitted up to 50 ms early. ([#957](https://github.com/grelinfo/grelmicro/pull/957))
* 🐛 The `RateLimit` and `X-RateLimit-Reset` headers no longer state one second too many until the quota is back. A `20` second window could report `t=21`. ([#950](https://github.com/grelinfo/grelmicro/issues/950))
* 🐛 On FastAPI, `http.route` in the access log carries the prefixes of the routers a route is included by. ([#953](https://github.com/grelinfo/grelmicro/issues/953))
* 🐛 A Litestar app mounted under another Litestar app serves its routes with idempotency, the response cache, rate limiting and conditional requests installed, and records no `http.route` for a URL it has no route for. ([#947](https://github.com/grelinfo/grelmicro/issues/947))
* 🐛 On Litestar, idempotency stores nothing for a handler that raises an unhandled exception when the app declares middleware of its own, so the retry runs the handler again instead of replaying the `500`. ([#942](https://github.com/grelinfo/grelmicro/issues/942))
* 🐛 The `"default"` backend of a kind is the Component named `"default"`, or the only Component of that kind when none is, as [Backends](architecture/backends.md) documents. A pattern, `micro.get(kind)`, `micro.fake()` and the backend scope check all resolve it this way. ([#877](https://github.com/grelinfo/grelmicro/pull/877))
* 🐛 A `Cache` and a `Coordination` sharing one SQLite file start together. The cache created its tables while another component held a transaction open on the shared connection, which failed with `cannot commit transaction - SQL statements in progress`. The rate limiter and the circuit breaker created theirs the same way. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 🐛 Two processes opening the same SQLite file at the same time no longer fail with `database is locked`. The provider retries while the other process sets the file up, and every later write waits for its turn. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 🐛 Opening an app that is already open says so, and names `install(app)` and `micro.fake()`. ([#881](https://github.com/grelinfo/grelmicro/issues/881))
* 🐛 `install(app)` called twice on one app wires it once. ([#881](https://github.com/grelinfo/grelmicro/issues/881))
* 🐛 A claimed interval task whose `sync` lock refuses the body reports the fire as `missed`, as a cron task does, instead of `skipped`. The claim holds the interval, so no other worker runs it. ([#910](https://github.com/grelinfo/grelmicro/pull/910))
* 🐛 An interval task claimed with a `TaskLock` runs once per interval across the fleet. The claim used to free one second after the body ended, so replicas with offset timers each ran their own tick. ([#879](https://github.com/grelinfo/grelmicro/issues/879))
* 🐛 A `TaskLock` whose hold ran out on its own clock lets the same instance back in, even when the backend stores lease times in whole seconds (SQLite, Kubernetes). A claimed interval task on those backends no longer skips every other interval. ([#879](https://github.com/grelinfo/grelmicro/issues/879))
* 🐛 A gated interval task renews its claim while the body runs, so a long body never lets a peer run the same interval. The lease now only bounds how long a crashed worker keeps the claim. ([#879](https://github.com/grelinfo/grelmicro/issues/879))
* 🐛 The `TaskLock` passed as a gate is the one the task holds, so `reconfigure()` on it reaches the running task. ([#879](https://github.com/grelinfo/grelmicro/issues/879))
* 🐛 `NoActiveAppError` arrives with a message instead of none at all. It names `micro.install(app)` and the `async with micro:` block, and its docstring covers the request handler that reaches it as well as the call made outside any block. ([#889](https://github.com/grelinfo/grelmicro/pull/889))
* 🐛 A pattern that resolves no backend outside any app adds that `micro.install(app)` covers request and message handlers, and not a lifespan of your own, so a caller who did install the app learns why the call still missed. Inside an open app, the message names only registering the missing component. ([#889](https://github.com/grelinfo/grelmicro/pull/889))
* 🐛 `Idempotency` and `IdempotencyMiddleware` report a cache backend that is not open as it is, instead of telling a caller who passed `cache=` to pass `cache=`. ([#889](https://github.com/grelinfo/grelmicro/pull/889))
* 🐛 Errors that carried no action now name the fix: `ComponentNotRegisteredError`, `TaskAddOperationError`, the lock backend errors, the precondition and credential refusals, closing an app that is not open, and every `OutOfContextError` that names a method. ([#889](https://github.com/grelinfo/grelmicro/pull/889))
* 🐛 The `412` detail no longer tells every client its `If-Match` tag went stale. It covers a refused `If-None-Match` too, such as a create-only write on a resource that exists. ([#889](https://github.com/grelinfo/grelmicro/pull/889))
* 🐛 `JWTClaims.expires_at` and `issued_at` are whole seconds for a token whose `exp` or `iat` carries a fraction, rounded down, instead of a `float` their `int` type never announced. `claims` keeps the value as it arrived. ([#871](https://github.com/grelinfo/grelmicro/pull/871))
* 🐛 On Litestar, an `include` or `exclude` pattern matches the path its router serves, with a trailing slash or a doubled slash dropped, whether or not the app has a root path. `exclude=("/livez",)` covers `/livez/` too. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* 🐛 `CachedResponses` and `IdempotentRequests` serve an app that mounts routes naming a parameter the mount names too, such as `/members/{id}` under `/orgs/{id}`. They failed with `ValueError` where Starlette serves it. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* 🐛 On Litestar, grelmicro's middleware answers in the order it was registered, the first one outermost, as on Starlette and FastAPI. It was nesting in reverse. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* 🐛 A JWKS endpoint that cannot be reached, or times out, raises `SigningKeysUnavailableError` instead of a raw `httpx` error. `async with verifier:` then opens without keys as documented, and the background refresh keeps retrying instead of stopping for good. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 🐛 A JWKS entry that is not a key object, names its `kty` with anything but a string, or holds key material the core cannot read, is skipped and the document's other keys still load, so one bad key no longer stops `async with verifier:` or ends the background refresh. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 🐛 A missing `httpx` raises `DependencyNotFoundError` from `async with verifier:` instead of being retried forever, and an unexpected error in the background refresh is logged without ending it. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 🐛 `ClientBans.record()` no longer reports a ban that has already run out. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 🐛 A full `ClientBans` table evicts the least recently recorded client, as documented, instead of the one that failed first, and a client `forget()` cleared no longer takes up room or gets a later entry evicted. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 🐛 A failure from an address `ClientBans` already tracks no longer evicts another address, so a full table can no longer be made to drop someone else's ban. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 🐛 A Postgres lease keeps its exact length across a daylight saving change. ([#990](https://github.com/grelinfo/grelmicro/pull/990))

### Security
* 🔒 A token whose `jti` is not a string is rejected with `malformed`, one whose `iat` is not a number with `invalid`, and one whose `iat` is still to come with `not-yet-valid`, so a handler never reads a number as a subject. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* 🔒 `JWTKey` holds its key material as a secret, so a `repr`, a log line or a dumped configuration never shows it. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* 🔒 On Litestar, middleware added with `Litestar(middleware=[...])` matches `include` and `exclude` against the path the request was routed to. The root path is taken off once, and a mount is matched by its own path, so `exclude` can no longer match a path inside a mount. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* 🔒 A request's route path is read exactly as the framework's router reads it, a `root_path` ending in a slash or equal to the path included, so the response cache, idempotency and the other components never check a route other than the one that answers. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* 🔒 The response cache and idempotent replays read a URL ending in a newline as the route Starlette serves it with, so a gated read is never cached, and a gated write never replayed, through that spelling. ([#839](https://github.com/grelinfo/grelmicro/issues/839))

### Performance
* ⚡ One refresh fetches at a time. A caller arriving while one runs waits for it, so a burst of tokens naming a new key costs the provider one request, and a request refused with `unknown-key` can await `refresh()` and verify again. ([#850](https://github.com/grelinfo/grelmicro/issues/850))
* ⚡ Importing a grelmicro package no longer loads FastAPI or Starlette, and only `grelmicro.log` loads OpenTelemetry. ([#975](https://github.com/grelinfo/grelmicro/issues/975))
* ⚡ Redacting a URL with nothing to hide returns it without parsing it. A clean URL with a query string costs about 0.6 µs instead of 8 µs, and one with no query about 0.3 µs. ([#841](https://github.com/grelinfo/grelmicro/issues/841))

### Docs
* 📝 The deployment page says to run one worker per container, and how to catch a blocked worker when a container runs several. ([#984](https://github.com/grelinfo/grelmicro/pull/984))
* 📝 The health page says why `/livez` runs no check, and which failures it still catches. ([#982](https://github.com/grelinfo/grelmicro/pull/982))
* 📝 The bulkhead page says each `Bulkhead` object counts its own calls, in one process, not across replicas. ([#977](https://github.com/grelinfo/grelmicro/pull/977))
* 📝 The landing page starts with one pattern, a job that runs once across replicas, then adds the next one and states one guarantee per module. ([#884](https://github.com/grelinfo/grelmicro/issues/884))
* 📝 Coming from Spring Boot, Quarkus, Django, Laravel or Symfony: one page each maps the concepts, the false friends and what has no equivalent. ([#884](https://github.com/grelinfo/grelmicro/issues/884))
* 📝 The JWT guide shows how to sign a test token. The pages define their jargon where it first appears. ([#884](https://github.com/grelinfo/grelmicro/issues/884))
* 📝 The package summary and keywords describe what grelmicro covers. ([#902](https://github.com/grelinfo/grelmicro/issues/902))
* 📝 CONTRIBUTING shows how to title an issue. ([#891](https://github.com/grelinfo/grelmicro/issues/891))
* 📝 What each kind of flood meets, and why client bans are opt-in. ([#943](https://github.com/grelinfo/grelmicro/issues/943))
* 📝 The snippet files run and show something: a FastAPI app answers requests, a snippet that defines `main()` calls it, and the logging examples print what the page shows. A block that only runs inside an `async` function is labelled `fragment`. ([#888](https://github.com/grelinfo/grelmicro/pull/888))
* 📝 The testing guide shows one fixture for the app you ship, and app factories cover two apps or clients at once. ([#881](https://github.com/grelinfo/grelmicro/issues/881))
* 📝 The [Authentication](https://grelmicro.grel.info/http/authentication/) page covers `AuthenticatedRequests`, and Where a rule applies counts it among the HTTP components. ([#839](https://github.com/grelinfo/grelmicro/issues/839))
* 📝 JWT verification is documented where people look first. The README lists it under a Security module marked Rust powered, Installation lists the `jwt` extra and the platforms its wheels cover, and the security overview and the roadmap no longer call it future work. ([#738](https://github.com/grelinfo/grelmicro/issues/738))
* 📝 `llms.txt` is a curated index again, and the new `llms-full.txt` lists every page of the site. A test asserts that each page in the nav appears in one of them, so a new page cannot go missing. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 📝 The Bulkhead, Fallback and Timeout pages name `RateLimiter` in the composition order, matching Composing patterns and `Stack`. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 📝 Backends and adapters says which error a Pattern resolved outside the app raises, and teaches `micro.install(app)` instead of adding the middleware by hand. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 📝 Graceful shutdown says what a force-cancelled lock holder releases. A task cancelled in its body still releases, and a cancel that lands during the release leaves the lease to expire by TTL. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 📝 Declarative configuration says the resolution rule covers the programmatic and environmental paths, and that `from_config` skips the env layer. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 📝 Configuration internals describes live reconfiguration as shipped, not as future work. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 📝 The `@cached` page and docstring say the `ttl=` form takes async functions only, and that a sync function needs a `TTLCache`. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 📝 Testing says how to build a verifier for a test instead of pointing at a JWT section that does not show it. ([#752](https://github.com/grelinfo/grelmicro/issues/752))
* 📝 The README describes the Task Scheduler as it behaves: every worker runs a task unless `gate=` picks one. ([#752](https://github.com/grelinfo/grelmicro/issues/752))

### Internal
* ✅ The snippet tests exercise each FastAPI snippet's routes, run the snippets that need no service, and compare a page's output block with what the snippet prints. ([#888](https://github.com/grelinfo/grelmicro/pull/888))
* ♻️ One shared duration type takes whole seconds or a `timedelta`, and a test fails when a `*Config` gains a float or `timedelta` field that no list names. ([#959](https://github.com/grelinfo/grelmicro/issues/959))
* 👷 CI runs the tests on the oldest version of every dependency grelmicro allows. ([#952](https://github.com/grelinfo/grelmicro/issues/952))
* ✅ The test that imports the FastAPI integration without FastAPI restores the module afterwards, so later tests patch the module the app reads. ([#1074](https://github.com/grelinfo/grelmicro/pull/1074))
* 👷 One release ships `grelmicro` and `grelmicro-core`. When PyPI lacks the crate version, the release builds the core and publishes it first, so `grelmicro[jwt]` always resolves. A `jwt` pin that names another version, or a crate changed after its version was published, fails the pull request. ([#875](https://github.com/grelinfo/grelmicro/issues/875))

## 0.41.1 - 2026-09-12

### Added
* ✨ `JWTVerifier` verifies the bearer token a caller presents, against a fixed key set and claim policy. Signature, `exp`, `nbf`, `aud` and `iss` are checked in a compiled core, so a verification costs about 12 microseconds where a pure-Python library costs 46. Install it with `pip install "grelmicro[jwt]"`, which pulls the compiled `grelmicro-core` wheel. ([#840](https://github.com/grelinfo/grelmicro/issues/840))
* ✨ `JWTConfig.from_jwks()` builds a verifier from the JWKS an OIDC provider publishes, reading the `kid` and `alg` off each key and skipping the ones published for encryption. AWS Cognito and Microsoft Entra ID both work, including Entra keys that carry no `alg`. ([#840](https://github.com/grelinfo/grelmicro/issues/840))
* ✨ `JWKSVerifier` fetches the JWKS itself and follows the provider when it rotates. `refresh()` is a coroutine you schedule and `verify()` stays synchronous, so no request waits on the provider. A token naming a key the verifier does not hold is refused and marks the key set stale, and `retry_interval` stops invented `kid` values from making the service hammer its provider. The endpoint must be `https`, bodies are abandoned past `max_bytes`, redirects are not followed, and a failed refresh leaves the loaded keys in place. ([#840](https://github.com/grelinfo/grelmicro/issues/840))
* ✨ A verified token is cached until its own `exp` or `cache_ttl` passes, whichever comes first, so a client that resends one token is answered in about 320 nanoseconds instead of 12 microseconds. The cache keys on a SHA-256 digest computed in the core, so a process holds no live bearer token beyond the request that presented it. `cache_key="token"` keys on the encoded token and is 94 nanoseconds faster. ([#840](https://github.com/grelinfo/grelmicro/issues/840))
* ✨ `required` covers any claim, not only the ones RFC 7519 registers, so `required=["exp", "tenant"]` refuses a token that carries no tenant. ([#840](https://github.com/grelinfo/grelmicro/issues/840))
* ✨ `ClientBans` refuses a caller that keeps presenting tokens that do not verify, so a forged-token flood costs a dictionary lookup instead of a signature check. It is off unless you pass one to `JWTVerifier(config, bans=...)` or `JWKSVerifier(config, bans=...)`, and a verifier built with bans refuses a call that gives it no `client` rather than quietly counting nothing. Only `signature`, `malformed` and `algorithm` are counted by default, because counting `unknown-key` or `expired` would ban a service's own users whenever the provider rotates its keys. ([#840](https://github.com/grelinfo/grelmicro/issues/840))
* 🔒 `required` only ever adds to what is enforced. Naming a claim used to replace the expiry requirement rather than extend it, so `required=["tenant"]` read as tightening a policy and in fact turned the `exp` check off, and a token carrying no expiry was then accepted for as long as its key stayed published. `exp` is now enforced whether or not it is named, and a claim written as `null` no longer counts as present. ([#840](https://github.com/grelinfo/grelmicro/issues/840))
* 🔒 `JWTClaims.raw` is read-only. A verified claim set is shared by every request presenting that token while it is cached, so writing into it changed what a later request was authorized as. ([#840](https://github.com/grelinfo/grelmicro/issues/840))
* 🔒 Naming an `audience` or an `issuer` requires that claim. A token that omits `aud` no longer satisfies a configured audience, which would have applied the check to the tokens carrying the claim and waved through the ones that did not. Leave `audience` empty for a provider whose tokens carry none, such as an AWS Cognito access token. ([#840](https://github.com/grelinfo/grelmicro/issues/840))

### Internal
* 👷 CI runs only what a change touches. A Python change runs lint, the docs build and the tests. A change under `rust/` runs formatting, clippy and the unit tier against the crate built from it. An unchanged crate is installed from PyPI instead of compiled, which cut that step from 53 seconds to under one. `rust-toolchain.toml` pins the compiler everywhere the core is built. ([#844](https://github.com/grelinfo/grelmicro/issues/844))
* 👷 A release dry run no longer reaches the credentials that publish. Building moved into a job with no environment, and only attesting and publishing stay behind the `pypi` environment, which now accepts a release tag alone and requires an approval. ([#842](https://github.com/grelinfo/grelmicro/issues/842))
* 👷 `grelmicro-core` wheels build for the interpreters pydantic-core ships, with free-threaded builds from 3.14t. The first attempt asked maturin for 3.13t, which it refuses, and produced no wheel on any target. ([#843](https://github.com/grelinfo/grelmicro/issues/843))
* 👷 Dependabot proposes updates to the compiled core's Rust dependencies, which include its crypto provider. ([#845](https://github.com/grelinfo/grelmicro/issues/845))
* 👷 Workflows reference this repository's own actions and reusable workflows with the `$/` syntax, which resolves to the running commit rather than to files on disk. ([#846](https://github.com/grelinfo/grelmicro/issues/846))

## 0.41.0 - 2026-09-12

### Breaking
* 💥 Every metric attribute grelmicro sets is namespaced. `outcome`, `result` and `decision` are one word, `grelmicro.outcome`, and `task.name`, `check.name`, `retry.name`, `circuit_breaker.name`, `bulkhead.name`, `timeout.name`, `rate_limiter.name`, `idempotency.name` and `topic` gain the same prefix. `error.type` is unchanged, because the semantic conventions own it. A dashboard or an alert rule reading the old label matches nothing and raises no error, so sweep your queries: in Prometheus the labels are now `grelmicro_outcome` and `grelmicro_task_name`. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 💥 `grelmicro.bulkhead.rejections` is now `grelmicro.bulkhead.calls` with `grelmicro.outcome` set to `admitted` or `rejected`. A rejection count with no denominator could not give a rejection rate. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 💥 `grelmicro.rate_limiter.decisions` is now `grelmicro.rate_limiter.calls`, and its outcome reads `admitted` or `rejected` instead of `allowed` or `limited`. Every admission primitive now answers one query. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 💥 `grelmicro.retry.attempts` counts attempts. It counted runs, one point per run, whatever the run cost, so a retry storm was invisible. Divide it by the count of `grelmicro.retry.duration` for the amplification. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 💥 `grelmicro.circuit_breaker.transitions` carries `grelmicro.circuit_breaker.previous_state` and `grelmicro.circuit_breaker.state` instead of `from` and `to`. The word the gauge uses is now the word the filter uses. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 💥 `grelmicro.task.duration` and `grelmicro.retry.duration` carry `grelmicro.outcome`, and `error.type` on a failure, so error latency is separable from success latency on one histogram. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 💥 `grelmicro.cache.operations`, `.stale_serves`, `.early_refreshes` and `grelmicro.shield.cache_writes` carry the instance name. Two caches in one process reported as one series. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 💥 A `cached(ttl=...)` decorator applied to more than one function builds one private cache per function instead of one shared between them. Each function gets its own `maxsize` budget, and `cache_info()` and `cache_clear()` answer for that function alone. Pass a `TTLCache` to keep sharing one store. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 💥 `CachedResponses(include=...)` refuses a pattern written for a path that answers no `GET`. It would cache nothing while reading as though it did. A prefix pattern is unaffected, because a router holds writes beside its reads. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* 💥 `CachedResponses`, `ConditionalRequests`, `IdempotentRequests`, `RateLimitedRequests` and `AccessLog` refuse a bad value with `SettingsValidationError` instead of `TypeError` or `ValueError`, the one error every setting raises, and the middleware under each of them raises it too. A wrong argument *type* is still a `TypeError` on the middleware, where hand-wired ASGI expects one: a set of paths or methods given as a string. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* 💥 `CachedResponses(vary_by_query=...)` defaults to `UNSET` rather than `None`. `None` is what the field means by "key on the whole query string", so writing it now says that over any variable, where before it read as an argument nobody passed and the environment answered instead. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* 💥 `IdempotentRequests(max_body_size=0)` and `ConditionalRequests(max_body_size=0)` are refused. Nothing was held, so every body counted as too large and every request was answered `413`, which is a mistake rather than a setting. `wait_timeout=0` is still accepted and still means a duplicate is answered without waiting. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* 💥 `AccessLogMiddleware` no longer carries `include`, `exclude`, `quiet`, `query` and `user_agent` as attributes. They are the component's to decide and move with a live reconfigure, so the middleware reads them from the snapshot it is given, the way every other grelmicro middleware already did. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* 💥 `IdempotentRequests(methods=...)` and `ConditionalRequests(require_precondition=...)` refuse a bare string. `tuple("POST")` is four one-letter methods, so the middleware metered nothing while reporting that it did. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* 💥 `IdempotentRequests(key_header=...)` and `replay_header=` refuse `bytes`. A header name is a string, and pydantic decoded the bytes rather than refusing them. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* 💥 The `fastapi` extra needs FastAPI 0.137 or later. From that release `include_router` keeps the router rather than copying its routes into the app, and everything grelmicro reads off a route reads it there. ([#744](https://github.com/grelinfo/grelmicro/issues/744))
* 💥 `configure()` moves uvicorn's own lines from `sys.stderr` to the stream the rest of the process writes to, so one process writes one stream and uvicorn's records go through the queue `queue_enabled` installs instead of being written on the event loop. A shell redirecting `2>` to keep uvicorn's startup and error lines apart no longer catches them. A handler already pointed somewhere else keeps its stream, a `FileHandler` keeps the file it opened, and `uvicorn_enabled=False` turns the whole pass off. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* 💥 Every grelmicro decorator refuses a function a registrar already holds. A `@retry(attempts=3)` under `@tasks.every` made one attempt on every scheduled run and three on a direct call, silently. Put the registering decorator on top. ([#788](https://github.com/grelinfo/grelmicro/issues/788))
* 💥 To wrap a registered function for a direct call, use `Stack.run` or `Shield.run`, or apply the decorator to a function that calls it. ([#788](https://github.com/grelinfo/grelmicro/issues/788))
* 💥 `IntervalTask` and `CronTask` gain a read-only `function` property, which is what `Tasks.add_task` marks. A `Task` of your own is covered when it exposes one too. ([#788](https://github.com/grelinfo/grelmicro/issues/788))
* 💥 `TaskRouter(tasks=[...])` and `Tasks(tasks=[...])` copy the list they are given, so changing it afterwards no longer changes the router. ([#788](https://github.com/grelinfo/grelmicro/issues/788))
* 💥 `CircuitBreakerStrategy` gains `abandon()`, the counterpart of `try_acquire()`. A custom backend has to implement it: it gives back a half-open probe slot when the admitted call produced no outcome. The four shipped adapters implement it, and the Postgres one does it with a plain statement, so no migration is needed. ([#789](https://github.com/grelinfo/grelmicro/issues/789))
* 💥 `GrelmicroMiddleware` is imported from the top level: `from grelmicro import GrelmicroMiddleware`. It is pure ASGI and belongs to no framework, so it no longer ships from one named after FastAPI or Starlette. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 💥 `IdempotencyMiddleware` and `StoredResponse` are imported from `grelmicro.http`, which is where the wire-facing pieces live. Both are pure ASGI and run on Starlette and Litestar as well as FastAPI. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 💥 A bounded lock acquire raises `LockTimeoutError` instead of a bare `TimeoutError`. It subclasses `WouldBlockError`, so one `except` now covers a lock you did not get whether the call refused to wait or waited and ran out, and it subclasses the builtin, so an `except TimeoutError` keeps working. It carries the lock and the elapsed wait, and answers a client with the same `503` a non-blocking refusal does instead of a `500`. Affects `Lock.acquire(timeout=...)` and `ReadWriteLock.acquire(timeout=...)`. ([#772](https://github.com/grelinfo/grelmicro/issues/772))
* 💥 `Timeout` raises `DeadlineExceededError` instead of a bare `TimeoutError`. It subclasses the builtin, so an `except TimeoutError` keeps working, and it carries `name` and `timeout`, which a bare builtin could not. Catch it to tell a deadline you set apart from a socket timeout raised underneath it. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* 💥 `IdempotencyMiddleware` answers with `application/problem+json` instead of `{"detail": ...}`. The `400`, `409`, `413`, and `422` responses all change shape, and a client reading `detail` still finds it, now beside `type`, `title`, `status`, and `instance`. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* 💥 The Postgres circuit breaker drops and recreates three stored functions on the next start, because their result columns grew. `auto_migrate` handles it under the advisory lock it already takes. A deployment that runs with `auto_migrate=False` has to apply the change itself. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* 💥 `Lock.do_thread_*` and the `ReadWriteLock` mode equivalents take the calling thread's identity instead of its ident. They carry ownership across the event loop for a worker thread and were never the documented way in: use `lock.from_thread`, which is unchanged and passes the identity for you. ([#781](https://github.com/grelinfo/grelmicro/pull/781))
* 💥 Every `Match` argument error is a `ValueError` at construction. `Match.exception_message()` refuses a non-string `contains=`, a `regex=` that is neither a string nor a compiled pattern, an invalid regex, a pattern compiled from bytes, and the missing-or-both `contains=`/`regex=` call. `Match.predicate()` refuses a non-callable. Some of these used to raise `TypeError`, `re.error`, or `AttributeError`, none of which pydantic converts, so they escaped every documented `except` in a validator. A non-string `contains=` and a bytes pattern used to build and fail at match time, where the total matcher would now read them as no match forever. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 💥 A shield's `timeout_errors=` refuses a `BaseException`-only type wherever it appears. Passed alone or by name it was already refused, passed inside a tuple it was accepted and then never retried, because the shield only retries `Exception` subclasses. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 💥 A shield's `timeout_errors=` takes an exception class, a tuple or list of them, or a fully-qualified name. A set, a `deque`, or a generator used to slip through and is refused now, because the value is classified before pydantic sees it: the type check pydantic runs reads `__class__`, which a lazy proxy raises from. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 💥 `GREL_LOG_JSON_SERIALIZER` defaults to `auto`, which uses orjson when it is installed and the standard library when it is not. Install `grelmicro[standard]` and JSON logs get faster with no further setting. `auto` never writes less than the standard library would, because anything orjson declines falls back to it, but the two do not render every value the same way: orjson writes a `UUID`, an `Enum`, and a dataclass natively and writes non-ASCII as UTF-8, where the standard library falls back to `repr` and escapes. Set `stdlib` or `orjson` to pin the exact bytes. ([#780](https://github.com/grelinfo/grelmicro/pull/780))
* 💥 A `Bulkhead` refuses two Components claiming one `(kind, name)` in `uses=` with `ComponentAlreadyRegisteredError`, where the second used to quietly win. A module-level bulkhead raises at import. `Grelmicro(uses=[...])` already refused the same list. ([#791](https://github.com/grelinfo/grelmicro/issues/791))
* 💥 A `Bulkhead`'s `uses=` scope overrides what it lists, where a bare Provider used to override nothing. `micro.fake()` and `micro.override(...)` swap the app's Components and a scope answers first, so neither reaches inside `uses=`: build the bulkhead with the backends a test wants. ([#791](https://github.com/grelinfo/grelmicro/issues/791))
* 💥 `IdempotencyMiddleware` and `IdempotentRequests` take `key_header=` where they took `header=`. Two headers have a name now, so the request one says which it is. ([#688](https://github.com/grelinfo/grelmicro/issues/688))
* 💥 `health_router()` keeps `/livez`, `/readyz` and `/healthz` out of the OpenAPI schema. They answer exactly the same, and the schema names neither the probes nor the shape of the report. Pass `include_in_schema=True` to publish them. ([#690](https://github.com/grelinfo/grelmicro/issues/690))
* 💥 `metrics_router()` keeps `/metrics` out of the OpenAPI schema. A scrape target is not part of a client contract. Pass `include_in_schema=True` to publish it. ([#690](https://github.com/grelinfo/grelmicro/issues/690))
* 💥 A published endpoint is documented as what it sends. `/livez` and `/readyz` carry no content, and `/metrics` carries the Prometheus text exposition. All three used to be described as JSON, so a generated client tried to parse an empty body or a text one. ([#690](https://github.com/grelinfo/grelmicro/issues/690))
* 💥 An `Idempotency-Key` holding a byte outside printable ASCII is refused with `400`, and the OpenAPI schema publishes the same rule as a pattern. A control byte or a high byte reached the cache as a key and travelled through proxies that may rewrite it, while the schema already said ASCII. ([#687](https://github.com/grelinfo/grelmicro/issues/687))
* 💥 Without an identity-aware `key_maker`, requests carrying `Authorization` or `Cookie`, authenticated Starlette scopes and FastAPI routes with dependencies bypass the default idempotency key and always run the application. The built-in key moves to a `v3:` format, so entries stored under the old format are not read. ([#822](https://github.com/grelinfo/grelmicro/pull/822))
* 💥 `IdempotentRequests` takes `ttl=`, `namespace=` and `cache=` instead of an `Idempotency` instance, so the common case reads `IdempotentRequests(ttl=3600)`. The component still owns one and exposes it as `.idempotency` for code that needs the store itself. ([#687](https://github.com/grelinfo/grelmicro/issues/687))

### Added
* ✨ `TTLCache(name=...)` names a cache, and every cache metric carries it. `micro.cache.ttl()` inherits the component's name, so name each cache when an app builds more than one. The caches grelmicro builds for you carry one too: `Idempotency` and `CachedResponses` use their registration name, and a private `@cached(ttl=...)` cache uses the function it serves. It is a metric label rather than a configuration address: a cache still reads no environment variable. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* ✨ `grelmicro.task.schedule.delay` records how late a fire started against the instant it was due, which is queueing on a healthy worker and the full replay age on a fire that came back after a restart. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* ✨ `grelmicro.task.next_run` is the instant of the next fire, as a Unix timestamp, so `grelmicro_task_next_run_seconds - time()` is the time left and a task that stopped shows as a next run stuck in the past. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* ✨ `grelmicro.lock.attempts`, `grelmicro.lock.renewals` and `grelmicro.lock.holders` report every distributed lock. `grelmicro.lock.mode` tells an exclusive lock, a task lock and a read or write lease apart. A backend nobody can reach counts as `error`, a lock another worker holds as `unavailable`, and a lease gone before the work finished as `lost`, which is the one to page on. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* ✨ `grelmicro.leader_election.attempts` and `grelmicro.leader_election.leading` report the election. The gauge reads 1 on the leader and 0 on every standby, so a healthy fleet sums to exactly one and a split brain sums to two. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* ✨ Every counter declares the semantic-convention unit for what it counts, such as `{run}` or `{call}`, instead of `1`. The Prometheus exporter drops the annotation, so no metric name changes. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* ✨ A nested mapping in a config file is written both ways, because the document does not say which it is: as JSON under its own name, for a field that takes a mapping such as `include` or `headers`, and walked as a level of nesting as well. Whichever name reaches a field fills it. A key is normalised the way an instance name is, so a `Lock("cart.v2")` is filled by a document that writes the name as it was given. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ Live reload tunes what a request costs, never what it is protected by. `CachedResponses`, `RateLimitedRequests` and `AccessLog` are fully live. `ConditionalRequests` and `IdempotentRequests` are configured at startup, every field of them, because every one of theirs protects something: taking a path out of either one, turning off payload fingerprinting, or lowering the body limit each removes a guarantee nobody is told about. A key a file may not change is reported and the rest of the file still applies. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ `RateLimitedRequests()` documents the `429` and the `Retry-After` it carries on every operation in the OpenAPI schema, and the `RateLimit` and `RateLimit-Policy` fields on every success beside it, because a client reads what it has left off the answer it got rather than off the refusal it did not, so a generated client has a branch for it. Every operation rather than the metered ones, because what is metered is tuned live and the schema is not. Pass `openapi=False` to leave the schema alone. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ The OpenAPI schema is built once, from the app as installed, and nothing it states is live. A published contract is not a tuning knob, and each replica polls its own source on its own clock, so a live schema would have two pods publishing two different documents. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ Every HTTP component is tuned live from a mounted ConfigMap. `GREL_CACHED_RESPONSES_TTL`, `GREL_ACCESS_LOG_EXCLUDE` and the rest reach the running middleware without a restart, because it reads a snapshot the component publishes rather than the values it was built with. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ `CachedResponsesConfig`, `ConditionalRequestsConfig`, `IdempotentRequestsConfig`, `RateLimitedRequestsConfig` and `AccessLogConfig`, each with a `from_config()` classmethod, for a configuration assembled from a settings tree. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ `RateLimitedRequests(include=...)` meters only the paths it names, so all five HTTP components now take the same two selectors. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ `CachedResponses(include=("/products/*",))` takes a tuple as well as a mapping, and keeps each path for the component's own `ttl`. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ `python -m grelmicro check --app` warns about an `include` pattern that matches no route. A mistyped one turns a rule off without saying so, and nothing matching is the only trace it leaves. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* 🔒 `CachedResponses(include=...)` names a path that is never cached when the app refuses it, whichever pattern named it: the store itself answers `None` for a read behind a security scheme, so no way of writing a pattern can put one in the cache. It is also refused where it is written. A pattern is matched against the URL a request asks for, and a route template stands for many, so `include={"/users/me": 30}` on `GET /users/{uid}` named no template, walked past the refusal, and cached a gated read: the second caller was handed the first caller's response, and a request carrying no credential was answered `200` with it. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ A row says `(some paths)` where a pattern names one URL of a route that serves many, such as `exclude=("/users/me",)` on `GET /users/{uid}`. Saying the rule applies to the endpoint would overstate it and saying it does not would be wrong. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ `micro.describe(app).endpoints` says what every registered component does to each route, so "what happens to `GET /products`" is one line instead of five registrations. `python -m grelmicro check app:micro --app app:app` prints it. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ A mounted file decodes a field holding many values the way the environment does, so one ConfigMap says the same thing whether it is mounted as a volume or read through `envFrom`. A field whose value is `Optional` was skipped before, which dropped every other key in the same file with it. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ A malformed value on a field holding many values says that JSON is what it takes, instead of naming the source that failed to parse it. ([#813](https://github.com/grelinfo/grelmicro/issues/813))
* ✨ `RateLimitedRequests(limiter, trusted=...)` turns a caller over its budget away at the edge, so a service stops writing the `429` by hand. A request spends one token of every limiter listed, so a burst limit stands beside a daily one. ([#739](https://github.com/grelinfo/grelmicro/issues/739))
* ✨ Allowed or refused, the response states what the caller has left in the `RateLimit` and `RateLimit-Policy` fields of the RateLimit header specification, and a refusal adds `Retry-After` and travels the same `AdmissionError` path every other rejection takes. `legacy_headers=True` adds the superseded `X-RateLimit-*` fields. ([#739](https://github.com/grelinfo/grelmicro/issues/739))
* ✨ The bucket is the client address a trusted proxy vouched for, resolved once per request and shared with everything downstream. A limiter keyed on the socket peer meters the ingress rather than the caller, so `trusted=` or a `key=` of your own is required. ([#739](https://github.com/grelinfo/grelmicro/issues/739))
* ✨ `RateLimited(limiter, cost=...)` meters one FastAPI route on top of whatever the app meters, for an endpoint that costs more than the rest. ([#739](https://github.com/grelinfo/grelmicro/issues/739))
* ✨ A rejection carrying `headers` puts them on the answer, so what a refusal has to tell the client travels with the status. Starlette, FastAPI and Litestar all merge them. ([#739](https://github.com/grelinfo/grelmicro/issues/739))
* ✨ `CachedResponses()` answers a repeated read from the cache instead of the handler. Declare `dependencies=[CachedResponse(ttl=60)]` on a route, or name the URLs with `include={"/products/*": 60}` on any ASGI framework. It rides the registered `Cache`, so a response one replica computed answers the callers of every other one, and one cold key runs the handler once rather than once per caller. ([#744](https://github.com/grelinfo/grelmicro/issues/744))
* ✨ A stored response carries an `ETag` and an `Age`, and a client that already holds the tag is answered `304 Not Modified` with no body. ([#744](https://github.com/grelinfo/grelmicro/issues/744))
* ✨ A response is never stored when it was answered for one caller: a request carrying `Authorization` or `Cookie`, a response carrying `Set-Cookie` or a `Cache-Control` refusing it, anything but a `200`, and a `Vary` naming a header outside `vary_by_headers`. None of those is configurable, because each one is the same mistake. ([#744](https://github.com/grelinfo/grelmicro/issues/744))
* ✨ `CachedResponses.purge()` drops every response it stored, for a write that changes what a read answers. ([#744](https://github.com/grelinfo/grelmicro/issues/744))
* ✨ `dict_config()` returns a logging configuration the application server applies itself, so the process reads in one format from its first record. Uvicorn takes it as `log_config`, Gunicorn and Hypercorn as `logconfig_dict`, Granian as `log_dictconfig`. It covers the two cases `configure()` cannot reach: the parent process behind `--reload` and `--workers`, which never imports your application, and a script that calls `configure()` and then `uvicorn.run(app)`. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* ✨ `dict_config(env_load=...)`, `formatter(env_load=...)`, `handler(env_load=...)` and both uvicorn formatters read `GREL_LOG_*` from a process that cannot set `GREL_ENV_LOAD`, the same word `configure()` takes. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* ✨ `dict_config_with(config)` builds the same document from a pre-built `LogConfig`, for settings that never reach the environment. Both documents are a snapshot of the settings they were built from, and JSON-serializable, so one is written to the file `uvicorn --log-config` reads. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* ✨ `formatter()` and `handler()` return the pieces the document is made of, for naming from a `dictConfig` of your own. `handler()` writes to the stream the rest of the process writes to, and starts the queue writer when the settings ask for one and none is running. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* ✨ `OpsServer` serves the health probes and the Prometheus endpoint on a port of its own, over a small HTTP/1.1 server from the standard library. A FastStream consumer, a scheduler, or any process that runs no web framework answers Kubernetes with `Grelmicro(uses=[health, OpsServer(port=8080)])`. ([#690](https://github.com/grelinfo/grelmicro/issues/690))
* ✨ `health_asgi()` and `metrics_asgi()` serve the same endpoints as pure-ASGI apps, so Starlette and Litestar mount them instead of hand-writing routes. On FastAPI, `health_router()` and `metrics_router()` stay the door, because they add the OpenAPI schema and the `Depends` gates. ([#690](https://github.com/grelinfo/grelmicro/issues/690))
* ✨ `Grelmicro.opened` says whether every registered item is open. Read it from something that answers before the app has finished starting: a component registered before another one runs while that other one is still connecting. ([#690](https://github.com/grelinfo/grelmicro/issues/690))
* ✨ Every door renders through one set of functions, and `tests/test_endpoint_parity.py` holds them to one status, one set of headers, and one body. ([#690](https://github.com/grelinfo/grelmicro/issues/690))
* ✨ A middleware grelmicro installs says whether it answers a request or only watches one. A watcher wraps outside the middleware the app added itself, so an access log records the request an outer layer refused, with the status it was refused with. One that may answer, an idempotent replay above all, stays innermost where it can never be the reason a request skipped authentication. ([#742](https://github.com/grelinfo/grelmicro/issues/742))
* ✨ `AccessLog()` writes one structured record per HTTP request, carrying the caller `grelmicro.security` resolved rather than the socket peer, the route template, the duration, and the trace context, under OpenTelemetry semantic convention field names. The level follows the answer: `5xx` an error, `4xx` a warning, and a probe that answered a debug, so Kubernetes polling every few seconds stops crowding out the requests a person wanted to read. Registering it silences uvicorn's own access log. ([#742](https://github.com/grelinfo/grelmicro/issues/742))
* ✨ `configure(queue_enabled=True)` hands log writes to a background thread, so a slow sink stops showing up as request latency. The record is still rendered on the calling thread, so the trace context and every bound field survive. One writer serves all three backends. ([#743](https://github.com/grelinfo/grelmicro/issues/743))
* ✨ The log queue is off by default, because it earns its keep only on a slow sink. Against a no-op write it costs about 0.9 µs per record. A burst of 5000 records against a sink taking 200 µs a line fits in the queue and takes the caller from 276 µs to under 8 µs a record, with all 5000 written. Sustained load past what the sink can drain drops about a quarter of them instead, reported as it goes, which is the trade the bound buys. Run `python benchmarks/log_queue_benchmark.py` for the table. ([#743](https://github.com/grelinfo/grelmicro/issues/743))
* ✨ `GREL_LOG_QUEUE_SIZE` sets how many rendered records the queue holds, 10000 by default. A full queue drops the arriving record rather than blocking the caller, and reports the count as one `ERROR` on `grelmicro.log` once it has room again. ([#743](https://github.com/grelinfo/grelmicro/issues/743))
* ✨ The queue is drained on shutdown, on reconfiguration, and across a fork. A forked child gets a worker of its own rather than inheriting a queue nothing reads, and a `multiprocessing` child drains before it exits, where `os._exit` skips the handler every other path relies on. Uvicorn's own handlers are pointed at the same queue, so its access lines go through it too. ([#743](https://github.com/grelinfo/grelmicro/issues/743))
* ✨ `PostgresProvider.from_engine(engine)` borrows a SQLAlchemy `AsyncEngine` instead of opening a second pool. Every operation takes a connection from the engine and unwraps it to asyncpg, so the statements run unchanged and the database sees one pool. The engine has to be `postgresql+asyncpg`, and an `AsyncSession` or an `AsyncConnection` is refused: those carry the transaction the caller has open, and a lock released inside it would come back locked on a rollback. A borrowed connection is cleaned before it goes back, so an open transaction or a `LISTEN` of grelmicro's is never found by the application's next query, and one that cannot be cleaned is dropped rather than pooled. The application's own session settings are left alone, because the engine applies those once per connection and never again. Nothing is sent when there is nothing to undo, so a statement run through the provider costs one round trip, not two. ([#685](https://github.com/grelinfo/grelmicro/issues/685))
* ✨ `EventLoopDeadlockError` says a sync entry point was reached from the event loop that has to serve it. A `BaseException`, so `except Exception`, a `Retry`, and a `Fallback` all pass it through: a wiring mistake no retry can fix reads as a failure, never as a fallback value. It is the one grelmicro error that is not an `Exception`. ([#787](https://github.com/grelinfo/grelmicro/issues/787))
* ✨ `Stack("recs", patterns=[...])` applies resilience patterns in the safe order, `Fallback → Retry → CircuitBreaker → RateLimiter → Bulkhead → Timeout → call`, whatever order you list them in. It takes built patterns and adds no configuration of its own, decorates and offers `run(fn, ...)`, skips a `None` entry the way `Grelmicro(uses=[...])` does, and refuses two of one pattern or a stack of none. ([#689](https://github.com/grelinfo/grelmicro/issues/689))
* ✨ Inside a `Stack`, a refusal by its own patterns is read as a call that never happened: its `CircuitBreakerError` is never retried by its `Retry`, and its `RateLimitExceededError` and `BulkheadFullError` are recorded as no outcome by its `CircuitBreaker`. Every other error reaches each pattern exactly as its own `when=` or `ignore_exceptions` decides. ([#689](https://github.com/grelinfo/grelmicro/issues/689))
* ✨ `RateLimiter` decorates. `@limiter` meters a function under the `default` bucket, and `@limiter(key="user:{user_id}")` meters per argument with the same key vocabulary `@cached` uses, plus `key_maker=`, `cost=`, and `max_wait=` for a bounded wait instead of an immediate refusal. ([#689](https://github.com/grelinfo/grelmicro/issues/689))
* ✨ A `@limiter` applied under a task decorator is refused, for the same reason a `Stack` is: the schedule holds the function it was handed, so a limiter below it would meter direct calls and leave every scheduled run unmetered. ([#689](https://github.com/grelinfo/grelmicro/issues/689))
* ✨ A `Stack` applied under a task decorator is refused. A task decorator registers the function it is handed and returns it unchanged, so a `Stack` below it wrapped direct calls only and left every scheduled run unprotected, silently. Put the task decorator on top. ([#689](https://github.com/grelinfo/grelmicro/issues/689))
* ✨ Export `Pattern`, the type of everything `Stack(patterns=[...])` accepts, and `RateLimiterBinding`, what `limiter(key=...)` returns. ([#689](https://github.com/grelinfo/grelmicro/issues/689))
* 📝 [Composing patterns](resilience/composition.md) says which name a pattern takes: `CircuitBreaker` and `RateLimiter` are named for the external system and shared between call sites, while `Retry`, `Timeout`, and `Fallback` are named for the call. One system usually has several stacks that share one breaker instance. ([#689](https://github.com/grelinfo/grelmicro/issues/689))
* ✨ Register `ErrorResponses()` and every rejection grelmicro raises answers the client as an [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457.html) problem detail. `micro.install(app)` wires the handler on FastAPI, Starlette, and Litestar, so a rate limiter over budget, a full bulkhead, an open circuit breaker, an elapsed deadline, or an idempotency conflict returns `application/problem+json` instead of becoming a `500`. Leave the component out and grelmicro changes nothing about how your framework answers an error. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* ✨ `grelmicro.http` ships `ProblemDetail` and `TMFError`, the Pydantic models for each body, `RenderedError` for what an integration writes, `send_error(send, rendered)` to write one from a pure-ASGI middleware, and `merge_headers` for an integration building a framework response. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* ✨ `CircuitBreakerError.retry_after` reports the seconds until the breaker next admits a probe, counted on the backend that holds the state so every replica agrees. It reaches a client as `Retry-After`. A breaker an operator forced open reports `0.0`, because nothing but a reset releases it. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* ✨ `CircuitBreakerSnapshot.retry_after` carries the same value from every adapter, memory, Redis, Postgres, and SQLite alike. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* ✨ `document_idempotency(app)` publishes a `ProblemDetail` component and points each middleware response at it, so a generated client knows the body it will get. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* ✨ `ErrorResponses.tmf()` renders rejections in the TM Forum error format of TMF630, for a service answering to a telco or OSS platform built on TM Forum Open APIs. The status codes are unchanged: TMF630 mandates the IANA registry and names `422`, `429` and `503` itself, so nothing is remapped and `Retry-After` keeps its meaning. `code_prefix=` namespaces the mandatory `code`, and `reference_error=` points the documentation URI at your own docs or leaves it out. ([#773](https://github.com/grelinfo/grelmicro/issues/773))
* ✨ `document_idempotency(app)` publishes whichever format is registered, so a generated client decodes `TMFError` rather than `ProblemDetail` when `ErrorResponses.tmf()` is wired. ([#773](https://github.com/grelinfo/grelmicro/issues/773))
* ✨ The framework's own errors answer in the registered format too, so the whole API answers in one shape. An `HTTPException` keeps its status, its message and any header it carried, and a request that failed validation becomes a `validation-failed` response carrying the field errors. The validation status stays the framework's, `422` on FastAPI and `400` on Litestar. Register a handler of your own for either and grelmicro leaves it alone. ([#773](https://github.com/grelinfo/grelmicro/issues/773))
* ✨ `error_response(request, status=...)` builds a response in the app's registered format from your own exception handler, on Starlette, FastAPI and Litestar. ([#773](https://github.com/grelinfo/grelmicro/issues/773))
* ✨ The generated OpenAPI follows the registered format on FastAPI and Litestar, so a client built from the schema decodes what the app actually sends. The models the framework published for its own error shape are dropped once nothing points at them. A response you declared yourself keeps its schema. ([#773](https://github.com/grelinfo/grelmicro/issues/773))
* ✨ `grelmicro.integrations.starlette` is the home of the pure-ASGI wiring: the lifespan, the per-request binding, the error responses, and `error_response`. A Starlette app no longer imports from a module named after another framework. ([#775](https://github.com/grelinfo/grelmicro/issues/775))
* ✨ `ConditionalRequests()` answers conditional requests, so a write cannot erase a change it never saw. `micro.install(app)` puts an `ETag` on responses and answers `304` to a read that already holds one, and `check_precondition(etag_of(cart.version))` refuses a stale write with `412` and an unconditional one with `428`. Works on FastAPI, Starlette, and Litestar. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 A `4xx` or `5xx` is never answered as `304`. A read that recorded a version and then failed, because the row was deleted or the caller was refused, would have told a client its cached copy was still good. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 A handler that sets its own `ETag` gets the `304` shortcut, which used to be the one case that lost it. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 A background task no longer delays the response. The middleware decides when the body completes rather than when the app returns, and a framework runs background work inside that call. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 On Litestar, the middleware lands under every layer the app built, not only the first. With CORS or a plugin configured, one hop left it above the layer that renders exceptions, and the framework's `500` was stored and replayed. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 `include=("/payments/*",)` selects `/payments` as well as what sits under it, so naming a router's prefix covers the create route on the router itself. ([#687](https://github.com/grelinfo/grelmicro/issues/687))
* 🐛 A second `micro.install(app)` wires nothing twice. It used to add a second binding on Starlette and FastAPI, and a second copy of every registered middleware on Litestar, which stored, captured and answered twice. ([#687](https://github.com/grelinfo/grelmicro/issues/687))
* 🐛 A streamed response carries the entity tag a handler recorded with `check_freshness`, and is still swapped for a `304` when the client already holds it. The tag is known before the first byte, so neither needs the body. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 A `304` a handler answers itself carries the entity tag it recorded with `check_freshness`, which [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html) asks for. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 `install_middleware` refuses an app that already built its middleware stack, the way `add_middleware` does, rather than editing a list nothing reads any more. ([#687](https://github.com/grelinfo/grelmicro/issues/687))
* 🐛 A streamed response is never held back. `ConditionalRequestsMiddleware` buffers a body only while it arrives in one piece, so an event stream reaches the client as it is produced rather than as one message at the end. A streamed response carries no generated entity tag, and neither does a `204`, whose empty body would otherwise hash to one tag for every empty resource. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 On Litestar, `IdempotencyMiddleware` runs under what turns an exception into a response, so an unhandled error is no longer stored and replayed as a sticky `500` for the whole window. It now matches Starlette and FastAPI, where the exception never reaches the middleware. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 `etag_of` refuses a version holding a comma, which separates two entity tags in one header and would have made every `If-Match` miss forever. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🐛 A middleware the app added by hand is not added a second time by `install`, on Starlette and FastAPI as it already was on Litestar. ([#687](https://github.com/grelinfo/grelmicro/issues/687))
* 🔒 `etag_of` and the idempotency `key_maker` check never let a caller's object raise out of them. A lazy proxy raises from `__class__`, a metaclass can raise from `__name__`, and a `model_dump` property runs caller code, so every shape test and every name goes through the same guards the matchers use. A rejected value is named by its type and never printed. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🔒 `micro.install(app)` places grelmicro's middleware innermost, behind every middleware the app added itself. A middleware that answers a request on its own, such as an idempotent replay, can no longer answer before the app's authentication runs. Registering the component after the app's own middleware, which is the natural order, used to put it in front. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 🔒 A new `middleware-placement` diagnostic warns on Litestar, which builds its middleware stack at construction so `install` can only wrap the whole app. It names the fix, and a middleware the app already wired at construction is left alone rather than wrapped twice. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* ✨ `ConditionalRequired` declares the precondition on the route, so the schema marks `If-Match` required exactly where the service refuses without it, and a missing one answers `428` rather than a validation error. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* ✨ `Conditional` injects the same guards on FastAPI, so a handler writes `conditional.check(cart.version)` with the dependency the framework expects. One implementation underneath, and the imported functions stay the portable form. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* ✨ Every HTTP middleware selects paths the same way: `include=` names what it acts on, empty meaning everything, and `exclude=` carves out, winning over `include`. A pattern ending with `*` matches as a prefix, so `include=("/payments/*",)` selects a router by its prefix. The OpenAPI annotations follow the same selection. ([#687](https://github.com/grelinfo/grelmicro/issues/687))
* ✨ `check_freshness(version)` puts the `ETag` on a read and returns whether the client already holds that version, so a handler needs no `Response` object and can skip the work behind a `304`. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* ✨ A registered HTTP component answers its own rejections. `ConditionalRequests()` alone returns `412` and `428` instead of a `500`, and `IdempotentRequests()` does the same for a conflict raised by the block form. `ErrorResponses()` chooses the format they render in, RFC 9457 by default. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* ✨ `micro.install(app)` describes the conditional headers in the OpenAPI schema, so Swagger offers `If-Match` on writes and `If-None-Match` on reads, with the `304`, `412` and `428` responses beside them. The header is marked required exactly when `require_precondition` refuses without it. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* ✨ `etag_of(value)` builds an entity tag from a version token (`int`, `str`, `UUID`, `datetime`) or by hashing a representation (`bytes`, JSON data, a pydantic model) with SHA-256. The serialization is canonical and never the JSON library that happens to be installed, so every replica issues the same tag for the same value. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* ✨ `PreconditionFailedError` and `PreconditionRequiredError` join the rendered rejections as `412` and `428`. Raise the first yourself when a conditional `UPDATE` changes no row, and the client reads the same answer as a stale `If-Match`. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 📝 A [Conditional Requests](http/conditional.md) guide, including the three ways to back the write in a database: a conditional `UPDATE` on a version column, `SELECT ... FOR UPDATE`, or a distributed `ReadWriteLock`, with the first named as the one to reach for. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* ✨ `IdempotentRequests()` in `uses=[...]` has `micro.install(app)` add `IdempotencyMiddleware` and describe it in the OpenAPI schema, so the container holds the whole wiring. It takes every middleware option, and `openapi=False` leaves the schema alone. ([#687](https://github.com/grelinfo/grelmicro/issues/687))
* ✨ An integration may carry `install_middleware(app, components)`, and a component may carry `asgi_middleware()`. `install` feature-detects both, so a component that asks for a middleware is wired on every framework that takes one and skipped on a framework that serves no HTTP. ([#687](https://github.com/grelinfo/grelmicro/issues/687))
* ✨ Every pattern works on every framework, and a test holds it. `tests/test_framework_parity.py` walks the package for ambient resolution, refuses an empty scan, and runs each pattern inside a FastAPI, Starlette, and Litestar handler and inside a FastStream subscriber. A rejection and an idempotent replay are compared byte for byte across the three HTTP frameworks. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 📝 The [Frameworks](frameworks.md) page states what is portable and names the three pieces that are not: `health_router()`, `metrics_router()`, and `document_idempotency(app)`, all of which need something only FastAPI builds. ([#771](https://github.com/grelinfo/grelmicro/issues/771))
* 📝 An [Error Responses](http/errors.md) guide and an [HTTP](reference/http.md) reference page. Each `type` URI dereferences to its own section. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* 📝 A [Performance](performance.md) page: the standard extra, serializer choice, orjson logging, stampede modes, `backend=` on hot paths, and `install(ambient=False)`. ([#780](https://github.com/grelinfo/grelmicro/pull/780))
* ✨ `replay_header=` names the response header that marks a replay, for clients that read another one. No standard names this header, and `Idempotent-Replayed` stays the default. ([#688](https://github.com/grelinfo/grelmicro/issues/688))
* ✨ A header name that is not a string, or not an HTTP field name, raises `SettingsValidationError` when the component is built, instead of reaching the wire as a broken header. `replay_header` also refuses a name that directs the client, such as `Content-Type` or `Content-Length`, and `key_header` refuses a name every request already carries, such as `Authorization`, which would key one stored response for every caller that shares the value. ([#688](https://github.com/grelinfo/grelmicro/issues/688))
* ✨ The replay marker means a replay and nothing else. A handler that sets the replay header itself loses it, on a fresh response as well as a replayed one, and the loss is logged once, so a client reading the header's presence is never told a fresh response is a replay. A marker from a second `IdempotencyMiddleware` running under the first is the one exception, and it travels. ([#688](https://github.com/grelinfo/grelmicro/issues/688))
* ✨ The OpenAPI schema describes the replay header on the responses of every covered operation, beside the key header it already described. The name is a service's to pick, so a generated client reads it there. It is published as a header that may appear, because which responses carry it is decided by the middleware order at runtime. ([#801](https://github.com/grelinfo/grelmicro/pull/801))
* 📝 [Idempotency Middleware](http/idempotency.md#the-two-header-names) says which of the two headers is standard. The draft registers `Idempotency-Key` and names no response header, so the replay header is common practice rather than a specification. ([#688](https://github.com/grelinfo/grelmicro/issues/688))

### Fixed
* 🐛 A query parameter that addresses a row rather than holding a secret keeps its value in a log. `sort_key`, `partition_key`, `routing_key`, `cache_key` and `shard_key` read as credentials to the `*_key` rule and never carry one, in any spelling: `sortKey`, `sort-key` and `sort.key` all read the same. Every other name ending in `key` is still masked, `idempotency_key` included, because a leaked one can replay a request. ([#833](https://github.com/grelinfo/grelmicro/issues/833))
* 🐛 A leaked loguru patcher no longer survives a reconfigure. Moving from a format that needs one, such as `{extra[serialized]}`, to a format that does not left the old patcher serializing every record, because loguru replaces a patcher only when it is handed one. ([#833](https://github.com/grelinfo/grelmicro/issues/833))
* 🐛 The sync `@cached` deadlock message names a callable object instead of raising `AttributeError` while building itself. Reading `__qualname__` off an object that has none lost the one line that says what to do about the deadlock. ([#821](https://github.com/grelinfo/grelmicro/pull/821))
* 🐛 `@retry` engages on an object whose `__call__` is async. It reported itself as applied and did nothing: the wrapper took the coroutine the object returned as the result, so the body ran once and the caller saw the first failure, with no retry, no backoff and no budget. ([#820](https://github.com/grelinfo/grelmicro/pull/820))
* 🐛 `@fallback` answers for an object whose `__call__` is async. Its `except` ran before the body did, so the failure reached the caller and the fallback never engaged. ([#820](https://github.com/grelinfo/grelmicro/pull/820))
* 🐛 `@timeout`, `@bulkhead`, `@shield` and `@cached` accept an object whose `__call__` is async, instead of refusing it as sync code. A genuinely sync callable is still refused. ([#820](https://github.com/grelinfo/grelmicro/pull/820))
* 🐛 `CircuitBreaker` admits an async callable object on the event loop instead of raising that it cannot be used from there, and `@measure` and `@instrument` time the body rather than the construction of its coroutine. A measured body that raised was never recorded as an error. ([#820](https://github.com/grelinfo/grelmicro/pull/820))
* 🐛 `@measure` no longer raises from inside the call it watches. An instrument name has to start with a letter and carry no brackets, so a function defined in the entry-point script (`__main__.charge`) or a lambda (`<lambda>`) made the OpenTelemetry SDK raise on the first call, and only once metrics were turned on. An app that ran in development failed in production. A name the specification already accepts is untouched, so no metric is renamed. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 🐛 A `functools.partial` or a callable object no longer puts a memory address in a name grelmicro derives from it. A `repr` carries the address of the object, so the name changed on every restart of the process. It reached the `@measure` metric name, the `@cached` cache key and its private cache name, the `@shield` name, and the `@instrument` span name. Each now names the function behind the partial, and falls back to the type's qualified name for a callable object. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 🐛 The default `@cached` key for a `functools.partial` was unreachable after a restart and from every other replica, because the address in it changed each run. A cache with no explicit `key=` served a permanent miss and grew its keyspace forever. Keys for a named function are unchanged. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 🐛 A `@shield` on a partial produced a `GREL_SHIELD_*` environment prefix carrying that address, so the variable an operator had to set could not be predicted, let alone bound. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 🐛 Four `type` aliases named something imported only for a type checker, so reading the alias raised `NameError`. A lazily-evaluated alias passes every import and every checker and then fails wherever pydantic, `typing.get_type_hints` or `fast_depends` reads it. `tests/test_public_api.py` now evaluates every alias in the package. ([#691](https://github.com/grelinfo/grelmicro/issues/691))
* 🐛 `ConditionalRequired` on a route of an included router documents `If-Match` as required again. FastAPI 0.137 stopped copying those routes into the app, so nothing found them. ([#744](https://github.com/grelinfo/grelmicro/issues/744))
* 🐛 `GREL_LOG_LEVEL` governs the application server's own lines. Gunicorn and Hypercorn pin a level on their loggers before they apply a log config, so the process answered to two thresholds: one for the application and the server's own for the server. Uvicorn sets its level afterwards, so `--log-level` still wins where it is passed. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* 🐛 The level is colored in the TEXT format. It was padded to eight characters before being looked up in the color table, so it never matched and only the time and the logger were colored. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* 🐛 `UvicornFormatter` and `UvicornAccessFormatter` accept `use_colors`. Uvicorn writes it into a log config it was handed as a dict, as `uvicorn.run(app, log_config=...)` does, when it is started with `--use-colors` or `--no-use-colors`. The formatters raised `ValueError: Unable to configure formatter` instead. A log config read from a file never carried the value, so it was never affected. The flag turns colors on and off for TEXT and PRETTY, and never colorizes JSON or logfmt. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* 🐛 `caller` follows `caller_enabled` on uvicorn's own records, like every other logger's. `UvicornFormatter` forced it off, so the two ways of rendering a uvicorn record disagreed. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* 🐛 A handler on the log queue follows when the writer is replaced or taken out, whether or not the uvicorn takeover is on. `Log` stopped the writer on exit and gave the root logger back, and a `configure(uvicorn_enabled=False)` after a document replaced it, and in both cases uvicorn's handlers kept the stopped one and wrote inline. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* 🐛 `asctime` and `color_message` no longer reach the sink. Uvicorn attaches an ANSI-colored copy of its message under `color_message`, and `asctime` is a time a `logging.Formatter` already rendered, which every record carries as `time`. Both rendered as an extra field. ([#737](https://github.com/grelinfo/grelmicro/issues/737))
* 🐛 `include=`, `exclude=` and `quiet=` refuse a bare string. `exclude="/internal/*"` is a sequence of characters, so it was walked one at a time, and the trailing `*` matched every path as a prefix: the middleware then acted on nothing at all, silently. Affects `AccessLog`, `IdempotentRequests`, `ConditionalRequests`, and the three middlewares behind them. ([#742](https://github.com/grelinfo/grelmicro/issues/742))
* 🐛 `Log(uvicorn_enabled=...)` is accepted. `LogConfig` carried the knob and `configure()` took it, but the component did not, so the only way to set it through `Log` was `from_config`. ([#743](https://github.com/grelinfo/grelmicro/issues/743))
* 🐛 A record written through the standard library reaches the format the app configured on every backend. `loguru` and `structlog` installed no root handler, so grelmicro's own component records, and every dependency logging through `logging`, fell through to `logging.lastResort`: the bare message on stderr at warning and above, and nothing at all below it. Those two backends now take the root logger the way the `stdlib` one always has, so a handler your code attached to the root before configuring is replaced rather than kept: attach it after, or on a logger of your own. ([#806](https://github.com/grelinfo/grelmicro/issues/806))
* 🐛 A loguru format template is read as the format it renders, by every writer in the process. `"{extra[serialized]}"` is JSON and `"{extra[logfmt_serialized]}"` is logfmt, wherever the record comes from. Any other template is loguru's alone, so records from the standard library and from uvicorn are written in grelmicro's text format: `UvicornFormatter` rendered those as JSON before, whatever the template said. ([#806](https://github.com/grelinfo/grelmicro/issues/806))
* 🐛 `/metrics` answers `Cache-Control: no-store`, as the health endpoints already did. A caching proxy could serve a stale exposition to a scrape. ([#690](https://github.com/grelinfo/grelmicro/issues/690))
* 🐛 `document_idempotency(app)` describes every installed `IdempotencyMiddleware`, each with its own paths and its own two header names. An app running a second set of rules had one of them published. Pass `idempotency=` to describe one alone, which is what `openapi=False` on a component now rests on. ([#801](https://github.com/grelinfo/grelmicro/pull/801))
* 🐛 `include=` and `exclude=` match the route, not the prefix a mount or a proxy adds. A pattern is now the same in an app served at the root, mounted under another app, or behind a `root_path`, and the same as the path the OpenAPI schema publishes. Only a whole segment is a prefix, so a `root_path` of `/api` leaves `/apikeys` alone. Affects `IdempotencyMiddleware` and `ConditionalRequestsMiddleware`. ([#801](https://github.com/grelinfo/grelmicro/pull/801))
* 🐛 The OpenAPI annotation for idempotency follows `include=` and `exclude=`. An operation the middleware passes through was described with the idempotency header and the responses only a covered operation can get. ([#801](https://github.com/grelinfo/grelmicro/pull/801))
* 🐛 A half-open probe that ends without a call outcome gives its slot back instead of holding it. The slot is taken on admission and returned by recording the outcome, so an exit with anything that is not an `Exception`, an `asyncio.CancelledError` above all, kept it forever: the circuit then refused every call for a day while the dependency was healthy. A cancelled probe, a shutdown mid-probe, and an outer deadline all did it. ([#789](https://github.com/grelinfo/grelmicro/issues/789))
* 🐛 A `Bulkhead` resolves `uses=` almost the way `Grelmicro(uses=[...])` does, so `Bulkhead("reports", uses=[redis])` scopes what redis serves instead of overriding nothing. A bare backend becomes its Component, a bare Provider fills a default Component per kind, two bare Providers raise `AmbiguousProviderError`, and a Provider or bare backend this app run already opened is never opened again. One thing listed twice is one item, where the app refuses the list. ([#791](https://github.com/grelinfo/grelmicro/issues/791))
* 🐛 A `Bulkhead` refuses a `uses=` entry that is not an async context manager, with a `TypeError` naming the bulkhead and the type it got. It used to construct and fail on the first entry, with a `TypeError` that named the type but not the bulkhead. ([#791](https://github.com/grelinfo/grelmicro/issues/791))
* 🐛 A `Bulkhead` opens its `uses=` scope once per app run, not once per process. The record lived on the bulkhead and was never released, so a second `Grelmicro` app in the same process entered nothing and ran every call against providers closed with the first, and an entry that had failed part way left the next app resuming at the item that failed. Entering a scope whose app run has gone now raises instead of using closed providers, and only the run that owns a scope enters its items, so a run overlapping it borrows them rather than opening a second set. ([#791](https://github.com/grelinfo/grelmicro/issues/791))
* 🐛 A `Bulkhead` gives its permit back when the scope it opens on first entry fails, and the retry resumes where that entry stopped. A `uses=` provider that was briefly down took a permit and never returned it, so a bulkhead saturated itself one failed entry at a time, and the next attempt entered every item it had already opened a second time. ([#689](https://github.com/grelinfo/grelmicro/issues/689))
* 🐛 Every sync entry point refuses a call made from the event loop its backend runs on instead of deadlocking on it. `lock.from_thread`, both `rwlock` views, `task_lock.from_thread`, `breaker.from_thread`, and the sync `@cached` wrapper hand their work to that loop and block on the answer, which never arrives when the caller is that loop: the process simply stopped making progress, with nothing logged. Each one now raises `EventLoopDeadlockError` and names the way in. A caller on a different loop, or on a thread with no loop at all, is unaffected. ([#787](https://github.com/grelinfo/grelmicro/issues/787))
* 🐛 A `Match` predicate that returns a non-bool is warned about once per predicate, not once per address, so a collected predicate no longer silences the next one. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 Calling a matcher never raises. A predicate that raises, a class with a hostile `__instancecheck__`, an exception whose `__cause__` raises, and a return whose truth value cannot be read each read as no match, and each is reported once per predicate. An exception whose `__str__` raises has no message to match, so a message matcher answers no match without a warning. `Retry` calls a matcher from an `except` block, so an error there replaced the very exception being handled. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 A config value that cannot be classified is refused with the error the component documents. `Retry(when=...)`, `Fallback(when=...)` and a shield's `timeout_errors=` all tested the shape with `isinstance`, which reads `__class__`, so a lazy proxy such as an unbound `werkzeug.local.LocalProxy` raised from inside the validator. Only `ValueError` is converted, so what it raised escaped `except SettingsValidationError` entirely. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 A container passed to `when=` or to a shield's `timeout_errors=` is walked once, and a container that refuses to be walked is an argument error. `__iter__` is caller code, and a lazily-populated container raises from it once it is detached from what filled it. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 `Match | other` and `Match & other` raise `TypeError` when the other side is not a `Match`, instead of building a combination that fails later. `TypeError` here and `ValueError` everywhere else is Python's operator protocol: the operators return `NotImplemented` and the interpreter raises, which is what lets the other side answer with `__ror__` if it can. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 Reporting a broken predicate never raises either. A logging filter is caller code and `Logger.handle` runs filters unguarded, so a request-context filter raising outside a request escaped from the warning itself. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 A warning names a predicate, it never prints one. A `functools.partial` predicate carries the arguments bound into it and an object predicate carries its attributes, so an API key held by either used to reach the log. A literal still reads as itself. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 A `Match.not_*` matcher reports a broken predicate under the name the caller wrote. It delegates to its positive twin, and the twin is what catches the predicate, so `not_exception(check)` said `exception(check)`. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 A `functools.partial` predicate reads as the function it wraps, so two partials in one policy are tellable apart. The arguments bound into it, where an API key would sit, stay out of the label. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 `Match.predicate()` coerces its return the way `Match.exception()` and `Match.result()` do, so a predicate returning `1` engages the strategy and is warned about once instead of returning `1` to it. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🐛 A lock token identifies the holder, not the thread ident or the object id it sat at. CPython hands both to the next holder, so a thread or task that died holding a lease left a token the next one reproduced exactly and could release, extend, or take a lock it never acquired. ([#781](https://github.com/grelinfo/grelmicro/pull/781))
* 🐛 A log record carrying a non-string dict key is written instead of raising. `extra={"counts": {1: "a"}}` raised `TypeError` under orjson where the standard library wrote it, so which one was installed decided whether the log call survived. ([#780](https://github.com/grelinfo/grelmicro/pull/780))

### Security
* 🔒 An idempotency key can no longer replay a private response across callers when no identity-aware `key_maker` is configured. Requests carrying `Authorization` or `Cookie`, authenticated Starlette scopes, and FastAPI routes with dependencies, including ordinary custom-header authentication, bypass the unscoped default and always run the application, so route-level authentication cannot be skipped by a replay. Discovery covers FastAPI wrapped directly, behind route-transparent ASGI middleware, through a directly wrapped mount or router endpoint, or mounted under another ASGI application while keeping parent dependencies outside a mounted public app. Starlette authentication configured lazily on an app, on an individual route, inside an included router, or inside a mount is detected path by path, so a protected mount bypasses the default without disabling public siblings. FastAPI dependency overrides are followed through included and nested routers, including an override added, replaced, or removed after traffic starts; an outer include provider remains authoritative over conflicting child application providers, matching FastAPI's routing context. Response-cache declarations and explicit parent cache rules stop at middleware wrapped around or configured inside a mounted application, and at route-local middleware, so a parent hit cannot skip those boundaries. A required idempotency key is still enforced before that bypass. The built-in key includes canonical authority, scheme, and root path and uses structured field encoding, so host-routed tenants, mounts, and fields containing delimiters cannot cross-replay. The serialization is stored as a fixed 67-byte `v3:` SHA-256 key, so large incompressible queries remain safe for indexed PostgreSQL text columns. Its version is bumped so an upgraded or rolling-deployment process cannot read entries written by either vulnerable format; custom `key_maker` values remain unchanged.
* 🔒 Access logs retain query parameter names but mask every value. OAuth/OIDC tokens, authorization codes, presigned URL signatures, cloud credentials, and application-specific bearer capabilities no longer depend on an incomplete credential-name denylist to stay out of logs. URL and configuration redaction also recognizes qualified and camel-case password, key, token, credential, secret, and signature names, masks credential parameters anywhere in fragments, including path-prefixed assignments and nested redirects separated by raw or percent-encoded question marks, and fully masks ambiguous scheme-less or malformed-scheme credentials containing colons, commas, or extra `@` characters.
* 🔒 `SettingsValidationError` is raised even when the rejected value resists inspection. Deciding what to redact ran `isinstance` and rendered the value, both caller code, so a lazy proxy raising from `__class__` replaced the error with its own and skipped the redaction that keeps a credential out of the message. Every step of the scrub is total now. ([#782](https://github.com/grelinfo/grelmicro/pull/782))
* 🔒 A problem detail never carries the exception message. Those messages name the thing that was refused, and `RateLimitExceededError` alone would have published the key it rejected, which is often a client address or a user id. grelmicro writes every `detail` itself. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* 🔒 A problem detail serializes through pydantic's JSON mode, so an extension member that is not a JSON native cannot fail the response. Whether the encoder coped with a `UUID` or a `Decimal` otherwise depended on which JSON library was installed, which is a page that works in development and fails in production. ([#740](https://github.com/grelinfo/grelmicro/issues/740))
* 🔒 Every error response carries `Cache-Control: no-store`, so a shared cache cannot serve one client's `429` to another, and `X-Content-Type-Options: nosniff`, because the body reflects the request path back in `instance`. ([#740](https://github.com/grelinfo/grelmicro/issues/740))

### Performance
* ⚡ `Stack.run` builds nothing per call. It rebuilt the whole pattern chain on every invocation, and now travels one chain built with the stack, carrying the target as an argument. A two-pattern stack drops from about 6.3 to about 3.5 microseconds per call, and a six-pattern one from about 15.5 to about 11.2, which puts the imperative form within about a microsecond of the decorator. Measure it with `python benchmarks/stack_benchmark.py`. ([#792](https://github.com/grelinfo/grelmicro/issues/792))
* ⚡ Ambient backend resolution costs about 2.7x less. A pattern that omits `backend=` ran three imports and two frames of lookup on every operation, and now runs one function and one dict lookup. `Lock` drops from ~270 ns to ~100 ns per resolution, and `TTLCache`, `RateLimiter`, and `CircuitBreaker` drop about the same. See [Performance](performance.md). ([#780](https://github.com/grelinfo/grelmicro/pull/780))

## 0.40.0 - 2026-08-18

### Breaking

* 💥 A bad configuration value raises `SettingsValidationError`, whichever pattern or component you built. The ten per-module subclasses are removed: `CacheSettingsValidationError`, `CoordinationSettingsValidationError`, `HealthSettingsValidationError`, `IdempotencySettingsValidationError`, `LogSettingsValidationError`, `MetricsSettingsValidationError`, `OutboxSettingsValidationError`, `ResilienceSettingsValidationError`, `TaskSettingsValidationError`, and `TraceSettingsValidationError`. Catch the base error, which every one of them already subclassed. No caller ever reacted differently by module, and the message names the exact variable. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* 💥 `Fallback`, `Shield`, and `TTLCache` raise `SettingsValidationError` for a bad value instead of letting `pydantic.ValidationError` through. Both are `ValueError`, so an `except ValueError` keeps working. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* 💥 A rejected instance name, table name, or key prefix raises `SettingsValidationError` instead of a bare `ValueError`, so one `except` covers identity and configuration alike. It still subclasses `ValueError`. ([#755](https://github.com/grelinfo/grelmicro/issues/755))
* 💥 `cached()`, `TrustedProxies`, and `ExternalConfig` raise `SettingsValidationError` for a bad value instead of a bare `ValueError` or `TypeError`. `cached(ttl=-1)` already did, while `lock=`, `early=`, and `stale_ttl=` did not, so one call had two contracts. ([#760](https://github.com/grelinfo/grelmicro/issues/760))
* 💥 `Grelmicro(environment=...)` refuses a value outside the four tiers instead of storing it. It was accepted in silence, and the backend check then ran as if no tier were declared. The environment variable already warned, so the two doors disagreed. ([#760](https://github.com/grelinfo/grelmicro/issues/760))
* 💥 `Match.exception()` and `Match.exception_cause()` raise `ValueError` instead of `TypeError` on an argument that is not an exception class, and on no argument at all. The same goes for a `when=` that is not a `Match`, an exception class, a tuple, or a callable. pydantic converts only `ValueError`, so the old `TypeError` escaped every documented `except` when the value came from a variable. An `except TypeError` around a direct `Match.exception(...)` call stops matching. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* 💥 `RedisProviderConfigError` and `PostgresProviderConfigError` are removed. A provider raises `SettingsValidationError`, like every other class. They were the last two per-module subclasses, left behind when the other ten went. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* 💥 An error no longer repeats any part of the value it rejected, including an unknown timezone name, which used to be quoted. The message names a close match instead, as `did you mean 'Europe/Zurich'`. ([#760](https://github.com/grelinfo/grelmicro/issues/760))

### Fixed

* 🔒 `Fallback`, `Shield`, and `TTLCache` echoed the rejected value into the error. Pydantic attaches the input to every error it raises, so `GREL_FALLBACK_{NAME}_WHEN` reached the traceback verbatim, and `GREL_SHIELD_{NAME}_MAX_RATE` failed with a bare `ValueError` from `float()` carrying the same string. 0.39.0 said every configuration path raised `SettingsValidationError`. These three did not. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* 🔒 A validator that names the value it rejected leaked it through the wrapper, which strips only pydantic's own copy of the input. The `when=` and `timeout_errors` entries on `Retry`, `Fallback`, and `Shield` no longer report any part of the rejected entry. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* 🐛 A `when=` or `timeout_errors` entry that resolved to something other than an exception class raised `TypeError`, which escaped `except SettingsValidationError` and `except ValueError` alike, because pydantic converts only `ValueError` and `AssertionError` into a validation error. `GREL_RETRY_{NAME}_WHEN=os.getcwd` hit it. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* 🐛 One bad key in a mounted ConfigMap stopped every other instance from reloading. `Match.exception` raised `TypeError`, which pydantic does not convert, so it escaped the reload loop and aborted the whole resync cycle. An empty `GREL_RETRY_{NAME}_WHEN` was enough to trigger it. The loop now skips any value a validator refuses, whatever it raises. ([#760](https://github.com/grelinfo/grelmicro/issues/760))
* 🐛 A malformed dict-valued variable such as `GREL_METRICS_HEADERS` raised `pydantic_settings.SettingsError` at app open, not `SettingsValidationError`. pydantic-settings decodes a complex field before validation runs, so the error never reached the wrapper. Affects the `headers` and `resource_attributes` fields on `Metrics` and `Trace`. ([#760](https://github.com/grelinfo/grelmicro/issues/760))
* 🔒 `SettingsValidationError` now scrubs the rejected value out of messages built elsewhere. Pydantic writes the input into some of its own text, so `GREL_RETRY_{NAME}_BACKOFF` echoed an unknown algorithm tag and `GREL_CIRCUITBREAKER_{NAME}_IGNORE_EXCEPTIONS` echoed the module half of an import path. ([#760](https://github.com/grelinfo/grelmicro/issues/760))
* 🔒 `RandomBackoff` reported both delays it rejected, reachable through `GREL_RETRY_{NAME}_BACKOFF`, and `UnknownEnvironmentWarning` reported the `GREL_ENVIRONMENT` value on both the warning and the logging channel. ([#760](https://github.com/grelinfo/grelmicro/issues/760))
* 🐛 An unknown timezone abbreviation was offered a zone on the wrong continent. `PST` and `JST` both suggested `MST`, `CEST` suggested `EST`. A short name that carries no region now gets no suggestion, and a city on its own such as `Zurich` reaches `Europe/Zurich`, which it could not before. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* 🔒 The scrub covers a custom error code, which is a message someone wrote rather than one pydantic built. It listed pydantic's own types, so a `PydanticCustomError` raised by a third-party config class was skipped. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* 🐛 `PostgresOutboxAdapter` raised a bare `ValueError` for a rejected table name while every other adapter raised `SettingsValidationError`. ([#755](https://github.com/grelinfo/grelmicro/issues/755))
* 🐛 `cleanup_interval` raised a bare `ValueError` and echoed the value it rejected, in the same constructor whose `table_name` raised `SettingsValidationError`. Affects the Postgres and SQLite cache and circuit breaker adapters. ([#760](https://github.com/grelinfo/grelmicro/issues/760))
* 🐛 A bad `GREL_SHIELD_MAX_RATE` reported `GREL_SHIELD_{NAME}_MAX_RATE`, a variable that is not set, sending the operator to the wrong one. The error names the variable it read. ([#760](https://github.com/grelinfo/grelmicro/issues/760))
* 🔒 A `reconfigure()` that refused a value wrote its message to the log on the reload path, where the message may name the value. Only the error class is logged, which the handler beside it already did. ([#760](https://github.com/grelinfo/grelmicro/issues/760))
* 🐛 `Trace(instrument=...)` validated the directive only when an exporter was active, so a bad one opened cleanly in development and first raised on the deploy that set an endpoint. ([#760](https://github.com/grelinfo/grelmicro/issues/760))

### Added

* 👷 `just release <version>` runs everything ahead of the tag: it cuts the changelog, runs the full preflight, and prints the `gh release create` command rather than running it. Creating the tag stays a conscious act, because it cannot be undone. CONTRIBUTING documents the sequence, which was previously discoverable only by triggering the failures. ([#757](https://github.com/grelinfo/grelmicro/issues/757))
* ✅ The public API snapshot records default values, including what a `default_factory` returns and the return annotation, so a changed default or return type fails CI. ([#764](https://github.com/grelinfo/grelmicro/pull/764))
* ✅ Three contract sweeps enforce what the architecture docs publish, discovered by walking the package rather than by a hand-written list. `tests/test_backend_contracts.py` covers the `bind` contract over every backend adapter, `tests/test_config_contracts.py` covers R3, R4 and the reload rules over every `Reconfigurable`, and `tests/test_construction_contracts.py` covers the declarative door over every class with `from_config`. Each refuses to pass on an empty scan, so an adapter or pattern added later is covered without anyone remembering. ([#755](https://github.com/grelinfo/grelmicro/issues/755))
* 📝 An [Errors](reference/errors.md) reference page. `SettingsValidationError` is now the one configuration error, and it had no documented home. ([#750](https://github.com/grelinfo/grelmicro/issues/750))
* ✅ The public API snapshot covers `grelmicro.outbox` and `grelmicro.types`. Both were documented in the API reference while their exports went unguarded, so a rename could have shipped unnoticed. A test now reads the reference pages, so documenting a module guards it. ([#750](https://github.com/grelinfo/grelmicro/issues/750))

## 0.39.0 - 2026-08-16

### Breaking

* 💥 Every configuration path that goes through `resolve_config` raises `SettingsValidationError` for a bad value. The patterns used to let the raw `pydantic.ValidationError` through, which carries `input_value` and so echoed a rejected environment value into the traceback. Catch `SettingsValidationError`, or `ValueError`, which both it and the pydantic error already are. (`Fallback`, `Shield`, and `TTLCache` resolve their own configuration and were missed here, fixed in the next release.)
* 💥 `CircuitBreaker`, `RateLimiter`, and the `Shield` factories read `GREL_CIRCUITBREAKER_*`, `GREL_RATELIMITER_*`, and `GREL_SHIELD_*` at construction when `GREL_ENV_LOAD` is on, like every other pattern. Variables that were silently ignored now apply, and a named instance refuses at startup a variable belonging to a different algorithm than the code runs. Before upgrading a deployment with `GREL_ENV_LOAD` set, run `env | grep -E "GREL_(RATELIMITER|CIRCUITBREAKER|SHIELD)_"` in the container and remove or fix what it prints. The environment still never picks the algorithm.
* 💥 `CircuitBreaker` no longer takes a positional config. Pass a pre-built config to `from_config`, which did exactly the same thing. `CircuitBreaker("payments")` still works, because consecutive-count is a sensible default.
* 💥 `RateLimiter` loses its bare constructor. Build it with `token_bucket`, `sliding_window`, or `from_config`. There is no default algorithm to fall back on, so the constructor now raises `TypeError` naming those three.
* 💥 `Timeout`, `Retry`, `Fallback`, `Bulkhead`, `Log`, `Metrics`, `Trace`, `Shield`, and `Outbox` no longer take `config=`. Pass a pre-built config to `from_config`, which did exactly the same thing. One door instead of two.
* 💥 `grelmicro.clientip` moved to `grelmicro.security`. Import `TrustedProxies`, `ClientAddress`, `ClientAddressReason`, `ClientAddressMiddleware`, and `resolve_client_address` from there. The logger is renamed to `grelmicro.security.clientip`, so a filter or a level set on the old name stops matching.

### Added

* ✨ `grelmicro.security` holds the checks a service runs on an inbound request. Client IP resolution is the first one, and the module states the line grelmicro keeps: it validates what arrives, it never issues credentials.
* ✨ `micro.install(app)` wires a Litestar app. It opens the components on startup, closes them after shutdown, and binds the app around each request so patterns resolve with no `backend=`. Call it after `Litestar(...)`, which builds its middleware stack at construction.
* ✨ New `fastapi`, `starlette`, and `litestar` extras, so `pip install "grelmicro[litestar]"` brings the framework along.
* 📝 A [Frameworks](frameworks.md) page lists every framework `micro.install(app)` supports and what it wires for each.
* 📝 [Plugins](architecture/plugins.md) states what grelmicro promises a third-party adapter: how an unsupported algorithm fails, that result tuples grow by name, that integration signatures are frozen, and that `ClockBackend` is complete. Adding a member to a protocol breaks every implementer, so these are settled before 1.0.
* ✨ `Outbox.from_config` and `TTLCache.from_config` complete the declarative path. Every primitive that has a config class now accepts one the same way.
* ✨ `Bulkhead.from_config` accepts `uses=` to scope providers and components, which the declarative path could not do before.
* 📝 [Configuration internals](architecture/config.md) states the environment contract as one invariant plus nine rules, with a Settled table recording the assumption behind each closed decision. Written down because this surface changed nineteen times across twelve releases, every time because the contract lived nowhere.
* 📝 Publish/subscribe is a stated non-goal. The [outbox consumer](outbox/consumer.md#publishing-to-a-broker) page shows the handler publishing through FastStream, and explains why the durable half and the transport half are separate.

### Fixed

* 🐛 `SettingsValidationError` raised `IndexError` instead of rendering when the failure came from a model-level validator, which has no field location. `Lock(retry_interval=0.0001)` hit it.
* 🐛 The gate-off report told the operator to remove a kind-wide variable that names another algorithm's field. That variable is a legitimate broadcast tuning the instances it fits, so the advice would have deleted working configuration. Only an instance address carries that message now.
* 🐛 `MemoryCircuitBreakerAdapter.bind` ran any algorithm as consecutive-count instead of refusing the ones it does not implement. The three other adapters already refused.
* 🐛 The `Shield` factories ignored the environment while the bare constructor read it, and neither reported a variable set with the gate off. `Shield.slow("x")` now resolves values from the environment with the preset pinned by code.
* 🐛 A `GREL_{KIND}_{FIELD}` variable set while `GREL_ENV_LOAD` was off went unreported on a named instance. Only the instance address was checked, so the kind-wide variable that would have applied was dropped in silence. Every component was affected.
* 🐛 `reconfigure` refused the config class its own docs told you to build. An instance constructed through the environment holds a settings subclass, and the runtime-type check rejected the plain config. Every pattern was affected, not just the two gaining the environment path here.
* 🐛 `docs/config.md` said `Idempotency` sets its `ttl` in code only. It reads `GREL_IDEMPOTENCY_TTL` like every other named pattern.
* 🐛 The rate limiter backends rejected an unsupported algorithm kind with `AssertionError`, while the circuit breaker backends raised `NotImplementedError`. All of them now raise `NotImplementedError` naming the kind. Every adapter also read the provider client before checking the kind, so an unsupported kind needed a live connection to fail.

## 0.38.1 - 2026-08-15

### Added

* ✨ `grelmicro.describe` exposes the report models `Grelmicro.describe()` returns, so a caller can annotate a report without reaching into a private module. `import grelmicro` still does not pay for them. ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* ✨ `micro.health`, `micro.metrics`, `micro.outbox`, `micro.ratelimiter`, and `micro.circuitbreaker` are typed properties. Every first-party kind now keeps its type through lookup instead of resolving as `Any`. ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* ✨ Export the names public signatures already required: `LockConfig` and `TaskLockConfig` (needed by `from_config`), `Task` (accepted by `Tasks(tasks=...)` and `TaskRouter.add_task`), and the four `Log*Type` enums (accepted by `configure`). ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* ✨ `Metrics.provider`, `Metrics.prometheus_registry`, and `Trace.provider` return their OpenTelemetry and Prometheus types instead of `Any`. ([#734](https://github.com/grelinfo/grelmicro/pull/734))

### Fixed

* 🐛 `HealthChecks` never registered for live reload, so `ExternalConfig` could not retune it from a mounted ConfigMap. It inherited the reconfiguration machinery like every other component but was the only one that did not track itself. ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* 🐛 `TTLCache.get_or_set` and `Idempotency.run` awaited only coroutines, so a factory returning any other awaitable, such as a `Future`, had that awaitable stored as the cached value or the idempotent response. ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* 🐛 `TrustedProxies` accepted `max_entries=0`, which slices as `entries[-0:]` and returns the whole list, so the cap silently allowed everything it was meant to bound. Zero and negative values now raise, and `max_hops=0` stays valid. ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* 🐛 The singleton guard only inspected the incoming component, so a plain component of a singleton kind could register after the singleton. Either side declaring the kind is now enough. ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* 🐛 `CallLog.count(name=None)` matched calls that never passed `name`, because an absent key read as `None`. ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* 🐛 `ExternalConfig(reload_interval=0)` polled without pause. The interval must now be positive. ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* 🐛 `@idempotent` accepted a synchronous function that then failed at runtime, and erased the decorated return type. It now requires a coroutine function and preserves the type. ([#734](https://github.com/grelinfo/grelmicro/pull/734))
* 🐛 The `CircuitBreaker.consecutive_count` docstring claimed the bare constructor reads environment variables. No circuit breaker path does. ([#734](https://github.com/grelinfo/grelmicro/pull/734))

## 0.38.0 - 2026-08-15

### Breaking

* 💥 The bare `GREL_{PATTERN}_` prefix is now the default for every instance of a pattern, not just the default instance. `GREL_LOCK_LEASE_DURATION=60` used to configure `Lock("default")` alone. It now sets the lease for every `Lock` that does not declare its own `GREL_LOCK_{NAME}_LEASE_DURATION`. A twelve-lock service tunes one variable instead of twelve. An app that relied on the bare variable reaching only the default instance must move that value to `GREL_LOCK_DEFAULT_...`, or accept the wider reach. ([#733](https://github.com/grelinfo/grelmicro/pull/733))

### Added

* ✨ `micro.describe()` returns a report of what the app is wired with: every component, its backend, the provider it borrows, and the checks that passed. Credential-like values are masked. `python -m grelmicro check app:micro` renders it and exits non-zero on a failing check, so CI can gate on the wiring. ([#733](https://github.com/grelinfo/grelmicro/pull/733))
* ✨ A provider report names the kinds it **declines**, not only the ones it serves. `uses=[redis]` leaving the outbox unwired was silently swallowed as a `NotImplementedError`, and is now the first thing the report shows. ([#733](https://github.com/grelinfo/grelmicro/pull/733))
* ✨ `micro.install(app)` resolves the framework through a new `grelmicro.integrations` entry-point group instead of sniffing attributes. A third-party package can now ship an integration, and a `FastAPI` subclass declared in your own package resolves correctly because the lookup walks the class's MRO. ([#733](https://github.com/grelinfo/grelmicro/pull/733))
* ✨ `micro.fake()` swaps every backed component onto an in-process store for a block, so a test runs the real code paths against real primitives with no Redis and no Postgres. A fixture can now open the app you actually ship and fake only its backends. ([#733](https://github.com/grelinfo/grelmicro/pull/733))
* ✨ `micro.get(Cache)` keeps the component type. Pass the class to resolve typed, the kind string to resolve a third-party component as `Any`. `micro.get("cache")` and `micro.<kind>` are unchanged. ([#733](https://github.com/grelinfo/grelmicro/pull/733))
* ✨ Every startup diagnostic carries a stable code, such as `backend-scope`. The code trails the message, travels as a `diagnostic` field on the log record, and links to a section in the new [Diagnostics](diagnostics.md) reference. Each warning also gets its own category (`BackendScopeWarning`, `EnvLoadOffWarning`, ...) under `GrelmicroConfigWarning`, so one diagnostic is silenced by category without matching message text and without silencing the rest. ([#733](https://github.com/grelinfo/grelmicro/pull/733))

### Fixed

* 🐛 A bare backend matching two protocols resolved by the order of two `if` statements. `runtime_checkable` compares member names only, so every `CircuitBreakerBackend` also matched `RateLimiterBackend`, and swapping the checks would have silently registered every breaker as a rate limiter. The most specific protocol now wins, and a backend matching two unrelated protocols raises `AmbiguousBackendError`. ([#733](https://github.com/grelinfo/grelmicro/pull/733))
* 🐛 A `TypeError` raised inside a zero-argument `__init__` was reported as "needs constructor arguments", suggesting a fix that could not work. The arity check now reads the signature before calling, so the real error propagates untouched. ([#733](https://github.com/grelinfo/grelmicro/pull/733))

## 0.37.4 - 2026-08-14

### Fixed

* 🐛 Drop the generic parameter from the `asyncpg.Connection` annotations in the Postgres outbox adapter. `asyncpg.Connection` is not generic, so `typing.get_type_hints` on `PostgresOutboxAdapter` raised `TypeError: type 'Connection' is not subscriptable`. Only deferred annotation evaluation kept it from raising at import. ([#731](https://github.com/grelinfo/grelmicro/pull/731))

### Docs

* 📝 Let the demo publish a port other than 8000 with `DEMO_PORT`. `just demo-smoke` now picks a free port on its own, and `just demo` refuses to start when the port is taken. A local port-forward on 8000 used to answer the probes in the demo's place, because it binds the loopback address while the container runtime binds the wildcard, so both start and neither reports a conflict.

## 0.37.3 - 2026-08-14

### Added

* ✨ Build the cache serializer from the type parameter. `TTLCache[User](ttl=300)` serializes with `PydanticSerializer(User)`, so the model is named once instead of twice. `TTLCache()` and `TTLCache[bytes]()` still store raw bytes, and so does a type parameter Pydantic cannot adapt. ([#684](https://github.com/grelinfo/grelmicro/issues/684))
* ✨ Accept a type wherever a serializer is accepted. `micro.cache.ttl(ttl=300, serializer=User)` and `Idempotency("http", serializer=Response)` build the `PydanticSerializer`, which is the way in for a factory that has no type parameter to read. ([#684](https://github.com/grelinfo/grelmicro/issues/684))

### Changed

* ✨ `Idempotency[Response]` stores responses with `PydanticSerializer(Response)` and replays the model itself. It used to store JSON, which cannot even encode a Pydantic model, so the typed form raised on the first response it was given. `Idempotency("http")` without a type parameter still stores JSON. ([#684](https://github.com/grelinfo/grelmicro/issues/684))

### Docs

* 📝 Return a typed value in every example. The README, the guides, the snippets, and the demo app returned `dict`, which read as untyped scripting rather than a type-safe library. Each one now returns a Pydantic model, a plain `str`, or an `int`, whichever is shortest for the point it makes. ([#679](https://github.com/grelinfo/grelmicro/issues/679))

## 0.37.2 - 2026-08-13

### Changed

* 📝 Split the six longest guide pages so each one answers a single question. Cache, Idempotency, Coordination, Outbox, Logging, and Providers are now sections with an index page and one page per topic. The top-level URLs are unchanged. ([#681](https://github.com/grelinfo/grelmicro/issues/681))
* 📝 Move Redis connection settings off the cache page and onto [Redis and Valkey](providers/redis.md). A pattern page says which backends work and links out. ([#681](https://github.com/grelinfo/grelmicro/issues/681))
* 📝 Move the logging benchmark table to [Benchmarks](benchmarks.md), next to every other measurement. ([#681](https://github.com/grelinfo/grelmicro/issues/681))

### Fixed

* 📝 Fail the docs build on a link whose anchor no longer exists. `mkdocs build --strict` caught a missing file but let a moved heading through. ([#681](https://github.com/grelinfo/grelmicro/issues/681))
* 📝 Render the ten snippets that no page included, and delete five that nothing needed. A test now fails on a snippet no page renders. ([#681](https://github.com/grelinfo/grelmicro/issues/681))

## 0.37.1 - 2026-08-13

### Added

* ✨ Add `ValkeyConfig`, which accepts Valkey's own URL schemes. `ValkeyProvider` reads `valkey://` in the constructor and in `VALKEY_URL`, but `from_config` took a `RedisConfig`, which refuses those schemes, so the one path that could not name the server was the config object. `from_config` still takes a `RedisConfig`. ([#718](https://github.com/grelinfo/grelmicro/issues/718))

### Fixed

* 🐛 Validate a URL passed to a provider exactly as one read from the environment. `RedisProvider("anything://host")` handed the string to redis-py and failed with its `ValueError`, while `REDIS_URL` was checked against the provider's own URL type and raised `RedisProviderConfigError`. Both paths now validate against one type, so they accept the same URLs and fail the same way, and `PostgresProvider` does too. A URL that a client library used to accept and the URL type refuses, such as a host-less authority, now raises at construction. ([#718](https://github.com/grelinfo/grelmicro/issues/718))
* 🐛 Carry the Sentinel password through `ValkeyProvider.from_config`. It was dropped, so a Valkey Sentinel built from a config connected to the Sentinel servers unauthenticated while the same config on `RedisProvider` authenticated. ([#718](https://github.com/grelinfo/grelmicro/issues/718))

## 0.37.0 - 2026-08-11

### Breaking

* 💥 Settle on **Component** as the one word for app-level wiring. `RateLimiterRegistry` becomes `RateLimiterComponent` and `CircuitBreakerRegistry` becomes `CircuitBreakerComponent`. Neither ever registered anything: each wraps one backend, so the name borrowed a contract it did not honor. Update `uses=[...]` and imports. ([#682](https://github.com/grelinfo/grelmicro/issues/682))
* 💥 `health_router(registry=...)` is now `health_router(component=...)`, matching `metrics_router(component=...)`. ([#682](https://github.com/grelinfo/grelmicro/issues/682))

### Added

* ✨ Refuse to start when a backend cannot keep the promise its component makes. Declare the tier with `GREL_ENVIRONMENT` or `Grelmicro(environment=...)`, and in `production` or `staging` a `Coordination` or `Outbox` bound to a memory or SQLite backend raises `BackendScopeError` before the first connection opens. A lock that excludes nothing the moment a second replica starts used to say nothing at all. ([#683](https://github.com/grelinfo/grelmicro/issues/683))
* ✨ Add `scope` to every adapter and `requires=` to every component that holds a backend. A backend provides a scope (`process`, `host` or `cluster`), a component requires one, and `Coordination(memory, requires="process")` declares a single-process deployment instead of muting a check. `RateLimiterComponent(redis, requires="cluster")` reads the other way and fails the day someone points it at memory. ([#683](https://github.com/grelinfo/grelmicro/issues/683))
* ✨ Report the same finding as a warning on two channels when no tier is declared, and stay silent in `development` and `test`. A value naming no tier, such as `preprod`, warns and reads as undeclared, so a fleet with its own tier names keeps booting and `prodution` is loud instead of silent. ([#683](https://github.com/grelinfo/grelmicro/issues/683))
* ✨ Add `micro.check_backends()`, which answers for production from a process that declares something else, so a test catches the wiring before a pod does. It raises `BackendScopeError` naming every binding that does not hold. ([#683](https://github.com/grelinfo/grelmicro/issues/683))
* ✨ Set the OpenTelemetry `deployment.environment.name` resource attribute from the declared tier, so one variable gates the check and names the environment in every trace. ([#683](https://github.com/grelinfo/grelmicro/issues/683))
* ✨ Read Valkey's own URL schemes wherever a Redis scheme works. `valkey://`, `valkeys://`, `valkey+sentinel://` and `valkey+cluster://` are accepted by `ValkeyProvider` in the constructor and in `VALKEY_URL` alike, so a deployment can name the server it runs. The URL keeps the scheme you wrote, so logs and errors name that server too. `RedisProvider` keeps the `redis` schemes only. ([#716](https://github.com/grelinfo/grelmicro/issues/716))

### Fixed

* 🐛 Register the read-write lock adapters under an entry-point group, like every other component kind. Without one, `readwritelock` short names resolved to nothing and a third-party adapter had nowhere to register. ([#714](https://github.com/grelinfo/grelmicro/issues/714))
* 🐛 Add `MemoryProvider.outbox()`. The memory outbox adapter ships and the capability matrix lists it, but the provider had no factory for it, so `Outbox(MemoryProvider())` raised while every other kind resolved. The SQL staging settings (`table`, `auto_migrate`, `notify`) are accepted and ignored, since messages live in a dict. ([#714](https://github.com/grelinfo/grelmicro/issues/714))
* 🐛 Wrap a bare read-write lock or schedule backend into its Component. `uses=[RedisReadWriteLockAdapter()]` registered no Component at all, so the backend was lifecycled, resolved by nothing, and the pattern failed on first use. Every coordination backend now wraps into the slot it belongs to. ([#712](https://github.com/grelinfo/grelmicro/issues/712))
* 🐛 Wire the read-write lock from a bare Provider. `Grelmicro(uses=[redis])` registered a `Coordination` holding the lock, election and schedule backends and left the read-write lock unset, so `ReadWriteLock` failed on first use with a message telling you to pass the provider you had already passed. The default Component now wires every coordination backend, and one list drives the wiring, the Provider discovery and the backend scope check, so the next backend added reaches all three. ([#710](https://github.com/grelinfo/grelmicro/issues/710))
* 🐛 Adopt a Provider that only a read-write lock backend borrows. `Grelmicro` walks a `Coordination` to find the Providers its backends borrow, and the read-write lock was missing from that walk, so `Coordination(rwlock=...)` with a Provider left out of `uses=` started clean and then raised `OutOfContextError` on first use. Pool sharing and open-ordering missed it the same way. ([#707](https://github.com/grelinfo/grelmicro/issues/707))
* 🐛 Cover uvicorn's takeover on every logging backend. `stdlib`, `structlog`, and `loguru` all hand uvicorn's own loggers the matching formatter, so one process emits one format whichever backend runs the app, and each is now tested. ([#705](https://github.com/grelinfo/grelmicro/issues/705))
* 🐛 Read a record as a request only when it is one. `UvicornAccessFormatter` split any record carrying five or more positional arguments, so an application record reaching it through a shared handler was rendered as a request line and lost its message. It now splits a record that carries uvicorn's access message, or that comes from uvicorn's access logger, and formats anything else whole. ([#705](https://github.com/grelinfo/grelmicro/issues/705))
* 🐛 Keep a log record readable after uvicorn's access formatter has seen it. `UvicornAccessFormatter` split the request fields by rewriting `msg` and `args` on the record itself, so any record carrying five or more positional arguments reached every later reader as `"%s %s %s"`: a second handler on the same logger, a queue listener, or a test reading `caplog`. The split now runs on a copy. ([#705](https://github.com/grelinfo/grelmicro/issues/705))

### Docs

* 📝 Say that a bare Provider registers every kind it serves except `outbox`, which carries handlers and a relay and is built where those are declared. Four docstrings and the wiring guide claimed every kind. ([#710](https://github.com/grelinfo/grelmicro/issues/710))
* 📝 Open every feature example on a real backend. [First Steps](first-steps.md), [Cache](cache/index.md), [Idempotency](idempotency/index.md), and [Coordination](coordination/index.md) all started on the memory provider with a note that it runs as-is, so the memory backend read as the normal choice. It is not: a distributed lock on memory gives no mutual exclusion the moment a second replica starts. Each page now starts on Redis and names the extra to install. [First Steps](first-steps.md) adds the one command that runs it. ([#680](https://github.com/grelinfo/grelmicro/issues/680))
* 📝 Keep memory where it belongs and say why it is there. It stays on the [testing](testing.md) page, in the backend tabs, in the provider reference, and in the landing example that is about a process-local rate limiter. The cache backend tabs led with Memory and now lead with Redis. ([#680](https://github.com/grelinfo/grelmicro/issues/680))
* 📝 Show the shortest correct wiring. `Grelmicro(uses=[redis])` registers a Component for every kind the Provider serves, and a bare backend is wrapped for you, so the landing page, the providers guide, and the resilience snippets no longer name a Component to do what the Provider already does. The Component classes now appear only where they are needed: a second named instance and `micro.override(...)`. ([#682](https://github.com/grelinfo/grelmicro/issues/682))
* 📝 Drop "Registry" from the mental model. [First Steps](first-steps.md) offered "Component or Registry" as one bullet with two names, and the word lingered in the health, rate limiter, and architecture pages. ([#682](https://github.com/grelinfo/grelmicro/issues/682))
* 📝 Fix the `Component` protocol docstring. It illustrated the protocol with a `Tasks` class carrying `kind = "task"`, but `Tasks` is a plain async context manager and no such kind exists. `Grelmicro.get` listed that kind too. ([#682](https://github.com/grelinfo/grelmicro/issues/682))
* 📝 Rewrite the [roadmap](roadmap.md) as direction instead of a feature list. It was a list of named features under **Next** and **Later**, which is what the issue tracker already is, so it went stale the day anything shipped: it still offered the FastAPI `Idempotency-Key` integration, the FastStream integration, and the transactional outbox as future work, all three of which ship. It now describes seven directions, names a few concretes under each as illustration, and points at the tracker once for the queue. Nothing is duplicated, so nothing falls out of sync. ([#647](https://github.com/grelinfo/grelmicro/issues/647))
* 📝 Stop framing the roadmap around a 1.0 that is not on the calendar. It opened with "post-1.0 items" while the project runs on `0.x`, and split into **Next** and **Later**, which read as release buckets without being any. Direction has no buckets, so both are gone. ([#647](https://github.com/grelinfo/grelmicro/issues/647))
* 📝 Correct the rate limit header standard. The docs cited RFC 9211, which defines `Cache-Status` and has nothing to do with rate limits. The IETF fields are an [Internet-Draft](https://datatracker.ietf.org/doc/draft-ietf-httpapi-ratelimit-headers/) that now defines `RateLimit` and `RateLimit-Policy` with `q`, `r`, and `t` parameters, not the `RateLimit-Limit` / `-Remaining` / `-Reset` names the [Rate Limiter](resilience/rate-limiter.md#result-fields) table showed. The table matches the draft and shows a real response. ([#647](https://github.com/grelinfo/grelmicro/issues/647))
* 📝 Match the README module table to what ships. Resilience listed two patterns out of seven, Cache and Coordination did not name Valkey, Cache named an adapter class instead of its backends, and Client IP was missing. The "why" line now names idempotency and metrics too. ([#647](https://github.com/grelinfo/grelmicro/issues/647))
* 📝 Keep the first README example to one idea. It ended by naming a container and a registry in the section meant to prove how little grelmicro asks for. That sentence is now a link to the example that introduces them. ([#647](https://github.com/grelinfo/grelmicro/issues/647))
* 📝 Stop [Shield](resilience/shield.md#what-shield-does-not-do) contradicting the roadmap. Hedged requests were called "not on the roadmap" while the roadmap listed them, fleet-wide retry budgets and deadline propagation read as never rather than planned, and one line said "async-only in 1.0" on a project that ships `0.x`. ([#647](https://github.com/grelinfo/grelmicro/issues/647))
* 📝 Say once, in the [documentation conventions](https://github.com/grelinfo/grelmicro/blob/main/CONTRIBUTING.md#documentation), that the roadmap holds direction and the issue tracker holds the queue. It is not in the per-pull-request checklist, because a page you touch when direction changes is not a page you check on every change. ([#647](https://github.com/grelinfo/grelmicro/issues/647))
* 📝 Make the idempotency quick start actually run. It built a `Grelmicro` app and never installed it, so the handler raised `OutOfContextError` on the first request while the page said it runs as-is. It calls `micro.install(app)` now. ([#647](https://github.com/grelinfo/grelmicro/issues/647))
* 📝 Stop claiming `RateLimitResult` carries everything an IETF rate limit header needs. It carries the per-request values. `RateLimit-Policy` describes the policy, so its window comes from the config you built the limiter with, and the [Rate Limiter](resilience/rate-limiter.md#result-fields) page now says where to read it. ([#647](https://github.com/grelinfo/grelmicro/issues/647))
* 📝 Fix the stale links and lists a reader trips over: the capability matrix pointed at a closed roadmap issue, said Memory adapters take no Provider when `MemoryProvider` ships, and listed three Providers out of five. The architecture index omitted three of its own pages, the ConfigMap page omitted YAML and TOML, the task page never mentioned cron in its own summary, and the idempotency quick start still opened with `Cache(MemoryCacheAdapter())`. ([#647](https://github.com/grelinfo/grelmicro/issues/647))

## 0.36.0 - 2026-08-09

### Breaking

* 💥 Reject a timezone abbreviation that names no zone. `GREL_LOG_TIMEZONE=CEST` used to validate and then fail at startup when `zoneinfo` could not load it. Names such as `CEST`, `PST`, `PDT`, `EDT`, `BST`, and `JST` are DST variants, not zones, and pinning one would freeze the offset year-round. Use the zone: `Europe/Zurich`, not `CEST`. Real zone names that look like abbreviations, such as `CET`, `EET`, `GMT`, `EST`, `MST`, and `HST`, keep working. ([#645](https://github.com/grelinfo/grelmicro/issues/645))
* 💥 Remove `LogTimeZoneType`. Use [`TimeZoneName`](reference/types.md) from `grelmicro.types`, which every component that takes a timezone now shares. ([#645](https://github.com/grelinfo/grelmicro/issues/645))
* 💥 Starting `Tasks` twice raises `TaskStartOperationError` instead of `TaskAddOperationError`, whose message advised calling `add_task` earlier and did not describe the mistake. ([#645](https://github.com/grelinfo/grelmicro/issues/645))
* 💥 A negative `Tasks(shutdown_timeout=...)` raises `TaskSettingsValidationError` instead of a plain `ValueError`, matching every other component. It still subclasses `ValueError`. ([#645](https://github.com/grelinfo/grelmicro/issues/645))

### Added

* ✨ Configure the task timezone once with [`Tasks(timezone=...)`](task.md#timezone), instead of repeating it on every cron task. A `TaskRouter` takes the timezone of the `Tasks` that includes it, in whatever order the wiring happens, and `TaskRouter(timezone=...)` gives one group of tasks a different clock. Nearest declaration wins: the task, then its router, then the `Tasks`. A cron task now reports its `timezone` for introspection. ([#645](https://github.com/grelinfo/grelmicro/issues/645))
* ✨ Add [`GREL_TIMEZONE`](config.md#one-timezone-for-the-whole-service), one variable saying what wall clock the service runs on. `Tasks` and `Log` both read it, and a component variable still wins, so `GREL_LOG_TIMEZONE=UTC` keeps logs on UTC under a service that schedules on local time. grelmicro ignores the POSIX `TZ` variable on purpose, since `TZ` falls back to UTC without complaint on a value it cannot parse. ([#645](https://github.com/grelinfo/grelmicro/issues/645))
* ✨ Add `TasksConfig` and `Tasks.from_config(...)`, so tasks configure like every other component. `timezone` and `shutdown_timeout` resolve from `GREL_TASK_*`. `Tasks` supports live reconfiguration of `shutdown_timeout`. `timezone` is startup-only, and an attempt to change it from a mounted ConfigMap is reported rather than applied. ([#645](https://github.com/grelinfo/grelmicro/issues/645))
* ✨ Log timestamps carry their UTC offset in the `TEXT` and `PRETTY` formats, rendered as `Z` for UTC. Without it, a non-UTC log timezone made the repeated hour after a daylight saving transition read as though time ran backwards. `JSON` and `LOGFMT` already carried the offset. ([#645](https://github.com/grelinfo/grelmicro/issues/645))
* ✨ Add [`ReadWriteLock`](coordination/read-write-lock.md), a distributed lock that lets every reader in at once and keeps writers alone. `lock.read` and `lock.write` are two views of one lock, each with `acquire`, `acquire_nowait`, `extend`, `release`, and a `from_thread` adapter. It is writer-preferring: a writer that finds readers in the way records an intent, so readers arriving after it wait and writers never starve. Every holder has its own lease, so a reader that died is reaped by the next acquire instead of blocking a writer until a shared expiry fires. `ReadGuard` and `WriteGuard` are distinct types, so a function that writes can demand the write guard in its signature, and reading a token from a spent guard raises `LockNotOwnedError` instead of handing back a stale one. `WriteGuard.poisoned` says the previous writer's lease expired without a release, and `await guard.downgrade()` turns a write lease into a read lease with no gap for another writer. Upgrading raises `LockUpgradeError` rather than shipping a deadlock. Redis, Valkey, PostgreSQL, SQLite, Kubernetes, and Memory all ship an adapter and pass one shared conformance suite. ([#686](https://github.com/grelinfo/grelmicro/issues/686))

### Fixed

* 🐛 Import `grelmicro.log` on an image with no timezone database. `pydantic-extra-types` read the whole timezone database while defining its type, so on a distroless or scratch image the import raised `ImportError` before any timezone was configured, and an app that never touched a timezone could not start. grelmicro now validates timezone names itself, and the default `UTC` needs no timezone database at all. Any other name reports what to install. This also drops the `pydantic-extra-types` dependency. ([#645](https://github.com/grelinfo/grelmicro/issues/645))
* 🐛 Fire a cron task once when the clocks go back. A wall time the clock passes twice resolved to the second pass, which sits above the durable last-fire state, so a `30 2 * * *` task claimed the fire again and ran a second time. An ambiguous time now always resolves to its first occurrence. ([#645](https://github.com/grelinfo/grelmicro/issues/645))
* 🐛 Stop a cron task spinning through the repeated hour when the clocks go back. Inside that hour the next matching minute resolves to an instant already past, so the loop woke immediately and read the schedule backend again, for up to an hour on every worker. It now waits for the next minute instead. ([#645](https://github.com/grelinfo/grelmicro/issues/645))

## 0.35.2 - 2026-08-06

### Fixed

* 🐛 Log the ignored-variable report, so it survives a JSON log stream. A `GREL_*` variable set without `GREL_ENV_LOAD` was reported through `warnings` only, which writes plain text to stderr, so in a pod the one line explaining why `GREL_LOG_LEVEL=DEBUG` did nothing was the one line the log collector could not parse. The report now also goes to the `grelmicro` logger, which the default backend renders like every other record, with the name in a `variable` field an alert can match. A component resolves its config before logging exists, so a report made then waits and goes out as soon as logging is configured. `Log` restores the reporting state on exit along with the handlers it replaced, so a second lifecycle formats its own reports. The `GrelmicroConfigWarning` channel is unchanged. ([#676](https://github.com/grelinfo/grelmicro/issues/676))

### Docs

* 📝 Add a [Deployment](deployment.md) guide, which says `GREL_ENV_LOAD=1` out loud and puts it in the image rather than the manifest, where one copy always forgets it. Covers the log format and the probe noise, the probe endpoints, the shutdown window against `Tasks(shutdown_timeout=...)`, and a Deployment manifest that applies as it stands. ([#676](https://github.com/grelinfo/grelmicro/issues/676))
* 📝 Scope the resolution order to the `GREL_*` namespace, in [Configuration](config.md#how-a-value-is-resolved). Step 2 read as though `GREL_ENV_LOAD` gated every environment variable, which no Provider has ever obeyed: `RedisProvider()` reads `REDIS_URL` with no flag, since that name belongs to the deployment rather than to grelmicro, and a missing one fails at construction naming the variable it wanted instead of falling back to a default. [Providers](providers/index.md) says the same where a reader of the env-driven recipe will see it. ([#676](https://github.com/grelinfo/grelmicro/issues/676))

## 0.35.1 - 2026-08-06

### Upgrading

**Uvicorn's own log lines change format.** `configure()` now applies your format to uvicorn's loggers, so lines that used to look like this:

```
INFO:     127.0.0.1:54321 - "POST /orders HTTP/1.1" 200 OK
```

now match everything else your app emits, with a timestamp, a level field, and structured request fields. That is the point, but a pipeline parsing uvicorn's plain format needs updating, or the old behaviour back:

```python
configure(uvicorn_enabled=False)
```

**A misconfigured `GREL_*` variable now warns.** Setting one without `GREL_ENV_LOAD` used to pass silently and now raises `GrelmicroConfigWarning`. A suite running `-W error`, or pytest with `filterwarnings = error`, will fail on it.

Fix the configuration, which is the point of the warning:

```bash
GREL_ENV_LOAD=1          # read GREL_* variables
```

or pass the value directly, which never needs the flag:

```python
configure(format="PRETTY")
```

To keep the warning visible without failing a build, filter the category rather than the message:

```toml
filterwarnings = ["error", "ignore::grelmicro.GrelmicroConfigWarning"]
```

### Features

* ✨ Configure the Sentinel password from the environment with `<prefix>SENTINEL_PASSWORD`. Sentinel servers commonly run with their own `requirepass`, and the Bitnami Redis chart enables it by default, but nothing read that password so the Sentinel connections went unauthenticated while the data connections worked. Only `RedisProvider.sentinel(...)` carried it, and that factory takes host and port pairs rather than a URL, so an authenticated Sentinel could not be expressed as a URL at all. It applies only when set, never inferred from the data password, because `AUTH` against a server without `requirepass` fails and would break every unauthenticated deployment. Set alongside a non-Sentinel scheme it warns rather than passing silently. Also available as `sentinel_password=` on the constructor and on `RedisConfig`. ([#661](https://github.com/grelinfo/grelmicro/issues/661))
* ✨ Make uvicorn's own logs match the application format, with no log config file. Uvicorn installs its own handlers and turns propagation off, so its lines never reached the handler `configure()` sets up and one process emitted two formats, the uvicorn half carrying no timestamp, no level field and no trace context. `configure()` now reformats them. Its handlers are kept and only the formatter is replaced, so the stderr/stdout split survives and access lines keep their structured fields. Pass `uvicorn_enabled=False`, or set `GREL_LOG_UVICORN_ENABLED=false`, when uvicorn's logging is configured elsewhere such as with `--log-config`. ([#666](https://github.com/grelinfo/grelmicro/issues/666))
* ✨ Quiet health probe access logs with `ProbeFilter`. Attach it to the access logger the same way as `DuplicateFilter` and `RateLimitFilter`. Kubernetes polls `/livez`, `/readyz` and `/healthz` every few seconds forever, and the access log reported each one, so a healthy pod logged almost nothing else. Suppressing them took a `logging.Filter` that reflected on the shape of uvicorn's access record. Only responses below `400` are dropped, so a readiness check that starts refusing traffic still appears. Paths match by suffix, so `health_router(prefix=...)` needs no configuration, and `paths=` covers other polled endpoints. ([#667](https://github.com/grelinfo/grelmicro/issues/667))

### Fixed

* 🐛 Keep the log line when a field cannot be serialized. An `extra={"url": httpx.URL(...)}` raised `TypeError` out of the formatter, so one unusual value destroyed the record and every field beside it. A value JSON has no representation for is now written as its `repr`, on both the stdlib and orjson paths. Elsewhere serialization still raises, because a cache value that cannot round-trip is a real error. ([#666](https://github.com/grelinfo/grelmicro/issues/666))
* 🐛 Set `record.message` when formatting, as `logging.Formatter` does. These formatters build their own mapping instead of calling up, so anything reading `record.message` afterwards saw an attribute that was never set, including pytest's `caplog` and any handler that formats a record twice. ([#666](https://github.com/grelinfo/grelmicro/issues/666))
* 🐛 Open a Provider before the Component that borrows it, whatever order they are listed in. A Provider left out of `uses=` was already discovered and inserted ahead of its Component, but one listed *after* it only got a warning and then failed on startup with `OutOfContextError`, so listing a Provider was worse than omitting it. Both cases are now reordered the same way: `uses=` says what the app is made of, and grelmicro opens it in dependency order. `Grelmicro(strict=True)` still raises `LifecycleOrderError`, for callers who want the list they wrote to be the list that runs. ([#665](https://github.com/grelinfo/grelmicro/issues/665))
* 🐛 Say so when a `GREL_*` variable is set but not applied. Environment-driven configuration is opt-in behind `GREL_ENV_LOAD`, so a documented variable such as `GREL_LOG_FORMAT` was read by nobody and the default applied with nothing reported. It now raises `GrelmicroConfigWarning` once, naming the variable and the flag. It is its own category so it can be filtered precisely, without silencing every `UserWarning` and without matching on message text, the way pytest ships `PytestConfigWarning`. Only the exact names a config declares are matched, never the prefix, because Kubernetes injects `{SVCNAME}_SERVICE_HOST` for every Service and a prefix sweep would warn on every pod start. An explicit `env_load=False` is a decision and stays silent. ([#662](https://github.com/grelinfo/grelmicro/issues/662))

### Docs

* 📝 Teach how a value is resolved, in [Configuration](config.md#how-a-value-is-resolved). Keyword arguments, environment behind `GREL_ENV_LOAD`, and a file through `ExternalConfig`, with a local development recipe that does not need exported variables. Says plainly that `ExternalConfig` reconfigures live components and not `Log`, so log format in local development comes from `configure(...)` or a loaded `.env`. ([#662](https://github.com/grelinfo/grelmicro/issues/662))
* 📝 Say why orjson is not selected just because it is installed. The two serializers disagree on some payloads: `NaN` and `Infinity` become `null`, and a non-string dict key raises instead of being coerced. Auto-selecting on importability would let an unrelated dependency change what logs say, or turn a working log call into an exception. The choice stays explicit, and the reasoning is now written down. ([#667](https://github.com/grelinfo/grelmicro/issues/667))
* 📝 Put the opt-in warning above every environment variable table, written once and included, so a reader who lands on a module page from a search engine sees it without following a link. The logging page also no longer claims every knob is an environment variable without saying when they are read. ([#662](https://github.com/grelinfo/grelmicro/issues/662))

## 0.35.0 - 2026-08-05

### Upgrading

**`/healthz` stopped sending null fields.** A check that passed no longer carries `error`, and a check with no details no longer carries `details`.

```diff
-{"status": "ok", "critical": true, "error": null}
+{"status": "ok", "critical": true}
```

A consumer that reads `error` unconditionally needs to treat it as absent:

```python
error = check.get("error")  # None when the check passed
if error is not None:
    alert(name, error)
```

A failing check still carries `error`, and `status` and `critical` are still on every entry, so a dashboard reading those needs no change.

**A `HealthChecks` no longer removes your backends.** Listing any Component used to switch provider auto-registration off entirely, so an app that added health checks lost its cache and locks with no warning. If you listed components explicitly only to work around that, the short form works now:

```diff
-micro = Grelmicro(uses=[
-    Coordination(redis), Cache(redis), RateLimiterRegistry(redis),
-    CircuitBreakerRegistry(redis), tasks, health,
-])
+micro = Grelmicro(uses=[redis, tasks, health])
```

Explicit components still win for their own kind, so mixed wiring keeps working untouched. Two or more providers still fill no defaults, so `HealthChecks(auto_health=True)` across several providers is unchanged.

**Redis credentials split across two variables now work.** `REDIS_PASSWORD` next to a `REDIS_URL` was read and then dropped, so the client connected unauthenticated. If you worked around that by building the provider from explicit settings, the plain form is enough again:

```diff
-provider = RedisProvider.sentinel(
-    sentinels=[("host", 26379)], service_name="mymaster", password=settings.password
-)
+provider = RedisProvider()
```

```bash
REDIS_URL=redis+sentinel://a:26379,b:26379/mymaster/0
REDIS_PASSWORD=...
```

That URL is the second half: `redis+sentinel://` and `redis+cluster://` are now accepted from the environment and from `RedisConfig`, including the multi-host form, so the topology no longer has to be hard-coded to be expressible.

One combination newly raises instead of passing silently: a URL that already carries credentials **and** a separate `REDIS_PASSWORD`. Keep the password in one place. The same applies to `VALKEY_*`.

### Breaking

* 💥 Back off per kind instead of disabling every provider default. Listing any Component used to turn provider auto-registration off entirely, so adding a `HealthChecks` silently removed the cache and the locks and the first `Lock("cart")` raised, naming the lock rather than the health registry that caused it. A Component now claims its own kind and the Provider fills the rest, which reads as one sentence: explicit wins, the Provider fills the rest. A Component of a kind no Provider serves (`HealthChecks`, `Log`, `Trace`) claims nothing and suppresses nothing. Two or more Providers still fill no defaults, since neither can be the default for a kind they both serve, so `HealthChecks(auto_health=True)` across several Providers is unchanged. ([#655](https://github.com/grelinfo/grelmicro/issues/655))
* 💥 Leave `error` and `details` out of a `/healthz` check that has neither. A passing check sent `"error": null` on every poll, and with details enabled it sent `"details": null` too, so the highest-frequency response in the service spent bytes reporting that nothing happened. A passing check is now `{"status": "ok", "critical": true}`, and a failing one still carries its `error`. The OpenAPI schema types both fields as a plain string and object instead of promising a nullable value that never arrives. Read an absent `error` as a pass. A consumer that required the key needs updating. ([#649](https://github.com/grelinfo/grelmicro/issues/649))

### Features

* ✨ Skip a `None` entry in `Grelmicro(uses=[...])` and `Bulkhead(uses=[...])`. A component registered only for one backend now stays a plain expression, `uses=[Log(), redis if backend == "redis" else None]`, instead of a star-unpacked conditional or a helper function. `micro.use(None)` still raises, because a single call can be guarded with `if`. ([#646](https://github.com/grelinfo/grelmicro/issues/646))
* ✨ Export `Usable`, the type of everything `uses=` accepts. Building the list in a variable did not type-check, because `Component` was the only exported name and a `Provider` is not a `Component`. Annotate it `list[Usable]` and append either. ([#646](https://github.com/grelinfo/grelmicro/issues/646))

### Fixed

* 🔒 Apply `REDIS_PASSWORD` to a `REDIS_URL` that carries no credentials. The password was read, validated and then dropped, so the client connected unauthenticated and the first command failed with `NOAUTH`, pointing at Redis rather than at the configuration. Host in a ConfigMap and password in a Secret is the shape the config docs recommend, and it was the one shape that did not work. A URL that already carries credentials plus a separate password now raises instead of silently preferring one, since the two can disagree. ([#653](https://github.com/grelinfo/grelmicro/issues/653))
* 🐛 Accept `redis+sentinel://` and `redis+cluster://` from `REDIS_URL`, `RedisConfig`, and `VALKEY_URL`. The environment and `from_config` paths validated against a stricter type than the constructor, so the topology that most needs environment configuration was the one that could not be expressed there. Multi-host authorities such as `redis+sentinel://a:26379,b:26379/mymaster/0` validate too. All three paths now share one URL type, so they cannot drift apart again. ([#654](https://github.com/grelinfo/grelmicro/issues/654))
* 🐛 Restore the component registry when an `override(...)` component fails to open. The registry was mutated one component at a time before the restore was armed, so a mock that raised on `__aenter__` stayed installed for the rest of the `async with micro:` block. The next lookup resolved the broken mock instead of the real component, with nothing reporting it, which in a session-scoped fixture leaked into every later test. ([#651](https://github.com/grelinfo/grelmicro/issues/651))
* 🐛 Instantiate a bare class passed to `Bulkhead(uses=[...])`. The parameter documented the same shape as `Grelmicro(uses=[...])`, which accepts a class with no parens, but the bulkhead entered the class object itself and failed on startup. ([#646](https://github.com/grelinfo/grelmicro/issues/646))
* 🐛 Reject `micro.use(None)` with a message naming the fix. It appended `None` to the item list and failed later inside the app lifecycle, pointing at nothing. ([#646](https://github.com/grelinfo/grelmicro/issues/646))

### Docs

* 📝 Show how to register a component conditionally, in [Wiring an App](wiring.md#register-something-conditionally). Covers the inline `None` entry, the `Usable`-annotated list, and how a Provider registers differently through `use` than inside `uses=`. ([#646](https://github.com/grelinfo/grelmicro/issues/646))
* 📝 Add a Providers recipe for taking the managed connection and nothing else. Application state that is not a cache, a lock, or a rate limiter is still yours to read and write through `provider.client`, with the lifecycle already handled. ([#646](https://github.com/grelinfo/grelmicro/issues/646))
* 📝 Document the `/healthz` report body, with a passing and a failing check side by side. ([#649](https://github.com/grelinfo/grelmicro/issues/649))
* 📝 Keep adapter classes out of the examples a first-time reader meets. The guide opened with `MemoryLeaderElectionAdapter()` and `Cache(MemoryCacheAdapter())` before the reader had any reason to know what an adapter is. Every quick start now names a provider once, `uses=[MemoryProvider()]` or `uses=[redis]`, and the pattern follows with no wiring in sight. Adapter references in the snippets went from 56 to 8, and the 8 that remain are Kubernetes and the outbox memory backend, where choosing a backend is the subject. Nothing about the API changed, so no code needs updating. ([#644](https://github.com/grelinfo/grelmicro/issues/644))

## 0.34.3 - 2026-08-05

### Security

* 🔒 Point client address identity checks at `forwarded` instead of `degraded`. `degraded` is False for `UNTRUSTED_PEER`, so one mistyped CIDR in `TrustedProxies` left every request carrying the proxy's own address, and the guard the docs recommended admitted it. The private network gate in the health docs then showed details to everyone, which is the bypass `degraded` was added to close. `forwarded` is True for `RESOLVED` alone, so it refuses that request. The docstrings and the reason table now say which outcomes mean the peer is the caller and which mean the address is one of your own proxies. If nothing fronts your app, `forwarded` is never True and there is nothing to gate on, so read [which check to use](security/clientip.md#which-check-to-use) before copying the new guard into a direct deployment. ([#636](https://github.com/grelinfo/grelmicro/issues/636))

### Features

* ✨ Log an untrusted peer that sends a non-empty `X-Forwarded-For` while `TrustedProxies` is not empty. That combination is either a caller sending the header directly or a proxy of yours missing from the trusted set, and the misconfiguration had no other symptom. The `grelmicro.clientip` logger gets one line per peer, for at most eight peers, so a busy proxy cannot flood it and a caller probing the header cannot take the line your own proxy needs. ([#636](https://github.com/grelinfo/grelmicro/issues/636))
* ✨ Cache an async generator with `@cached`. Iterating the decorated producer streams its items and stores the assembled list once it finishes, and `collect()` reads that same entry whole, so a streaming endpoint and a buffered one share one producer, one key and one execution. Only a completed sequence is stored, so a reader that stops early and a producer that raises part way both leave the key untouched rather than publishing a truncated result. ([#501](https://github.com/grelinfo/grelmicro/issues/501))

### Fixed

* 🐛 Report a truncated forwarded chain as `TOO_MANY_ENTRIES`. The reason existed but was never returned. A header longer than `max_entries` whose read window held only trusted proxies came back as `CHAIN_EXHAUSTED`, which claims every entry was seen. ([#636](https://github.com/grelinfo/grelmicro/issues/636))
* 🐛 Stop `@cached` hanging on a generator function. An async generator is not a coroutine function, so it took the sync wrapper, which blocks its own thread waiting on the cache loop. Decorating one wedged the event loop on the first call, with no error. Async generators are now supported, and a sync generator raises at decoration time, since it yields its items once and a cached one would replay as empty. ([#501](https://github.com/grelinfo/grelmicro/issues/501))

## 0.34.2 - 2026-08-02

### Security

* 🔒 Refuse an idempotency key that cannot separate one caller from another. A `key_maker` reading a value that was not set yet folded `None` into the key, so every caller shared one entry and could replay each other's stored response, while the request still answered `200`. A key that is partly missing does not fail, it merges, and the widening was invisible. `IdempotencyMiddleware` now raises `IdempotencyKeyMakerError` when the key is empty, drops the client's key, or carries an unresolved `None`.
* 🔒 Stop the multi-tenant `key_maker` example reading an unauthenticated header. It took the tenant from `X-Tenant`, which the client sets, so a caller could name the tenant whose entry they read. It now folds in an authenticated identity, uses a separator an identity cannot contain, and raises rather than building a partial key. The docs also say plainly that a client address is not a tenant identity, because carrier-grade NAT puts many subscribers behind one.

### Docs

* 📝 Say that a `key_maker` reading the scope needs its source middleware outside `IdempotencyMiddleware`. `ClientAddressMiddleware` added the wrong way round leaves `client_address` unset when the key is built, so the key folds in `None`, every caller shares one entry, and the request still answers `200`. A key that looks like it separates callers and does not is worse than no `key_maker` at all.
* 📝 Warn that a mounted sub-application does not fail loudly. A mount is an ordinary call in the same task, so the host's request scope is still bound inside it. A sub-application that forgot `install` therefore resolves against the host's components rather than raising, and two applications that look isolated share one store with nothing reporting it. `check_ambient_binding` catches it, per app.

### Internal

* 👷 Run the Python matrix in the release preflight. `just release-check` tested only the primary Python, so 0.34.0 passed every check it ran and still failed its release on 3.14, which burned the version. The new `just test-matrix` runs the unit and integration tiers on every other Python in the matrix, and reads that list out of the workflow so the preflight cannot drift away from what CI runs.

## 0.34.1 - 2026-08-02

### Internal

* ✅ Stop the release matrix failing on tests that were racing their own lease. Two runs of the 0.34.0 release failed on Python 3.14, each on a different test. A leader election test tripped a 5s per-test timeout, and a lock test asserting `extend()` keeps its fencing token got a fresh one instead, because the 10 ms lease had already lapsed and `extend` re-acquired. Neither was a product bug: 3.14 runs the modules about twice as slow as 3.12, on a runner already oversubscribed by `-n auto`. The affected tests now use the generous-lease fixture the file already had for this, and the timeout that only guards against hangs is generous enough to survive the matrix.

## 0.34.0 - 2026-08-02

Tagged but never published. The release run failed on the Python 3.14 matrix
before the publish step, so this version does not exist on PyPI. Everything
below ships in 0.34.1.

### Breaking

* 💥 Refuse `@cached` on a method unless it names its key. The default key is the `repr()` of every argument, and on a method that includes `self`, which was wrong in both directions: two instances whose `repr()` matched shared one entry, so a call on one returned the other's value, and an instance using the default `repr()` carried a memory address, so its key changed on every restart. Neither said anything. Decorating a method without `key=` or `key_maker=` now raises `TypeError` at decoration time. Pass a key naming what identifies the entry, such as `key="repo:{user_id}"`. ([#600](https://github.com/grelinfo/grelmicro/issues/600))

### Fixed

* 🐛 Keep the grelmicro request scope outside every other middleware. `IdempotencyMiddleware` had to be added before `micro.install(app)`, and the wrong order raised nothing at setup, so the first failure arrived in production from a client that actually sent `Idempotency-Key`. `install` now places the binding middleware outermost when the stack is built, so either order works, and reads the placement back on startup so a stack that still ends up wrong raises `AmbientBindingError` at boot. ([#599](https://github.com/grelinfo/grelmicro/issues/599))
* 🐛 Start more than one worker against a fresh Postgres. `CREATE TABLE IF NOT EXISTS` checks and creates in two steps, so two workers starting together both passed the check and one crashed on the row type the table creates. Every Postgres adapter now installs its schema under an advisory lock, as the outbox already did. ([#595](https://github.com/grelinfo/grelmicro/issues/595))
* 🐛 Give each worker of a pre-fork server its own coordination identity. `gunicorn --preload` builds the application once and forks, so every child inherited the identity generated in the parent. Two workers presented the same lock token, and every child read the leader record holder as itself, so all of them led at once. A child now appends its own random suffix. `uvicorn --workers N` spawns instead of forking and is unaffected. ([#595](https://github.com/grelinfo/grelmicro/issues/595))
* 🐛 Report a task fire that never ran. `grelmicro.task.runs` only counted fires that reached the body, so a schedule backend or a lock that stopped answering left no metric at all and looked exactly like a task with nothing due. A fire now always lands on the counter: `coordination_error` when coordination failed, `missed` when no worker ran it, and `skipped` when a peer handled it. The bare total counts more than it did, so read the [migration note](migration.md#0-34-task-run-outcomes) if a chart treats it as the run rate. ([#605](https://github.com/grelinfo/grelmicro/issues/605))
* 🐛 Warn when a cron fire is dropped for coming back too late. Past `misfire_grace_seconds` the fire was skipped with no log and no metric, so a task that never replayed said nothing at all. ([#605](https://github.com/grelinfo/grelmicro/issues/605))
* 🐛 Record a fire that never reached the body on `last_fire`. An introspection endpoint reading it during a coordination outage reported the previous successful fire and looked healthy. ([#605](https://github.com/grelinfo/grelmicro/issues/605))

### Internal

* 👷 Add `just` recipes for the release path. `just release-check <version>` runs what the Release workflow runs, before the tag exists, so a failure costs nothing rather than burning an immutable tag. `just verify-release <version>` downloads a published wheel and sdist and verifies build provenance for each, which turns the SLSA Build Level 2 badge into something anyone can check. `just release-notes <version>` prints the changelog section the GitHub Release body should hold. ([#584](https://github.com/grelinfo/grelmicro/issues/584))
* ✅ Pin both sides of the span exception check, so the coverage gate stops failing at random. Only one side had a test of its own. The other was covered whenever some unrelated test happened to raise inside a non-recording span, which depends on the order `pytest-randomly` picks, so a run could report `_span.py` at 96% and fail `--fail-under=100` on a pull request that changed nothing near it.
* 🧪 Verify the Patterns across real process boundaries. A new multiprocess tier races worker processes against Redis, so cross-process exclusion, single leadership, and the per-worker memory adapters are asserted rather than read off the code. The demo smoke stack now runs two uvicorn workers and checks the rate limit holds across both. ([#595](https://github.com/grelinfo/grelmicro/issues/595))

### Docs

* 📝 Name the hazard `env_load=False` guards against. Env reads fill every field the caller did not pass, so a config half taken from a `Settings` object silently gets the rest from the environment. A `Settings` default that differs from the environment is dropped without a word. ([#606](https://github.com/grelinfo/grelmicro/issues/606))
* 📝 Treat outbox retention as a decision the caller makes. A payload sits in the database until its row is deleted, so a single-use secret is at rest for as long as the row lives. The default deletes a delivered row, which is the safe end, but a default is not a guarantee. Pin `keep_delivered` rather than inherit it, and note that dead rows are never purged automatically. ([#607](https://github.com/grelinfo/grelmicro/issues/607))
* 📝 Say that a stored idempotent response sits at rest for `ttl`. The same audit: the middleware stores the whole response, so `ttl` is a retention window and not only a replay window. ([#607](https://github.com/grelinfo/grelmicro/issues/607))
* 📝 Correct the pre-fork guidance for coordination. It told the reader to pass an explicit `worker` identity, which every child inherits just the same, so the advice turned a likely collision into a certain one. ([#595](https://github.com/grelinfo/grelmicro/issues/595))
* 📝 Say that `Bulkhead.max_concurrent` and `Shield.max_rate` are per worker process. Both read as a deployment-wide ceiling, so four workers quietly gave the dependency four times the configured number. ([#595](https://github.com/grelinfo/grelmicro/issues/595))

## 0.33.0 - 2026-07-31

### Features

* ✨ Add `ClientAddress.degraded`, which marks a result whose address is the connecting peer rather than the caller. Anything treating the address as an identity must refuse when it is set. ([#609](https://github.com/grelinfo/grelmicro/issues/609))
* ✨ Add `grelmicro.clientip`, which resolves the real client address behind a reverse proxy. `X-Forwarded-For` is append-only, so its leftmost entry is attacker-controlled. The resolver reads the header only when the connecting peer is a trusted proxy, walks right to left, and returns the first entry no trusted proxy wrote. The trusted set is required and there is no wildcard. ([#609](https://github.com/grelinfo/grelmicro/issues/609))

### Security

* 🔒 Refuse to show health details when the client address is a fallback. Resolving alone was not enough: a forged chain that could not be believed still returned the proxy's own private address, so the `is_private` check admitted everyone again. `ClientAddress.degraded` marks every such case. ([#609](https://github.com/grelinfo/grelmicro/issues/609))
* 🔒 Stop the health-detail example from showing details to everyone behind a proxy. It gated on `request.client.host` being private, which is the proxy's own address for every external caller, so `is_private` was true for all of them. It now resolves the client. The rate limiter example keyed on the same value, giving every caller one shared bucket. ([#609](https://github.com/grelinfo/grelmicro/issues/609))

### Internal

* 👷 Enforce the coverage total on the pull request that changes code, not in the next nightly. The slow and integration tiers now run on a code-touching pull request or push, on the primary Python only, so the combined 100% total is measurable there. The Python matrix and the demo tier stay on the nightly, dispatch, and release paths. About two minutes per pull request. ([#602](https://github.com/grelinfo/grelmicro/issues/602))
* 👷 Stop a Codecov upload from failing CI. The test-results action crashed on a transient network error, which fails the step whatever `fail_ci_if_error` says, so a green test run with a passing coverage gate was reported as a failure. Uploads are telemetry and now cannot gate a build. ([#602](https://github.com/grelinfo/grelmicro/issues/602))

### Docs

* 📝 Write down the pre-1.0 deprecation policy. A rename before 1.0 is a clean cut, with the reasoning recorded so the question does not get re-litigated per rename. ([#613](https://github.com/grelinfo/grelmicro/issues/613))
* 📝 Add a [migration page](migration.md), one note per minor from 0.30 onward, listing only what an upgrade requires. It leads with a symptom table, so an adopter several versions behind can match the error they see instead of reconstructing the path from every release's notes. ([#608](https://github.com/grelinfo/grelmicro/issues/608))

## 0.32.9 - 2026-07-30

### Fixed

* 🐛 Report a failed background cache refresh. The task's exception was discarded, so a permanently failing recompute silently degraded every hot key back to a cold miss. It now logs a warning naming the key and records `grelmicro.cache.early_refreshes` with `outcome` and `error.type`. ([#605](https://github.com/grelinfo/grelmicro/issues/605))
* 🐛 Hold a strong reference to a background cache refresh task. The event loop keeps only weak references, so the task could be collected before finishing and would then report nothing at all. ([#605](https://github.com/grelinfo/grelmicro/issues/605))
* 🐛 Report a failed `Shield` cache write. It was logged at debug with no counter, so the copy the shield serves when the primary fails could stop being written and nothing said so until the incident it exists for. ([#605](https://github.com/grelinfo/grelmicro/issues/605))
* 🐛 Rate-limit the `Shield` cache warning to once a minute per shield, and report a failing cache read as well as a write. A cache write rides along with every successful call, so an unreachable store would otherwise log once per request. The counter still records every failure. ([#605](https://github.com/grelinfo/grelmicro/issues/605))
* 🐛 Remove the Postgres outbox termination listener before releasing the connection. asyncpg calls it on any close, so a clean shutdown warned about a lost listener, and a shared pool could warn again when it later recycled that connection. ([#605](https://github.com/grelinfo/grelmicro/issues/605))
* 🐛 Back off when an outbox backend's `wait_notify` fails instantly. The relay returned with no delay and spun its claim query, one warning and one query per iteration. ([#605](https://github.com/grelinfo/grelmicro/issues/605))
* 🐛 Report a lost Postgres outbox listener connection. Delivery silently fell back to polling, bounded by `poll_interval`, until the process restarted. ([#605](https://github.com/grelinfo/grelmicro/issues/605))
* 🐛 Report a crashed outbox relay or purge loop when it crashes. `asyncio.wait` never re-raises, so a crash stopped delivery for the life of the process, and reporting it only at shutdown would have arrived long after it mattered. Relay wait errors moved from debug to warning. ([#605](https://github.com/grelinfo/grelmicro/issues/605))

### Docs

* 📝 State the background-failure contract: work with no caller to raise into always becomes observable through a counter, a warning, or a health degradation, never a silent suppression. ([#605](https://github.com/grelinfo/grelmicro/issues/605))

## 0.32.8 - 2026-07-30

### Internal

* 👷 Enforce the 100% coverage claim in CI. Every tier reset coverage instead of accumulating, so CI only ever measured the unit tier and no `fail-under` gate ran there at all. The claim was checked only by a local hook that pre-commit.ci skips. The slow and integration tiers now append, and the full path fails under 100%. ([#602](https://github.com/grelinfo/grelmicro/issues/602))
* 👷 Make Codecov's project status advisory. It compared a pull request's unit-only coverage against a base built from the full tier, so it reported a regression that was a tier mismatch rather than a real one. ([#602](https://github.com/grelinfo/grelmicro/issues/602))

## 0.32.7 - 2026-07-30

### Features

* ✨ Add `refresh()` to a `@cached` function. It recomputes for the given arguments, overwrites the stored entry, and returns the new value, so an endpoint honouring `Cache-Control: no-cache` keeps the decorator's key handling and tag invalidation. Concurrent refreshes each recompute rather than folding, and an error propagates instead of serving stale. ([#500](https://github.com/grelinfo/grelmicro/issues/500))
* ✨ Add `IdempotencyMiddleware`. A request carrying an `Idempotency-Key` header runs once, and a retry replays the stored response without reaching the handler. Pure ASGI, so it works on FastAPI, Starlette, and Litestar alike. ([#503](https://github.com/grelinfo/grelmicro/issues/503))
* ✨ Bound the single-flight wait with `wait_timeout=` on an `Idempotency` block and on `run()`. A duplicate that waits longer than that raises `IdempotencyWaitTimeoutError`, which subclasses `TimeoutError`, instead of holding the caller indefinitely. ([#503](https://github.com/grelinfo/grelmicro/issues/503))
* ✨ Add `document_idempotency(app)`, which describes the installed `IdempotencyMiddleware` in the OpenAPI schema. A middleware is invisible to the generated schema, so a client built from it never learns the header exists. ([#503](https://github.com/grelinfo/grelmicro/issues/503))

### Fixed

* 🐛 Accept a SQLAlchemy-style Postgres URL. `PostgresProvider` took `postgresql+asyncpg://` without complaint and then failed at connect time, so every adopter stripped the driver suffix by hand. The suffix is now dropped when the URL is resolved, from a keyword, the environment, or a config, whatever the scheme's case. ([#596](https://github.com/grelinfo/grelmicro/issues/596))
* 🐛 Type the helpers a `@cached` function exposes. `cached()` returned a plain `Callable`, so `cache_info()` and `cache_clear()` were documented but invisible to type checkers, and calling them failed a downstream `ty` or `mypy` run. It now returns `CachedFunction`. ([#500](https://github.com/grelinfo/grelmicro/issues/500))
* 🐛 Release the single-flight lock correctly when an `Idempotency` block is cancelled while acquiring it. The lock was bound to the block before it was held, so the cleanup path tried to release a lock the block did not own and raised `LockNotOwnedError` over the original error. ([#503](https://github.com/grelinfo/grelmicro/issues/503))
* 🐛 Release the in-process idempotency lock even when the distributed release is cancelled mid-flight. A cancellation there left the key locked for the life of the process. ([#503](https://github.com/grelinfo/grelmicro/issues/503))

### Internal

* 🚨 Satisfy the stricter type narrowing in `ty` 0.0.62. Two existing call sites lost a type parameter through `isinstance`, which failed the lint gate on the dependency bump rather than in any user-visible way. ([#598](https://github.com/grelinfo/grelmicro/pull/598))

### Docs

* 📝 Document how to report a bug: where to file, what a report needs, and what happens after you file it. ([#592](https://github.com/grelinfo/grelmicro/pull/592))
* 📝 Add GitHub issue forms for bug reports and feature requests, so a report arrives with the version, the backend, and a runnable reproduction. ([#592](https://github.com/grelinfo/grelmicro/pull/592))
* 📝 Add the OpenSSF Best Practices badge, now passing at 100%. ([#592](https://github.com/grelinfo/grelmicro/pull/592))

## 0.32.6 - 2026-07-29

### Fixed

* 🐛 Take the state lifetime off the in-memory circuit breaker's admission path. Every call recomputed the lifetime and read the clock, which made `try_acquire` 2.4x slower from 0.32.2 on. Entries now carry an absolute deadline, and a closed circuit admits from one dictionary lookup. ([#582](https://github.com/grelinfo/grelmicro/issues/582))

### Docs

* 📝 Lead the README with one sentence that says what grelmicro is, and add the SLSA Build Level 2 badge. ([#581](https://github.com/grelinfo/grelmicro/pull/581))

## 0.32.5 - 2026-07-28

### Security

* 🔒 Attest build provenance for every release. Each published artifact now carries a provenance attestation signed on GitHub infrastructure separate from the build job, and the release verifies it before publishing, so a missing or invalid attestation fails the release. ([#575](https://github.com/grelinfo/grelmicro/pull/575))

### Docs

* 📝 Move the documentation site to [grelmicro.grel.info](https://grelmicro.grel.info). The old GitHub Pages address redirects, so existing links keep working. ([#577](https://github.com/grelinfo/grelmicro/pull/577))
* 📝 Add a root `CHANGELOG.md` pointing to the published changelog, so tools that look for one at the repository root find it. ([#576](https://github.com/grelinfo/grelmicro/pull/576))

## 0.32.4 - 2026-07-28

### Docs

* 📝 Document the recommended `CircuitBreaker` lifecycle. Build one per name at module level. The circuit lives in the backend keyed by name, but `last_error`, the call totals, and the cached state are per instance, so a per-request breaker reports empty metrics and logs a transition that never happened. ([#497](https://github.com/grelinfo/grelmicro/issues/497))
* 📝 Correct the cross-replica story for cron tasks. The task page said at-most-once always needs a `TaskLock` or `LeaderElection`, which is true for `every` and false for `cron`. Cron claims each fire against the schedule backend, so a wired `Coordination` component is all it needs. ([#502](https://github.com/grelinfo/grelmicro/issues/502))
* 📝 Warn against gating a cron body on leadership. Winning the claim advances the durable state before the body runs, so an early return consumes the fire without doing the work. ([#502](https://github.com/grelinfo/grelmicro/issues/502))
* 📝 Document what the `auto` trace exporter selects. It resolves to OTLP HTTP or to the no-op and never to gRPC, whatever the endpoint URL or the installed exporter packages. ([#498](https://github.com/grelinfo/grelmicro/issues/498))

## 0.32.3 - 2026-07-28

### Fixed

* 🐛 Bound the cache cleanup sweep. It deleted every expired row in one statement, so a large backlog held one long delete against the table. Each pass now takes at most 1000 rows and the interval is jittered, so replicas do not sweep in lockstep. ([#496](https://github.com/grelinfo/grelmicro/issues/496))
* 🐛 Log cache cleanup failures instead of swallowing them. A failing sweep was silently suppressed, so a cache that stopped reclaiming disk gave no signal. ([#496](https://github.com/grelinfo/grelmicro/issues/496))

## 0.32.2 - 2026-07-28

### Features

* ✨ Add `CircuitBreaker.keyed(key)` to give each tenant, endpoint, or model its own circuit, with independent counters, state, and cool-down. ([#496](https://github.com/grelinfo/grelmicro/issues/496))
* ✨ Circuit breakers now reclaim their stored state instead of keeping it forever, so a dynamic key set no longer grows the backend without bound. Redis expires the key, Postgres and SQLite sweep hourly via `cleanup_interval=`. ([#496](https://github.com/grelinfo/grelmicro/issues/496))

### Upgrading

Circuit-breaker rows written before this release carry no activity timestamp, so an already-open circuit on Postgres or SQLite reads as expired the first time the new code touches it and starts again from `CLOSED`. This happens once, on the first call after the upgrade. Circuits held open by `isolate()` are unaffected.

## 0.32.1 - 2026-07-28

Re-cut of 0.32.0, which never reached PyPI. A flaky test failed the release run, so publishing was skipped. The 0.32.0 tag is immutable, so the same contents ship here. See [0.32.0](#0320-2026-07-28) for the changes.

### Internal

* ✅ Stop `test_lock_acquire_nowait_would_block` racing its own lease. The test asserts that a second worker is blocked, but held the lock on a 10 ms lease, so a loaded runner could let the lease lapse before the second worker tried. It then acquired cleanly and `WouldBlock` never fired, which failed the 0.32.0 release on Python 3.14. Contention tests now use a lease that outlives scheduling jitter, matching the from-thread twin.

## 0.32.0 - 2026-07-28

### Breaking

* 💥 Credential-carrying URL fields are now `SecretUrl`: `url` on `PostgresConfig` and `RedisConfig`, and `endpoint` on `TraceConfig` and `MetricsConfig`. Each `headers` value on `TraceConfig` and `MetricsConfig` is now a `SecretStr`. Passing a plain string still works, but reading the value back needs `.get_secret_value()`. ([#550](https://github.com/grelinfo/grelmicro/issues/550))
* 💥 `SQLiteLockAdapter` and `SQLiteScheduleAdapter` now take `provider=` instead of `path=`, like every other SQLite adapter. Replace `SQLiteLockAdapter("app.db")` with `SQLiteLockAdapter(provider=SQLiteProvider("app.db"))`, or pass the provider to `Coordination(sqlite)` and let it build both. A missing path now raises `SettingsValidationError` instead of `CoordinationSettingsValidationError`. ([#546](https://github.com/grelinfo/grelmicro/issues/546))

### Features

* ✨ Add `grelmicro.types.SecretUrl`, a URL that never shows its credentials. It displays the URL with the userinfo password and credential-like query values replaced by `***`, so the scheme, host, and path stay readable in logs. Parametrize it with any pydantic URL type to keep that type's validation: `SecretUrl[RedisDsn]`, `SecretUrl[PostgresDsn]`, or a bare `SecretUrl` for any URL. ([#550](https://github.com/grelinfo/grelmicro/issues/550))

### Fixed

* 🐛 Capture the running event loop in `PostgresLockAdapter` and `PostgresScheduleAdapter`. Both protocols require a `_loop` attribute, but neither adapter set it, so `Lock.from_thread` and `TaskLock.from_thread` raised `AttributeError` against a Postgres backend instead of working. Every other backend already captured it. ([#541](https://github.com/grelinfo/grelmicro/issues/541))
* 🐛 Share one SQLite connection across every component on the same file. `SQLiteLockAdapter` and `SQLiteScheduleAdapter` opened their own connection, so an app pairing a lock with a cache held two. They now borrow the provider's connection and shared lock, so `Grelmicro` can dedupe them onto one provider like every other adapter. ([#546](https://github.com/grelinfo/grelmicro/issues/546))
* 🐛 Adopt the provider behind a `Coordination` schedule backend. Provider discovery walked the lock and election backends only, so a schedule-only `Coordination` left its provider unopened and duplicate providers undeduped. ([#546](https://github.com/grelinfo/grelmicro/issues/546))

### Security

* 🔒 Mask credentials embedded in connection URLs. `url` on `PostgresConfig` and `RedisConfig`, and `endpoint` and `headers` on `TraceConfig` and `MetricsConfig`, appeared in full in `repr()`, `model_dump()`, and `model_dump_json()`. Nothing changes on the wire. ([#550](https://github.com/grelinfo/grelmicro/issues/550))
* 🔒 Stop echoing rejected values from `PostgresConfig`, `RedisConfig`, `TraceConfig`, and `MetricsConfig`. A mistyped URL carried its password into the `ValidationError` text. ([#550](https://github.com/grelinfo/grelmicro/issues/550))

### Internal

* ✅ Add `tests/test_adapter_contracts.py`, which asserts every first-party adapter initializes `_loop` and captures the running loop on `__aenter__`. A `Protocol` attribute annotation declares the requirement but never creates it, so both type checkers pass an adapter that omits it. ([#541](https://github.com/grelinfo/grelmicro/issues/541))
* 👷 Clear 16 modules from the mypy override ladder, leaving 3. The `uses=` resolver, the optional-import rebinding, and the `functools.wraps` returns now type-check under both checkers. ([#541](https://github.com/grelinfo/grelmicro/issues/541))
* 🔥 Drop a stale `# type: ignore` in `grelmicro/metrics/_component.py`. grelmicro suppresses with `# ty: ignore` only. ([#541](https://github.com/grelinfo/grelmicro/issues/541))
* ⬆️ Bump `ruff` to 0.16. Markdown formatting is now stable, so the formatter skips `*.md` and leaves the README and docs examples written as they read best. The new `CPY001` rule stays off: the MIT licence lives in `LICENSE`, not in a per-file header. ([#557](https://github.com/grelinfo/grelmicro/pull/557))
* 👷 Pin the `ty-check` pre-commit hook to `TY_MAX_PARALLELISM=1`, matching CI. ty resolves inference cycles in whichever order threads reach them, so a local run could flag a diagnostic that CI did not. ([#551](https://github.com/grelinfo/grelmicro/issues/551))
* 📝 List each Provider once in the SQLite and bulkhead examples. A Component that borrows a Provider already adopts its lifecycle, so the bare Provider beside it was redundant. The Redis and Postgres examples were already written this way. ([#559](https://github.com/grelinfo/grelmicro/pull/559))

## 0.31.0 - 2026-07-27

### Breaking

* 💥 Default `Metrics()` to the `auto` exporter. It exports over OTLP HTTP when an endpoint is configured and otherwise auto-disables into a true no-op, so an unconfigured `Metrics()` no longer falls back to `localhost:4318`. Register it unconditionally: an auto-disabled `Metrics` installs no provider and never conflicts with a second app. ([#508](https://github.com/grelinfo/grelmicro/issues/508))
* 💥 Credential fields are now `SecretStr`: `basic_auth_password` on `TraceConfig` and `MetricsConfig`, and `password` on `PostgresConfig` and `RedisConfig`. Passing a plain string still works, but reading the value back needs `.get_secret_value()`. ([#549](https://github.com/grelinfo/grelmicro/pull/549))

### Features

* ✨ Add `basic_auth=(username, password)` to `Metrics`, matching `Trace`. grelmicro builds the `Authorization: Basic` header and attaches it to the OTLP exporter directly, bypassing the fragile `OTEL_EXPORTER_OTLP_HEADERS` encoding. From the environment, set `GREL_METRICS_BASIC_AUTH_USERNAME` and `GREL_METRICS_BASIC_AUTH_PASSWORD`. ([#507](https://github.com/grelinfo/grelmicro/issues/507))

### Fixed

* 🏷️ Preserve the wrapped function's signature through the resilience decorators. Applying `Retry`, `Shield`, `Bulkhead`, `Timeout`, `CircuitBreaker`, or `Fallback` no longer erases the parameter and return types, so calls to a decorated function stay type-checked. ([#545](https://github.com/grelinfo/grelmicro/pull/545))
* 🐛 Declare `_loop` on `LockBackend`, `ScheduleBackend`, `CacheBackend`, and `CircuitBreakerBackend`. The attribute was already required in prose, so a third-party adapter that omitted it type-checked and then raised `AttributeError` on the first `from_thread` call. ([#540](https://github.com/grelinfo/grelmicro/pull/540))
* 🐛 Raise a clear error when `Lock.from_thread` or `TaskLock.from_thread` runs before the backend is opened, matching the cache and circuit-breaker behavior. ([#540](https://github.com/grelinfo/grelmicro/pull/540))
* 🐛 Point the circuit-breaker worker-thread error at `async with micro:` instead of `grelmicro.lifespan()`, which is not a public API. ([#540](https://github.com/grelinfo/grelmicro/pull/540))
* 🐛 Raise a clear error when installing the FastStream ambient middleware on an app with no broker, instead of an `AttributeError`. ([#540](https://github.com/grelinfo/grelmicro/pull/540))

### Security

* 🔒 Mask credentials in config objects. `basic_auth_password` on `TraceConfig` and `MetricsConfig`, and `password` on `PostgresConfig` and `RedisConfig`, were plain `str` and so appeared in `repr()`, `model_dump()`, and `model_dump_json()`. All four are now `SecretStr`. Nothing changes on the wire. ([#549](https://github.com/grelinfo/grelmicro/pull/549))

### Internal

* 🐛 Set `strict` directly on `LogTimeZoneType` instead of using `@timezone_name_settings`. The decorator's return type references the class it decorates, so `ty` resolved the subclass differently between parallel runs and failed about 9 runs in 10. Runtime behavior is unchanged. ([#549](https://github.com/grelinfo/grelmicro/pull/549))
* 📝 Document the `_loop` capture contract in the third-party adapter guide. The protocols require it, but the guide did not mention it, so a new adapter could follow the docs and still fail on the first `from_thread` call. ([#549](https://github.com/grelinfo/grelmicro/pull/549))
* ✅ Widen the circuit-breaker cool-down margins in the SQLite, Postgres, and Redis backend tests. The rejection assert now uses a 60s cool-down so a stalled runner cannot let the window elapse between two adjacent calls, and the elapse asserts wait 5x the cool-down instead of racing a 0.05s gap. ([#548](https://github.com/grelinfo/grelmicro/pull/548))
* 👷 Enable the Pydantic mypy plugin and shrink the mypy override ladder from 29 modules to 19. Ten modules now type-check under both checkers. ([#547](https://github.com/grelinfo/grelmicro/pull/547))
* ♻️ Declare `arbitrary_types_allowed` in the `_BaseShieldConfig` class kwargs instead of a second `model_config` assignment. Pydantic merged both, so the settings are unchanged. ([#547](https://github.com/grelinfo/grelmicro/pull/547))
* 🔥 Drop the inert mypy `# type: ignore` comments. grelmicro type-checks with ty, which never read them, and `ty check` stays clean without them. ([#539](https://github.com/grelinfo/grelmicro/pull/539))
* ✅ Add `tests/typechecking/`, a suite of `assert_type` claims on the public API, checked by both ty and mypy. grelmicro ships `py.typed`, so these annotations are part of the contract. ([#544](https://github.com/grelinfo/grelmicro/pull/544))
* 👷 Run mypy in CI alongside ty. The 30 modules that do not pass yet are listed in `[[tool.mypy.overrides]]` and tracked in [#541](https://github.com/grelinfo/grelmicro/issues/541). ([#544](https://github.com/grelinfo/grelmicro/pull/544))
* 🔥 Delete `grelmicro/metrics/_otel.py`, which nothing imported. ([#544](https://github.com/grelinfo/grelmicro/pull/544))
* ♻️ Return `OTel | None` from the private trace resolver so the handles narrow together, rather than a tuple of independently optional fields. ([#540](https://github.com/grelinfo/grelmicro/pull/540))

## 0.30.1 - 2026-07-18

### Fixed

* 🐛 Use `inspect.iscoroutinefunction` in `@cached`, so grelmicro runs clean on Python 3.14, where `asyncio.iscoroutinefunction` is deprecated. ([#532](https://github.com/grelinfo/grelmicro/pull/532))

## 0.30.0 - 2026-07-18

### Breaking

* 💥 Replace the idempotency `Operation.response` attribute with an `Operation.result()` method typed as the stored type, so the replay branch returns it without a cast. It is valid only on a replay: calling it on a first execution raises the new `IdempotencyStateError`. ([#504](https://github.com/grelinfo/grelmicro/issues/504))

### Fixed

* 🏷️ Preserve the decorated function's type through `@health.check`, so awaiting an async check directly type-checks without `# type: ignore`. ([#499](https://github.com/grelinfo/grelmicro/issues/499))

### Internal

* ♻️ Use the standard library `uuid.uuid7()` on Python 3.14+, so outbox ids stay monotonic within a millisecond. The vendored generator stays as the fallback for 3.12 and 3.13. ([#522](https://github.com/grelinfo/grelmicro/issues/522))
* ✅ Treat warnings as errors in the test suite and close the FastAPI health test client cleanly. ([#526](https://github.com/grelinfo/grelmicro/pull/526))
* ⬆️ Adopt `httpx2` in the test suite so Starlette's `TestClient` stops warning about httpx v1. ([#527](https://github.com/grelinfo/grelmicro/pull/527))

## 0.29.5 - 2026-07-18

### Security

* 🔒 Add a security policy with private vulnerability reporting. ([#523](https://github.com/grelinfo/grelmicro/pull/523))

### Docs

* 📝 Add a Contributing section to the README linking issues and the contributing guide. ([#523](https://github.com/grelinfo/grelmicro/pull/523))
* 📝 Add an `llms.txt` documentation index for LLM-friendly discovery. ([#524](https://github.com/grelinfo/grelmicro/pull/524))

### Internal

* 👷 Pin the demo Docker image by digest and track it with Dependabot. ([#523](https://github.com/grelinfo/grelmicro/pull/523))

## 0.29.4 - 2026-07-18

### Internal

* ⬆️ Bump the Python dependency group (including `redis` 8.0.1, `pytest`, `ruff`, and `ty` 0.0.58), the GitHub Actions, and the pre-commit hooks. ([#514](https://github.com/grelinfo/grelmicro/pull/514), [#510](https://github.com/grelinfo/grelmicro/pull/510), [#488](https://github.com/grelinfo/grelmicro/pull/488))
* 🚨 Adapt to `ty` 0.0.58: type the `Component` protocol's `name` as a read-only property and trim stale `ty: ignore` directives.

### Docs

* 📝 List the transactional outbox among the modules in the README intro.

## 0.29.3 - 2026-07-18

### Features

* ✨ Read the Postgres database name from `POSTGRES_DATABASE` too, not only `POSTGRES_DB`, so the longer spelling works from the environment. `DB` still wins when both are set. ([#518](https://github.com/grelinfo/grelmicro/issues/518))

## 0.29.2 - 2026-07-18

### Features

* ✨ Let the outbox auto-purge delivered rows. `keep_delivered` now accepts a `timedelta`: the relay keeps delivered rows for that window and purges them in the background, so retention needs no scheduled job. `True` still keeps them for good and `False` still deletes on delivery.
* ✨ Add `Outbox.current()` to resolve the app-registered outbox, so a producer can `publish` without holding the instance or a config-bound singleton. ([#517](https://github.com/grelinfo/grelmicro/issues/517))
* ✨ Add `PostgresOutboxAdapter.create_table_sql()` and `drop_table_sql()`, the exact DDL `auto_migrate` runs, so Alembic and other migration tools own the outbox schema with `auto_migrate=False`.

### Docs

* 📝 List the outbox in the README module table and align the outbox guide with the other module docs.

## 0.29.1 - 2026-07-18

### Features

* ✨ Add `command_timeout` to `PostgresProvider` (kwarg or `POSTGRES_COMMAND_TIMEOUT`) so a query against a frozen or unreachable Postgres raises `TimeoutError` in bounded time instead of hanging until the OS TCP timeout.
* ✨ Add the `outbox` module: a PostgreSQL transactional outbox that runs any async handler exactly after your transaction commits, at least once. `publish` stages a message in your own asyncpg, SQLAlchemy, or SQLModel transaction, and a relay delivers it with `FOR UPDATE SKIP LOCKED`, `NOTIFY` wakeups, a visibility lease, retries with backoff, and dead-lettering. Trace context and delivery metrics ride the [trace](tracing.md) and [metrics](metrics.md) components, and `purge` trims delivered and dead rows. Backend-first, so SQLite and MySQL can follow.

## 0.28.2 - 2026-07-05

### Fixed

* 🐛 Make idempotency storage atomic. The fingerprint guard is now written before the response and outlives it, so a failed guard write can never leave a response that a different payload could replay. ([#494](https://github.com/grelinfo/grelmicro/issues/494))
* 🐛 Guard the process-global active-app registry with a lock so two apps starting concurrently cannot both enter and clobber each other's `Log`/`Trace`/`Metrics` state. The second raises `MultipleActiveAppsError`. ([#494](https://github.com/grelinfo/grelmicro/issues/494))
* 🐛 Roll back an opened `Grelmicro` app when a later FastStream startup hook fails, so a failed startup no longer leaves the app open and registered. ([#494](https://github.com/grelinfo/grelmicro/issues/494))
* 🐛 Export `SQLiteCircuitBreakerAdapter` from `grelmicro.resilience`, matching the other circuit breaker adapters. ([#494](https://github.com/grelinfo/grelmicro/issues/494))

### Security

* 🔒 Make the `TaskLock` token nonce unpredictable (a process-local counter joined with random bytes) so an untrusted in-process caller cannot forge another handle's ownership token. ([#494](https://github.com/grelinfo/grelmicro/issues/494))

### Docs

* 📝 Point every ambient-miss `OutOfContextError` at `micro.install(app)`, and switch the README and first-steps examples to the one-call `micro.install(app)` form. ([#494](https://github.com/grelinfo/grelmicro/issues/494))
* 📝 Add a first-use mental model, an operator defaults reference, an API conventions page, an adapter import policy, and decision tables for rate limiter methods and task entry points. ([#494](https://github.com/grelinfo/grelmicro/issues/494))
* 📝 Warn that `/healthz` always returns each check's `error` string, and that cache keys and tags derived from untrusted input must stay bounded. ([#494](https://github.com/grelinfo/grelmicro/issues/494))

## 0.28.1 - 2026-07-05

### Features

* ✨ Make `Trace` a true no-op when the exporter auto-disables. With the default `auto` exporter and no endpoint, `Trace` installs no tracer provider, leaves the global untouched, runs no auto-instrumentation, and no longer counts against the single-active-app guard, so `Trace()` is safe to register unconditionally in dev, test, and CI. An explicit `exporter=none` still installs the provider. ([#487](https://github.com/grelinfo/grelmicro/issues/487))

### Fixed

* 🐛 Block a second app that installs `Metrics` while one is active, matching `Log` and `Trace`. `Metrics` owns the process-global meter provider, so two overlapping apps would clobber it.

### Docs

* 📝 Refresh stale docs: the optional-extras table, the capability matrix, the module lists, the `@cached` `lock` default, and the `DuplicateFilter` `ttl` field.

## 0.28.0 - 2026-06-28

### Breaking

* 💥 Rename the recurring-task decorator from `@task.interval(seconds=...)` to `@task.every(seconds=...)`, pairing it with `@task.cron(...)` as a verb-form family. The `seconds=` keyword is unchanged. Update your call sites.
* 💥 Move the framework integration modules into `grelmicro.integrations`. `grelmicro.fastapi` becomes `grelmicro.integrations.fastapi`, so `GrelmicroMiddleware` is now `from grelmicro.integrations.fastapi import GrelmicroMiddleware`, and the new FastStream wiring lives at `grelmicro.integrations.faststream`.
* 💥 Move the FastAPI health router from `grelmicro.health.fastapi` to `grelmicro.integrations.fastapi`, so all FastAPI integration code (middleware, install, health router) lives under `grelmicro.integrations`. Update `from grelmicro.health.fastapi import health_router` to `from grelmicro.integrations.fastapi import health_router`.
* 💥 Collapse the four `@task.every` lock passthroughs into one typed `lock=TaskLock(...)`. The `lease_duration`, `min_hold_duration`, `backend`, and `worker` parameters are removed. Pass a `TaskLock` instead, like `@task.every(seconds=60, lock=TaskLock(lease_duration=300))`. The lock keeps its default `"default"` name and is re-stamped to the task name, so you never repeat it. The lock's settings are authoritative. `leader=` and `sync=` stay separate, self-documenting parameters.
* 💥 `HealthChecks` now namespaces its env vars per instance: the default instance keeps `GREL_HEALTH_*`, but a named instance reads `GREL_HEALTH_{NAME_UPPER}_*` (matching `Lock`, `CircuitBreaker`, and the other named components). Update env vars for any named `HealthChecks`.
* 💥 The log filters now namespace env vars per instance. `GREL_DUPLICATE_FILTER_*` becomes `GREL_DUPLICATEFILTER_*` and `GREL_RATE_LIMIT_FILTER_*` becomes `GREL_RATELIMITFILTER_*`, with a new `env_name=` kwarg for a named instance (`GREL_DUPLICATEFILTER_{NAME}_*`). `DuplicateFilter.key_mode` also gains `logger`, `level`, and `global` so both filters share one vocabulary. Update env vars and `env_prefix=` overrides.
* 💥 Replace the six manual circuit-breaker control methods with two operator verbs. `isolate()` forces the breaker open until reset, `reset()` returns it to normal automatic operation starting `CLOSED`. Replace `transition_to_forced_open()` with `isolate()` and `restart()` with `reset()`. The remaining `transition_to_closed`, `transition_to_open`, `transition_to_half_open`, and `transition_to_forced_closed` are removed.
* 💥 `CircuitBreakerMetrics` and `ErrorDetails` are now frozen slotted dataclasses instead of Pydantic models. Attribute access is unchanged, but they no longer offer `.model_dump()` or Pydantic validation. This matches `CircuitBreakerSnapshot` and `CacheInfo` (read-models are dataclasses, Pydantic is reserved for serialization boundaries).
* 💥 `@cached` now folds concurrent misses of the same key in-process by default (`lock="local"` instead of `lock=False`). This removes a silent thundering-herd footgun at no I/O cost. Pass `lock=False` to restore the old behavior where every concurrent miss recomputes.
* 💥 Move the backend protocols out of the public `abc` submodules into private `_protocol` modules (`clock`, `config`, `coordination`, `task`), matching `cache` and `resilience`. `VirtualClock` likewise moves to `clock/_virtual.py`. The protocols stay exported from each package, so import them from the package (`from grelmicro.coordination import LockBackend`) instead of `grelmicro.coordination.abc`.
* 💥 `reconfigure()` now raises `CoordinationSettingsValidationError` (a `SettingsValidationError`, still a `ValueError` subclass) instead of a bare `ValueError` when a new config would change the immutable `worker`. Catch `SettingsValidationError` or `GrelmicroError` to handle it.
* 💥 Rename the `ExternalConfig` `interval` parameter to `reload_interval`, tying the knob to the `reload()` verb it controls. Update `ExternalConfig(interval=...)` to `reload_interval=`.
* 💥 Rename the log dedup `ttl_seconds` field to `ttl`, matching the bare-noun duration convention used everywhere else (the cache `ttl`, lock durations). Update `DuplicateFilter(ttl_seconds=...)` and `DuplicateFilterConfig` to `ttl=`.
* 💥 Rename the `Trace` component symbols to the `Trace` stem so they match the component name. `TracingConfig`, `TracingError`, `TracingExporterType`, `TracingProcessorType`, `TracingSamplerType`, and `TracingSettingsValidationError` become `TraceConfig`, `TraceError`, `TraceExporterType`, `TraceProcessorType`, `TraceSamplerType`, and `TraceSettingsValidationError`. Update imports.
* 💥 Rename the `Log` component symbols to the `Log` stem so they match the component name. `LoggingConfig`, `LoggingError`, `LoggingBackendType`, `LoggingFormatType`, `LoggingLevelType`, `LoggingSerializerType`, `LoggingTimeZoneType`, and `LoggingSettingsValidationError` become `LogConfig`, `LogError`, `LogBackendType`, `LogFormatType`, `LogLevelType`, `LogSerializerType`, `LogTimeZoneType`, and `LogSettingsValidationError`. Update imports.
* 💥 Rename the `TaskLock` lease boundaries to lease-anchored names, matching `LockConfig` and the Kubernetes `LeaseDuration`. `max_lock_seconds` becomes `lease_duration` and `min_lock_seconds` becomes `min_hold_duration`. This covers the `TaskLockConfig` fields and the `TaskLock` constructor. Update `TaskLock(max_lock_seconds=..., min_lock_seconds=...)` to `lease_duration=..., min_hold_duration=...` and the env vars `GREL_TASKLOCK_{NAME_UPPER}_MAX_LOCK_SECONDS` and `_MIN_LOCK_SECONDS` to `_LEASE_DURATION` and `_MIN_HOLD_DURATION`.
* 💥 Rename the concrete leader election adapters to the `*Adapter` suffix every other pattern already uses. `MemoryLeaderElectionBackend`, `RedisLeaderElectionBackend`, `PostgresLeaderElectionBackend`, and `KubernetesLeaderElectionBackend` become `MemoryLeaderElectionAdapter`, `RedisLeaderElectionAdapter`, `PostgresLeaderElectionAdapter`, and `KubernetesLeaderElectionAdapter`. The `LeaderElectionBackend` protocol keeps its name (protocol stays `*Backend`, concrete stays `*Adapter`). Update direct imports and constructions.
* 💥 Rename the resilience component wrappers to the singular `*Registry` form, matching their singular `kind` and the `Coordination` and `Cache` siblings. `RateLimiters` becomes `RateLimiterRegistry` and `CircuitBreakers` becomes `CircuitBreakerRegistry`. Update `uses=[...]` and imports.
* 💥 Drop the redundant `DEFAULT` segment from the default instance env prefix. A default instance (`Lock("default")`, `Retry.exponential("default")`, and the like) now reads the bare `GREL_{COMPONENT}_{FIELD}` instead of `GREL_{COMPONENT}_DEFAULT_{FIELD}`. Rename env vars like `GREL_LOCK_DEFAULT_LEASE_DURATION` to `GREL_LOCK_LEASE_DURATION`. Named instances are unchanged. The default instance now owns the bare `GREL_{COMPONENT}_` namespace, so name your other instances to avoid clashing with a field name (a `Lock("lease")` would share `GREL_LOCK_LEASE_DURATION` with the default instance).
* 💥 Raise `OutOfContextError` with an actionable message on every ambient backend miss: `Lock`, `TaskLock`, `LeaderElection`, `TTLCache`, `@cached`, the cron schedule resolution, and `Idempotency` now match `CircuitBreaker` and `RateLimiter`. `NoActiveAppError` stays the low-level error raised by `Grelmicro.current()` itself.
* 💥 Remove the implicit memory fallback on `CircuitBreaker` and `RateLimiter`. Backend resolution is now one rule on every pattern: explicit `backend=` wins, else the active app's component, else `OutOfContextError`. For a per-process limiter or breaker without an app, pass `backend=MemoryRateLimiterAdapter()` or `backend=MemoryCircuitBreakerAdapter()` (both import from `grelmicro.resilience`). Inside FastAPI handlers, add `GrelmicroMiddleware` so ambient resolution works there. `RateLimiter.reconfigure` now publishes the config and rebinds the strategy lazily on the next call, matching `CircuitBreaker`.
* 💥 Add positional argument capture to `grelmicro.testing`: `Call` is now `Call(method, args=..., kwargs=...)` and `CallLog.count` matches positional arguments too. Update direct `Call(...)` constructions.
* 💥 Align the leader election and task lock env var prefixes with their single-token names: `GREL_LEADER_ELECTION_{NAME}_` becomes `GREL_LEADERELECTION_{NAME}_` and `GREL_TASK_LOCK_{NAME}_` becomes `GREL_TASKLOCK_{NAME}_`. Update any environment variables set for these components. PR [#346](https://github.com/grelinfo/grelmicro/pull/346).
* 💥 Rename the pattern factory methods so each uses the pattern's single-token name: `Provider.breaker()` becomes `circuitbreaker()`, `leader_election()` becomes `leaderelection()` on both `Provider` and `Coordination`, and `Coordination.task_lock()` becomes `tasklock()`. This matches the module names (`grelmicro.coordination.leaderelection`, `grelmicro.coordination.tasklock`, `grelmicro.resilience.circuitbreaker`) and the `ratelimiter`/`circuitbreaker` kind strings. Update `provider.circuitbreaker()`, `micro.coordination.leaderelection(...)`, and `micro.coordination.tasklock(...)` call sites. PR [#343](https://github.com/grelinfo/grelmicro/pull/343), PR [#344](https://github.com/grelinfo/grelmicro/pull/344).
* 💥 Make `Log`, `Trace`, and `Metrics` singletons. Each configures process-global state (the root logger, the OpenTelemetry tracer and meter providers), so registering a second one on the same app now raises `ComponentAlreadyRegisteredError` instead of silently clobbering the first. PR [#343](https://github.com/grelinfo/grelmicro/pull/343).
* 💥 Make the component `name` a read-only property everywhere (`Coordination`, `Cache`, `Log`, `Trace`, `Metrics`, `RateLimiters`, `CircuitBreakers`, `HealthChecks`, `RealClock`, `VirtualClock`), matching the resilience and coordination primitives. Pass `name=` at construction. PR [#343](https://github.com/grelinfo/grelmicro/pull/343).

### Features

* ✨ Trace FastStream messages. `micro.install(faststream_app)` now wires the broker's OpenTelemetry telemetry middleware against the app's tracer, so consumed and published messages get spans with no per-handler decoration. Selected by the same `Trace(instrument=...)` directive under the `faststream` name, and a no-op when the broker's faststream telemetry support is not installed. ([#470](https://github.com/grelinfo/grelmicro/issues/470))
* ✨ Trace Valkey commands. grelmicro ships a first-party `ValkeyInstrumentor` (valkey-py has no official OpenTelemetry package), registered as a standard `opentelemetry_instrumentor` entry point so `Trace(instrument=...)` discovers it like any other library, and `ValkeyProvider` uses it. It reuses the Redis span factories against the `valkey.*` classes, so Valkey spans match the Redis ones. ([#479](https://github.com/grelinfo/grelmicro/issues/479))
* ✨ Trace any library the app uses, not just grelmicro-managed providers. `Trace(instrument=True)` now sweeps every installed `opentelemetry-instrumentation-*` package and attaches it to the app's tracer, so an app's own SQLAlchemy or asyncpg engine, httpx client, and the like are traced with no grelmicro provider. The set of installed instrumentors defines coverage (no new hard dependency), names follow the OpenTelemetry instrumentor names, and the asyncpg/SQLAlchemy pair is de-duplicated to avoid double spans. ([#479](https://github.com/grelinfo/grelmicro/issues/479))
* ✨ Fail fast on a missing ambient binding. `micro.install(app, ambient=False)` now warns at startup when ambient-resolving components are registered (it raises `AmbientBindingError` under `Grelmicro(strict=True)`), and the new `micro.check_ambient_binding(app)` returns whether the binding middleware is wired so a test can catch a forgotten `micro.install(app)` before it 500s on the first request. ([#471](https://github.com/grelinfo/grelmicro/issues/471))
* ✨ Auto-disable `Trace` until an endpoint is configured. The exporter now defaults to `TraceExporterType.AUTO`, which exports over OTLP HTTP when an endpoint is set (the `endpoint` argument, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, or `OTEL_EXPORTER_OTLP_ENDPOINT`) and no-ops otherwise. Register `Trace()` unconditionally and it stays silent in dev, test, and CI instead of falling back to `localhost:4318`. ([#476](https://github.com/grelinfo/grelmicro/issues/476))
* ✨ Add first-class HTTP Basic auth to `Trace`. Pass `basic_auth=(username, password)` or set `GREL_TRACE_BASIC_AUTH_USERNAME` and `GREL_TRACE_BASIC_AUTH_PASSWORD`, and the `Authorization: Basic` header is built and attached to the exporter directly, bypassing the fragile `OTEL_EXPORTER_OTLP_HEADERS` encoding. ([#476](https://github.com/grelinfo/grelmicro/issues/476))
* ✨ Add native auto-instrumentation to `Trace`. `Trace(instrument=...)` traces incoming FastAPI requests and Redis and Postgres calls against the app's tracer provider, no per-handler decoration. On by default, a no-op until the new `instrumentation` extra is installed. Pass `False`, a name or list to select, or a `{name: False}` map to exclude. Redis attaches per-client, asyncpg is patched process-wide, and Valkey and SQLite stay on `@instrument`.
* ✨ Add `RateLimiter.wait()`, a blocking admission verb that waits until tokens are available then consumes them. It polls on the clock seam (so `VirtualClock` drives it in tests), waits as long as needed by default, and raises `RateLimitExceededError` once an optional `max_wait` budget is exceeded. A `cost` larger than the limit raises `ValueError` instead of waiting forever.
* ✨ Add `LeaderElection.lead(func, *, repeat=False)`, which runs a coroutine only while the worker holds leadership and cancels it the instant leadership is lost, so no stale work outlives the lease. It returns the body's result if it finishes while still leader, or `None` if cancelled. Pass `repeat=True` to re-run after re-acquiring leadership.
* ✨ Add `micro.install(app)`, one call that wires the lifecycle and per-handler ambient binding for Starlette, FastAPI, and FastStream. Pass `ambient=False` to skip the binding.
* ✨ Accept a `timedelta` for the interval `seconds=`, like `@task.every(seconds=timedelta(minutes=2))`. A plain number of seconds still works.
* ✨ Add a `key=` template to `@cached` for a stable, readable cache key rendered from the arguments, like `@cached(key="user:{user_id}")`. Pass `key_maker=` for the fully dynamic case. Passing both raises `TypeError`.
* ✨ Type `FireInfo.outcome` as the new `FireOutcome` `StrEnum` (`SUCCESS`, `ERROR`, `SKIPPED`). String comparisons like `outcome == "success"` still work.
* ✨ Add `Idempotency.run(key, factory)`, a one-call helper that runs an operation once and replays its response. It takes a sync or async factory and mirrors `TTLCache.get_or_set`.
* ✨ Every component now raises a typed `*SettingsValidationError` for invalid configuration, rooted in the shared `SettingsValidationError` base. Adds `TraceSettingsValidationError`, `HealthSettingsValidationError`, `LogSettingsValidationError`, and `IdempotencySettingsValidationError`. Catch `SettingsValidationError` to handle any of them.
* ✨ Cache adapters (`MemoryCacheAdapter`, `RedisCacheAdapter`, `PostgresCacheAdapter`, `SQLiteCacheAdapter`) now declare the `CacheBackend` protocol explicitly, matching the lock, circuit breaker, and rate limiter adapters.
* ✨ Add `Log.from_config`, `Trace.from_config`, and `Metrics.from_config` to build each component from a pre-built config, matching the declarative path on every other pattern. The `config=` kwarg still works.
* ✨ Add `MemoryProvider` so Memory has the same provider-direct surface (`memory.lock()`, `memory.cache()`, ...) as Redis, Postgres, and SQLite.
* ✨ Add a built-in readiness check per provider. Every connection provider ships a cheap `check()` probe (Redis and Valkey `PING`, Postgres and SQLite `SELECT 1`). Register it with `health.add_provider(redis)` as a critical `provider:redis` check, or register one for every active provider at once with `HealthChecks(auto_health=True)`. `Grelmicro.providers` lists the active providers.
* ✨ Default the rate limiter `key` to `"default"` on `acquire`, `acquire_or_raise`, `allow`, `peek`, and `reset`, so the single-bucket case is `await limiter.allow()`. The limiter `name` already namespaces the backend key.
* ✨ Add the zero-object `@cached(ttl=30)` form for plain memoization: it binds a private process-local `TTLCache` at decoration, never resolves the active app, and never shares across replicas. Pass a `TTLCache` for shared state. Passing both `cache` and `ttl` raises `TypeError`.
* ✨ Add the OpenSSF Scorecard workflow and badge.
* ✨ Make `Grelmicro(uses=[...])` and `micro.use(...)` forgiving: a bare Component class is constructed for you, a bare adapter (class or instance) is wrapped in its matching Component, and a bare Provider with no Components auto-registers one default Component per kind it serves. The explicit form always wins, so any explicit Component turns provider auto-registration off entirely.
* ✨ Add `AmbiguousProviderError`, raised when `uses=[...]` lists two bare Providers with no Components, so the default Component for a shared kind would be ambiguous. Wrap each Provider in the Components it should serve to resolve it.
* ✨ Add the Idempotency pattern: a new `grelmicro.idempotency` module with an `Idempotency` primitive and `@idempotent` decorator. A caller-provided key (an `Idempotency-Key` header) executes the operation once, stores the response for `ttl` seconds, and replays it on repeats. Duplicates arriving mid-flight fold into the first execution, across replicas when a Coordination lock backend is configured. A failure stores nothing, so a retry executes fresh. An optional `fingerprint=` rejects a reused key with a different payload via `IdempotencyConflictError`. Storage rides the cache layer (`cache=` or the active app's `Cache` component).
* ✨ Add Redis Sentinel and Redis Cluster support: `redis+sentinel://host1:26379,host2:26379/service` and `redis+cluster://host1,host2` URL schemes on `RedisProvider`, plus `RedisProvider.sentinel(...)` and `RedisProvider.cluster(...)` factories, so one URL switches topology. On Cluster, the multi-key cache and lock operations require a hash-tagged prefix (`prefix="{app}cache"`), enforced with a clear error at construction.
* ✨ Add Valkey support: a `ValkeyProvider` in `grelmicro.providers.valkey` (extra `valkey`) serves the full Redis adapter column (Lock, TaskLock, LeaderElection, Schedule, TTLCache, RateLimiter, CircuitBreaker) through the `valkey` client.
* ✨ Add the Externalized Configuration pattern: a new `grelmicro.config` module with an `ExternalConfig` component that reconfigures live components from a mounted ConfigMap, Secret, `.env`, JSON, YAML, or TOML file (`FileConfigAdapter`, nested mappings flatten to env-style keys), polling on an interval with a public `reload()` for an immediate pass. Sources are pluggable via the `ConfigBackend` protocol. Every named pattern built imperatively registers under its `GREL_{PATTERN}_{NAME}_` keys, including `CircuitBreaker` (`GREL_CIRCUITBREAKER_{NAME}_`) and `RateLimiter` (`GREL_RATELIMITER_{NAME}_`). Instances built from a pre-built config stay static. Validation warnings log field names only, never values.
* ✨ Add `GrelmicroMiddleware` in `grelmicro.fastapi`: a pure ASGI middleware that binds the active app inside request handlers, so `Lock("cart")`, `RateLimiter.sliding_window(...)`, and `@cached` resolve ambiently in handlers without explicit `backend=` wiring.
* ✨ Add a bounded wait to `Lock.acquire(timeout=)`, raising `TimeoutError` at the deadline, and `Lock.extend()` to renew the lease of a held lock without releasing it. Both are mirrored on the `from_thread` facade.
* ✨ Add `TaskLock.refresh()` so a task body that may outrun `max_lock_seconds` can renew its claim, raising `LockNotOwnedError` when the claim was lost.
* ✨ Add `retry_jitter` to `Lock` and `LeaderElection` (default 0.1): each retry sleeps `retry_interval * uniform(1 - jitter, 1 + jitter)`, so contending workers spread their attempts instead of retrying in lockstep.
* ✨ Add scheduler introspection: `next_fire_time` and `last_fire` on interval and cron tasks, with `FireInfo` (started_at, outcome, duration) exported from `grelmicro.task`.
* ✨ Add `Match.explain()` returning the human-readable matcher tree, and warn once when a predicate returns a non-bool value.
* ✨ Add a shared `AdmissionError` base so every gatekeeping rejection is catchable with one `except`. `RateLimitExceededError`, `BulkheadFullError`, `CircuitBreakerError`, and `WouldBlockError` now inherit it, so `except AdmissionError` handles a rate limiter over budget, a full bulkhead, an open circuit breaker, or a non-blocking lock that would block. It is purely additive: the existing per-primitive `except` clauses still work. PR [#354](https://github.com/grelinfo/grelmicro/pull/354).
* ✨ Add `RateLimiter.allow(key=...)` returning a `bool` for the common served-or-throttled branch, and make `RateLimitResult` truthy (`bool(result)` is `result.allowed`). `if await limiter.acquire(key=...):` now reads as the decision while `retry_after` and `remaining` stay available on the result. PR [#354](https://github.com/grelinfo/grelmicro/pull/354).
* ✨ Add serve-stale-on-error to the cache with `stale_ttl=` on `@cached`, `get_or_set`, and `TTLCache.set`. Each value keeps a fallback copy for `ttl + stale_ttl` seconds, so a recompute that fails after the TTL serves the last good value instead of raising, up to `stale_ttl` seconds late. A flaky upstream degrades to slightly stale data instead of an error storm. It composes with `lock` and `early`, an explicit delete or tag invalidation drops the fallback, and each stale serve records the `grelmicro.cache.stale_serves` metric. PR [#350](https://github.com/grelinfo/grelmicro/pull/350).
* ✨ Add SQLite cache and circuit breaker backends, completing the SQLite column of the capability matrix (the circuit breaker coordinates single-host multi-process state). PR [#349](https://github.com/grelinfo/grelmicro/pull/349).
* ✨ Add a durable `@tasks.cron(expr, timezone="UTC")` decorator that runs a task on a 5-field cron schedule (`minute hour day-of-month month day-of-week`). The parser is built in, with no external dependency, and supports `*`, steps, ranges, lists, and the `7`-as-Sunday alias. It uses standard Vixie day-of-month/day-of-week OR semantics. Each fire is claimed against a durable last-fire state via a new `ScheduleBackend` (Memory, Redis, Postgres, and SQLite), so the task runs at most once across all workers per fire. A fire missed while every worker was down replays once on restart, bounded by `misfire_grace_seconds`, and only the most recent missed fire runs. Wire it via `Coordination(provider)` or `Coordination(schedule=...)`. PR [#348](https://github.com/grelinfo/grelmicro/pull/348).
* ✨ Add a time-based stop to `Retry` with `max_seconds=`. Retrying stops as soon as either `attempts` is reached or the wall-clock budget elapses, whichever comes first (`attempts` still defaults to 3). Available on the `Retry.exponential`/`Retry.constant` factories, the constructor, and `RetryConfig` (env var `GREL_RETRY_{NAME}_MAX_SECONDS`). The budget reads the clock seam, so `VirtualClock` drives it in tests. PR [#347](https://github.com/grelinfo/grelmicro/pull/347).
* ✨ Re-export `FunctionTypeError` and `TaskAddOperationError` from `grelmicro.task`, so the task errors users catch live next to `TaskError` instead of only in `grelmicro.task.errors`. PR [#343](https://github.com/grelinfo/grelmicro/pull/343).
* ✨ Export the catch-all base `GrelmicroError` and the cross-cutting `DependencyNotFoundError`, `OutOfContextError`, and `SettingsValidationError` from the top-level `grelmicro` package, so `except GrelmicroError` catches any library error from one import. Re-export `WouldBlockError` and `CoordinationBackendError` from `grelmicro.coordination` (the latter moved into `grelmicro.coordination.errors`). PR [#343](https://github.com/grelinfo/grelmicro/pull/343).

### Fixed

* 🐛 Name the failing source in the `ExternalConfig` reload warning, so a broken config or secrets mount is no longer a generic warning. Each source loads under its own guard, so a config failure no longer hides a working secrets source. Source values are never logged.
* 🐛 Raise an actionable `RuntimeError` from a sync `@cached` call when the backend never captured a running loop, instead of an opaque `AttributeError`. The message says to open the backend with `async with micro:` first.
* 🐛 Reconcile cache tags on every Redis `set` and `set_many`, even with no tags. Re-setting a previously tagged key without tags now drops its stale tag membership, so a later `delete_tags` no longer wrongly removes it. PR [#353](https://github.com/grelinfo/grelmicro/pull/353).
* 🐛 Store the cache sidecar entries (the `early=` refresh metadata, and the new stale reserve) under a `\x1f` separator instead of `\x00`, so they are valid Postgres text keys. `@cached(early=...)` previously raised on a Postgres cache backend. PR [#350](https://github.com/grelinfo/grelmicro/pull/350).

### Docs

* 📝 Add `docs/architecture/decorators.md` documenting the bare `@deco` versus parametrized `@deco(...)` rule and which decorators wrap sync functions. PR [#343](https://github.com/grelinfo/grelmicro/pull/343).

## 0.27.0 - 2026-06-07

### Breaking

* 💥 Replace `@cached(stampede="local" | "distributed" | None)` with `@cached(lock=False | True | "local")`. `lock=True` folds concurrent misses and picks the cross-replica path automatically when the active app has a `Coordination` lock backend (in-process otherwise), `lock="local"` forces the in-process path, and the default is now `lock=False` (no protection, opt in explicitly). Migrate `stampede="local"` to `lock="local"`, `stampede="distributed"` to `lock=True`, and `stampede=None` to `lock=False`. Issue [#235](https://github.com/grelinfo/grelmicro/issues/235).
* 💥 Move `LeaderElection` out of `grelmicro.sync` into a new `grelmicro.coordination` package. Import it from `grelmicro.coordination`. `Sync.leader_election()` is removed: register a `Coordination` component and call `micro.coordination.leader_election(...)`. Leader election now runs on a dedicated `LeaderElectionBackend`, not the lock `SyncBackend`, so it can use a different vendor than `Lock` (Redis for `Lock`, a Kubernetes Lease for leader election). Issue [#223](https://github.com/grelinfo/grelmicro/issues/223).
* 💥 Unify `grelmicro.sync` into `grelmicro.coordination` and delete `grelmicro.sync`. Import `Lock`, `TaskLock`, `LeaderElection`, and `Coordination` from `grelmicro.coordination`. The `Sync` component is gone: use one `Coordination` component, which exposes `.lock(...)`, `.task_lock(...)`, and `.leader_election(...)`, and reach it on `micro.coordination`. The `SyncBackend` protocol is now `LockBackend`, the `*SyncAdapter` backends are now `*LockAdapter`, and the provider factory `.sync()` is renamed to `.lock()`. Issue [#223](https://github.com/grelinfo/grelmicro/issues/223).
* 💥 Make the JSON utilities internal. The `grelmicro.json` module is removed. Use `JsonSerializer` from `grelmicro.cache` for cache JSON, or `orjson` directly if you need raw fast JSON.

### Features

* ✨ Add a `Metrics` component that installs an OpenTelemetry `MeterProvider` for the app's lifetime, with OTLP, Prometheus, console, and none exporters. A `@measure` decorator times and counts any function, `metrics_router()` serves a Prometheus `/metrics` endpoint, and every built-in component (health, circuit breaker, retry, rate limiter, bulkhead, timeout, cache, tasks) emits its own metrics. All metric calls are no-ops without the `opentelemetry` extra or an active component.
* ✨ Leader election leases carry a Kubernetes-style `LeaderRecord` (holder, lease duration, acquire and renew times, leadership transitions, and free-form metadata). Read it from `LeaderElection.record`, set the metadata via `LeaderElection(metadata=...)`. Metadata-storing backends ship for memory, Redis, Postgres, and Kubernetes Lease, resolved through `provider.leader_election()` or passed to `Coordination(...)` directly. Issue [#223](https://github.com/grelinfo/grelmicro/issues/223).
* ✨ Add `grelmicro.testing.record(backend)` for protocol-level call assertions. It instruments a backend's public async methods in place and returns a `CallLog`, so the backend keeps its type and behavior while every call is recorded. Assert with `log.count(method, **kwargs)`, inspect `log.methods()`, or read the raw `log.calls`. Works like `pytest-mock`'s `mocker.spy`. Issue [#271](https://github.com/grelinfo/grelmicro/issues/271).
* ✨ Add cache tags, `get_or_set`, and batch operations. Tag entries via `set`, `set_many`, `get_or_set`, or `@cached(tags=["users", "user:{user_id}"])`, then invalidate a whole group with `delete_tags`. `get_or_set(key, factory)` computes a missing value once under the same stampede protection as `@cached(lock=True)`. `get_many`, `set_many`, and `delete_many` work on many keys at once. Tags and batch ops run on Memory, Redis, and Postgres.
* 📝 Correct the comparison page and capability matrix to show the Postgres and SQLite cache, rate limiter, and circuit breaker backends as shipped (they were stale-labeled "planned").
* 📝 Add a "what grelmicro is not" line to the README and docs landing for sharper first-read positioning.
* 🔧 Set the PyPI `Development Status` classifier to `4 - Beta`.
* ✨ Discover Providers and Adapters through entry-point groups. Third-party packages register under `grelmicro.providers` and `grelmicro.{kind}.adapters` (`coordination`, `cache`, `ratelimiter`, `circuitbreaker`) and resolve by short name, the same path first-party backends use. Unknown names raise `ProviderNotRegisteredError` or `AdapterNotRegisteredError` listing the installed names. New `docs/architecture/plugins.md` and an `examples/third-party-adapter/` skeleton. Issue [#234](https://github.com/grelinfo/grelmicro/issues/234).
* ✨ Add `VirtualClock` for deterministic time in tests. Time-dependent primitives (`Retry` backoff, `CircuitBreaker` half-open window, `RateLimiter` refill, `Shield` adaptive gate) read time through a clock seam (`grelmicro.clock.monotonic` / `sleep`). Install a `VirtualClock` (`Grelmicro(uses=[clock, ...])` or `async with VirtualClock()`) and call `clock.advance(seconds)` to drive that behavior with no real waiting. With no clock registered, the seam forwards to `time.monotonic` and `asyncio.sleep`, so production keeps real time. Issue [#272](https://github.com/grelinfo/grelmicro/issues/272).
* ✨ Auto-discover shared Providers in `Grelmicro(uses=[...])`. A Provider held by a Component (`Coordination(redis)`, `Cache(redis)`) no longer has to be listed separately: it is adopted and lifecycled exactly once, opened before the Components that hold it. Listing it explicitly stays valid and keeps control over lifecycle order. Issue [#263](https://github.com/grelinfo/grelmicro/issues/263).

### Docs

* 📝 Lead every feature page with the simplest runnable example, then explain, moving deep theory into collapsible sections. Covers the resilience patterns and the cache, coordination, logging, health, tracing, and task guides.

## 0.26.0 - 2026-06-05

### Breaking

* 💥 The `Task` protocol's `__call__` now takes a `stop: asyncio.Event | None = None` keyword used for graceful shutdown. Custom `Task` implementations must accept it. The built-in `interval` tasks and `LeaderElection` are unaffected. Issue [#187](https://github.com/grelinfo/grelmicro/issues/187).
* 💥 Replace the `@cached(lock=...)` parameter with `@cached(stampede="local" | "distributed" | None)`. `lock=True` becomes `stampede="local"` (now the default), `lock=False` becomes `stampede=None`, and the custom-context-manager form is dropped in favor of the `"distributed"` cross-replica mode. Issue [#235](https://github.com/grelinfo/grelmicro/issues/235).

### Features

* 📝 Add a runnable FastAPI demo under `examples/fastapi-demo/`. `docker compose up --wait` starts Redis, Postgres, and a FastAPI app that exercises every Pattern (cache, rate limiter, circuit breaker, distributed lock, leader-gated task, health probes), with a `Demo Smoke` CI job and a `just demo` shortcut. Issue [#166](https://github.com/grelinfo/grelmicro/issues/166).
* 📝 Add a ConfigMap-watcher example wiring `reconfigure()` (`docs/configuration/reconfigure-from-configmap.md`), with a `SIGHUP` variant for non-Kubernetes hosts. Issue [#169](https://github.com/grelinfo/grelmicro/issues/169).
* ✨ Accept bare zero-arg classes in `Grelmicro(uses=[...])`, `micro.use(...)`, and the `Sync` / `Cache` / `RateLimiters` / `CircuitBreakers` constructors. `uses=[MemorySyncAdapter]` and `Sync(MemorySyncAdapter)` now work without the trailing `()`, in the spirit of FastAPI's `Depends(dep)`. A class that needs constructor arguments raises a clear error. Issue [#263](https://github.com/grelinfo/grelmicro/issues/263).
* ✨ Guard against two overlapping `Grelmicro` apps clobbering process-global state. Opening a second app that registers `Log` or `Trace` while another such app is active now raises `MultipleActiveAppsError`. Apps without those components overlap freely. Pass `Grelmicro(allow_multiple=True)` to opt out. New `docs/architecture/multiple-apps.md` documents the policy. Issue [#266](https://github.com/grelinfo/grelmicro/issues/266).
* ✨ Add `Tasks(shutdown_timeout=...)` for graceful shutdown. On exit, `Tasks` signals every `interval` task to finish its current run and stop, force-cancelling only stragglers that outlast the timeout. The default `30.0` matches Kubernetes' `terminationGracePeriodSeconds`, and `LeaderElection` releases leadership on the same signal. New `docs/architecture/graceful-shutdown.md` covers signal wiring. Issue [#187](https://github.com/grelinfo/grelmicro/issues/187).
* ✨ Add a three-layer cache stampede menu to `@cached`. `stampede="local"` (default) folds concurrent same-key misses to one in-process run, `stampede="distributed"` coordinates across replicas through the `Sync` component, and `early=` (XFetch) refreshes the hottest keys in the background before they expire so no caller blocks. Issue [#235](https://github.com/grelinfo/grelmicro/issues/235).
* ✨ Add `LeaderElection.last_confirmation_age()` (seconds since the last backend response that confirmed local leadership, `None` until first acquisition and after confirmed loss) and `LeaderElection.is_leader_confirmed_within(max_age)` (stricter variant of `is_leader()` that requires a recent backend renewal). The `is_leader()` docstring now spells out the advisory uncertainty window during a backend partition.
* ✨ Add `Grelmicro(strict=True)` to raise `LifecycleOrderError` instead of warning when a Component holds a Provider that is missing from `uses=` or listed after the dependent Component. The default `False` preserves the lenient warn-only behavior. `LifecycleOrderError` is exported from `grelmicro`.
* ✨ Add `Shield` resilience pattern: per-attempt timeout, retry-budget-gated retries, CUBIC-style adaptive rate limiter, optional cache and fallback recovery paths. Three profiles (`internal`, `api`, `slow`) cover the common cases. Decorator (`@shield`, `@shield.api(...)`), class (`Shield.api("name")`), and imperative (`Shield.api("name").run(fn, ...)`) forms supported. Issue [#249](https://github.com/grelinfo/grelmicro/issues/249).
* ✨ Add `TTLCacheConfig` and expose it via `TTLCache.config`. Matches the frozen-config shape used by every other primitive.
* ✨ Add `RedisProvider.safe_url` and `PostgresProvider.safe_url` returning the resolved URL with the password replaced by `***`. The new `__repr__` on both providers uses the safe form so credentials never leak through logs or tracebacks.
* ✨ Add `TracingConfig.shutdown_timeout` (default `5.0` seconds). `Trace.__aexit__` now runs `TracerProvider.shutdown()` in a thread with this deadline so a slow or broken exporter no longer hangs application shutdown.
* ✨ Add `SQLiteProvider` and SQLite rate limiting. Use `RateLimiters(SQLiteProvider("app.db"))` for file-backed limits on a single host. Each acquire runs a read-modify-write inside a `BEGIN IMMEDIATE` transaction. Issue [#173](https://github.com/grelinfo/grelmicro/issues/173).
* ✨ Add `PostgresCircuitBreakerAdapter` for fleet-wide circuit breaker state on Postgres, plus `PostgresProvider.breaker()` so `CircuitBreakers(postgres)` resolves it. Transitions run in PL/pgSQL functions guarded by `pg_advisory_xact_lock`.
* ✨ Add `Bulkhead` resilience pattern to cap concurrent in-flight calls. `max_concurrent` bounds concurrency, `max_wait` lets callers queue briefly before a `BulkheadFullError` (default fails fast), and `max_workers` runs blocking work through `bulkhead.to_thread` on a dedicated pool. Async context manager and decorator forms. Issue [#168](https://github.com/grelinfo/grelmicro/issues/168).
* ✨ Add `Bulkhead(uses=[...])` to scope Providers and Components to a bulkhead. Inside the scope, a Pattern resolving its default backend picks up the bulkhead's Component, isolating a business context onto its own pool. Explicit `backend=` still wins. Issue [#168](https://github.com/grelinfo/grelmicro/issues/168).

### Fixes

* 🐛 The README and `simple_fastapi_app.py` FastAPI examples now pass an explicit `backend=` to patterns used inside request handlers. Request handlers run outside the app's ambient `Grelmicro.current()` scope, so the previous ambient form raised `NoActiveAppError` (locks, cache) or silently fell back to an in-memory backend (rate limiter, circuit breaker) at runtime. Background `Tasks` keep using ambient resolution. Ambient resolution in handlers is tracked in [#328](https://github.com/grelinfo/grelmicro/issues/328).
* 🔒 `SettingsValidationError` no longer echoes the offending input value. Env-loaded credentials (DSNs, tokens) no longer surface in error messages.
* 🚨 `ComponentNotRegisteredError` from `Grelmicro.get(kind, name)` now lists every registered `(kind, name)` pair (or states that none are registered). Agents and developers see what is available without inspecting the container.
* 🚨 `HealthChecks.add` invalid-name errors now include valid examples (`'redis'`, `'db-primary'`, `'weather:circuitbreaker'`) alongside the regex.
* 🐛 `Log.__aenter__` and `Log.__aexit__` now serialize on a class-level `threading.Lock` so concurrent `Grelmicro` lifecycles in the same process cannot interleave the stdlib root-logger snapshot / restore sequence.
* 🐛 Unexpected exceptions inside a health check now surface as `"TypeName: message"` in the `CheckResult.error` field instead of the generic `"Health check failed"`. Operators reading only the `/healthz` payload can identify the failing class without grepping logs.
* 🔒 `Lock("...")` now validates the name against `^[A-Za-z0-9][A-Za-z0-9._:/-]*$` (max 200 chars). Names with whitespace, control characters, or leading separators are rejected with a message that includes valid examples. Existing namespaced names (`users:42`, `payments/eu`, `weather.svc`) keep working.
* ⚡ `DuplicateFilter` now sweeps entries older than `ttl_seconds` once per window, so high-cardinality log floods stop evicting still-active keys by size pressure.

### Docs

* 📝 Lead `README.md` and `docs/index.md` with a one-route, one-primitive FastAPI example before the full composition demo.
* 📝 Annotate `Grelmicro.use`, `Grelmicro.get`, `instrument`, and `CacheBackend` protocol parameters with `Annotated[..., Doc(...)]`.
* 📝 Align the `CONTRIBUTING.md` discriminator rule with the code: `kind` (not `type`).
* 📝 Document the per-process scope of `Tasks` and point at `TaskLock` / `LeaderElection` for cluster-wide scheduling.
* 📝 Add a Kubernetes operational-assumptions section covering RBAC, API server availability, etcd latency, and single-cluster scope to `docs/architecture/kubernetes.md`.
* 📝 Fix the `sync.md → task.md#tasks` internal anchor so `mkdocs --strict` no longer reports it.
* 📝 Add a lifespan-only example (one provider, one component) between the minimal example and the full composition demo in `README.md` and `docs/index.md`.
* 📝 Drop unsupported claims and idioms from the landing copy ("Stop reinventing the wheel", "battle-tested in production", "TL;DR").
* 📝 Add `Start here` / `Common recipes` lead lines to every page under `docs/reference/`.
* 📝 Add an explicit `Running tests` section to `CONTRIBUTING.md` with the commands for unit-only, integration-only, and the full local gate.
* 📝 Add a `What should I pick?` decision tree to the top of `docs/comparison.md` so readers can map their situation to the right tool (one primitive, two or more, task queue, workflow engine, web framework).
* 📝 Add a `Your first contribution` section to `CONTRIBUTING.md` with the expected code, test, and docs shape and a pointer to the `good first issue` label.
* 📝 Add `Annotated[..., Doc(...)]` to the `SyncBackend`, `RetryStrategy`, `RateLimiterStrategy`, `RateLimiterBackend`, `CircuitBreakerStrategy`, and `CircuitBreakerBackend` protocol parameters so IDE and LLM tools surface the same hints on backends as on user-facing primitives.
* 📝 Group the `grelmicro.resilience` package docstring into front doors, components, adapters, and configs so import-site hover help guides agents and humans to the preferred entry point.
* 📝 Document that auto-generated task references (`module:qualname`) surface in logs, distributed lock keys, and metric labels. Suggest passing an explicit `name=` for sensitive workflows in `validate_and_generate_reference` and the `docs/task.md` Interval Task section.
* 📝 Add a `Why Python 3.12` section to `docs/installation.md` listing the language features (PEP 695, `asyncio.timeout`) that drive the floor, and note that CI runs the matrix on every advertised classifier (3.12, 3.13, 3.14).
* 📝 Add a `Platforms` column to the Optional extras table in `docs/installation.md` calling out that `uvloop` is skipped on Windows and PyPy.
* 📝 Document `RateLimitResult.remaining` as an estimate for continuous-state algorithms (GCRA-based sliding window). Enforcement still uses exact state, so the next `acquire` may be denied even when `remaining > 0`.
* 📝 Add a FastStream resilience recipe (`docs/snippets/resilience/faststream.py`) that uses a fleet-wide per-key `Lock` and a sliding-window `RateLimiter` inside a Redis-broker subscriber. Linked from `docs/resilience/index.md`.
* 📝 Formalize the `test_<component>_<scenario>_<expected_outcome>` test-name shape in `CONTRIBUTING.md` with three concrete examples.
* 📝 Add `docs/benchmarks.md` with reproducible request-path benchmarks for the rate limiter, circuit breaker, cache, and lock, plus runnable scripts under `benchmarks/`.
* 📝 Add a `Choosing a backend` guide to the sync, cache, rate limiter, and circuit breaker pages.
* 📝 Expand `docs/json.md` with supported types, the orjson fallback, and serializer boundaries.
* 📝 Note that the default OTLP HTTP trace exporter expects a running collector in `docs/tracing.md`, with `CONSOLE` and `NONE` for local development.

### Internal

* 🔒 `@instrument` now filters arguments whose names match common secret keywords (`password`, `token`, `secret`, `api_key`, `authorization`, `cookie`, ... matched case-insensitively) from both span attributes and log context. Pass extra names via `skip=` for custom secret-bearing parameters. Unchanged for non-sensitive args.
* 🔧 Replace the optional `orjson` redef-as-`Any | None` pattern in `grelmicro/_json.py` with try/except branches that define the dumps/loads functions in scope. The per-call `# type: ignore[union-attr]` directives are gone, and `orjson` keeps its real type from the stub package in the available branch.
* 🚨 `Trace.__aenter__` now raises `TracingError` if `opentelemetry.trace._TRACER_PROVIDER` is missing instead of silently no-op patching. A future OTel that drops the private global surfaces a clear error pointing at the workaround. An inline comment near the patch documents why the private attribute is required.
* 🔒 `PickleSerializer` docs upgraded to a Danger callout. Pickle is now framed as trusted in-process backends only, and the `@cached` decorator example leads with `JsonSerializer`. The `TTLCache` docstring lists Pydantic and JSON before Pickle.
* 🔧 Comment why `_env_prefix=env_prefix` needs a type-ignore in `RedisProvider` and `PostgresProvider` (pydantic-settings runtime kwarg the stubs do not expose).
* ⚡ Snapshot hot config fields (`cost`, `allowed_repetitions`, `ttl_seconds`, `cache_size`) onto `RateLimitFilter` and `DuplicateFilter` instances during setup so the per-record `filter()` path reads plain attrs instead of walking the Pydantic config.
* 🔧 Drop three unused `ty: ignore` directives in `grelmicro/_json.py`.
* ⚡ `@cached(lock=True)` per-key lock dictionaries now bound their size with LRU eviction (1024 entries). High-cardinality miss-heavy workloads no longer accumulate `asyncio.Lock` / `threading.Lock` objects indefinitely. Held locks are never evicted, so in-flight stampede protection is preserved.
* 🔒 `PostgresRateLimiterAdapter` advisory locks now use `pg_advisory_xact_lock(hashtextextended(key, namespace))`. The grelmicro-specific seed gives rate-limiter keys their own 64-bit lock-id space, isolating them from any other advisory lock in the same database and reducing intra-rate-limiter collisions from a 32-bit birthday risk to a 64-bit one.
* ✅ Add a `tests/typing/` sample (`test_cache_generics.py`) that uses `typing.assert_type` to lock in `TTLCache[T]`, `PickleSerializer[T]`, and `PydanticSerializer[T]` inference end-to-end. A regression that widens inference back to `Any` fails `uv run ty check`.
* ✅ Add a guard test that every `_LAZY` key in `grelmicro/resilience/__init__.py` is exported in `__all__` and actually resolves at runtime.
* ✅ Add Hypothesis property tests for token-bucket and sliding-window math and for exponential backoff jitter bounds.
* ✅ Enable branch coverage (`--cov-branch`). The 100% gate now covers both lines and branches. Defensive guards against impossible state are marked with `# pragma: no branch`.
* 🔧 Document why every `type: ignore` and `ty: ignore` in `grelmicro/_config.py` is required (Pydantic dynamic-subclass boundary).
* 🔧 Explain the double-checked `pragma: no cover` in `Reconfigurable.reconfigure` so future contributors see the concurrent-caller intent.
* 🔧 Add inline attribution cues to `grelmicro/task/_utils.py` and `grelmicro/resilience/_protocol.py` / `grelmicro/cache/_protocol.py` so readers immediately see where third-party adaptations live and that protocol bodies live in concrete adapters.
* 🔧 Fix the `THIRD_PARTY_NOTICES.md` path to `grelmicro/resilience/ratelimiter/redis.py`.

## 0.25.0 - 2026-05-21

### Features

* ✨ Add `Timeout` reconfigurable resilience pattern. `Timeout("db", seconds=2.0)` wraps `asyncio.timeout`, usable as an async context manager (`async with db_timeout:`) or decorator on async functions. `TimeoutConfig` is a frozen three-paths Pydantic config with `seconds: PositiveFloat`. Env prefix `GREL_TIMEOUT_{NAME_UPPER}_`. Inherits `Reconfigurable[TimeoutConfig]` for live deadline swaps. Issue [#176](https://github.com/grelinfo/grelmicro/issues/176).
* ✨ Add `Fallback` primitive with decorator, block, and class forms. `@fallback(when=..., default=...)` / `@fallback(when=..., factory=...)` swap a matched exception for a safe value. `async with falling_back(when=..., default=...) as result:` covers inline blocks. `Fallback("name", when=..., default=...)` is the named, reconfigurable class form. `FallbackConfig` is a frozen three-paths Pydantic config with `default` / `factory` mutually exclusive. `when=` matches Retry's keyword so the `Match` DSL stays universal. Composition order documented in [Composing patterns](resilience/composition.md). Issue [#199](https://github.com/grelinfo/grelmicro/issues/199).
* ✨ Add `PostgresCacheAdapter` for Postgres-backed cache storage. Register via `Grelmicro(uses=[postgres, Cache(postgres)])`. Entries land in a single `grelmicro_cache` table keyed on `key TEXT PRIMARY KEY` with `value BYTEA` and `expires_at TIMESTAMPTZ`. `get` filters expired rows with `WHERE expires_at > NOW()`, `set` is one `INSERT ... ON CONFLICT DO UPDATE`. Schema auto-migrates on first connect, opt out with `auto_migrate=False`. Optional janitor reclaims storage when `cleanup_interval=` is set (off by default). Issue [#167](https://github.com/grelinfo/grelmicro/issues/167).
* ✨ Add `PostgresRateLimiterAdapter` for fleet-wide rate limiting on Postgres. Register via `Grelmicro(uses=[postgres, RateLimiters(postgres)])` and `RateLimiter.token_bucket(...)` or `RateLimiter.sliding_window(...)` runs against a single `grelmicro_rate_limiter` table. `acquire` and `peek` each run one round-trip to a PL/pgSQL function. Concurrent writes for the same key are serialized with `pg_advisory_xact_lock`. Schema and functions auto-migrate on first connect, opt out with `auto_migrate=False`. Issue [#164](https://github.com/grelinfo/grelmicro/issues/164).

## 0.24.0 - 2026-05-18

### Features

* ✨ Add `CircuitBreakerStrategy` Protocol and `CircuitBreakerBackend.bind(name, config) -> Strategy`. Mirrors the RateLimiter shape so a second algorithm plugs in without breaking changes. `CircuitBreakerConfig` gains a `kind: Literal["consecutive_count"]` discriminator. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* ✨ Add `RedisCircuitBreakerAdapter` for fleet-wide breaker state. Register via `Grelmicro(uses=[redis, CircuitBreakers(redis)])` and `CircuitBreaker("name")` consults Redis for admission, counters, and transitions. Half-open admission cap is enforced globally via atomic Lua scripts. `last_error` and `last_error_time` stay per-replica. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* ✨ Add `CircuitBreaker.consecutive_count(name, ...)` factory classmethod, mirroring `RateLimiter.token_bucket(...)` and `RateLimiter.sliding_window(...)`. Each algorithm of every Pattern lands as a classmethod on the Pattern class. The algorithm-config module loads lazily on first call. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* ✨ `grelmicro.resilience` is now a PEP 562 lazy package: `from grelmicro.resilience import CircuitBreaker` no longer loads `RateLimiter`, its algorithm configs, or memory/redis adapters. Same in the other direction. Top-level `__getattr__` dispatches to the right subpackage on first access. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).

### Breaking

* 💥 `CircuitBreaker.transition_to_closed`, `transition_to_open`, `transition_to_half_open`, `transition_to_forced_open`, `transition_to_forced_closed`, and `restart` are now `async def`. Add `await` at every call site. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* 💥 `CircuitBreakerBackend` Protocol is now lifecycle + `bind(name, config)`. Custom backends should return a `CircuitBreakerStrategy` instance from `bind`. `register(breaker)` and the local fast-path are dropped: every backend (including `MemoryCircuitBreakerAdapter`) goes through the Strategy. Memory state lives in adapter-owned dicts keyed by breaker name. `CircuitBreakerSharedState` renamed to `CircuitBreakerSnapshot`. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* 💥 `CircuitBreakerConfig` is now a `Discriminator("kind")`-tagged union (matches `RateLimiterConfig`). Instantiate `ConsecutiveCountConfig(...)` directly. The algorithm config lives at `grelmicro.resilience.circuitbreaker.consecutive_count`. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* 💥 `FORCED_OPEN` and `FORCED_CLOSED` no longer increment `consecutive_error_count` / `consecutive_success_count`. Per-replica `total_error_count` / `total_success_count` still tick. Dashboards keying off consecutive counts during forced states need updating. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* 💥 Resilience layout: each Pattern is now a subpackage with its algorithm configs and adapters as siblings. `grelmicro.resilience.memory` → `grelmicro.resilience.circuitbreaker.memory` and `grelmicro.resilience.ratelimiter.memory`. `grelmicro.resilience.redis` → `grelmicro.resilience.circuitbreaker.redis` and `grelmicro.resilience.ratelimiter.redis`. `grelmicro.resilience.algorithms` is gone: rate-limiter configs live at `grelmicro.resilience.ratelimiter.{token_bucket,sliding_window}`, circuit-breaker configs at `grelmicro.resilience.circuitbreaker.consecutive_count`. Top-level `from grelmicro.resilience import ...` shortcuts are unchanged. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* 💥 Rename Components: `Breaker` → `CircuitBreakers`, `RateLimit` → `RateLimiters`. Plural matches existing Component convention (`Tasks`, `HealthChecks`). Mechanical migration: replace `Breaker(...)` with `CircuitBreakers(...)` and `RateLimit(...)` with `RateLimiters(...)` at every call site. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* 💥 `CircuitBreaker.__init__` drops the algorithm kwargs path (`error_threshold=`, `success_threshold=`, `reset_timeout=`, `half_open_capacity=`, `log_level=`, `ignore_exceptions=`, `env_prefix=`, `env_load=`). Signature is now `CircuitBreaker(name, config=None, *, backend=None)`, matching `RateLimiter`. Use `CircuitBreaker.consecutive_count("name", error_threshold=5, ...)` for the simple case, `CircuitBreaker("name", ConsecutiveCountConfig(...))` for the declarative case, or bare `CircuitBreaker("name")` for defaults. Env loading via `GREL_CIRCUIT_BREAKER_*` is gone: build the config from `pydantic-settings` if you need that. Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).
* ✨ `CircuitBreaker` and `RateLimiter` fall back to a process-global implicit `MemoryCircuitBreakerAdapter` / `MemoryRateLimiterAdapter` when no `CircuitBreakers` / `RateLimiters` Component is registered. `CircuitBreaker("payments")` and `RateLimiter.token_bucket("api", capacity=10, refill_rate=1)` work without any `Grelmicro(uses=[...])` setup. Fleet-wide opt-in stays explicit (`Grelmicro(uses=[redis, CircuitBreakers(redis), RateLimiters(redis)])`). Issue [#163](https://github.com/grelinfo/grelmicro/issues/163).

## 0.23.0 - 2026-05-17

### Breaking

* 💥 Rename the discriminator field from `type` to `kind` on every tagged union. Affects `RateLimiterConfig` (`TokenBucketConfig`, `SlidingWindowConfig`) and `RetryBackoffConfig` (`ExponentialBackoff`, `ConstantBackoff`, `LinearBackoff`, `FibonacciBackoff`, `RandomBackoff`). Serialized YAML and JSON configs must replace `type:` with `kind:` (for example `GREL_RETRY_FOO_BACKOFF={"kind":"exponential",...}`). Frees the Python `type` builtin from being shadowed on every config object. Issue [#268](https://github.com/grelinfo/grelmicro/issues/268).
* 💥 Rename `GCRAConfig` to `SlidingWindowConfig` and `RateLimiter.gcra(...)` to `RateLimiter.sliding_window(...)`. The discriminator value also moves from `"gcra"` to `"sliding_window"`. Module `grelmicro.resilience.algorithms.gcra` becomes `grelmicro.resilience.algorithms.sliding_window`. Internal strategy classes (`_RedisGCRA`, `_MemoryGCRA`) keep their names since they describe the underlying algorithm. Issue [#259](https://github.com/grelinfo/grelmicro/issues/259).

### Features

* ✨ Add `Log` and `Trace` components. Register `Log()` and `Trace()` in `Grelmicro(uses=[...])` to wire observability through the same verb as `Sync`, `Cache`, `RateLimit`, `Breaker`, and `Tasks`. `Log()` wraps `grelmicro.log.configure(...)` and snapshots stdlib root handlers on enter so sequential apps in tests do not stack handlers. `Trace()` owns an OTel `TracerProvider`: builds it from `TracingConfig` (env prefix `GREL_TRACE_`), installs it on enter, shuts it down and restores the prior global provider on exit. OTLP HTTP and gRPC exporters are lazy-imported. Issue [#224](https://github.com/grelinfo/grelmicro/issues/224).

### Docs

* 📝 Add [Testing](architecture/testing.md) page documenting `micro.override(...)` and the conftest recipe. Issue [#236](https://github.com/grelinfo/grelmicro/issues/236).
* 📝 Add [Capability matrix](capabilities.md) page covering Pattern × Adapter pairs for `1.0.0`. Issue [#161](https://github.com/grelinfo/grelmicro/issues/161).

## 0.22.0 - 2026-05-16

### Features

* ✨ Add `Grelmicro` app object and `Component` protocol. The user composes everything attached to the app into one container and opens it with `async with micro:`. Single `Grelmicro.use(item)` registration verb (and `uses=` constructor kwarg) accepts `Component` instances (registered with `(kind, name)` lookup, exposed on `micro.<kind>`), first-party backends (auto-wrapped into their matching Component: `RedisCacheAdapter` → `Cache`, `RedisSyncAdapter` → `Sync`), and any other async context manager (lifecycled only, caller keeps the reference). Typed accessors `micro.sync` and `micro.cache` provide IDE completion. `Grelmicro.components` returns the registered Components in order for `/healthz`-style introspection. Issue [#208](https://github.com/grelinfo/grelmicro/issues/208), epic [#201](https://github.com/grelinfo/grelmicro/issues/201), unified in [#219](https://github.com/grelinfo/grelmicro/issues/219), `Component` rename and `.components` accessor in [#233](https://github.com/grelinfo/grelmicro/issues/233).
* ✨ Add `Sync` component. Wraps a `SyncBackend` and exposes `lock(...)`, `task_lock(...)`, `leader_election(...)` factories. Use it via `Grelmicro(uses=[redis, Sync(redis)])` (Provider-direct) or `Sync(MemorySyncAdapter())` (Backend-direct). Reach it on `micro.sync`. Issue [#210](https://github.com/grelinfo/grelmicro/issues/210).
* ✨ Add `Cache` component. Wraps a `CacheBackend` and exposes a `ttl(...)` factory that builds a `TTLCache` bound to the wrapped backend. Use it via `Grelmicro(uses=[redis, Cache(redis)])` (Provider-direct) or `Cache(MemoryCacheAdapter())` (Backend-direct). Reach it on `micro.cache`. Issue [#212](https://github.com/grelinfo/grelmicro/issues/212).
* ✨ Add Component-direct Provider API. `Sync`, `Cache`, `RateLimit`, and `Breaker` accept a `Provider` or a `Backend` instance. When given a Provider, the Component calls `provider.sync()`, `provider.cache()`, `provider.ratelimiter()`, or `provider.breaker()` to build the matching adapter. Add `Provider` base class in `grelmicro.providers._base` with the four factory methods. Add `RedisProvider.ratelimiter()` returning a `RedisRateLimiterAdapter`. The Adapter classes stay public as escape hatches for custom Providers, but the recommended user code uses `Sync(redis)` instead of `Sync(RedisSyncAdapter(provider=redis))`.
* ✨ Add `Grelmicro.current()` classmethod for ambient lookup. Inside `async with micro:` it returns the active app for the current asyncio task.
* ✨ Add `Retry` primitive with decorator, block, and class forms. Five backoff algorithms ship: `ExponentialBackoff` (default, with full jitter), `ConstantBackoff`, `LinearBackoff`, `FibonacciBackoff`, and `RandomBackoff`. `when=` is required and accepts a `Match` (or shorthand). Live reconfiguration via `Reconfigurable[RetryConfig]`. Three-paths configuration. Underlying exception is re-raised with a PEP 678 note on exhaustion. Issue [#165](https://github.com/grelinfo/grelmicro/issues/165).
* ✨ Add `Match` and `Outcome` to `grelmicro.resilience`. `Match` is the resilience-wide outcome filter DSL: `Match.exception(...)`, `Match.result(...)`, `Match.exception_message(...)`, `Match.exception_cause(...)`, `Match.predicate(...)`, `Match.always()`, `Match.never()` plus their `not_*` twins, composed with the `|` and `&` operators. `Outcome[T]` is the dataclass passed to custom predicates (`exception`, `result`, `raised`). Issue [#242](https://github.com/grelinfo/grelmicro/issues/242).
* ✨ Add `grelmicro.providers.redis.RedisProvider`. First-class Redis connection holder shared across components: `RedisProvider("redis://...")`, `RedisProvider(host="...", port=...)`, `RedisProvider()` (env-driven via `REDIS_*`), `RedisProvider.from_config(RedisConfig(...))`, and `RedisProvider.from_client(client, own=False)` for bring-your-own clients. `Grelmicro` dedupes implicit providers by `(provider_class, env_prefix)`, so two adapters with the same prefix share one connection pool. Issue [#226](https://github.com/grelinfo/grelmicro/issues/226).
* ✨ Add `grelmicro.providers.postgres.PostgresProvider`. First-class Postgres connection holder wrapping an `asyncpg.Pool`: `PostgresProvider("postgresql://...")`, `PostgresProvider(host=..., database=..., user=..., password=...)`, `PostgresProvider()` (env-driven via `POSTGRES_*`), `PostgresProvider.from_config(PostgresConfig(...))`, and `PostgresProvider.from_client(pool, own=False)` for bring-your-own pools. Shares the same `(provider_class, env_prefix)` dedupe as `RedisProvider`. Issue [#255](https://github.com/grelinfo/grelmicro/issues/255).

### Breaking

* 💥 Patterns `RateLimiter`, `CircuitBreaker`, and the FastAPI health router resolve through the active `Grelmicro` app. Add the two new Components `RateLimit` (wraps `RateLimiterBackend`, kind `"ratelimiter"`) and `Breaker` (wraps `CircuitBreakerBackend`, kind `"circuitbreaker"`). `Grelmicro.use(...)` auto-wraps a `RateLimiterBackend` or `CircuitBreakerBackend` instance into its matching Component. `HealthChecks` becomes a Component (`kind = "health"`, default `name = "default"`). Pass it to `Grelmicro(uses=[...])` and the FastAPI `health_router()` resolves it via `Grelmicro.current()`. Delete the `rate_limiter_backend_registry`, `circuit_breaker_backend_registry`, `health_checks` registries plus `grelmicro/_backends.py` (`BackendRegistry`, `BackendNotLoadedError`, `BackendAlreadyRegisteredError`). Closes out [#201](https://github.com/grelinfo/grelmicro/issues/201). Issue [#261](https://github.com/grelinfo/grelmicro/issues/261).
* 💥 Redis adapters now take `provider=` or `env_prefix=`, not a positional `url=`. `RedisSyncAdapter`, `RedisCacheAdapter`, and `RedisRateLimiterAdapter` lose their `url=` argument. Pass `provider=RedisProvider(...)` to share a pool, or rely on `env_prefix=` (default `REDIS_`) to build one. Issue [#226](https://github.com/grelinfo/grelmicro/issues/226).
* 💥 `PostgresSyncAdapter` now takes `provider=` or `env_prefix=`, not a positional `url=`. Pass `provider=PostgresProvider(...)` to share a pool, or rely on `env_prefix=` (default `POSTGRES_`) to build one. Issue [#255](https://github.com/grelinfo/grelmicro/issues/255).
* 💥 Rename `TaskManager` to `Tasks`. Class still extends `TaskRouter`, mirroring FastAPI's `APIRouter` ← `FastAPI` shape. Update imports to `from grelmicro.task import Tasks`. Issue [#218](https://github.com/grelinfo/grelmicro/issues/218).
* 💥 Rename `HealthRegistry` to `HealthChecks` (and `HealthRegistryConfig` to `HealthChecksConfig`). Update imports to `from grelmicro.health import HealthChecks`. Issue [#201](https://github.com/grelinfo/grelmicro/issues/201).
* 💥 Rename concrete backends to `*Adapter`. `MemorySyncBackend`, `RedisSyncBackend`, `PostgresSyncBackend`, `SQLiteSyncBackend`, `KubernetesSyncBackend`, `MemoryCacheBackend`, `RedisCacheBackend`, `MemoryRateLimiterBackend`, `RedisRateLimiterBackend`, and `MemoryCircuitBreakerBackend` become `*Adapter`. The `SyncBackend`, `CacheBackend`, `RateLimiterBackend`, and `CircuitBreakerBackend` Protocols stay as-is. Issue [#201](https://github.com/grelinfo/grelmicro/issues/201).
* 💥 Rename nested backoff classes to drop the redundant `Config` suffix. `ExponentialBackoffConfig`, `ConstantBackoffConfig`, `LinearBackoffConfig`, `FibonacciBackoffConfig`, and `RandomBackoffConfig` become `ExponentialBackoff`, `ConstantBackoff`, `LinearBackoff`, `FibonacciBackoff`, and `RandomBackoff`. The `RetryBackoffConfig` discriminated-union alias and the JSON discriminator (`type: "exponential"`) are unchanged. Issue [#239](https://github.com/grelinfo/grelmicro/issues/239).
* 💥 Rename the `Module` protocol to `Component` to avoid clashing with Python's own "module". `ModuleAlreadyRegisteredError` becomes `ComponentAlreadyRegisteredError` and `ModuleNotRegisteredError` becomes `ComponentNotRegisteredError`. The `Sync` and `Cache` classes keep their names. No deprecation shim. Issue [#233](https://github.com/grelinfo/grelmicro/issues/233).
* 💥 Rename the env-loading flag to align the per-call kwarg and the global env var. `read_env=` becomes `env_load=` on every component, `GREL_CONFIG_FROM_ENV` becomes `GREL_ENV_LOAD`, and the `grelmicro._config.env_opt_in_enabled()` helper becomes `env_load_default()`. No deprecation shim. Issue [#232](https://github.com/grelinfo/grelmicro/issues/232).
* 💥 Remove the module-level registry and lifespan API. `grelmicro.lifespan()` is gone. The `register` / `unregister` / `use` / `use_backend` / `use_registry` helpers across `grelmicro.{sync,cache,health,resilience}` (plus the resilience circuit-breaker variants) are gone. Patterns (`Lock`, `TaskLock`, `LeaderElection`, `TTLCache`) now resolve their backend via `Grelmicro.current()` at every call. Build a `Grelmicro(uses=[...])` and open it with `async with micro:`. The `grelmicro.sync._backends` and `grelmicro.cache._backends` modules are removed (sync and cache resolve through the app). The internal `rate_limiter_backend_registry`, `circuit_breaker_backend_registry`, and `health_checks` registries stay private until follow-up issues introduce their Component wrappers. Issue [#207](https://github.com/grelinfo/grelmicro/issues/207).
* 💥 `Retry` outcome filter is now `when=` accepting a `Match`. The old `on=` parameter is gone. The `Match` DSL (`Match.exception(...)`, `Match.result(...)`, `Match.exception_message(...)`, `Match.exception_cause(...)`, `Match.always()`, `Match.never()`, `Match.predicate(...)`) plus their `not_*` twins and the `|`/`&` operators cover the common retry-filter surface. Bare-class shorthand is still accepted (`when=httpx.HTTPError`). Result-based retry lands in the same change: `when=Match.result(None)` retries until the function stops returning `None`. Env var renamed `GREL_RETRY_{NAME}_ON` → `GREL_RETRY_{NAME}_WHEN`. Issue [#242](https://github.com/grelinfo/grelmicro/issues/242).

### Internal

* ⚡ Defer the `opentelemetry` import in `grelmicro.trace`. `import grelmicro.trace` no longer loads `opentelemetry` (was 16 modules). The package is resolved lazily on first call to `instrument`, `span`, or `add_context` and cached. Issue [#189](https://github.com/grelinfo/grelmicro/issues/189).

## 0.21.0 - 2026-05-06

### Breaking

* 💥 Drop Python 3.11. The new floor is `requires-python = ">=3.12"`. RHEL 9 (App Stream `python3.12`) and RHEL 10 (default) ship 3.12 and the UBI images are available, so enterprise users are covered. Issue [#66](https://github.com/grelinfo/grelmicro/issues/66).
* 💥 Drop AnyIO. grelmicro now targets `asyncio` directly. Issue [#183](https://github.com/grelinfo/grelmicro/issues/183).
* 💥 `CircuitBreaker` now takes a backend (``CircuitBreakerBackend``). The in-memory backend (``MemoryCircuitBreakerBackend``) is the default. A future Redis-backed implementation will share state across replicas (issue #188). The async API stays primary, sync code goes through ``cb.from_thread``.
* 💥 The sync adapters on `Lock`, `TaskLock`, `TTLCache`, and `CircuitBreaker` now require the backend to be opened (``async with backend:`` or ``grelmicro.lifespan()``). The backend captures the running loop and the sync adapter dispatches through it. Zero hot-path overhead.
* 💥 Resilience registries are now namespaced. The rate limiter registry name moves from ``"resilience"`` to ``"resilience.ratelimiter"`` and the circuit breaker registry is ``"resilience.circuitbreaker"``. ``grelmicro.lifespan(exclude=...)`` now matches by dotted prefix, so ``exclude={"resilience"}`` still skips both registries.

### Features

* ✨ Add `uvloop` to the `standard` extra (Linux and macOS). Activate with `uvloop.run(main())`.

### Internal

* ✅ Migrate the test suite from `pytest.mark.anyio` to `pytest-asyncio` with `asyncio_mode = "auto"`. AnyIO is no longer a direct dependency of grelmicro (it may still arrive transitively, for example through `fast-depends`).
* ♻️ Adopt PEP 695 generic syntax (`class Foo[T]:`, `def f[T](...)`, `type X = ...`) across `_backends.py`, `_config.py`, `_types.py`, `health/_types.py`, `trace/_instrument.py`, and `tests/task/conftest.py`. Two files keep the older form: the recursive aliases in `_json.py` (ty cannot expand recursive PEP 695 aliases) and the decorator factory in `cache/cached.py` (PEP 695 binds the inner decorator to the outer scope's type parameters, breaking per-decoration-site inference). Issue [#65](https://github.com/grelinfo/grelmicro/issues/65).
* 🔨 Bump `tool.ruff.target-version` to `py312` and the CI matrix to `["3.12","3.13","3.14"]`.

## 0.20.0 - 2026-05-03

Live reconfiguration is complete. Every stateful primitive now exposes `reconfigure(new_config)`, so you can hot-reload from a `ConfigMap` or SIGHUP without restarting the process. See [Live reconfiguration](architecture/reconfigure.md) for the contract.

### Features

* ✨ Add `RateLimiter.reconfigure(new_config)`. Swap algorithm config without rebuilding the limiter. PR [#153](https://github.com/grelinfo/grelmicro/pull/153).
* ✨ Add `reconfigure(new_config)` to `Lock`, `TaskLock`, and `LeaderElection`. Swap timing fields without restarting. The `worker` field cannot change. PR [#159](https://github.com/grelinfo/grelmicro/pull/159).
* ✨ Add `CircuitBreaker.reconfigure(new_config)`. Swap thresholds and `ignore_exceptions` without restarting. Runtime state and `last_error` are kept. `log_level` is applied to the logger. PR [#160](https://github.com/grelinfo/grelmicro/pull/160).
* ✨ Add `HealthRegistry.reconfigure(new_config)`. Swap `cache_ttl` and the default `timeout` without restarting. Per-check timeouts stay as registered. PR [#180](https://github.com/grelinfo/grelmicro/pull/180).

### Docs

* 📝 Reframe README and docs landing as a microservice patterns toolkit. PR [#155](https://github.com/grelinfo/grelmicro/pull/155).
* 📝 Replace "Production-ready" with "Railguarded": 100% pytest coverage, ty-checked, ruff-linted, Pydantic-validated. PR [#181](https://github.com/grelinfo/grelmicro/pull/181).

### Internal

* 🔨 Switch build backend to Hatch. PR [#155](https://github.com/grelinfo/grelmicro/pull/155).
* 🎨 Supersample favicon PNGs with Lanczos downscaling for smoother anti-aliasing. PR [#156](https://github.com/grelinfo/grelmicro/pull/156).

## 0.19.0 - 2026-05-01

Cleans out the long-deprecated APIs (`ResilienceException`, `Synchronization`, `scheduled()`, the `token=` kwarg) ahead of the 1.0.0 design work, ships a 3.4× speedup on env-driven config construction, and brings the test suite under 20s for contributors.

### Breaking

* 💥 The Environmental config path is now opt-in. Set `GREL_CONFIG_FROM_ENV=true` once at startup to enable env reads across every component, or pass `read_env=True` per call. The per-call value (`True`/`False`) always wins over the global flag. This stops grelmicro from silently picking up ambient env vars in unit tests or scripts. Issue [#142](https://github.com/grelinfo/grelmicro/issues/142).
* 💥 The `read_env` kwarg default flips from `True` to `None` on every component. `None` follows the global flag. `True` and `False` keep their meaning as explicit per-call overrides.
* 💥 Remove obsolete deprecation shims that were marked for removal in 0.7.0. Replace `ResilienceException` with `ResilienceError`, `Synchronization` with `SyncPrimitive`, and the `scheduled()` decorator on `TaskRouter` / `TaskManager` with `interval(seconds=N, max_lock_seconds=N*5)`. The `token=` kwarg on `LockAcquireError`, `LockReleaseError`, and `LockNotOwnedError` is removed (drop it from your code). The `sync=` parameter on `interval()` no longer warns when used with non-`Lock` primitives.

### Internal

* ♻️ Add `grelmicro._config.env_opt_in_enabled()` helper that exposes the truthy `GREL_CONFIG_FROM_ENV` check (`1`, `true`, `yes`, `on`, case-insensitive). Issue [#142](https://github.com/grelinfo/grelmicro/issues/142).
* 📝 Document the "no field-mirroring" decision in `docs/architecture/config.md` with the benchmark numbers from `benchmarks/config_attr_benchmark.py`. Closes Issue [#113](https://github.com/grelinfo/grelmicro/issues/113) without code changes: hot-path config reads cost <1% of a real call (~2 ns out of ~250 ns), so we keep `self._config` as the single source of truth instead of copying frozen fields onto the component.
* 🔇 Silence the upstream `testcontainers` `@wait_container_is_ready` deprecation banner via a scoped `filterwarnings` entry in `pyproject.toml`. Replace the unawaited `lambda: sleep(math.inf)` mock side-effect in `tests/sync/test_leaderelection.py::test_leadership_abandon_on_renew_deadline_reached` with an explicit async helper. The full suite now reports zero warnings.
* ⚡ Speed up the test suite from ~73s to ~19s by adding `pytest-xdist` (`-n auto` in `addopts`) and shrinking expiration sleeps in `tests/sync/test_backends.py`. Fix `--durations` reporting by removing the autouse `freeze_time` fixture: `@freeze_time()` decorator stays on the two tests that compare `datetime.now()`, the two tests that previously called `frozen_time.tick(...)` switch to `monkeypatch.setattr(circuitbreaker, "monotonic", ...)`. Issue [#125](https://github.com/grelinfo/grelmicro/issues/125).
* ⚡ Cache the dynamic `BaseSettings` subclass built by `grelmicro._config._build_settings_cls` with `@functools.lru_cache(maxsize=256)`. The env path of `resolve_config` now reuses the same `_<Config>Settings` subclass across calls instead of rebuilding it every time, which makes `Lock("cart")`-style construction ~3.4× faster (232 µs/op → 68 µs/op). The bound is a safety net for long-running processes that might derive prefixes from runtime inputs. Issue [#119](https://github.com/grelinfo/grelmicro/issues/119).
* ♻️ Rename the local `parent_config` to `merged_config` in `_build_settings_cls` and document why the existing `# type: ignore` comments are needed. Issue [#127](https://github.com/grelinfo/grelmicro/issues/127).

## 0.18.0 - 2026-04-30

M2 milestone closed: backend wiring is now fully explicit. Construction is pure (no global writes), registration is named (`<module>.register(backend, "name")`), and `grelmicro.lifespan(*ad_hoc, exclude=...)` walks every registry that has been imported and opens its registered backends in one call. Task-scoped overrides via `with <module>.use(...):` swap backends per request or per test through `contextvars`.

### Breaking

* 💥 Backend constructors are now pure: `__init__` performs no registry writes. The `auto_register` kwarg is removed from every backend and from `HealthRegistry`. PR [#138](https://github.com/grelinfo/grelmicro/pull/138).
* 💥 `BackendRegistry.set` is renamed `register` and `BackendRegistry.unregister` is added with an identity check. `reset` remains for test fixtures. PR [#138](https://github.com/grelinfo/grelmicro/pull/138).
* 💥 `async with backend` opens the connection but no longer registers. Call `register(backend)` (or `use_backend(backend)`) to register, or open everything at once with `grelmicro.lifespan()`. PR [#139](https://github.com/grelinfo/grelmicro/pull/139).
* 💥 `BackendRegistry` is now multi-name: `register(backend, name="default")`, `unregister(name, backend=None)`, `get(name="default")`. PR [#139](https://github.com/grelinfo/grelmicro/pull/139).
* 💥 The sync registry name changed from `"lock"` to `"sync"` (used in error messages and `lifespan()` exclude keys). The rate limiter registry changed from `"rate_limiter"` to `"resilience"`. PR [#139](https://github.com/grelinfo/grelmicro/pull/139).
* 💥 Overwriting a registered name with a different instance now raises `BackendAlreadyRegisteredError` (was: warning + replace). Re-registering the same instance stays a no-op. PR [#139](https://github.com/grelinfo/grelmicro/pull/139).

### Features

* ✨ Add `grelmicro.sync.use_backend`, `grelmicro.cache.use_backend`, `grelmicro.resilience.use_backend`, and `grelmicro.health.use_registry` for explicit, idempotent process-lifetime registration. PR [#138](https://github.com/grelinfo/grelmicro/pull/138).
* ✨ `grelmicro.lifespan(*ad_hoc, exclude=...)` opens every registered backend across every imported module in one call, with reverse-order shutdown. PR [#139](https://github.com/grelinfo/grelmicro/pull/139).
* ✨ Per-module helpers `register`, `unregister`, `use_backend`, `use` on `grelmicro.sync`, `grelmicro.cache`, `grelmicro.resilience` (and `use_registry`, `use` on `grelmicro.health`). PR [#139](https://github.com/grelinfo/grelmicro/pull/139).
* ✨ Task-scoped overrides via `<module>.use(backend)` or `<module>.use(default=a, analytics=b)`. Stacks LIFO via `contextvars` for per-test and per-request substitution. PR [#139](https://github.com/grelinfo/grelmicro/pull/139).
* ✨ Primitives accept `backend=` as either a backend instance or a registered name (`Lock("audit", backend="analytics")`). The registry is consulted on each call so `<module>.use(...)` overrides apply. PR [#139](https://github.com/grelinfo/grelmicro/pull/139).
* ✨ Registries subscribe themselves on import: `lifespan()` walks only modules that are actually imported, so unused components have zero RAM cost and zero startup work. PR [#139](https://github.com/grelinfo/grelmicro/pull/139).
* ✨ Lookup falls back to the sole registered entry when no `"default"` is named, so the single-backend case stays one-call. PR [#139](https://github.com/grelinfo/grelmicro/pull/139).

## 0.17.0 - 2026-04-29

### Breaking

* 💥 `CircuitBreaker` config moves to a frozen `CircuitBreakerConfig`. Read it via `cb.config`. PR [#132](https://github.com/grelinfo/grelmicro/pull/132).
* 💥 The mutable attributes `cb.error_threshold`, `cb.success_threshold`, `cb.reset_timeout`, `cb.half_open_capacity`, `cb.ignore_exceptions`, `cb.log_level` are removed. Construct a new `CircuitBreaker` to change config. PR [#132](https://github.com/grelinfo/grelmicro/pull/132).
* 💥 Rename `grelmicro.logging` to `grelmicro.log` and `grelmicro.tracing` to `grelmicro.trace`. Avoids shadowing stdlib `logging` and aligns with the OpenTelemetry / `ddtrace` `trace` (singular) convention. Update imports: `from grelmicro import log, trace`. PR [#135](https://github.com/grelinfo/grelmicro/pull/135).
* 💥 `configure_logging()` is renamed `log.configure()`. Use `log.configure_with(config)` for the declarative path. Both return the applied `LoggingConfig`. PR [#135](https://github.com/grelinfo/grelmicro/pull/135).
* 💥 `LoggingSettings` (the `BaseSettings` shadow class) is removed. `LoggingConfig` is the config class. Env reading happens inside `log.configure()`. PR [#135](https://github.com/grelinfo/grelmicro/pull/135).
* 💥 `LoggingConfig` field names move to lowercase: `LOG_BACKEND` → `backend`, `LOG_LEVEL` → `level`, `LOG_FORMAT` → `format`, `LOG_TIMEZONE` → `timezone`, `LOG_JSON_SERIALIZER` → `json_serializer`, `LOG_CALLER_ENABLED` → `caller_enabled`, `LOG_OTEL_ENABLED` → `otel_enabled`. PR [#135](https://github.com/grelinfo/grelmicro/pull/135).
* 💥 Env vars move from `LOG_*` to `GREL_LOG_*` to align with the rest of the library. PR [#135](https://github.com/grelinfo/grelmicro/pull/135).
* 💥 `LoggingSettingsValidationError` is removed. `pydantic.ValidationError` propagates from `log.configure()` like every other component. PR [#135](https://github.com/grelinfo/grelmicro/pull/135).

### Features

* ✨ Add `CircuitBreakerConfig` and `CircuitBreaker.from_config(name, config)`. PR [#132](https://github.com/grelinfo/grelmicro/pull/132).
* ✨ `CircuitBreaker` reads `GREL_CIRCUIT_BREAKER_<NAME>_*` env vars and accepts `env_prefix=` / `read_env=`. PR [#132](https://github.com/grelinfo/grelmicro/pull/132).
* ✨ `ignore_exceptions` accepts fully-qualified import strings (`"builtins.ValueError"`) so YAML and env loaders can specify exception types. PR [#132](https://github.com/grelinfo/grelmicro/pull/132).
* ✨ Env vars for tuple/list fields accept comma-separated values in addition to JSON arrays. PR [#132](https://github.com/grelinfo/grelmicro/pull/132).
* ✨ `log.configure(**kwargs)` accepts every `LoggingConfig` field as a kwarg, mirroring the three-paths contract used by other components. PR [#135](https://github.com/grelinfo/grelmicro/pull/135).
* ✨ `log.configure_with(config)` is the declarative entry point. Returns the applied `LoggingConfig`. PR [#135](https://github.com/grelinfo/grelmicro/pull/135).

### Internal

* ♻️ Add `grelmicro/_types.py` for shared lightweight type aliases (`LogLevel`). PR [#132](https://github.com/grelinfo/grelmicro/pull/132).
* ♻️ Add `grelmicro/_config.py::parse_csv_or_json` shared utility for env var list parsing. PR [#132](https://github.com/grelinfo/grelmicro/pull/132).

### Docs

* 🎨 Switch logo typeface from Funnel Sans to Funnel Display.

## 0.16.1 - 2026-04-29

### Internal

* ✅ "No registry call at construction" tests now patch the registry source instead of the per-module import alias, so a future refactor that bypasses the local alias can no longer silently pass the check. PR [#130](https://github.com/grelinfo/grelmicro/pull/130).
* ⬆️ Bump `ty` from 0.0.29 to 0.0.30. PR [#111](https://github.com/grelinfo/grelmicro/pull/111).
* ⬆️ Pre-commit autoupdate. PR [#114](https://github.com/grelinfo/grelmicro/pull/114).

## 0.16.0 - 2026-04-29

### Breaking

* 💥 `LockConfig`, `TaskLockConfig`, `LeaderElectionConfig`, and `RateLimiterConfig` no longer carry a `name` field. Pass the name positionally: `Lock("cart", LockConfig(lease_duration=30))`. PR [#123](https://github.com/grelinfo/grelmicro/pull/123).
* 💥 Rename `TokenBucket` to `TokenBucketConfig` and `GCRA` to `GCRAConfig`. `RateLimiterConfig` becomes the discriminated union of algorithm configs. PR [#123](https://github.com/grelinfo/grelmicro/pull/123).
* 💥 `RateLimiter` takes the algorithm config positionally: `RateLimiter("api", GCRAConfig(limit=100, window=60))`. The `algorithm=`, `limit=`, `window=` kwargs are removed. PR [#123](https://github.com/grelinfo/grelmicro/pull/123).
* 💥 `fail_open` moves from `RateLimiter(...)` to the algorithm config. PR [#123](https://github.com/grelinfo/grelmicro/pull/123).

### Features

* ✨ Add `Component.from_config(name, config)` to every primitive (`Lock`, `TaskLock`, `LeaderElection`, `RateLimiter`, `HealthRegistry`, `RateLimitFilter`, `DuplicateFilter`). PR [#123](https://github.com/grelinfo/grelmicro/pull/123).
* ✨ Read environment variables under `GREL_<COMPONENT>_<NAME>_*` for every component that supports the environmental path. PR [#123](https://github.com/grelinfo/grelmicro/pull/123).
* ✨ Add `RateLimiter.token_bucket(name, ...)` and `RateLimiter.gcra(name, ...)` factory classmethods. PR [#123](https://github.com/grelinfo/grelmicro/pull/123).
* ✨ Add `env_prefix=` and `read_env=` kwargs to every component that exposes the environmental path. PR [#123](https://github.com/grelinfo/grelmicro/pull/123).
* ✨ Normalise instance names like `payments-eu`, `cart.v2`, or `weather/svc` into POSIX env var segments. PR [#123](https://github.com/grelinfo/grelmicro/pull/123).

### Changed

* ♻️ `Lock`, `TaskLock`, `LeaderElection`, and `RateLimiter` now resolve the backend lazily on first use instead of at construction. `BackendNotLoadedError` surfaces on the first `acquire`/`peek`/`reset` call rather than in `__init__`. Each component exposes a public `backend` property. PR [#128](https://github.com/grelinfo/grelmicro/pull/128).

### Fixed

* 🐛 Auto-registered backends now identity-check before clearing the registry on `__aexit__`, so a replacement instance is left alone. PR [#122](https://github.com/grelinfo/grelmicro/pull/122).
* 🐛 `Lock.release` clears local ownership only after the backend confirms the release. PR [#122](https://github.com/grelinfo/grelmicro/pull/122).

## 0.15.0 - 2026-04-29

### Breaking

* 💥 Redesign the `health` module: `@health.check("name")` decorator, binary `ok`/`error` status, empty probe bodies, per-check caching. PR [#112](https://github.com/grelinfo/grelmicro/pull/112).
* 💥 Endpoint renames: `/health/live` → `/livez`, `/health/ready` → `/readyz`. New `/healthz` returns the full check JSON. PR [#112](https://github.com/grelinfo/grelmicro/pull/112).
* 💥 `HealthRegistry.check()` renamed to `run()`. The `check` name is now the decorator. PR [#112](https://github.com/grelinfo/grelmicro/pull/112).
* 💥 `HealthChecker` Protocol removed. Use plain `def` or `async def` functions. PR [#112](https://github.com/grelinfo/grelmicro/pull/112).
* 💥 `HealthReport.components: list` becomes `HealthReport.checks: dict[name, ...]`. PR [#112](https://github.com/grelinfo/grelmicro/pull/112).
* 💥 `HealthCheckTimeoutError` and the three-state `HealthStatus` removed. PR [#112](https://github.com/grelinfo/grelmicro/pull/112).

### Docs

* 📝 Restate the versioning policy: pre-1.0 `MINOR` may break, `PATCH` never. Post-1.0 deprecations get two `MINOR` releases.

## 0.14.3 - 2026-04-22

### Docs

* 🐛 Fix the wordmark duplicating on PyPI and other renderers that don't understand GitHub's theme-only URL fragments. PR [#109](https://github.com/grelinfo/grelmicro/pull/109).

## 0.14.2 - 2026-04-22

### Docs

* 🐛 Fix the landing-page wordmark disappearing when the docs site is toggled into dark mode. PR [#108](https://github.com/grelinfo/grelmicro/pull/108).
* 📝 Centre the badges row under the tagline. PR [#108](https://github.com/grelinfo/grelmicro/pull/108).

## 0.14.1 - 2026-04-22

### Docs

* 🎨 Ship the grelmicro brand identity: wordmark, favicon, and social-preview card. PR [#106](https://github.com/grelinfo/grelmicro/pull/106).
* 🎨 Refresh the docs theme with the brand palette. PR [#106](https://github.com/grelinfo/grelmicro/pull/106).
* 📝 Rewrite the "Why grelmicro" pillars. PR [#106](https://github.com/grelinfo/grelmicro/pull/106).
* 📝 Split the resilience docs into per-pattern pages.
* 📝 Add an Installation guide with `pip`, `uv`, and `poetry` tabs.
* 📝 Render PEP 727 `Annotated[..., Doc(...)]` parameter docs via `griffe-typingdoc`.
* 📝 Plain-English pass on docs and docstrings for non-native readers.
* 📝 Add a Mermaid state diagram to the Circuit Breaker page.
* 📝 Document every `__all__` symbol in the API reference.
* 📝 Add a plain-English style guide to `CONTRIBUTING.md`.

### Internal

* 🐛 De-flake `test_lock_reentrant_from_thread` on Python 3.12. Fixes [#105](https://github.com/grelinfo/grelmicro/issues/105).
* 🔧 Add keywords to `pyproject.toml` for PyPI discovery.

## 0.14.0 - 2026-04-21

### Features

* ✨ Add pluggable `RateLimiter` algorithms via the `algorithm=` parameter: `TokenBucket` and `GCRA`. PR [#102](https://github.com/grelinfo/grelmicro/pull/102).
* ✨ Add `MemoryTokenBucket`, a standalone synchronous token-bucket primitive. PR [#102](https://github.com/grelinfo/grelmicro/pull/102).
* ✨ Add `RateLimitFilter`, a `logging.Filter` with configurable `key_mode`. PR [#102](https://github.com/grelinfo/grelmicro/pull/102).
* ✨ Add `DuplicateFilter`, a `logging.Filter` that caps repeated records per key with optional TTL. PR [#94](https://github.com/grelinfo/grelmicro/pull/94).
* ✨ `HealthRegistry` now logs every unhealthy path at `WARNING` (`ERROR` for unexpected exceptions). PR [#92](https://github.com/grelinfo/grelmicro/pull/92).

### Deprecations

* 🗑️ `RateLimiter(name, limit=..., window=...)` is deprecated. Use `RateLimiter(name, algorithm=GCRA(limit=..., window=...))` instead. Will be removed in 0.15.0. PR [#102](https://github.com/grelinfo/grelmicro/pull/102).

### Docs

* 📝 Add [`CONTRIBUTING.md`](https://github.com/grelinfo/grelmicro/blob/main/CONTRIBUTING.md) with repo conventions. PR [#102](https://github.com/grelinfo/grelmicro/pull/102).
* 📝 Add a "Choosing an algorithm" guide for `TokenBucket` vs `GCRA` in the [Rate Limiter](resilience/rate-limiter.md) docs. PR [#102](https://github.com/grelinfo/grelmicro/pull/102).
* 📝 Surface `THIRD_PARTY_NOTICES.md` in the docs site. PR [#102](https://github.com/grelinfo/grelmicro/pull/102).

### Security

* 🔒️ Harden CI supply chain: pin all Actions to SHAs, close `run:` injection vectors, add zizmor workflow-lint, restrict Dependabot auto-merge to uv patch/minor updates. PRs [#95](https://github.com/grelinfo/grelmicro/pull/95), [#100](https://github.com/grelinfo/grelmicro/pull/100), [#101](https://github.com/grelinfo/grelmicro/pull/101).

### Internal

* ⬆️ Bump `pydantic` to 2.13.0, `opentelemetry-api` / `opentelemetry-sdk` to 1.41.0, `pytest` to 9.0.3, `ruff` to 0.15.10, `ty` to 0.0.29, `fastapi` to 0.135.3, `uvicorn` to 0.44.0. PR [#99](https://github.com/grelinfo/grelmicro/pull/99).
* ⬆️ Bump `pydantic-extra-types` from 2.11.1 to 2.11.2. PR [#89](https://github.com/grelinfo/grelmicro/pull/89).
* ⬆️ Pre-commit `ruff` autoupdate (v0.15.9 → v0.15.11). PR [#91](https://github.com/grelinfo/grelmicro/pull/91).
* ⬆️ Bump `codecov/codecov-action` to v6. PR [#96](https://github.com/grelinfo/grelmicro/pull/96).
* ⬆️ Bump `astral-sh/setup-uv` to v8. PR [#97](https://github.com/grelinfo/grelmicro/pull/97).
* ⬆️ Bump `dependabot/fetch-metadata` to v3. PR [#98](https://github.com/grelinfo/grelmicro/pull/98).

## 0.13.0 - 2026-04-08

### Features

* ✨ Add `RateLimiter.peek(key)`: check rate limit state without consuming tokens. PR [#90](https://github.com/grelinfo/grelmicro/pull/90).
* ✨ Add `RateLimiter.reset(key)`: delete rate limit state for a key, restoring full quota. PR [#90](https://github.com/grelinfo/grelmicro/pull/90).
* ✨ Add `fail_open` parameter to `RateLimiter`: return allowed result on backend errors instead of propagating exceptions. PR [#90](https://github.com/grelinfo/grelmicro/pull/90).

## 0.12.0 - 2026-04-07

### Features

* ✨ Add `health` module with health check registry, concurrent checker execution, and FastAPI integration for liveness/readiness probes. PR [#84](https://github.com/grelinfo/grelmicro/pull/84).

### Internal

* ⬆️ Bump orjson from 3.11.7 to 3.11.8. PR [#72](https://github.com/grelinfo/grelmicro/pull/72).
* ⬆️ Bump ty from 0.0.26 to 0.0.27. PR [#74](https://github.com/grelinfo/grelmicro/pull/74).
* ⬆️ Update uv-build requirement from `<0.10.0` to `<0.12.0`. PR [#75](https://github.com/grelinfo/grelmicro/pull/75).
* 👷 Add build provenance attestations and wheel verification to release pipeline.
* ♻️ Pre-release cleanup: add health/json to overview, fix style inconsistencies, remove stale branches.

## 0.11.0 - 2026-04-03

### Breaking Changes

* 💥 **Logging**: split `caller` into separate `logger` (logger name) and `caller` (`function:line`) fields. `caller` is now opt-in via `GREL_LOG_CALLER_ENABLED` (default: `False`), following common structured-logging conventions. Uvicorn formatter never includes `caller`.
* 💥 **Cache**: replace `TTLCache` `serializer`/`deserializer` callable pair with a single `serializer` accepting a `CacheSerializer` protocol object. Use `JsonSerializer()`, `PydanticSerializer(Model)`, or `PickleSerializer()` instead.

### Features

* ✨ Add `GREL_LOG_CALLER_ENABLED` setting to opt in to caller info (`function:line`) in log records. Disabled by default for cleaner logs and better performance.
* ✨ Add `logger` field (logger name, e.g., `myapp.api`) to all log records across all backends and formats.
* ✨ Add `grelmicro.json` module with fast JSON serialization using `orjson` when available, with automatic fallback to stdlib `json`.

## 0.10.0 - 2026-04-02

### Features

* ✨ Add `RateLimiter` to the `resilience` module: Redis-backed sliding-window rate limiting using the GCRA algorithm. Includes `RateLimitResult` with fields mapping to IETF rate limit headers, weighted requests via `cost` parameter, and `RateLimitExceededError`.

### Removals

* 🗑️ Remove deprecated `UvicornJSONFormatter` and `UvicornAccessJSONFormatter`. Use `UvicornFormatter` and `UvicornAccessFormatter` instead (deprecated since 0.9.1).

### CI

* ⚡ Migrate PyPI publishing from API token to OIDC trusted publishing.

## 0.9.1 - 2026-04-01

### Deprecations

* 🗑️ **`UvicornJSONFormatter` and `UvicornAccessJSONFormatter` are deprecated.** Use `UvicornFormatter` and `UvicornAccessFormatter` instead. The new formatters respect `GREL_LOG_FORMAT` instead of always producing JSON. Old names kept as aliases with `DeprecationWarning`.

## 0.9.0 - 2026-04-01

### Breaking Changes

* 💥 **`GREL_LOG_FORMAT` default changed from `JSON` to `AUTO`.** In production (non-TTY), behavior is identical (JSON output). In local dev (TTY), output switches to human-readable `TEXT` with colors. Set `GREL_LOG_FORMAT=JSON` explicitly to restore the previous default.

### Features

* ✨ Add `AUTO` log format (new default): detects TTY and selects `TEXT` (terminal) or `JSON` (piped/CI).
* ✨ Add `LOGFMT` log format: key-value pairs following the [logfmt](https://brandur.org/logfmt) convention, 30-40% smaller than JSON.
* ✨ Add `PRETTY` log format: multi-line indented output with structured error rendering.
* ✨ Enhanced `TEXT` format: now includes extra context fields as `key=value` pairs and supports ANSI colors.
* ✨ Add `NO_COLOR` / `FORCE_COLOR` environment variable support following [no-color.org](https://no-color.org) standard.

## 0.8.0 - 2026-04-01

### Breaking Changes

* 💥 **Backend imports moved to submodules.** Use `from grelmicro.sync.redis import RedisSyncBackend` instead of `from grelmicro.sync import RedisSyncBackend`. Same for all sync, cache, and logging backends. See [Import Strategy](architecture/imports.md).

### Features

* ✨ Add Uvicorn JSON formatters (`UvicornJSONFormatter`, `UvicornAccessJSONFormatter`) for structured logging via `dictConfig`.

## 0.7.0 - 2026-03-31

### Breaking Changes

* 💥 **Logging JSON format redesigned** to follow industry standards:
    * `logger` renamed to `caller`
    * `thread` removed
    * `ctx` removed: extra fields are now flat at the top level
    * `exception` replaced by structured `error` object (`type`, `message`, `stack`)

### Features

* ✨ Add `tracing` module with `@instrument` decorator, `span()` context manager, and `add_context()` for unified logging and OTel instrumentation.

### Performance

* ⚡ **Logging**: Up to +23% throughput across all backends.
* ⚡ Use `OrderedDict` for O(1) LRU operations in `TTLCache`.

### Refactors

* ♻️ Extract shared Redis config into `grelmicro/_redis.py`.
* ♻️ Make `TTLCache` generic and add `Doc` annotations.
* ♻️ Extract context stack into `grelmicro/_context.py` to decouple logging from tracing.
* ♻️ Filter private (`_`-prefixed) attributes from stdlib JSON log output.
* ♻️ Widen `@instrument(skip=...)` type from `set[str]` to `AbstractSet[str]`.

### Removals

* 🗑️ `Synchronization` protocol removed. Use `SyncPrimitive` instead (deprecated since 0.6.0).
* 🗑️ `ResilienceException` removed. Use `ResilienceError` instead (deprecated since 0.6.0).
* 🗑️ The `token` parameter on lock errors removed (deprecated since 0.6.0).
* 🗑️ The `sync` parameter on `interval()` removed (deprecated since 0.6.0).
* 🗑️ The `scheduled()` decorator removed (deprecated since 0.6.0).

## 0.6.0 - 2026-03-30

### Deprecations

* 🗑️ `Synchronization` protocol renamed to `SyncPrimitive`. The old name still works but emits a `DeprecationWarning`. Will be removed in 0.7.0.
* 🗑️ `ResilienceException` renamed to `ResilienceError`. The old name still works but emits a `DeprecationWarning`. Will be removed in 0.7.0.
* 🗑️ The `token` parameter on `LockAcquireError`, `LockReleaseError`, and `LockNotOwnedError` is deprecated. Tokens are no longer included in error messages for security. Will be removed in 0.7.0.
* 🗑️ The `sync` parameter on `interval()` for `TaskLock` and `LeaderElection` is deprecated. Use `max_lock_seconds` and `leader` parameters instead. Will be removed in 0.7.0.
* 🗑️ The `scheduled()` decorator is deprecated. Use `interval()` with `max_lock_seconds` or `leader` instead. Will be removed in 0.7.0.

### Features

* ✨ Add in-memory [TTL cache](cache/index.md) with LRU eviction, per-key stampede protection, and `@cached` decorator.
* ✨ Add `RedisCacheBackend` for distributed cache storage.
* ✨ Add cache statistics via `CacheInfo` (hits, misses, evictions, stampedes).
* ✨ Add Kubernetes sync backend using Lease resources (`pip install grelmicro[kubernetes]`).
* ✨ Add SQLite sync backend for home lab and local testing (`pip install grelmicro[sqlite]`).

### Security

* 🔒️ Remove token values from lock error messages to prevent leaking in logs.
* 🔒️ Upgrade `requests` to 2.33.0 (CVE fix in transitive dependency).

### Refactors

* ♻️ Unify error hierarchy under `GrelmicroError` base class. All module errors (`SyncError`, `ResilienceError`, `LoggingError`, `TaskError`, `CacheError`) now share a common base.
* ♻️ Use server-side timestamps and native Lease fields in sync backends.
* ♻️ Simplify token generation from UUID-based to string concatenation.
* ♻️ Harden TaskLock token nonce and error handling.

### Internal

* ✅ Achieve 100% library code coverage.
* 💚 Fix flaky integration test timeout in CI.
* ⬆️ Bump dependencies and fix ty v0.0.26 type errors.

### Docs

* 📝 Add [cache module](cache/index.md) documentation with usage guide and API reference.
* 📝 Add [Kubernetes Backend Architecture](architecture/kubernetes.md) page.
* 📝 Add [SQLite Backend Architecture](architecture/sqlite.md) page.
* 📝 Add backend comparison matrix to [Coordination](coordination/index.md#backends) guide.
* 📝 Rewrite README with project vision.

## 0.5.0 - 2026-03-17

### Breaking Changes

* 💥 Add namespace prefix to sync primitive backend keys (`lock:`, `tasklock:`, `leader:`). See [Migration Guide](#migration-guide) below.

### Features

* ✨ Add `TaskLock.from_thread` thread-safe adapter. PR [#57](https://github.com/grelinfo/grelmicro/pull/57).
* ✨ Add specific lock error classes (`LockAcquireError`, `LockReleaseError`, `LockLockedCheckError`, `LockOwnedCheckError`, `LockReentrantError`). PR [#57](https://github.com/grelinfo/grelmicro/pull/57).

### Refactors

* ♻️ Consolidate distributed lock and leader gating into the `interval()` decorator via `max_lock_seconds` and `leader` parameters. PR [#54](https://github.com/grelinfo/grelmicro/pull/54).

### Docs

* 📝 Add [Coordination Architecture](architecture/coordination.md) page. PR [#57](https://github.com/grelinfo/grelmicro/pull/57).

### Internal

* ⬆️ Bump redis, fastapi, pydantic, and pydantic-settings. PR [#55](https://github.com/grelinfo/grelmicro/pull/55).
* ⬆️ Update pre-commit hooks. PR [#50](https://github.com/grelinfo/grelmicro/pull/50).

### Migration Guide

#### Namespace-Prefixed Backend Keys

Prior versions used the `name` parameter directly as the backend key. Now each primitive adds a type-specific prefix:

| Primitive | Name | Backend Key |
|---|---|---|
| `Lock("my-resource")` | `my-resource` | `lock:my-resource` |
| `TaskLock("cleanup")` | `cleanup` | `tasklock:cleanup` |
| `LeaderElection("main")` | `main` | `leader:main` |

Existing locks stored in Redis or PostgreSQL will no longer match after upgrading. A running instance on the old version and one on the new version will **not** see each other's locks.

Upgrade all running instances together so they use the same key format. Old keys expire automatically via their lease duration (Redis `PEXPIRE` / PostgreSQL `expire_at`).

## 0.4.1 - 2026-03-13

### Docs

* 📝 Add Task Lock to synchronization primitives guide.

### Internal

* ⬆️ Bump actions/checkout to v6 and astral-sh/setup-uv to v7.

## 0.4.0 - 2026-03-13

### Features

* ✨ Add `TaskLock` for distributed task locking with auto-renewal.
* ✨ Add `GREL_LOG_TIMEZONE` support for configurable timezone in logging output.
* ✨ Add OpenTelemetry trace context injection into log records.
* ✨ Add `structlog` as alternative logging backend.
* ✨ Add configurable JSON serializer (`json` / `orjson`) for logging.

### Docs

* 📝 Add logging benchmark and performance documentation.

### Internal

* ⬆️ Bump orjson from 3.11.5 to 3.11.6. PR [#51](https://github.com/grelinfo/grelmicro/pull/51).
* ⬆️ Bump freezegun from 1.5.2 to 1.5.5. PR [#33](https://github.com/grelinfo/grelmicro/pull/33).

## 0.3.2 - 2026-01-27

### Internal

* 👷 Migrate from mypy to Astral ty for type checking. PR [#45](https://github.com/grelinfo/grelmicro/pull/45).
* 🔧 Add Python 3.14 support. PR [#47](https://github.com/grelinfo/grelmicro/pull/47).
* 🔧 Switch build system to `uv_build`. PR [#49](https://github.com/grelinfo/grelmicro/pull/49).
* 💚 Simplify CI and release workflow. PR [#24](https://github.com/grelinfo/grelmicro/pull/24).

## 0.3.1 - 2025-06-05

### Docs

* 📝 Add resilience patterns section and update links in README and index.

### Internal

* 💚 Fix release pipeline and GitHub Pages deployment permissions.

## 0.3.0 - 2025-06-05

### Features

* ✨ Add Circuit Breaker resilience pattern. PR [#18](https://github.com/grelinfo/grelmicro/pull/18).

### Docs

* 📝 Refactor code examples to use snippets.

### Internal

* 👷 Add Dependabot configuration for weekly updates.
* 🔒️ Fix workflow permission issues. PR [#21](https://github.com/grelinfo/grelmicro/pull/21), [#22](https://github.com/grelinfo/grelmicro/pull/22).

## 0.2.3 - 2024-12-04

### Features

* ✨ Add Redis key prefix support to avoid conflicts in shared instances.
* ✨ Add Redis and PostgreSQL settings management from environment variables.

## 0.2.2 - 2024-11-28

### Features

* ✨ Add PostgreSQL backend configuration from environment variables.

### Internal

* 🐛 Fix release workflow. PR [#7](https://github.com/grelinfo/grelmicro/pull/7), [#9](https://github.com/grelinfo/grelmicro/pull/9).

## 0.2.1 - 2024-11-26

### Internal

* 💚 Set up release workflow with version tagging.

## 0.2.0 - 2024-11-26

First public release.

### Features

* ✨ Add distributed `Lock` with lease-based expiration.
* ✨ Add `LeaderElection` for single-leader task execution.
* ✨ Add `IntervalTask` scheduler for periodic tasks with synchronization support.
* ✨ Add Redis, PostgreSQL, and in-memory synchronization backends.
* ✨ Add logging module with JSON and TEXT formatting via `GREL_LOG_LEVEL` and `GREL_LOG_FORMAT` environment variables.

### Docs

* 📝 Add MkDocs documentation site with Material theme.

### Internal

* 👷 Add unified CI workflow with linting, testing, and coverage.
