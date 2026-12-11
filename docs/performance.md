# Performance

Grelmicro's own overhead on a cache, rate limiter or circuit breaker call is under a microsecond. Whether that matters depends entirely on where your state lives.

On Redis or Postgres, one operation costs a network round trip of 100 microseconds or more. Everything on this page is rounding error against that. On the in-process backends, and inside a loop that runs millions of times, the same knobs are worth real throughput.

So work down this page in order. The tips at the top pay off on any deployment. The ones at the bottom pay off only when you have already removed the network from the path.

## Measure first

[Benchmarks](benchmarks.md) ships runnable scripts for every request-path primitive. Run them on the hardware you deploy on, before and after each change:

```bash
uv run python benchmarks/cache_benchmark.py
uv run python benchmarks/lock_benchmark.py
```

Every number on this page was measured on 2026-12-11 with grelmicro 0.45.5 on CPython 3.14.10, in a Linux arm64 dev container with 6 cores on Apple Silicon. The machine was shared with other work, so each figure is the best of three runs, taken while the 1-minute load stayed under 2. Treat them as an order of magnitude.

## Install the standard extra

```bash
pip install "grelmicro[standard]"
```

That brings two things:

- **orjson**, picked up automatically wherever grelmicro serializes JSON.
- **uvloop**, a faster event loop. Nothing activates it for you. Start your app with `uvloop.run(main())`.

[Installation](installation.md) lists the platforms uvloop covers.

## Choose the cache serializer

The serializer runs on every cache read and write, so it is the single biggest lever on a cache-heavy service.

| Serializer | Use it for | Write and read back |
|---|---|---|
| `PydanticSerializer` | `BaseModel`, dataclasses, `TypedDict` | ~1.1 µs for a five-field model, roughly 2x faster than pickle |
| `JsonSerializer` | dicts, lists, JSON-native types | ~340 ns for the same fields as a dict, roughly 6x faster than stdlib json when orjson is installed |
| `PickleSerializer` | arbitrary Python objects | ~2.3 µs for the same model, and the least portable |

Annotate the type and grelmicro picks the matching serializer for you:

```python
users = TTLCache[User]()  # PydanticSerializer
```

See [Cache](reference/cache.md) for the full list.

## Pick a fast logging backend

Logging runs on every request, and the serializer already follows the standard extra: `GREL_LOG_JSON_SERIALIZER` defaults to `auto`, which uses orjson when it is installed. So the lever here is the backend:

```bash
export GREL_LOG_BACKEND=structlog
```

--8<-- "env_gate.md"

structlog with orjson reaches roughly 216,000 records per second against 106,000 for loguru with stdlib json, a 2x spread. [Benchmarks](benchmarks.md#logging) has the full table from another machine, and [Logging](logging/index.md#which-serializer-you-get) covers the values the two serializers write differently.

## Fold cache misses at the right level

`@cached` and `get_or_set` default to `lock="process"`, which folds concurrent misses inside one worker and never touches a backend. That is free. Raise it to `lock="cluster"` only when you need misses folded across replicas, because it costs one lock backend call per cold miss.

[Stampede protection](cache/cached.md#stampede-protection) compares every mode.

## Bind the backend on the hottest paths

A pattern written without `backend=` resolves the active app on every operation. A pattern given `backend=` binds once, at construction:

```python
--8<-- "performance/explicit_backend.py"
```

| Pattern | Ambient | With `backend=` |
|---|---|---|
| `Lock` | ~140 ns | ~30 ns |
| `TTLCache` | ~120 ns | ~40 ns |
| `RateLimiter` | ~120 ns | ~30 ns |
| `CircuitBreaker` | ~120 ns | ~30 ns |

Rounded to the nearest 10 nanoseconds, because run-to-run spread on a shared machine is wider than the digits underneath.

A lock acquire and release cycle on the in-memory backend costs about 13.1 microseconds ambient against 12.3 explicit. Most of it is the turn of the event loop that each release takes.

!!! note "Ambient is the right default"
    Ambient resolution is what makes `micro.override(...)` and `micro.fake()` work, because the lookup happens per call rather than once. Reach for `backend=` on the few call sites a profile actually points at, not everywhere.

## What the access log costs

`AccessLog()` adds one middleware, and what a request pays depends on whether
it writes a record:

| Request | Cost over a bare app |
|---|---|
| A record is written | about 9 microseconds |
| A quiet path that answered, so the level drops it | about 900 nanoseconds |
| A path named in `exclude` | about 630 nanoseconds |

Most of the first row is the standard library emitting a record at all, which
is the same cost uvicorn's own access log pays, and the [logging
backend](logging/index.md) is the lever on it. The other two rows are the
middleware deciding it has nothing to write, which is why the probe paths are
quiet by default: a pod polled every few seconds pays under a microsecond for
it rather than nine.

The matching is decided once, when the middleware is built, so a plain path
costs a set lookup rather than a walk through the patterns.

Measure it on your own hardware with `python benchmarks/access_log_benchmark.py`.

## Skip the ambient binding

`micro.install(app)` adds one middleware that binds the app around each request. It costs about 400 nanoseconds per request. Drop it when nothing needs it:

```python
micro.install(app, ambient=False)
```

!!! warning "Only when every call site passes `backend=`"
    Without the binding, a pattern that omits `backend=` raises `OutOfContextError` on the first request that reaches it. The app still starts up healthy, so the failure shows up in production rather than at boot.

    A registered `IdempotentRequests()` needs it too: its middleware resolves the `Cache` through the request scope, so without the binding the first request that carries a key fails.

    `install(ambient=False)` warns at startup when ambient components are registered, and raises under `Grelmicro(strict=True)`. Assert the wiring in a test either way:

    ```python
    def test_ambient_binding_is_wired() -> None:
        assert micro.check_ambient_binding(app)
    ```

[Wiring](wiring.md#fastapi) covers the failure modes in full.

## What not to tune

Do not choose a backend for its per-call compute cost. The in-process algorithms all run in under a microsecond, so on a distributed backend the round trip decides your latency. Choose a backend for the coordination and durability you need, then tune the path around it.
