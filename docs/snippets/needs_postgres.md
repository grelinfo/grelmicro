!!! note "Run these examples against PostgreSQL"
    Examples that build a `PostgresProvider` need the `postgres` extra and a
    running PostgreSQL. Examples that read `POSTGRES_URL` take this URL:

    ```bash
    pip install "grelmicro[postgres]"
    docker run -d -p 5432:5432 -e POSTGRES_PASSWORD=secret postgres
    export POSTGRES_URL=postgresql://postgres:secret@localhost:5432/postgres
    ```
