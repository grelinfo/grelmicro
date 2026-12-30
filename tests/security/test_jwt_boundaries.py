"""Verifier behaviour pinned by mutation testing.

Two checks the suite ran but never asserted: a fetch failure for a key URL
that carries credentials must not chain the fetcher's own error, which may
quote them, and an issuer that `urlsplit` cannot parse is refused.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from grelmicro.security import (
    DiscoveryConfig,
    JWKSConfig,
    JWTVerifier,
    SigningKeysUnavailableError,
)
from grelmicro.security.jwks import Fetcher

AUDIENCE = "grelmicro-api"
ISSUER = "https://auth.grel.info/"
SECRET = "s3cret-pass"
PLAIN_URL = "https://idp.example.com/.well-known/jwks.json"
CREDENTIAL_URL = f"https://keys:{SECRET}@idp.example.com/.well-known/jwks.json"


def failing_fetch(error: Exception) -> Fetcher:
    """Return a fetcher that always raises `error`."""

    async def fetch(
        url: str,  # noqa: ARG001
        *,
        timeout: float,  # noqa: ARG001, ASYNC109
        max_bytes: int,  # noqa: ARG001
    ) -> bytes:
        raise error

    return fetch


def verifier(url: str, error: Exception) -> JWTVerifier:
    """Return a verifier whose key endpoint at `url` always fails."""
    config = JWKSConfig(url=url, issuer=[ISSUER], audience=[AUDIENCE])
    return JWTVerifier.from_config(config, fetch=failing_fetch(error))


class TestFetchFailureCause:
    """The fetcher's error is chained only when the URL holds no secret."""

    async def test_credentials_in_the_url_drop_the_cause(self) -> None:
        """The fetcher's error, quoting the URL, is neither cause nor context."""
        # Arrange
        quoting = OSError(f"connection refused: {CREDENTIAL_URL}")
        # Act
        with pytest.raises(SigningKeysUnavailableError) as caught:
            await verifier(CREDENTIAL_URL, quoting).refresh()
        # Assert
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
        assert SECRET not in str(caught.value)

    async def test_a_plain_url_keeps_the_cause(self) -> None:
        """With nothing to hide, the fetcher's error stays chained."""
        # Arrange
        refused = OSError("connection refused")
        # Act
        with pytest.raises(SigningKeysUnavailableError) as caught:
            await verifier(PLAIN_URL, refused).refresh()
        # Assert
        assert caught.value.__cause__ is refused


class TestIssuerUrl:
    """Discovery accepts one plain `https` issuer only."""

    def test_an_unparsable_issuer_is_refused(self) -> None:
        """An issuer `urlsplit` cannot read is not taken as plain `https`."""
        # Act / Assert
        with pytest.raises(ValidationError):
            DiscoveryConfig(issuer="https://[::1", audience=AUDIENCE)
