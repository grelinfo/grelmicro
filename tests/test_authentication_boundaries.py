"""Authentication middleware details pinned by mutation testing.

Two checks the suite ran without asserting: a caller a `check=` refuses is
refused as revoked and the refusal names its subject, which the security
events record; and a CORS preflight carrying only the two headers a
browser must send is still read as one.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from grelmicro.http._authentication import _checked, _is_preflight
from grelmicro.security import TokenRejectedError, TokenRejectedReason

SUBJECT = "user-1"


class TestRevokedCaller:
    """A `check=` answering None revokes the caller it was handed."""

    async def test_the_refusal_names_the_revoked_subject(self) -> None:
        """The rejection is `revoked` and carries the caller's subject."""
        # Arrange
        caller = SimpleNamespace(is_authenticated=True, subject=SUBJECT)
        # Act
        with pytest.raises(TokenRejectedError) as caught:
            await _checked(lambda _caller, _scope: None, caller, {})
        # Assert
        assert caught.value.reason is TokenRejectedReason.REVOKED
        assert caught.value.subject == SUBJECT


class TestPreflight:
    """A preflight is an `OPTIONS` request with both preflight headers."""

    def test_exactly_the_two_preflight_headers_make_a_preflight(self) -> None:
        """No other header is needed for the request to read as a preflight."""
        # Arrange
        scope = {
            "method": "OPTIONS",
            "headers": [
                (b"origin", b"https://app.example"),
                (b"access-control-request-method", b"POST"),
            ],
        }
        # Act / Assert
        assert _is_preflight(scope) is True

    def test_one_preflight_header_alone_is_no_preflight(self) -> None:
        """Without the request-method header, it is a plain `OPTIONS`."""
        # Arrange
        scope = {
            "method": "OPTIONS",
            "headers": [(b"origin", b"https://app.example")],
        }
        # Act / Assert
        assert _is_preflight(scope) is False
