"""How the idempotency middleware tells whether a request has a caller.

The default key is shared by every caller of a route, so a request with a
caller must never be stored under it, and neither may one whose caller
authentication behind the middleware set or changed. Mutation testing
showed these checks ran without being asserted: a user with no
`is_authenticated`, and a caller changed in place rather than replaced.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from grelmicro.http._idempotency import (
    _authenticated_scope,
    _authentication_changed,
    _authentication_snapshot,
)


class _UserModel:
    """A user model of the Litestar kind, with no `is_authenticated`."""


def _anonymous() -> SimpleNamespace:
    """Return a user an authentication layer has not filled in yet."""
    return SimpleNamespace(
        is_authenticated=False, identity="", display_name="", username=""
    )


class TestAuthenticatedScope:
    """A user counts as a caller unless it says it is not one."""

    def test_a_user_without_is_authenticated_is_a_caller(self) -> None:
        """A user model alone, with no credential beside it, is a caller."""
        # Act / Assert
        assert _authenticated_scope({"user": _UserModel()}) is True

    def test_a_user_saying_it_is_anonymous_is_no_caller(self) -> None:
        """`is_authenticated` False and no credential is no caller."""
        # Act / Assert
        assert _authenticated_scope({"user": _anonymous()}) is False


class TestAuthenticationChanged:
    """A caller set or changed behind the middleware is always noticed."""

    def test_nothing_changed_is_no_change(self) -> None:
        """The same user and credential, untouched, are no change."""
        # Arrange
        scope: dict[str, Any] = {
            "user": _anonymous(),
            "auth": SimpleNamespace(scopes=["read"]),
        }
        before = _authentication_snapshot(scope)
        # Act / Assert
        assert _authentication_changed(before, scope) is False

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("is_authenticated", True),
            ("identity", "alice"),
            ("display_name", "Alice"),
            ("username", "alice"),
        ],
    )
    def test_a_user_filled_in_place_is_a_change(
        self, name: str, value: object
    ) -> None:
        """Setting one attribute on the same user object is a change."""
        # Arrange
        user = _anonymous()
        scope: dict[str, Any] = {"user": user, "auth": None}
        before = _authentication_snapshot(scope)
        # Act
        setattr(user, name, value)
        # Assert
        assert _authentication_changed(before, scope) is True

    def test_scopes_granted_in_place_are_a_change(self) -> None:
        """A scope appended to the same credential's list is a change."""
        # Arrange
        auth = SimpleNamespace(scopes=["read"])
        scope: dict[str, Any] = {"user": None, "auth": auth}
        before = _authentication_snapshot(scope)
        # Act
        auth.scopes.append("admin")
        # Assert
        assert _authentication_changed(before, scope) is True

    def test_a_user_replaced_by_a_look_alike_is_a_change(self) -> None:
        """Another user object with the same attributes is another caller."""
        # Arrange
        scope: dict[str, Any] = {"user": _anonymous(), "auth": None}
        before = _authentication_snapshot(scope)
        # Act
        scope["user"] = _anonymous()
        # Assert
        assert _authentication_changed(before, scope) is True

    def test_a_credential_replaced_by_a_look_alike_is_a_change(self) -> None:
        """Another credential object with the same scopes is a change."""
        # Arrange
        scope: dict[str, Any] = {
            "user": None,
            "auth": SimpleNamespace(scopes=["read"]),
        }
        before = _authentication_snapshot(scope)
        # Act
        scope["auth"] = SimpleNamespace(scopes=["read"])
        # Assert
        assert _authentication_changed(before, scope) is True
