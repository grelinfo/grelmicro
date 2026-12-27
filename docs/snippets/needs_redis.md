!!! note "Run these examples against Redis"
    Examples that build a `RedisProvider` need the `redis` extra and a
    running Redis. `RedisProvider()` with no URL reads `REDIS_URL`:

    ```bash
    pip install "grelmicro[redis]"
    docker run -d -p 6379:6379 redis
    export REDIS_URL=redis://localhost:6379/0
    ```
