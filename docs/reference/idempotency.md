# Idempotency

- **Start here**: [Idempotency guide](../idempotency/index.md)
- **Common recipes**: [`Idempotency`](../idempotency/index.md#the-block-form), [`@idempotent`](../idempotency/index.md#decorator), [In your transaction](../idempotency/index.md#in-your-transaction)
- **Configuration**: [Storage](../idempotency/index.md#storage), [Configuration](../idempotency/index.md#configuration)

::: grelmicro.idempotency
    options:
      show_submodules: true
      members:
        - Idempotency
        - IdempotencyConfig
        - IdempotencyConflictError
        - IdempotencyError
        - IdempotencyHandleError
        - IdempotencyStateError
        - IdempotencyTransactionError
        - IdempotencyWaitTimeoutError
        - Operation
        - idempotent

::: grelmicro.idempotency.postgres
    options:
      members:
        - PostgresIdempotencyAdapter
