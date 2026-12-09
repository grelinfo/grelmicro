# Litestar

- **Start here**: [Frameworks](../frameworks.md#litestar)
- **Install**: the `litestar` extra is required. Combine it with your other extras, for example `"grelmicro[redis,litestar]"`. See [Installation](../installation.md#optional-extras).
- **Common recipes**: `micro.install(app)` opens the app on startup and binds the active app inside route handlers, so patterns resolve their backends ambiently without explicit `backend=` wiring. Call it after `Litestar(...)`, which builds the middleware stack at construction.

::: grelmicro.integrations.litestar
    options:
      members:
        - install
        - install_error_responses
        - install_middleware
        - is_bound
        - error_response
        - Authenticated
        - Anonymous
        - current_token
