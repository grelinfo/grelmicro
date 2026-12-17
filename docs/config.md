# Configuration

You build a pattern with keyword arguments. You tune it in deployment with
environment variables. No code change between the two.

## How a value is resolved

A field takes the first of these that supplies it:

1. **A keyword argument.** Always wins, always available, needs nothing enabled.
2. **A `GREL_*` environment variable**, unless `GREL_ENV_LOAD=0`. On by
   default.
3. **A file**, through
   [`ExternalConfig`](configuration/reconfigure-from-configmap.md), which also
   reconfigures a running component when the file changes.
4. The field's default.

The flag gates the `GREL_*` namespace, which is grelmicro's own. It does not
gate a [Provider](providers/index.md), and it never did. `RedisProvider()` reads
`REDIS_URL`, `PostgresProvider()` reads `POSTGRES_URL`, with no flag, because
those names belong to your environment rather than to grelmicro. A provider
variable that is missing fails at construction and names the variable it
wanted, so there is no silent default to protect you from. Pass
`env_load=False` to a provider to turn its env reads off.

Two `GREL_*` names sit outside the flag as well, because neither fills a
component field. `GREL_ENV_LOAD` is the flag. `GREL_ENVIRONMENT` says where
the app runs, which decides how a backend that cannot keep a promise across
replicas is reported: see
[the backend check](deployment.md#the-backend-check).

`GREL_ENV_LOAD` is a single process-wide switch. Unset, or set to `1`, every
`GREL_*` field is read. Set to `0`, none is: a variable that is set is ignored,
the default applies, and startup reports it by name:

```
EnvLoadOffWarning: GREL_LOG_FORMAT is set but was not applied: GREL_ENV_LOAD
turns environment-driven configuration off. Unset it or set GREL_ENV_LOAD=1 to
read the variable, or pass the value directly.
```

The same report is logged on the `grelmicro` logger once logging is configured,
so on the default backend it also lands in the JSON log stream, where a warning
on stderr would be lost.

Step 2 fills *every* field you did not pass, not only the ones with no default.
Pass `env_load=False` to a component when the values in code are the whole
truth. [Config resolution](advanced/config.md) has the full contract.

### Local development without exporting variables

Two options, and they cover different things.

**Put the variables in a `.env` and load them into the process.** Anything that
populates `os.environ` works, and relative paths are fine:

```bash
# .env
GREL_LOG_FORMAT=pretty
GREL_LOCK_CART_LEASE_DURATION=60
```

```bash
uv run --env-file .env python -m myapp
```

**Or pass the values in code**, which needs no switch at all and is the only
option for logging:

```python
from grelmicro.log import configure

configure(format="pretty")
```

`ExternalConfig` reads a `.env` as well, but it feeds *reconfigurable*
components (locks, retries, timeouts, health checks) and not `Log`, which
installs logging once at startup. For log format in local development, use
`configure(...)` or the loaded-environment route above.

## Build with keyword arguments

Pass the name first, then the settings:

```python
from grelmicro.coordination import Lock

lock = Lock("cart", lease_duration=60, retry_interval=0.1)
```

Patterns with variants use factory methods:

```python
from grelmicro.resilience import RateLimiter

api = RateLimiter.sliding_window("api", limit=100, window=60)
```

That is the whole story for code. Every value lives next to the pattern, easy to
read and easy to test.

## Tune with environment variables

The deployment overrides any field without touching code. Set the environment
variable for the field and grelmicro reads it at startup.

--8<-- "env_gate.md"

The variable name is built from the pattern and the instance name:

```
GREL_{PATTERN}_{NAME}_{FIELD}
```

A `Lock("cart")` reads its lease duration from `GREL_LOCK_CART_LEASE_DURATION`:

```bash
export GREL_LOCK_CART_LEASE_DURATION=120
export GREL_LOCK_CART_RETRY_INTERVAL=0.2
```

Names with hyphens, dots, slashes, or colons normalise into uppercase segments
(`payments-eu` becomes `PAYMENTS_EU`, `cart.v2` becomes `CART_V2`).

The instance name becomes the namespace, and the bare `GREL_{PATTERN}_` prefix
is the default for the whole pattern. Every instance falls back to it, so one
variable retunes them all:

```bash
export GREL_LOCK_LEASE_DURATION=60   # every Lock in the service
```

Name an instance to carve out an exception:

```bash
export GREL_LOCK_LEASE_DURATION=60          # every Lock
export GREL_LOCK_CHECKOUT_LEASE_DURATION=300   # except this one
```

That is the whole rule. A twelve-lock service changes one variable, not twelve.

Because the bare prefix is shared, name your instances so their segment cannot
start a field name of the same pattern. A `Lock("lease")` reads
`GREL_LOCK_LEASE_DURATION` for a field named `duration`, which is the key every
lock already reads for `lease_duration`. This is rare, and renaming the
instance is the fix.

A value passed in code wins over both variables. So a hard-coded
`Lock("cart", lease_duration=60)` ignores `GREL_LOCK_CART_LEASE_DURATION` and
`GREL_LOCK_LEASE_DURATION`. Leave a field out of the constructor to let the
deployment set it.

### Prefix reference

| Pattern | Prefix | Falls back to |
|---|---|---|
| `Lock("default")` | `GREL_LOCK_` | it is the pattern default |
| `Lock("cart")` | `GREL_LOCK_CART_` | `GREL_LOCK_` |
| `TaskLock("etl")` | `GREL_TASKLOCK_ETL_` | `GREL_TASKLOCK_` |
| `LeaderElection("svc")` | `GREL_LEADERELECTION_SVC_` | `GREL_LEADERELECTION_` |
| `RateLimitFilter()` | `GREL_RATELIMITFILTER_` | it is the pattern default |
| `RateLimitFilter(env_name="audit")` | `GREL_RATELIMITFILTER_AUDIT_` | `GREL_RATELIMITFILTER_` |
| `DuplicateFilter()` | `GREL_DUPLICATEFILTER_` | it is the pattern default |
| `DuplicateFilter(env_name="audit")` | `GREL_DUPLICATEFILTER_AUDIT_` | `GREL_DUPLICATEFILTER_` |
| `HealthChecks()` | `GREL_HEALTH_` | it is the pattern default |
| `log.configure()` | `GREL_LOG_` | it is the pattern default |
| `Tasks()` | `GREL_TASK_` | it is the pattern default |
| `CachedResponses()` | `GREL_CACHED_RESPONSES_` | it is the pattern default |
| `ConditionalRequests()` | `GREL_CONDITIONAL_REQUESTS_` | it is the pattern default |
| `IdempotentRequests()` | `GREL_IDEMPOTENT_REQUESTS_` | it is the pattern default |
| `RateLimitedRequests()` | `GREL_RATE_LIMITED_REQUESTS_` | it is the pattern default |
| `AccessLog()` | `GREL_ACCESS_LOG_` | it is the pattern default |
| `JWTVerifier.jwks()` | `GREL_JWTVERIFIER_` | it is the pattern default |
| `JWTVerifier.jwks(name="partner")` | `GREL_JWTVERIFIER_PARTNER_` | nothing, a verifier reads its own prefix only |
| `ClientBans()` | `GREL_CLIENTBANS_` | it is the pattern default |

Each pattern page lists its own fields and the exact variable names.

A field holding many values is written as JSON, because that is what a
variable can carry and still say where one value ends:

```bash
export GREL_ACCESS_LOG_EXCLUDE='["/livez", "/readyz"]'
export GREL_CACHED_RESPONSES_INCLUDE='{"/products/*": 60}'
```

The same in a mounted file, which is easier to read because the document has
lists of its own:

```yaml
grel:
  access_log:
    exclude: ["/livez", "/readyz"]
  cached_responses:
    include:
      "/products/*": 60
```

### One timezone for the whole service

Most services run on a single wall clock. `GREL_TIMEZONE` says which one:

```bash
export GREL_TIMEZONE=Europe/Zurich
```

Cron tasks now fire on Zurich wall-clock time, and log timestamps render in
Zurich too. It carries no pattern segment, because it belongs to the process
rather than to one component.

A component variable is more specific, so it wins. Keep logs on UTC under a
Zurich service with:

```bash
export GREL_TIMEZONE=Europe/Zurich
export GREL_LOG_TIMEZONE=UTC
```

The full order for a cron fire time, first one that supplies it:

1. `@tasks.cron(..., timezone="...")` on the task.
2. `TaskRouter(timezone="...")` on the nearest router that declares one.
3. `Tasks(timezone="...")`.
4. `GREL_TASK_TIMEZONE`.
5. `GREL_TIMEZONE`.
6. `"UTC"`.

Names are IANA names such as `Europe/Zurich`, in any casing. grelmicro
ignores the POSIX `TZ` variable on purpose. `TZ` falls back to UTC without
complaint when it cannot parse a value, which would turn a typo into a
schedule running at the wrong hour. Note that `TZ` still decides what a
naive `datetime.now()` returns inside your own task bodies.

`GREL_TIMEZONE` is read once at startup. See
[Live reconfiguration](configuration/reconfigure-from-configmap.md) for what
that means for a mounted ConfigMap.

### Defaults reference

The most important defaults for operators. All times are in seconds. Override
any of them with the pattern prefix above plus the field name, uppercased.

| Pattern | Field | Default |
|---|---|---|
| `Lock` | `lease_duration` | `60` |
| `Lock` | `retry_interval` | `0.1` |
| `TaskLock` | `lease_duration` | `60` |
| `TaskLock` | `min_hold_duration` | `1` |
| `LeaderElection` | `lease_duration` | `15` |
| `LeaderElection` | `renew_deadline` | `10` |
| `LeaderElection` | `retry_interval` | `2` |
| `LeaderElection` | `backend_timeout` | `5` |
| `TTLCache` | `ttl` | `60` |
| `RateLimiter` | `fail_open` | `False` |
| `CircuitBreaker` | `error_threshold` | `5` |
| `CircuitBreaker` | `success_threshold` | `2` |
| `CircuitBreaker` | `reset_timeout` | `30` |
| `Retry` | `attempts` | `3` |
| `Retry` | `backoff.base_delay` | `0.1` |
| `Retry` | `backoff.max_delay` | `30` |
| `Bulkhead` | `max_concurrent` | `None` (unbounded) |
| `HealthChecks` | `timeout` | `5` |
| `HealthChecks` | `cache_ttl` | `1` |
| `Idempotency` | `ttl` | `86400` (1 day) |
| `Tasks` | `timezone` | `UTC` |
| `Tasks` | `shutdown_timeout` | `30` |

`TTLCache` sets its `ttl` in code, not from the environment: it takes no name,
so it has no environment namespace of its own. `Idempotency` does read
`GREL_IDEMPOTENCY_TTL` like every other named pattern.
`Timeout.seconds`, `Fallback.when`, and `Fallback.default` are required and have
no default.

## See where a value came from

A value is not what you expected, and you want to know why.
`micro.describe_config()` answers per field: the value in effect, and which
source supplied it.

```python
--8<-- "config/where_from.py"
```

With `GREL_LOCK_CART_LEASE_DURATION=120` and `GREL_LOCK_LEASE_DURATION=90`
set, the snippet prints this. A lock `worker` is a random id, so yours
differs:

```
health/default
  timeout    2.0   keyword
  cache_ttl  PT1S  default

lock/cart
  worker          acefe366a24c67b3  default
  lease_duration  PT2M              env GREL_LOCK_CART_LEASE_DURATION
    not applied: GREL_LOCK_LEASE_DURATION (outranked)
  retry_interval  0.1               default
  retry_jitter    0.1               default

lock/checkout
  worker          c0b2f726a0bf966a  default
  lease_duration  PT30S             keyword
    not applied: GREL_LOCK_LEASE_DURATION (keyword)
  retry_interval  0.1               default
  retry_jitter    0.1               default
```

The report holds one `InstanceReport` per object, headed by its kind and its
name. `report.of(cart)` returns the one for `cart`, a mapping from each field
name to a `FieldReport`. Lookup goes by the object itself, so two locks with
one name stay apart, and a name such as `cart.v2` needs no escaping. A field
of a nested config adds its name after a dot, such as `backoff.base_delay`.

`render()` writes a value as you would write it in a variable. A duration
reads `PT2M` for 120 seconds. In a test, read `value` instead, which holds the
Python value, such as `timedelta(seconds=120)`.

### The sources

| `source` | What supplied the value | Also set |
|---|---|---|
| `keyword` | A keyword argument, or a factory method such as `RateLimiter.sliding_window` | |
| `env` | An environment variable | `variable` |
| `external` | A key in an [`ExternalConfig`](configuration/reconfigure-from-configmap.md) source | `variable`, `location` |
| `from_config` | A field you set on the config passed to `from_config` | |
| `reconfigure` | A call to `reconfigure()` from your code | |
| `default` | The field's default | |

`variable` is the exact name that was read, such as
`GREL_LOCK_CART_LEASE_DURATION`. It tells the instance address from the kind
address `GREL_LOCK_LEASE_DURATION` and from an app-wide one such as
`GREL_TIMEZONE`. `location` is the path or URL given to `ExternalConfig`,
with credentials masked.

An `ExternalConfig` source applies when the app opens and on each poll after
that. Each key it carries replaces the value in effect, whatever supplied it,
a keyword argument included. The field then reports `external`, and lists the
value it replaced as not applied.

A key removed from the source does not undo its value. The value stays in
effect until the process restarts or the key comes back with a new one. The
field still reports `external`, and its `key_removed` flag is `True`.

A field left out of the config you pass to `from_config` holds the class
default, so it reports `default`. A call to `reconfigure()` marks only the
fields whose value it changed. The others keep the source they had.

A nested model, such as the backoff of a `Retry`, is reported field by field.
A nested field takes the source of the model only if the model was given it.
`Retry("payments", ExponentialBackoff(base_delay=0.2), ...)` reports
`backoff.base_delay` as `keyword` and `backoff.max_delay` as `default`.

An algorithm is code. A rate limiter's `kind` always reports `keyword`,
because the environment never chooses one.

### A value that was set and not applied

A value can be set and still lose. Each field lists them in `unapplied`, each
an `Unapplied` with the `variable` that was set, the `reason` and the `source`
the value came from. `variable` is `None` when the value that lost was set in
code: its `source` is then `keyword`, `from_config` or `reconfigure`.

| `reason` | Why it lost |
|---|---|
| `env-load-off` | `GREL_ENV_LOAD=0` turns the environment off. |
| `keyword` | Code passed the field, and a keyword argument wins over a variable. |
| `outranked` | A more specific variable is set too, such as the instance address over the kind address. |
| `external` | An `ExternalConfig` key replaced the value. |
| `reconfigure` | A call to `reconfigure()` replaced the value. |

Only the names a field declares are looked up. A variable that names no field
is never listed, so a Kubernetes service link such as `GREL_LOG_SERVICE_HOST`
does not show up. The value of an unapplied variable is never read into the
report.

This is the question you ask when you already suspect a problem. The
[`env-load-off`](diagnostics.md#env-load-off) warning still fires at startup on
its own, so you hear about an ignored variable even when you do not ask.

### Secrets stay masked

A report never holds a credential, so printing it, logging it or dumping it
cannot leak one. It shows a value only when it knows what the value is:

- Plain data is shown as it is: text, numbers, booleans, `None`, enum members,
  dates, times, durations, UUIDs, decimals and paths. So are the lists, tuples,
  sets and dicts that hold only these, with plain keys.
- A URL has its password replaced by `***`, whether it is text, such as a JWKS
  URL or a token endpoint, or a pydantic URL type such as `HttpUrl` or
  `PostgresDsn`. A `SecretUrl` is shown the same way.
- A secret type, such as `SecretStr` or `SecretBytes`, reads `***`.
- A grelmicro config is reported field by field, by these same rules. So is
  a grelmicro config you pass as a value, such as a `Fallback` default, with
  its secret marks kept. A `Match` filter is shown as it is.
- Anything else is shown as its type name alone, never its content, other
  grelmicro objects included. A model
  or a dataclass of yours reads `<Credentials>`, and a dict with a key that is
  not plain reads `<dict>`. So does any other object, and a value nested more
  than 16 levels deep or holding itself.

A value from the `secrets=` source of `ExternalConfig` reads `***`, whatever
its type and field. The mark stays with the config object it is in, so it
holds on any object you hand that config to, whatever the first object does
later.

grelmicro's own fields are masked by type, never by name. Every one that holds
a credential is typed as a secret, and a test fails when a field named like a
credential is not. A config grelmicro does not own, such as one of a component
you wrote, comes with no such check. Its fields are masked by name as well: a
value is masked when its field name contains `password`, `secret`, `token`,
`credential`, `certificate`, `key` or `auth` anywhere, so `api_key`,
`api_keys`, `apikey` and `authorization` all read `***`.

Each masked or replaced value has its `sensitive` flag set to `True`.

A variable name is shown, because it is yours and already appears in every
error message. `micro.describe()` applies the same rule to the config of each
component.

### In a test

The report is data. Look the object up and compare:

```python title="fragment"
report = micro.describe_config()

lease = report.of(checkout)["lease_duration"]
assert lease.source == "keyword"
assert [(lost.variable, lost.reason) for lost in lease.unapplied] == [
    ("GREL_LOCK_LEASE_DURATION", "keyword"),
]
```

An `InstanceReport` is a `Mapping`, so `in`, `get()`, `len()` and `values()`
work too. Each value is a `FieldReport`, with `name`, `value`, `source`,
`variable`, `location`, `sensitive`, `key_removed` and `unapplied`. Import the
types from `grelmicro.describe` to annotate them, along with `ConfigSource` and
`UnappliedReason`, the choices `source` and `reason` take.

### What it covers

The report lists the providers, every registered component and every live
pattern, such as `Lock("cart")`, the same set `ExternalConfig` reconfigures.
A pattern is process-wide, so an app reports the patterns it did not build as
well. A pattern built with `from_config` is not listed, because
`ExternalConfig` does not reconfigure it either. `Log`, `Metrics` and `Trace`
resolve their config when the app opens, so they appear inside
`async with micro:`.

A provider reports its connection `url`, with the password masked, and
Postgres its `command_timeout`. It is headed by its own prefix: `redis/default`
reads `REDIS_URL`, and `RedisProvider(env_prefix="CACHE_REDIS_")` reports as
`redis/cache_redis`. A provider built from a client or an engine you pass
reports what it knows: the `url` of a Postgres engine, as a `keyword`, and
nothing for a client.

The sources are recorded when each config resolves, so the report reads no
environment when you call it. It adds nothing to a request.

It is not served over HTTP. Masking covers every field grelmicro knows to be a
credential, and the rest still maps your deployment: hosts, limits and key
prefixes. Serve it yourself behind your own authentication if you need it
remotely.

## Advanced

The kwargs-and-env path covers most apps. When you need more, the
[Advanced configuration](advanced/config.md) page covers:

- Building from a Pydantic config object with `from_config`.
- Composing settings under one `pydantic-settings` tree.
- Custom env prefixes with `env_prefix=` and disabling env reads with
  `env_load=False`.
- The full resolution order contract.

For live reload from a Kubernetes ConfigMap, see
[Live reconfiguration](configuration/reconfigure-from-configmap.md).
