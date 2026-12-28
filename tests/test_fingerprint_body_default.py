"""`fingerprint_body` defaults to `True` from 0.46.0, on every door."""

import warnings
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette

from grelmicro import Grelmicro
from grelmicro.errors import GrelmicroFutureWarning
from grelmicro.http import (
    IdempotentRequests,
    IdempotentRequestsConfig,
    IdempotentRequestsMiddleware,
)
from grelmicro.idempotency import Idempotency
from grelmicro.providers.memory import MemoryProvider
from tests._warnings import without_resource_warnings

HEADER = "Idempotency-Key"
HTTP_413_CONTENT_TOO_LARGE = 413
HTTP_422_UNPROCESSABLE_CONTENT = 422


def _middleware(**options: object) -> IdempotentRequestsMiddleware:
    """Build the middleware by hand around an empty app."""
    return IdempotentRequestsMiddleware(
        Starlette(),
        idempotency=Idempotency("http"),
        **options,  # type: ignore[arg-type] # ty: ignore[invalid-argument-type]
    )


def _future_warnings(build: Callable[[], object]) -> list[str]:
    """Return the message of each future warning `build` emits."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        build()
    return [
        str(warning.message)
        for warning in without_resource_warnings(caught)
        if issubclass(warning.category, GrelmicroFutureWarning)
    ]


def test_the_config_defaults_to_true() -> None:
    """`IdempotentRequestsConfig()` fingerprints the body."""
    assert IdempotentRequestsConfig().fingerprint_body is True


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(IdempotentRequests, id="component"),
        pytest.param(
            lambda: IdempotentRequests.from_config(IdempotentRequestsConfig()),
            id="from_config",
        ),
    ],
)
def test_a_component_left_at_the_default_fingerprints_quietly(
    build: Callable[[], IdempotentRequests],
) -> None:
    """Left out, the body is fingerprinted and nothing warns."""
    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error", GrelmicroFutureWarning)
        component = build()

    # Assert
    assert component.config.fingerprint_body is True


def test_a_hand_built_middleware_left_at_the_default_fingerprints_quietly() -> (
    None
):
    """A middleware built by hand defaults the same way, with no warning."""
    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error", GrelmicroFutureWarning)
        middleware = _middleware()

    # Assert
    assert middleware._live.state.config.fingerprint_body is True


@pytest.mark.parametrize("value", [True, False])
def test_a_value_passed_in_is_kept(value: bool) -> None:  # noqa: FBT001
    """`True` and `False` passed in are kept, with no warning."""
    assert (
        _future_warnings(lambda: IdempotentRequests(fingerprint_body=value))
        == []
    )
    assert (
        IdempotentRequests(fingerprint_body=value).config.fingerprint_body
        is value
    )
    assert (
        _middleware(fingerprint_body=value)._live.state.config.fingerprint_body
        is value
    )


def test_false_from_the_environment_keeps_the_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GREL_IDEMPOTENT_REQUESTS_FINGERPRINT_BODY=false` turns the check off."""
    monkeypatch.setenv("GREL_ENV_LOAD", "1")
    monkeypatch.setenv("GREL_IDEMPOTENT_REQUESTS_FINGERPRINT_BODY", "false")

    assert IdempotentRequests().config.fingerprint_body is False


def _charge_app(component: IdempotentRequests) -> FastAPI:
    """Build a FastAPI app with one charge route behind `component`."""
    micro = Grelmicro(uses=[MemoryProvider(), component])
    app = FastAPI()

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        return {"amount": 100}

    micro.install(app)
    return app


def test_a_reused_key_with_a_new_body_gets_422_by_default() -> None:
    """The second request with another body is refused, not replayed."""
    # Arrange
    app = _charge_app(IdempotentRequests())

    # Act
    with TestClient(app) as client:
        client.post("/charge", headers={HEADER: "abc"}, json={"amount": 100})
        reused = client.post(
            "/charge", headers={HEADER: "abc"}, json={"amount": 999}
        )

    # Assert
    assert reused.status_code == HTTP_422_UNPROCESSABLE_CONTENT


def test_a_body_over_max_body_size_gets_413_by_default() -> None:
    """The body is buffered for its hash, so a larger one is refused."""
    # Arrange
    app = _charge_app(IdempotentRequests(max_body_size=16))

    # Act
    with TestClient(app) as client:
        response = client.post(
            "/charge", headers={HEADER: "abc"}, content=b"x" * 17
        )

    # Assert
    assert response.status_code == HTTP_413_CONTENT_TOO_LARGE
