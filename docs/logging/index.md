# Logging

Check its [maturity level](../capabilities.md#features-with-no-backend).

Zero-config logging that follows the **12-factor app** methodology. Use it to get structured, environment-aware logs without wiring handlers by hand.

- **Zero-config**: logs go to stdout, the format is picked automatically.
- **Structured**: extra fields become flat top-level keys, exceptions become structured error data.
- **Environment-driven**: every knob is a `GREL_LOG_*` environment variable, read unless `GREL_ENV_LOAD=0`, or passed straight to `configure()`.

Three more pages cover the rest: [Integrations](integrations.md) for
OpenTelemetry, FastAPI, and uvicorn, [Access Log](access.md) for one
structured record per HTTP request, and [Filters](filters.md) for taming a
noisy logger.

## Quick Start

```python
--8<-- "log/configure.py"
```

Or attach it to a `Grelmicro` app via `uses=`:

```python
--8<-- "log/component.py"
```

`Log()` accepts the same knobs as `configure()` and resolves `GREL_LOG_*` environment variables. On exit, the previous stdlib root handlers are restored.

With no environment variables set, `configure()` detects your terminal:

- **Terminal (TTY)**: human-readable colored text
- **Piped / CI / container**: structured JSON

This is the `auto` format (the default). Most users never need to set `GREL_LOG_FORMAT`.

## Backends

grelmicro supports three logging backends. All backends produce **identical output** for each format, so switching is easy. Select one with the `GREL_LOG_BACKEND` environment variable, then use the matching logger.

| Backend | Dependencies | Best for |
|---------|-------------|----------|
| **stdlib** (default) | None | Zero-dependency setups |
| **[Loguru](https://loguru.readthedocs.io/)** | `loguru` | Developer ergonomics |
| **[structlog](https://www.structlog.org/)** | `structlog` | High-throughput services |

The backend is how your own code writes a record. Whichever one you pick,
anything logging through the standard library renders in the same format on
the same stream: grelmicro's own components, and every dependency you run,
httpx, SQLAlchemy and redis among them. One process, one format.

`configure()` owns the root logger, so a handler attached to it beforehand is
replaced. Attach yours afterwards, or to a logger of its own.

The exception is a loguru format template of your own. `json`, `logfmt`,
`text` and `pretty` are formats grelmicro renders on both sides, and a
template asking for the serialized record is read as one of them. Any other
template is loguru's alone, so records from the standard library are written
in grelmicro's text format instead.

=== "stdlib"
    ```python
    import logging

    from grelmicro.log import configure

    configure()
    logger = logging.getLogger(__name__)
    logger.info("Hello, World!", extra={"user_id": 123})
    ```

=== "Loguru"
    ```python
    from loguru import logger

    from grelmicro.log import configure

    configure(backend="loguru")
    logger.info("Hello, World!", user_id=123)
    ```

=== "structlog"
    ```python
    import structlog

    from grelmicro.log import configure

    configure(backend="structlog")
    log = structlog.get_logger()
    log.info("Hello, World!", user_id=123)
    ```

??? note "Installation"
    === "stdlib (no dependencies)"
        No additional dependencies required. Uses Python's built-in `logging` module.

    === "Loguru"
        ```bash
        pip install grelmicro loguru
        ```

    === "structlog"
        ```bash
        pip install "grelmicro[structlog]"
        ```

    === "With OpenTelemetry"
        ```bash
        pip install "grelmicro[opentelemetry]" loguru
        # or
        pip install "grelmicro[structlog,opentelemetry]"
        ```

Every level and an exception, on the loguru backend:

```python title="basic.py"
--8<-- "log/basic.py"
```

## Structured Logging

Extra context fields are passed as keyword arguments and appear as flat top-level fields:

```python
--8<-- "log/structured_logging.py"
```

Output:
```json title="output"
{"user_id":123,"ip_address":"192.168.1.1","time":"2026-04-01T10:30:00.123456+00:00","level":"INFO","msg":"User logged in","logger":"__main__"}
```

### Credentials in fields

Masking is opt-in. Set `GREL_LOG_CREDENTIAL_MASKING_ENABLED=true` or
`configure(credential_masking_enabled=True)`, and a top-level field whose
name names a credential is written as `***` on every backend and in every
format. The field keeps its name, and the rest of the line is written as
given. Off, which is the default, every field is written as given.

```python
--8<-- "log/credential_fields.py"
```

Output:
```json title="output"
{"user":"ada","password":"***","time":"2026-04-01T10:30:00.123456+00:00","level":"INFO","msg":"login","logger":"__main__"}
```

The name is read by the rule [`describe()`](../config.md) masks config
fields by. A name matches when one of its words, in any case and run
together or not, names credential material:

- `password`, `passwd`, `passphrase`, `pass`, `pwd`, `pin`, `otp`
- `secret`, `token`, `key`, `auth`, `credential`, `signature`, `sig`, `hmac`
- `session`, `sid`, `cookie`, `bearer`, `jwt`, `ticket`, `assertion`
- `csrf`, `xsrf`, `seed`, `pepper`, `pem`, `saml`, `kubeconfig`
- phrases such as `access_code`, `connection_string` or `magic_link`

So `api_key`, `accessToken`, `authorization`, `session_id` and `clientSecret`
match. `author`, `keyboard` and `tokenizer` do not.

The rule also matches fields that hold no credential, such as `code`,
`key`, `event_key`, `job_key`, `tenant_key` and `kafka_key`, and text under
`key_name`, `auth_type` or `session_id`. `status_code`, `routing_key` and
`request_id` do not match. Check your log searches before you turn it on.

A `bool` or `None` keeps its value. A number keeps it when its name says it
counts or limits, such as `max_tokens`, `token_ttl` or `key_count`, or ends
in `tokens` with no credential word before it, such as `prompt_tokens` or
`total_tokens`. A number under `api_tokens`, `access_tokens` or
`refresh_tokens` is read as such a count and stays visible. Text under them
is masked. A number under `secret_tokens` is masked. `lock_key`,
`cache_key`, `token_type` and `auth_method` keep their value. `key` and
`idempotency_key` are masked: the first can be an API key, and the second
can replay a stored answer. So is a longer name such as `api_lock_key`.
Rename such a field to keep it visible.

Masking is a safety net for a field logged by mistake. It does not cover:

- a value nested in a field, such as `headers={"authorization": ...}` or
  a model or dataclass with a `token` attribute
- a field whose name says nothing, such as `dsn` or `database_url`
  holding a password in its URL
- the message and its arguments, such as `logger.info("token=%s", token)`
- an exception's text and stack
- a loguru template of your own that reads `{extra[...]}`, and a handler
  grelmicro did not set up

Keep a credential out of the line in those cases: log a `SecretStr`, which
masks itself wherever it is written, or leave the value out.

## Exception Handling

Exceptions are automatically captured as structured `ErrorDict`:

```python
--8<-- "log/exception_logging.py"
```

JSON output:
```json title="output"
{"operation":"divide","time":"2026-04-01T10:30:00.123456+00:00","level":"ERROR","msg":"Operation failed","logger":"__main__","error":{"type":"ZeroDivisionError","message":"division by zero","stack":"..."}}
```

??? note "logfmt and pretty output"
    The same record in `logfmt`:
    ```text
    time=... level=ERROR msg="Operation failed" logger=__main__ error.type=ZeroDivisionError error.message="division by zero" error.stack="Traceback..." operation=divide
    ```

    And in `pretty`:
    ```text
      ... ERROR Operation failed
        at __main__
        operation: divide
        error.type: ZeroDivisionError
        error.message: division by zero
        error.stack:
          Traceback (most recent call last):
            ...
          ZeroDivisionError: division by zero
    ```

## Log Formats

grelmicro provides **five format options**, following common structured-logging conventions:

| Format | Use Case | Machine-Parseable |
|--------|----------|-------------------|
| `auto` | **Default**. Adapts to environment | Depends |
| `json` | Production, log aggregation | Yes |
| `logfmt` | Structured + human-readable | Yes |
| `text` | Local development | No |
| `pretty` | Verbose debugging | No |

### `auto` (default)

Detects the output target and selects the best format automatically:

| Condition | Selected Format |
|-----------|-----------------|
| `stdout` is a TTY (terminal) | `text` (colored) |
| `stdout` is piped or redirected | `json` |
| `FORCE_COLOR` env var set | `text` (colored) |
| `NO_COLOR` env var set | `json` |

```python
--8<-- "log/auto_format.py"
```

In your terminal:
```text
2026-04-01 10:30:00.123Z INFO     __main__ - Application started version=1.0.0
```

In a container or CI:
```json title="output"
{"version":"1.0.0","time":"2026-04-01T08:30:00.123456+00:00","level":"INFO","msg":"Application started","logger":"__main__"}
```

??? note "json, logfmt, text, and pretty formats"
    #### json

    Structured newline-delimited JSON. Ideal for production, log aggregation (Datadog, Loki, ELK).

    ```
    GREL_LOG_FORMAT=json
    ```

    ```python
    --8<-- "log/json_format.py"
    ```

    Output:
    ```json title="output"
    {"version":"1.0.0","environment":"production","time":"2026-04-01T10:30:00.123456+00:00","level":"INFO","msg":"Application started","logger":"__main__"}
    ```

    #### logfmt

    Key-value pairs following the [logfmt](https://brandur.org/logfmt) convention. 30-40% smaller than JSON, grep-friendly, parseable by Grafana Loki and most log tools.

    ```
    GREL_LOG_FORMAT=logfmt
    ```

    ```python
    --8<-- "log/logfmt_format.py"
    ```

    Output:
    ```text title="output"
    time=2026-04-01T10:30:00.123456+00:00 level=INFO msg="Request handled" logger=__main__ method=GET path=/health status=200
    ```

    Nested dicts use dot notation:
    ```
    error.type=ValueError error.message="invalid input"
    ```

    #### text

    Single-line, human-readable output. Includes extra fields as `key=value` pairs. Colors are enabled when output is a TTY.

    ```
    GREL_LOG_FORMAT=text
    ```

    ```python
    --8<-- "log/text_format.py"
    ```

    Output:
    ```text title="output"
    2026-04-01 10:30:00.123Z INFO     __main__ - Application started version=1.0.0
    ```

    #### pretty

    Multi-line format with indented fields. Best for debugging with low log volume.

    ```
    GREL_LOG_FORMAT=pretty
    ```

    ```python
    --8<-- "log/pretty_format.py"
    ```

    Output:
    ```text title="output"
      2026-04-01 10:30:00.123Z INFO Request handled
        at __main__
        method: GET
        path: /health
        status: 200
    ```

    With exceptions:
    ```text
      2026-04-01 10:30:01.456Z ERROR Operation failed
        at myapp.service
        error.type: ZeroDivisionError
        error.message: division by zero
        error.stack:
          Traceback (most recent call last):
            File "/app/myapp/service.py", line 8, in process
              result = 1 / 0
                       ~~^~~
          ZeroDivisionError: division by zero
    ```

### Custom Format (Loguru only)

You can provide a custom [loguru format template](https://loguru.readthedocs.io/en/stable/api/logger.html#message):

```
GREL_LOG_FORMAT="{level} | {message}"
```

```python
--8<-- "log/custom_format.py"
```

Output:
```text title="output"
INFO | Custom format example
```

!!! note
    Custom format strings only work with the loguru backend.

## Settings

Every setting can be passed to `configure()` directly, or read from the
environment:

--8<-- "env_gate.md"

| Variable | Values | Default |
|----------|--------|---------|
| `GREL_LOG_BACKEND` | `stdlib`, `loguru`, `structlog` | `stdlib` |
| `GREL_LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` | `INFO` |
| `GREL_LOG_FORMAT` | `auto`, `json`, `logfmt`, `text`, `pretty` | `auto` |
| `GREL_LOG_TIMEZONE` | IANA timezone (e.g., `UTC`, `Europe/Zurich`) | `UTC` |
| `GREL_LOG_JSON_SERIALIZER` | `auto`, `stdlib`, `orjson` (warns, writes as `auto`) | `auto` |
| `GREL_LOG_CALLER_ENABLED` | `true`, `false` | `false` |
| `GREL_LOG_OTEL_ENABLED` | `true`, `false` | auto-detected |
| `GREL_LOG_UVICORN_ENABLED` | `true`, `false` | `true` |
| `GREL_LOG_CREDENTIAL_MASKING_ENABLED` | `true`, `false` | `false` |
| `GREL_LOG_QUEUE_ENABLED` | `true`, `false` | `false` |
| `GREL_LOG_QUEUE_SIZE` | positive integer | `10000` |
| `NO_COLOR` | any value | (unset) |
| `FORCE_COLOR` | any value | (unset) |

!!! note "Color Support"
    Colors follow the [NO_COLOR](https://no-color.org) and [FORCE_COLOR](https://force-color.org) standards.
    When `NO_COLOR` is set, `auto` resolves to `json` and colors are disabled.
    `FORCE_COLOR` takes precedence over `NO_COLOR`.

### Timezone

The `GREL_LOG_TIMEZONE` setting controls timestamps in all formats:

```
GREL_LOG_TIMEZONE=Europe/Zurich
```

**`json` / `logfmt`**: ISO 8601 with timezone offset
```
"time":"2026-04-01T15:56:36.066922+02:00"
```

**`text` / `pretty`**: local time with its offset, `Z` when that is UTC
```
2026-04-01 15:56:36.066+02:00
2026-04-01 13:56:36.066Z
```

Leave it unset to follow [`GREL_TIMEZONE`](../config.md#one-timezone-for-the-whole-service),
the wall clock the whole service runs on. Set it to `UTC` to keep log
timestamps on UTC under a service that schedules on local time.

### Which serializer you get

grelmicro writes JSON logs with [pydantic_core](https://pydantic.dev/docs/validation/latest/api/pydantic-core/pydantic_core/), the serializer pydantic uses. It stopped using orjson in 0.45.7, because orjson has [unpatched advisories](https://osv.dev/list?ecosystem=PyPI&q=orjson).

The default, `auto`, writes each line byte for byte as 0.45.7 wrote it. A small flat record takes about a third less time to write. A record that holds a long list of dicts takes longer, about 40% more with 20 dicts. A record with a value that warns takes about twice as long until 0.48.0. A value that pydantic_core writes differently keeps its old form and warns `Grelmicro047Warning`, once per kind of value. The warning names the kind, never the value. A log call never loses its line, so a filter that turns the warning into an error does not catch it, and the line is written as before. With the default filter, it prints once per kind. In a test run that uses the error filter, see it with `-W default::grelmicro.Grelmicro047Warning`. From 0.47.0, these values take the pydantic_core form:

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

`stdlib` is the opt-out. It writes what the standard library writes on its own, and warns nothing. Pin it when a downstream parser matches on the exact bytes:

| Value in `extra={...}` | `auto` | `stdlib` |
|---|---|---|
| `float("nan")`, `float("inf")` | `null` | `NaN`, `Infinity` |
| `"Zürich"` | `"Zürich"` | `"Z\u00fcrich"` |
| `UUID(...)` | `"0d8e..."` | `"UUID('0d8e...')"` |
| `date(...)`, `time(...)` | ISO 8601 | `repr` of the object |
| a plain `Enum`, a dataclass | the value, the public fields | `repr` of the object |

```bash
export GREL_LOG_JSON_SERIALIZER=stdlib
```

Bare `NaN` is not valid JSON, so a strict reader rejects the `stdlib` line where it accepts the `null` of `auto`. With either setting, any other value JSON has no form for is written as its `repr`, and a dict key JSON has no key for, such as a `UUID`, is written as text. No record is lost to a value or a key.

`auto` writes a dataclass as its public fields, leaving out a field named with a leading `_`, as 0.45.7 did. A record that holds itself is written with the repeat as `{...}` for a dict and `[...]` for a list, with either setting. `auto` writes a repeated dataclass as its class name and `(...)`. An iterator is written as its `repr`, and the log call leaves it unread.

`orjson` is still accepted, so a deployment that sets it keeps starting. It warns `OrjsonSerializerWarning` and writes the way `auto` does. Remove the setting.

## JSON Record Structure

All JSON log records follow this schema. Required fields are always present, optional fields may be absent. Extra context fields are merged flat at the top level:

```python
class JSONRecordDict:
    # Required
    time: str              # ISO 8601 timestamp with timezone
    level: str             # DEBUG, INFO, WARNING, ERROR, CRITICAL
    msg: str               # Log message
    logger: str            # Logger name (e.g., "myapp.api")
    # Optional (opt-in via GREL_LOG_CALLER_ENABLED=true)
    caller: str            # function:line (e.g., "handle:45")
    # Optional
    trace_id: str          # OpenTelemetry trace ID (32 hex chars)
    span_id: str           # OpenTelemetry span ID (16 hex chars)
    error: ErrorDict       # Structured error info
```

The `ErrorDict` structure:

```python
class ErrorDict:
    type: str              # Exception class name (e.g., "ValueError")
    message: str           # Exception message
    stack: str             # Optional: full traceback string
```

??? note "Design decisions"
    **Level casing**: UPPERCASE (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`), following common structured-logging conventions.

    **Field naming**: Core field names (`time`, `level`, `msg`, `logger`, `caller`, `error`) follow common structured-logging conventions. `logger` is the logger name, `caller` is the call site (`function:line`).

    **Caller opt-in**: `caller` is disabled by default, as in many structured-logging libraries. Enable with `GREL_LOG_CALLER_ENABLED=true`. Uvicorn formatters never include `caller` (points to uvicorn internals, not application code).

    **Collision protection**: Core fields cannot be overwritten by user-supplied extra context.

## Keeping Writes Off the Event Loop

A log call writes to stdout on the thread that made it. On a fast local
terminal that write is invisible. On a throttled container stdout, or a
file on a busy volume, it is request latency on everything that logs.

Turn on the queue and the write moves to a background thread:

```python
--8<-- "log/queue_enabled.py"
```

The record is still rendered on the calling thread, so every bound field
and the trace context survive. Only the write moves.

It is off by default because it is not free. Measured with the stdlib
backend and JSON format, per record, from the caller's side:

| Sink | Records | Direct | Queued | Dropped |
|---|---|---|---|---|
| Fast, a no-op write | 20,000 | 4.3 µs | 5.2 µs | 0 |
| Slow, 10 µs per line | 20,000 | 20.9 µs | 5.1 µs | ~5,400 |
| Stalled, 200 µs per line | 5,000 | 276 µs | 7.8 µs | 0 |

Read the queued column: it stays near 5 µs whatever the sink does, while
the direct column tracks the sink and grows with it.

The last row is a burst of 5,000 records against a sink that would need
a full second to write them. It fits inside the queue, so the caller pays
under 8 µs a record instead of 276, and all 5,000 are written.

The middle row is the other case. 20,000 records arrive faster than a
10 µs-per-line sink can drain them, so the queue sits at its bound and
about a quarter of them are dropped and reported. A queue does not make a
slow sink faster. It absorbs bursts, and past that it trades records for
latency, which is the whole point of the bound.

Against a fast sink the queue costs about 0.9 µs and buys nothing, which
is why it ships off. Turn it on when your logs go somewhere slower than a
local terminal.

Run `python benchmarks/log_queue_benchmark.py` to reproduce the table.

### When the queue fills up

The queue holds 10,000 rendered records. A full queue drops the arriving
record rather than blocking the caller, because blocking is the thing the
queue exists to remove.

Nothing is dropped quietly. The count is reported as a single `ERROR` on
the `grelmicro.log` logger once the queue has room again:

```json
{"time":"...","level":"ERROR","msg":"Log queue full, dropped 499 records","logger":"grelmicro.log","dropped":499}
```

One summary rather than one line per drop, because logging on every drop
would add to the queue that is already overflowing. It is reported at
`ERROR` so a service running at `WARNING` still hears about it. A service
configured above `ERROR` filters the report out with everything else.

Raise the size if your bursts are bigger than your sink is fast:

```python
--8<-- "log/queue_size.py"
```

The queue is drained on shutdown, so a stopping process writes what it
still holds. `Log` drains it when the app exits, and a drain also runs at
interpreter exit. It is drained before a `fork` and started again on both
sides, so a forked child writes through a worker of its own.

A sink still stalled when that drain gives up is the one case the queue
does not survive: the worker stops later, nothing starts another, and the
process goes on writing directly on the calling thread. Every record is
still written. It is a slower process, not a wrong one.

The queue binds the stream at `configure()` time, so replacing
`sys.stdout` afterwards does not redirect the logs. That is already how
`configure()` behaves on the stdlib and loguru backends, both of which
hand the stream to a handler once. Turning the queue on brings structlog
into line with them rather than changing the rule.

!!! note "Uvicorn's own lines are queued too"
    With `uvicorn_enabled=True` (the default) grelmicro takes over uvicorn's
    handlers, format and stream both, so the access line for each request
    goes through the queue instead of being written on the event loop. A
    handler uvicorn was given on a stream of its own keeps it, and so does a
    `FileHandler`.

!!! note "One queue owner per process"
    `Log` gives the root logger back on exit, and it takes the queue out
    with it. A `configure(queue_enabled=True)` made before the block is
    not put back afterwards: the restored handlers keep writing, directly
    rather than through a queue. Pick one owner, the component or the
    module-level call, which is the same rule as running one `Log` per
    process.

!!! note "structlog caches its logger"
    `structlog` is configured with `cache_logger_on_first_use=True`, so a
    logger obtained before a second `configure()` keeps writing to the
    stream it was built with. Without the queue both streams are stdout
    and nothing shows. With it, those records go direct while new loggers
    go through the new queue. Fetch loggers with `structlog.get_logger()`
    at call time, rather than binding one at import, if you reconfigure.

!!! note "Color tags in a custom loguru template"
    Loguru decides whether to render its own `<green>`-style tags by
    inspecting the sink, and it special-cases the real `sys.stdout` to
    turn colors on for known CI environments. With the queue on, the sink
    is grelmicro's writer, so only `isatty()` is consulted and those tags
    are stripped on CI. Every built-in format is unaffected, since
    grelmicro colors those itself. Pass `colorize=` on your own
    `logger.add(...)` if you need the tags rendered.

## Production Deployment

For strict unbuffered output (12-factor compliance):

```bash
PYTHONUNBUFFERED=1
```
