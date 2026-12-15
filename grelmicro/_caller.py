"""Who the caller of a request is, read the same way everywhere.

A route requirement, the security events, and the access log read the
caller an authentication layer left on the request scope through here, so
a caller one of them admits is never one another names as nobody.
"""

from __future__ import annotations

import base64

__all__ = ["encoded_field", "is_authenticated", "issuer_field", "subject_of"]


def is_authenticated(caller: object) -> bool:
    """Return whether `caller` was authenticated.

    Only an `is_authenticated` that is `True` itself counts. A caller
    without one, or with a value that is merely truthy, was not
    authenticated.
    """
    return getattr(caller, "is_authenticated", False) is True


def subject_of(caller: object) -> str | None:
    """Return the subject of an authenticated caller, or `None`.

    A subject that is not a non-empty string names nobody. A caller whose
    attribute raises when read names nobody too, so recording what a
    request did never becomes an error of its own.
    """
    try:
        if not is_authenticated(caller):
            return None
        subject = getattr(caller, "subject", None)
    except Exception:  # noqa: BLE001
        return None
    return subject if isinstance(subject, str) and subject else None


def encoded_field(name: str, value: str | bytes | None) -> str:
    """Encode one typed, length-delimited field as backend-safe ASCII.

    A digest over these fields cannot be forged by a separator inside a
    value, since each value carries its own length.
    """
    if value is None:
        return f"{name}=n0:"
    kind = "b" if isinstance(value, bytes) else "s"
    raw = (
        value
        if isinstance(value, bytes)
        else value.encode("utf-8", errors="surrogatepass")
    )
    encoded = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{name}={kind}{len(raw)}:{encoded}"


def issuer_field(caller: object) -> str:
    """Return the issuer of `caller` as an encoded field.

    An issuer that is not a string is encoded as no issuer.
    """
    issuer = getattr(caller, "issuer", None)
    return encoded_field("issuer", issuer if isinstance(issuer, str) else None)
