"""JWT verification for inbound requests.

grelmicro checks the token a caller presents, it never issues one.
`JWTVerifier` resolves its keys and claim policy once, then answers every
request from a compiled core: key selection, signature check, `exp`, `nbf`,
`aud` and `iss` checks and claim decoding happen in one call.

Read more in the [JWT](../security/jwt.md) docs.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import timedelta
from logging import getLogger
from math import floor
from time import monotonic_ns, time, time_ns
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    Literal,
    LiteralString,
    Protocol,
    Self,
    cast,
    get_args,
)
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    GetCoreSchemaHandler,
    SecretBytes,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import (
    CoreSchema,
    ErrorType,
    PydanticCustomError,
    core_schema,
)
from pydantic_settings import NoDecode
from typing_extensions import Doc

from grelmicro._config import (
    Reconfigurable,
    env_prefixes,
    parse_csv_or_json,
    resolve_config,
)
from grelmicro._duration import (
    NANOSECONDS_PER_SECOND,
    Duration,
    Retention,
    check_positive_wait,
    nanoseconds,
    nanoseconds_from_seconds,
)
from grelmicro._unset import UNSET, Unset
from grelmicro.clock._seam import monotonic, sleep
from grelmicro.errors import (
    DependencyNotFoundError,
    SettingsValidationError,
)
from grelmicro.security._errors import TokenRejectedError, TokenRejectedReason
from grelmicro.security.jwks import (
    SigningKeysUnavailableError,
    fetch_with_httpx,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from types import TracebackType

    from pydantic.config import ExtraValues
    from pydantic_core import InitErrorDetails

    from grelmicro.security.jwks import Fetcher

__all__ = [
    "ALGORITHMS",
    "DiscoveryConfig",
    "JWKSConfig",
    "JWTClaims",
    "JWTKey",
    "JWTKeysConfig",
    "JWTPolicy",
    "JWTVerifier",
    "TokenRejectedError",
    "TokenRejectedReason",
    "TokenVerifier",
    "unverified_header",
]

logger = getLogger("grelmicro.security.jwt")

_JWK_ALGORITHM: Final[Mapping[tuple[str, str], str]] = {
    ("RSA", ""): "RS256",
    ("EC", "P-256"): "ES256",
    ("EC", "P-384"): "ES384",
    ("OKP", "Ed25519"): "EdDSA",
}
"""Algorithm assumed for a JWK that names none, by key type and curve.

Entra ID publishes signing keys without an `alg`. The verifier pins one
algorithm per key either way, so a token asking for a different one is
refused whether the algorithm was published or inferred.
"""

_SecretAlgorithm = Literal["HS256", "HS384", "HS512"]
"""Algorithms that verify with a shared secret."""

_AsymmetricAlgorithm = Literal[
    "EdDSA",
    "ES256",
    "ES384",
    "PS256",
    "PS384",
    "PS512",
    "RS256",
    "RS384",
    "RS512",
]
"""Algorithms that verify with a public key."""

_Algorithm = Literal[_SecretAlgorithm, _AsymmetricAlgorithm]
"""Every algorithm a key may verify."""

ALGORITHMS: Final = frozenset(get_args(_Algorithm))
"""Signature algorithms a verifier accepts. `none` is not one of them."""

_SECRET_BYTES: Final[Mapping[str, int]] = {
    "HS256": 32,
    "HS384": 48,
    "HS512": 64,
}
"""Shortest secret each `HS*` algorithm accepts, its hash output in bytes.

RFC 7518 section 3.2 requires a key at least as long as the hash. A shorter
secret can be recovered by brute force from a single token signed with it.
"""

BEARER_PREFIX: Final = "Bearer "
"""Scheme an `Authorization` header must carry, per RFC 6750.

Matched without regard to case, because RFC 7235 makes the scheme token
case-insensitive and clients and proxies do normalise it.
"""

_BEARER_LOWER: Final = BEARER_PREFIX.lower()
_BEARER_LENGTH: Final = len(BEARER_PREFIX)

_ONE_MIB: Final = 1_048_576

_NOT_LOADED: Final = (
    "No key set has been loaded. Open the verifier with `async with`, or"
    " await refresh(), before verifying."
)

_ASYMMETRIC_KEY_TYPES: Final = frozenset({"EC", "OKP", "RSA"})
"""Key types a JWKS may publish for verifying a signature.

A JWKS is served to anyone who asks, so a symmetric key in one is a secret
that is not secret: whoever can read the document can mint tokens with it.
A key of any other type is skipped. Configure a shared secret with
`JWTKey.secret(...)`, from somewhere that is not published.
"""


_HIDDEN_INPUT: Final = "**********"
"""What a validation error shows in place of the input it refused."""

_KNOWN_ERROR_TYPES: Final = frozenset(get_args(ErrorType))
"""Every error type pydantic raises itself, rebuilt from its type alone."""


def _without_input(exc: ValidationError) -> ValidationError:
    """Return `exc` with the input of every error replaced by `_HIDDEN_INPUT`.

    Each error keeps its type, location, message and context. An error type
    pydantic does not define is rebuilt as a `PydanticCustomError` with the
    message it already rendered.
    """
    details: list[InitErrorDetails] = []
    for error in exc.errors(include_url=False, include_input=False):
        context = error.get("ctx")
        error_type: str | PydanticCustomError = error["type"]
        if error_type not in _KNOWN_ERROR_TYPES:
            error_type = PydanticCustomError(
                cast("LiteralString", error["type"]),  # type: ignore[redundant-cast]
                cast("LiteralString", error["msg"]),  # type: ignore[redundant-cast]
                context,
            )
        detail: InitErrorDetails = {
            "type": error_type,
            "loc": error["loc"],
            "input": _HIDDEN_INPUT,
        }
        if context is not None:
            detail["ctx"] = context
        details.append(detail)
    return ValidationError.from_exception_data(
        exc.title, details, hide_input=True
    )


def _validate_without_input(
    value: object, handler: core_schema.ValidatorFunctionWrapHandler
) -> object:
    """Validate `value`, raising an error that never carries any input.

    Raises:
        ValidationError: If validation fails. It keeps the type, location,
            message and context of every error.
    """
    try:
        return handler(value)
    except ValidationError as exc:
        raise _without_input(exc) from None


class _InputHidingModel(BaseModel):
    """A model whose validation errors never carry the input they refused.

    The input of a key holds its key material, and so does the input of any
    model that nests one. Every error a validation raises has its input
    replaced, so the material stays out of `str()`, `repr()`, `errors()` and
    `json()` alike.
    """

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[BaseModel], handler: GetCoreSchemaHandler, /
    ) -> CoreSchema:
        """Return the model schema, wrapped so its errors carry no input."""
        schema: dict[str, Any] = dict(handler(source))
        ref = schema.pop("ref", None)
        metadata = schema.pop("metadata", None)
        return core_schema.no_info_wrap_validator_function(
            _validate_without_input,
            cast("CoreSchema", schema),
            ref=ref,
            metadata=metadata,
        )

    @classmethod
    def model_validate_json(
        cls,
        json_data: str | bytes | bytearray,
        *,
        strict: bool | None = None,
        extra: ExtraValues | None = None,
        context: Any | None = None,  # noqa: ANN401
        by_alias: bool | None = None,
        by_name: bool | None = None,
    ) -> Self:
        """Validate a JSON document, refusing it with no input in the error.

        A document that is not valid JSON is refused before the model
        schema runs, with the whole document as the input of the error.
        That input is hidden here.
        """
        try:
            return super().model_validate_json(
                json_data,
                strict=strict,
                extra=extra,
                context=context,
                by_alias=by_alias,
                by_name=by_name,
            )
        except ValidationError as exc:
            raise _without_input(exc) from None


class JWTKey(_InputHidingModel, frozen=True, hide_input_in_errors=True):
    """One verification key and the algorithm it verifies.

    Build one with `pem`, `secret` or `jwk`. The constructor takes the same
    fields, for a key that arrives as data, such as from a settings file.

    The key material is held as a secret, so it never appears in a `repr`, a
    log line or a dumped configuration.

    Example:
        ```python
        JWTKey.pem(public_pem, algorithm="RS256", kid="2026-09")
        ```
    """

    algorithm: Annotated[
        _Algorithm,
        Doc("Signature algorithm this key verifies, such as `RS256`."),
    ]
    key: Annotated[
        SecretBytes,
        Doc(
            "The key material: a PEM public key, an `HS*` secret, or one JWK"
            " written as JSON."
        ),
    ]
    kid: Annotated[
        str | None,
        Doc("Key id this key answers to. `None` serves tokens with no `kid`."),
    ] = None
    format: Annotated[
        Literal["jwk", "pem", "secret"] | None,
        Doc(
            "How `key` is written. `None` reads a secret for an `HS*`"
            " algorithm and a PEM for every other one."
        ),
    ] = None

    @classmethod
    def pem(
        cls,
        key: Annotated[bytes | str, Doc("The PEM public key.")],
        *,
        algorithm: Annotated[
            _AsymmetricAlgorithm,
            Doc("Signature algorithm this key verifies, such as `RS256`."),
        ],
        kid: Annotated[
            str | None,
            Doc("Key id this key answers to. `None` serves tokens with none."),
        ] = None,
    ) -> Self:
        """Build a key from a PEM public key."""
        return cls(
            algorithm=algorithm, key=_material(key), kid=kid, format="pem"
        )

    @classmethod
    def secret(
        cls,
        key: Annotated[bytes | str, Doc("The shared secret.")],
        *,
        algorithm: Annotated[
            _SecretAlgorithm,
            Doc("`HS256`, `HS384` or `HS512`."),
        ],
        kid: Annotated[
            str | None,
            Doc("Key id this key answers to. `None` serves tokens with none."),
        ] = None,
    ) -> Self:
        """Build a key from a shared secret, for tokens your own service signs.

        The secret must be at least as long as the algorithm's hash: 32 bytes
        for `HS256`, 48 for `HS384` and 64 for `HS512`, as RFC 7518 requires.
        Load it from a secret store or a mounted file, never from a document
        that is published, which is why a JWKS never supplies one.
        """
        return cls(
            algorithm=algorithm, key=_material(key), kid=kid, format="secret"
        )

    @classmethod
    def jwk(
        cls,
        jwk: Annotated[Mapping[str, Any], Doc("One key from a JWKS document.")],
        *,
        algorithm: Annotated[
            _AsymmetricAlgorithm | None,
            Doc("Algorithm to pin when the JWK names none."),
        ] = None,
    ) -> Self:
        """Build a key from one JWK, as published at a JWKS endpoint.

        The `kid` and `alg` are read from the JWK. A provider that publishes
        no `alg`, as Entra ID does, needs one here or gets the algorithm its
        key type implies. A symmetric JWK is refused, because a published
        key cannot be a shared secret.
        """
        named = jwk.get("alg") or algorithm
        if not named:
            key_type = str(jwk.get("kty", ""))
            curve = str(jwk.get("crv", "")) if key_type in {"EC", "OKP"} else ""
            named = _JWK_ALGORITHM.get((key_type, curve))
        if not named:
            msg = (
                "the JWK names no alg and none can be inferred from its kty,"
                " so pass algorithm= to pin one"
            )
            raise SettingsValidationError(msg)
        return cls(
            algorithm=str(named),  # ty: ignore[invalid-argument-type]
            key=json.dumps(dict(jwk)).encode(),
            kid=jwk.get("kid"),
            format="jwk",
        )

    @model_validator(mode="after")
    def _check_material(self) -> Self:
        """Refuse key material that does not fit its algorithm.

        A secret goes with an `HS*` algorithm and nothing else, so a PEM can
        never be read as an HMAC secret, and a secret must be as long as the
        hash RFC 7518 sizes it by.
        """
        secret = self.algorithm in _SECRET_BYTES
        written = self.format or ("secret" if secret else "pem")
        if secret != (written == "secret"):
            msg = (
                "an HS* algorithm takes a secret, and a secret takes only an"
                " HS* algorithm"
            )
            raise ValueError(msg)
        if secret and (
            len(self.key.get_secret_value()) < _SECRET_BYTES[self.algorithm]
        ):
            msg = (
                "the secret is shorter than the hash output of its algorithm,"
                " which RFC 7518 forbids"
            )
            raise ValueError(msg)
        return self


def _material(key: bytes | str) -> bytes:
    """Return key material as bytes, encoding a PEM or secret given as text."""
    return key.encode() if isinstance(key, str) else key


class JWTPolicy(_InputHidingModel, frozen=True, hide_input_in_errors=True):
    """What a verifier checks, and what it remembers.

    Everything here is independent of where the keys came from, so a verifier
    built from a PEM and one built from a JWKS endpoint enforce it the same
    way.
    """

    audience: Annotated[
        list[str] | None,
        NoDecode,
        BeforeValidator(parse_csv_or_json),
        Doc(
            "Accepted `aud` values, one or several. Required, because a"
            " resource server has to check that a token was issued for it."
            " `None` says the service identifies with no audience, and RFC"
            " 7519 then requires refusing any token that carries an `aud`"
            " claim, which fits a provider whose access tokens carry none,"
            " such as AWS Cognito."
        ),
    ]
    issuer: Annotated[
        list[str],
        NoDecode,
        BeforeValidator(parse_csv_or_json),
        Doc("Accepted `iss` values. Empty leaves the issuer unchecked."),
    ] = Field(default_factory=list)
    leeway: Annotated[
        int,
        Doc("Seconds of clock skew allowed on `exp`, `nbf` and `iat`."),
    ] = 0
    token_type: Annotated[
        Literal["at+jwt"] | None,
        Doc(
            "Type every token must declare in its `typ` header. `None` accepts"
            " a token that declares none, `JWT`, `JOSE` or `at+jwt`, and"
            " refuses any other type, such as a DPoP proof or a logout token."
            " `at+jwt` requires the access token type of RFC 9068, which"
            " Microsoft Entra ID does not send and Keycloak sends only when a"
            " client asks for it."
        ),
    ] = None
    scope_claims: Annotated[
        list[str],
        NoDecode,
        BeforeValidator(parse_csv_or_json),
        Doc(
            "Claims the granted scopes are read from, in order. The first one"
            " the token carries decides, as a space-separated string or an"
            " array of strings. Microsoft Entra ID writes `scp` as a string"
            " and Okta writes it as an array. A claim of any other shape"
            " grants nothing."
        ),
    ] = Field(default_factory=lambda: ["scope", "scp"])
    required: Annotated[
        list[str],
        NoDecode,
        BeforeValidator(parse_csv_or_json),
        Doc(
            "Further claims that must be present. `exp` and `sub` are always required"
            " and do not need naming, and naming an `audience` or an"
            " `issuer` requires that claim too, so this only ever adds to"
            " what is enforced."
        ),
    ] = Field(default_factory=lambda: ["exp"])
    cache_size: Annotated[
        int,
        Doc(
            "Verified tokens held in memory. A client resends one token until"
            " it expires, so a hit answers without repeating the signature"
            " check. Zero turns the cache off."
        ),
    ] = 1024
    cache_key: Annotated[
        str,
        Doc(
            "What the cache holds as its key. `sha256` keeps a digest, so a"
            " live bearer token is not held in memory for the lifetime of"
            " the entry. It is computed in the core and costs around 80 ns"
            " on a hit, under 1% of a verification. `token` keeps the"
            " encoded token instead, which is what an in-process cache"
            " normally does and is the faster of the two."
        ),
    ] = "sha256"
    cache_ttl: Annotated[
        Retention,
        Doc(
            "How long a verified token stays cached, in whole seconds or as"
            " a `timedelta`. A float is refused. Zero turns the cache off."
            " An entry also never"
            " outlives the token's own `exp`, so this is the bound that"
            " matters for a long-lived token: it caps how long a token"
            " withdrawn upstream keeps being accepted from memory."
        ),
    ] = timedelta(minutes=5)

    @field_validator("audience")
    @classmethod
    def _check_audience(cls, value: Any) -> Any:  # noqa: ANN401
        """Refuse an empty audience, which says neither which one nor none."""
        if value is not None and not value:
            msg = (
                "audience must name at least one value, or be None to answer"
                " to no audience"
            )
            raise ValueError(msg)
        return value

    @field_validator("scope_claims")
    @classmethod
    def _check_scope_claims(cls, value: Any) -> Any:  # noqa: ANN401
        """Refuse an empty list, which would grant no scope to any token."""
        if not value:
            msg = "scope_claims must name at least one claim"
            raise ValueError(msg)
        return value

    @field_validator("cache_key")
    @classmethod
    def _check_cache_key(cls, value: Any) -> Any:  # noqa: ANN401
        """Refuse a key strategy the verifier does not implement."""
        if value not in {"sha256", "token"}:
            msg = "cache_key must be 'token' or 'sha256'"
            raise ValueError(msg)
        return value

    @field_validator("leeway", "cache_size")
    @classmethod
    def _check_not_negative(cls, value: Any) -> Any:  # noqa: ANN401
        """Refuse a negative count of seconds or entries."""
        if value < 0:
            msg = "value must not be negative"
            raise ValueError(msg)
        return value

    def enforced_claims(self) -> list[str]:
        """Return the claims a token must carry under this policy.

        Naming an `audience` or an `issuer` requires the matching claim. A
        token that simply omits `aud` satisfies an audience check otherwise,
        which turns a configured check into one that silently does not apply
        to the tokens most worth checking. Set `audience=None` for a
        provider whose tokens carry none, such as an AWS Cognito access
        token.
        """
        # `exp` and `sub` are seeded rather than defaulted, so naming any
        # other claim adds to the policy instead of replacing it. Without
        # this, `required=["tenant"]` would read as tightening the policy and
        # would in fact drop the expiry check, and a token carrying no `exp`
        # would then be accepted for as long as its key is published. RFC
        # 9068 requires `sub` of an access token, and a caller is keyed by it.
        enforced = ["exp", "sub"]
        enforced += [claim for claim in self.required if claim not in enforced]
        for claim, configured in (("aud", self.audience), ("iss", self.issuer)):
            if configured and claim not in enforced:
                enforced.append(claim)
        return enforced


class JWTKeysConfig(JWTPolicy):
    """A claim policy together with the keys that verify against it."""

    keys: Annotated[
        list[JWTKey],
        Doc("Keys this verifier accepts, selected by the token's `kid`."),
    ]

    @classmethod
    def from_jwks(
        cls,
        jwks: Annotated[
            Mapping[str, Any],
            Doc("A JWKS document, as an OIDC provider serves it."),
        ],
        *,
        algorithm: Annotated[
            _AsymmetricAlgorithm | None,
            Doc("Algorithm to pin for keys that name none."),
        ] = None,
        **policy: Annotated[Any, Doc("Any other `JWTKeysConfig` setting.")],  # noqa: ANN401
    ) -> JWTKeysConfig:
        """Build a config from a JWKS document.

        Keys marked for encryption are skipped, and so are symmetric keys: a
        signature is never verified with the first, and the second would be a
        shared secret published to anyone who can read the document.
        Everything else in `policy` is passed through.

        Example:
            ```python
            jwks = httpx.get(f"{issuer}/.well-known/jwks.json").json()
            config = JWTKeysConfig.from_jwks(
                jwks, audience="my-api", issuer=issuer
            )
            ```
        """
        keys = []
        for jwk in jwks.get("keys", []):
            if not _usable_for_signatures(jwk):
                continue
            try:
                keys.append(JWTKey.jwk(jwk, algorithm=algorithm))
            except SettingsValidationError, ValueError:
                # A provider is free to publish a key type this does not read.
                # Skipping it keeps the keys that do work, where failing the
                # whole document would take authentication down over a key
                # nothing was going to be verified with.
                continue
        return cls(keys=keys, **policy)

    @field_validator("keys")
    @classmethod
    def _check_keys(cls, value: Any) -> Any:  # noqa: ANN401
        """Refuse an empty key set, and two keys claiming one `kid`."""
        if not value:
            msg = "keys must name at least one key"
            raise ValueError(msg)
        seen = [key.kid for key in value]
        if len(set(seen)) != len(seen):
            msg = "each kid must appear once, and only one key may omit it"
            raise ValueError(msg)
        return value


class _KeyPublishing(BaseModel, frozen=True):
    """How keys published over HTTP are fetched, for every remote key source."""

    ttl: Annotated[
        Duration,
        Doc(
            "How long a fetched document is treated as current, in whole"
            " seconds or as a `timedelta`. A float is refused."
        ),
    ] = timedelta(hours=1)
    retry_interval: Annotated[
        float,
        Doc(
            "Least time between two fetches. This is what stops a caller"
            " presenting invented `kid` values from making the service fetch"
            " on demand."
        ),
    ] = 60.0
    timeout: Annotated[
        float,
        Doc("Seconds to wait for the endpoint before giving up."),
    ] = 5.0
    max_bytes: Annotated[
        int,
        Doc(
            "Largest document accepted, so a hostile endpoint cannot exhaust"
            " memory."
        ),
    ] = _ONE_MIB
    max_keys: Annotated[
        int,
        Doc("Most keys accepted from one document."),
    ] = 32
    algorithm: Annotated[
        _AsymmetricAlgorithm | None,
        Doc("Algorithm to pin for keys that publish none, as Entra ID does."),
    ] = None

    @field_validator("retry_interval", "timeout")
    @classmethod
    def _check_positive(cls, value: Any, info: ValidationInfo) -> Any:  # noqa: ANN401
        """Refuse a wait that is not a finite number, or is zero or below."""
        return check_positive_wait(value, info.field_name or "value")

    @field_validator("max_bytes", "max_keys")
    @classmethod
    def _check_limit(cls, value: Any) -> Any:  # noqa: ANN401
        """Refuse a limit that would accept nothing."""
        if value < 1:
            msg = "value must be at least one"
            raise ValueError(msg)
        return value


class JWKSConfig(JWTPolicy, _KeyPublishing):
    """Where the keys are published, and the claim policy they enforce.

    Carries every `JWTPolicy` setting, so a verifier fed from a JWKS endpoint
    checks exactly what one built from a PEM checks.
    """

    url: Annotated[
        str,
        Doc(
            "The JWKS endpoint. Must be `https`, because the keys it serves"
            " decide who is believed."
        ),
    ]

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: Any) -> Any:  # noqa: ANN401
        """Refuse a URL that is not `https`."""
        if not str(value).startswith("https://"):
            msg = "url must be an https URL"
            raise ValueError(msg)
        return value


class DiscoveryConfig(JWTPolicy, _KeyPublishing):
    """An issuer whose metadata says where its keys are published.

    The issuer is the one URL to configure. Its RFC 8414 authorization server
    metadata is read first, then its OpenID Connect discovery document, and
    the first one that answers names the JWKS endpoint. That document must
    name the issuer exactly, and every token must carry it in `iss`.
    """

    @model_validator(mode="after")
    def _check_issuer(self) -> Self:
        """Refuse anything but one `https` issuer with no query or fragment."""
        if len(self.issuer) != 1:
            msg = "issuer must name exactly one issuer to discover"
            raise ValueError(msg)
        parts = urlsplit(self.issuer[0])
        if (
            parts.scheme != "https"
            or not parts.netloc
            or parts.query
            or parts.fragment
        ):
            msg = "issuer must be an https URL with no query or fragment"
            raise ValueError(msg)
        return self


_PUBLISHING_FIELDS: Final = (
    frozenset(JWKSConfig.model_fields) | frozenset(DiscoveryConfig.model_fields)
) - frozenset(JWTPolicy.model_fields)
"""Fields that say where keys are published, never how a token is checked.

Read off the classes rather than listed, so a field added to any of them
lands on the right side without anybody remembering to add it here.
"""


@dataclass(frozen=True, slots=True)
class JWTClaims:
    """The claims of a verified token.

    `claims` holds every claim as it arrived. The named fields are the
    registered claims lifted out of it, so the common path needs no dict
    lookups. It satisfies `Principal`, and answers what Starlette reads off
    `request.user`, so it can stand for the caller in a request scope.
    """

    claims: Annotated[
        Mapping[str, Any],
        Doc(
            "Every claim the token carries, read-only all the way down: an"
            " object is a read-only mapping and an array a tuple. A verified"
            " claim set is shared by every request presenting that token"
            " while it is cached, so writing into it would change what a"
            " later request is authorized as."
        ),
    ]
    subject: Annotated[str | None, Doc("The `sub` claim.")]
    issuer: Annotated[str | None, Doc("The `iss` claim.")]
    audience: Annotated[str | tuple[str, ...] | None, Doc("The `aud` claim.")]
    expires_at: Annotated[
        int | None,
        Doc("The `exp` claim, in whole seconds, a fraction rounded down."),
    ]
    issued_at: Annotated[
        int | None,
        Doc("The `iat` claim, in whole seconds, a fraction rounded down."),
    ]
    token_id: Annotated[str | None, Doc("The `jti` claim.")]
    scopes: Annotated[
        frozenset[str],
        Doc("What the token grants, read from the policy's `scope_claims`."),
    ] = frozenset()

    @property
    def is_authenticated(self) -> bool:
        """Always true: a verified token authenticates its caller."""
        return True

    @property
    def identity(self) -> str:
        """The subject, or an empty string for a token that names none."""
        return self.subject or ""

    @property
    def display_name(self) -> str:
        """The subject, which is what a token names its caller by."""
        return self.subject or ""


def _usable_for_signatures(
    jwk: Annotated[object, Doc("One entry from a JWKS document's `keys`.")],
) -> bool:
    """Whether a JWK is published for verifying signatures.

    A key says so with `use`, with `key_ops`, or by saying nothing at all,
    which RFC 7517 leaves open and every provider uses for a signing key.
    A key that names another purpose is not one a signature is checked with.

    A symmetric key is refused whatever it says about itself, because a JWKS
    is a public document and a shared secret in one is not a secret.

    An entry that is not a JSON object, or names its `kty` with anything but
    a string, is not a key. The document comes from outside this process, so
    its shape is checked before anything is read from it.
    """
    if not isinstance(jwk, dict):
        return False
    key_type = jwk.get("kty")
    if not isinstance(key_type, str) or key_type not in _ASYMMETRIC_KEY_TYPES:
        return False
    use = jwk.get("use")
    if use is not None:
        return bool(use == "sig")
    operations = jwk.get("key_ops")
    if operations is None:
        return True
    # A provider serving this as a string rather than the array RFC 7517
    # asks for would otherwise match on a substring.
    return isinstance(operations, list) and "verify" in operations


def _claims_of(raw: dict[str, Any], scope_claims: tuple[str, ...]) -> JWTClaims:
    """Wrap a verified claim set, lifting the registered claims out of it."""
    get = raw.get
    return JWTClaims(
        claims=_frozen(raw),
        subject=get("sub"),
        issuer=get("iss"),
        audience=_frozen(get("aud")),
        expires_at=_whole_seconds(get("exp")),
        issued_at=_whole_seconds(get("iat")),
        token_id=get("jti"),
        scopes=_scopes_of(raw, scope_claims),
    )


def _whole_seconds(value: float | None) -> int | None:
    """Return a verified NumericDate in whole seconds, a fraction rounded down.

    RFC 7519 lets a NumericDate carry a fraction, so a token may say
    `"exp": 1726400000.5`, which reads as `1726400000`.
    """
    return floor(value) if isinstance(value, float) else value


_STRING_CLAIMS: Final = ("jti",)
"""Registered claims RFC 7519 makes strings, which the core leaves unchecked.

`sub` is not one of them: it is always required, and the core refuses one
that is not a string as a missing claim.
"""


def _check_registered(raw: dict[str, Any], leeway: int) -> None:
    """Refuse a registered claim of the wrong type, or an `iat` still to come.

    RFC 7519 makes `jti` a string and `iat` a number of seconds. A token
    breaking that is refused the way the core refuses an `nbf` that is not
    a number. An `iat` past now and the leeway is refused as not yet valid,
    as an `nbf` there is.

    Raises:
        TokenRejectedError: With `malformed` for a `jti` that is not a
            string, `invalid` for an `iat` that is not a number, and
            `not-yet-valid` for an `iat` in the future.
    """
    for name in _STRING_CLAIMS:
        value = raw.get(name)
        if value is not None and not isinstance(value, str):
            raise TokenRejectedError(
                TokenRejectedReason.MALFORMED, subject=_subject_of(raw)
            )
    issued = raw.get("iat")
    if issued is None:
        return
    if isinstance(issued, bool) or not isinstance(issued, int | float):
        raise TokenRejectedError(
            TokenRejectedReason.INVALID, subject=_subject_of(raw)
        )
    if issued > time() + leeway:
        raise TokenRejectedError(
            TokenRejectedReason.NOT_YET_VALID, subject=_subject_of(raw)
        )


def _subject_of(raw: Mapping[str, Any]) -> str | None:
    """Return the `sub` of a verified claim set, or `None` for no usable one."""
    subject = raw.get("sub")
    return subject if isinstance(subject, str) and subject else None


def _frozen(value: Any) -> Any:  # noqa: ANN401
    """Return `value` with every object and array in it made read-only.

    An object becomes a read-only mapping and an array a tuple, all the way
    down. Run once, when a token is first verified, so a cache hit pays
    nothing for it.
    """
    if isinstance(value, dict):
        return MappingProxyType(
            {
                key: _frozen(item) if isinstance(item, (dict, list)) else item
                for key, item in value.items()
            }
        )
    if isinstance(value, list):
        return tuple(_frozen(item) for item in value)
    return value


def _scopes_of(
    raw: Mapping[str, Any], names: tuple[str, ...]
) -> frozenset[str]:
    """Return the scopes the first of `names` the token carries grants.

    A space-separated string or an array of strings. The first claim present
    decides, so a claim of the wrong shape grants nothing rather than passing
    the question on to the next one.
    """
    for name in names:
        value = raw.get(name)
        if value is None:
            continue
        if isinstance(value, str):
            return frozenset(value.split())
        if isinstance(value, list) and all(
            isinstance(item, str) for item in value
        ):
            return frozenset(value)
        return frozenset()
    return frozenset()


@dataclass(frozen=True, slots=True)
class _KeySet:
    """One loaded key set, and the tokens verified against it.

    Held together and replaced whole. A request reads the keys and the cache
    that belongs to them in one attribute read, so a token verified under a
    key the provider has since withdrawn never survives into the next set.

    The cache is a plain `dict` with its insertion order kept in a `deque`
    beside it. A verifier is shared across a thread pool, so nothing walks
    the `dict`: every operation on either is one the interpreter applies
    whole.
    """

    verify: Callable[[str], dict[str, Any]]
    cache: dict[str | bytes, tuple[int, JWTClaims]] = field(
        default_factory=dict
    )
    order: deque[str | bytes] = field(default_factory=deque)


class TokenVerifier(Protocol):
    """What every verifier in grelmicro answers.

    `JWTVerifier` satisfies it whether its keys are held in code or fetched
    from an endpoint, so a dependency written against this takes either, and
    a verifier of your own too.
    """

    def verify(
        self,
        token: Annotated[str, Doc("The encoded JWT, with no scheme prefix.")],
    ) -> JWTClaims:
        """Return the claims of `token`, or raise `TokenRejectedError`."""
        ...  # pragma: no cover

    def verify_header(
        self,
        header: Annotated[
            str | None, Doc("The `Authorization` header value, or `None`.")
        ],
    ) -> JWTClaims:
        """Return the claims of the bearer token in `header`."""
        ...  # pragma: no cover


_LIVE_FIELDS: Final = frozenset(
    {"cache_size", "retry_interval", "timeout", "ttl"}
)
"""Fields a mounted file may change while the service runs.

Each one tunes what a verification costs: how many tokens stay cached, and
how the key set is fetched. None of them decides whose tokens are trusted or
how long a withdrawn token keeps being accepted.
"""


_NO_AUDIENCE: Final = "\x00no-audience"
"""Stands in for the audience while the environment is read.

Code that answers to no audience says so with `None`, which the resolver
would otherwise read as "not given" and fill from a variable. The stand-in
keeps the variable out, and `None` replaces it once resolution is done.
"""

_ONE_OR_MANY: Final = ("audience", "issuer", "scope_claims")
"""Settings a keyword may pass as a single string."""


class JWTVerifier(Reconfigurable[JWTKeysConfig | JWKSConfig | DiscoveryConfig]):
    """Verifies inbound JWTs against a key set and a claim policy.

    Build one with a factory that names where the keys come from:
    `JWTVerifier.discover` for an issuer that publishes its metadata,
    `JWTVerifier.jwks` for a JWKS endpoint, `JWTVerifier.keys` for keys you
    hold, or `JWTVerifier.from_config` for a config assembled elsewhere.
    There is no bare constructor, because no key source is a safe default.

    Keys are parsed once, when they are loaded. Verification runs in the
    compiled core with the GIL released, so a thread pool verifies in
    parallel. Keys a provider publishes are fetched by `refresh`, a
    coroutine, and never on the request path.

    `keys` and `jwks` also read the environment unless `GREL_ENV_LOAD=0`,
    under `GREL_JWTVERIFIER_`, or `GREL_JWTVERIFIER_{NAME}_` for a named
    verifier, and a keyword always wins. The environment may say whose tokens
    to trust, such as the issuer or the audience. It never chooses the key
    source, the algorithm or the key material, and a mounted file changes
    only what a verification costs while the service runs.

    Example:
        ```python
        verifier = JWTVerifier.keys(
            JWTKey.pem(public_pem, algorithm="RS256"),
            audience="grelmicro-api",
            issuer="https://auth.example.com/",
        )
        claims = verifier.verify(token)
        ```
    """

    _IMMUTABLE_RECONFIGURE_FIELDS: ClassVar[frozenset[str]] = (
        frozenset(JWTKeysConfig.model_fields)
        | frozenset(JWKSConfig.model_fields)
        | frozenset(DiscoveryConfig.model_fields)
    ) - _LIVE_FIELDS
    """Every field but the ones that tune what a verification costs.

    Read off the two configs rather than listed, so a field added to either
    one starts out fixed at startup instead of becoming live by omission.
    """

    def __init__(self, *args: object, **kwargs: object) -> None:  # noqa: ARG002
        """Refuse construction: a verifier has no default key source."""
        msg = (
            "JWTVerifier has no default key source, so it cannot be built from"
            " a bare constructor. Use JWTVerifier.discover(issuer,"
            " audience=...), JWTVerifier.jwks(url, audience=...),"
            " JWTVerifier.keys(key, ..., audience=...) or"
            " JWTVerifier.from_config(config)."
        )
        raise TypeError(msg)

    @classmethod
    def keys(  # noqa: PLR0913
        cls,
        *keys: Annotated[
            JWTKey,
            Doc("Keys this verifier accepts, selected by the token's `kid`."),
        ],
        audience: Annotated[
            str | Sequence[str] | Unset | None,
            Doc(
                "Accepted `aud` values. `None` answers to no audience, which"
                " refuses any token that names one, and only code can say it."
                " Left out, it is read from the environment, where it is"
                " required."
            ),
        ] = UNSET,
        issuer: Annotated[
            str | Sequence[str] | None,
            Doc("Accepted `iss` values. Left out, nothing checks the issuer."),
        ] = None,
        leeway: Annotated[
            int | None,
            Doc("Seconds of clock skew allowed on `exp`, `nbf` and `iat`."),
        ] = None,
        token_type: Annotated[
            Literal["at+jwt"] | None,
            Doc("Type every token must declare in its `typ` header."),
        ] = None,
        scope_claims: Annotated[
            str | Sequence[str] | None,
            Doc("Claims the granted scopes are read from, in order."),
        ] = None,
        required: Annotated[
            Sequence[str] | None,
            Doc("Further claims that must be present. `exp` always is."),
        ] = None,
        cache_size: Annotated[
            int | None,
            Doc("Verified tokens held in memory. Zero turns the cache off."),
        ] = None,
        cache_key: Annotated[
            Literal["sha256", "token"] | None,
            Doc("What the cache keys on: a digest, or the encoded token."),
        ] = None,
        cache_ttl: Annotated[
            int | timedelta | None,
            Doc(
                "How long a verified token stays cached, in whole seconds or"
                " as a `timedelta`. A float is refused. Zero turns the cache"
                " off."
            ),
        ] = None,
        name: Annotated[
            str,
            Doc(
                "Instance name, which is the environment namespace:"
                " `GREL_JWTVERIFIER_{NAME}_`. The default instance reads"
                " `GREL_JWTVERIFIER_`."
            ),
        ] = "default",
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read environment variables. `None` follows the"
                " process-wide `GREL_ENV_LOAD` flag."
            ),
        ] = None,
    ) -> Self:
        """Build a verifier from keys you hold, such as a PEM or a secret.

        A setting left out is read from the environment, then takes the
        default `JWTKeysConfig` gives it. Key material only ever comes from
        code.

        Raises:
            SettingsValidationError: If a key or a setting is refused.
        """
        config, env_prefix = cls._resolve(
            JWTKeysConfig,
            name,
            audience=audience,
            env_load=env_load,
            keys=list(keys),
            issuer=issuer,
            leeway=leeway,
            token_type=token_type,
            scope_claims=scope_claims,
            required=required,
            cache_size=cache_size,
            cache_key=cache_key,
            cache_ttl=cache_ttl,
        )
        instance = cls.from_config(config, name=name)
        instance._track_reconfigure(env_prefix)  # noqa: SLF001
        return instance

    @classmethod
    def jwks(  # noqa: PLR0913
        cls,
        url: Annotated[
            str | None,
            Doc(
                "The JWKS endpoint. Must be `https`. Left out, it is read from"
                " the environment."
            ),
        ] = None,
        *,
        audience: Annotated[
            str | Sequence[str] | Unset | None,
            Doc(
                "Accepted `aud` values. `None` answers to no audience, which"
                " refuses any token that names one, and only code can say it."
                " Left out, it is read from the environment, where it is"
                " required."
            ),
        ] = UNSET,
        issuer: Annotated[
            str | Sequence[str] | None,
            Doc("Accepted `iss` values. Left out, nothing checks the issuer."),
        ] = None,
        algorithm: Annotated[
            _AsymmetricAlgorithm | None,
            Doc(
                "Algorithm to pin for keys that publish none, as Entra ID"
                " does. Only code chooses it."
            ),
        ] = None,
        ttl: Annotated[
            int | timedelta | None,
            Doc(
                "How long a fetched document is treated as current, in whole"
                " seconds or as a `timedelta`. A float is refused."
            ),
        ] = None,
        retry_interval: Annotated[
            float | None,
            Doc("Least time between two fetches."),
        ] = None,
        timeout: Annotated[
            float | None,
            Doc("Seconds to wait for the endpoint before giving up."),
        ] = None,
        max_bytes: Annotated[
            int | None,
            Doc("Largest document accepted."),
        ] = None,
        max_keys: Annotated[
            int | None,
            Doc("Most keys accepted from one document."),
        ] = None,
        leeway: Annotated[
            int | None,
            Doc("Seconds of clock skew allowed on `exp`, `nbf` and `iat`."),
        ] = None,
        token_type: Annotated[
            Literal["at+jwt"] | None,
            Doc("Type every token must declare in its `typ` header."),
        ] = None,
        scope_claims: Annotated[
            str | Sequence[str] | None,
            Doc("Claims the granted scopes are read from, in order."),
        ] = None,
        required: Annotated[
            Sequence[str] | None,
            Doc("Further claims that must be present. `exp` always is."),
        ] = None,
        cache_size: Annotated[
            int | None,
            Doc("Verified tokens held in memory. Zero turns the cache off."),
        ] = None,
        cache_key: Annotated[
            Literal["sha256", "token"] | None,
            Doc("What the cache keys on: a digest, or the encoded token."),
        ] = None,
        cache_ttl: Annotated[
            int | timedelta | None,
            Doc(
                "How long a verified token stays cached, in whole seconds or"
                " as a `timedelta`. A float is refused. Zero turns the cache"
                " off."
            ),
        ] = None,
        fetch: Annotated[
            Fetcher | None,
            Doc("Fetcher to use. Defaults to one built on `httpx`."),
        ] = None,
        name: Annotated[
            str,
            Doc(
                "Instance name, which is the environment namespace:"
                " `GREL_JWTVERIFIER_{NAME}_`. The default instance reads"
                " `GREL_JWTVERIFIER_`."
            ),
        ] = "default",
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read environment variables. `None` follows the"
                " process-wide `GREL_ENV_LOAD` flag."
            ),
        ] = None,
    ) -> Self:
        """Build a verifier from keys a provider publishes at a JWKS endpoint.

        Nothing is fetched here. Open the verifier with `async with`, or
        await `refresh`, before the first request. A setting left out is read
        from the environment, then takes the default `JWKSConfig` gives it.

        Raises:
            SettingsValidationError: If a setting is refused, or a variable
                names the algorithm.
        """
        config, env_prefix = cls._resolve(
            JWKSConfig,
            name,
            audience=audience,
            env_load=env_load,
            url=url,
            issuer=issuer,
            algorithm=algorithm,
            ttl=ttl,
            retry_interval=retry_interval,
            timeout=timeout,
            max_bytes=max_bytes,
            max_keys=max_keys,
            leeway=leeway,
            token_type=token_type,
            scope_claims=scope_claims,
            required=required,
            cache_size=cache_size,
            cache_key=cache_key,
            cache_ttl=cache_ttl,
        )
        instance = cls.from_config(config, fetch=fetch, name=name)
        instance._track_reconfigure(env_prefix)  # noqa: SLF001
        return instance

    @classmethod
    def discover(  # noqa: PLR0913
        cls,
        issuer: Annotated[
            str | None,
            Doc(
                "The issuer, exactly as its tokens carry it in `iss`. Must be"
                " `https`. Left out, it is read from the environment."
            ),
        ] = None,
        *,
        audience: Annotated[
            str | Sequence[str] | Unset | None,
            Doc(
                "Accepted `aud` values. `None` answers to no audience, which"
                " refuses any token that names one, and only code can say it."
                " Left out, it is read from the environment, where it is"
                " required."
            ),
        ] = UNSET,
        algorithm: Annotated[
            _AsymmetricAlgorithm | None,
            Doc(
                "Algorithm to pin for keys that publish none, as Entra ID"
                " does. Only code chooses it."
            ),
        ] = None,
        ttl: Annotated[
            int | timedelta | None,
            Doc(
                "How long the metadata and the key set are treated as"
                " current, in whole seconds or as a `timedelta`. A float is"
                " refused."
            ),
        ] = None,
        retry_interval: Annotated[
            float | None,
            Doc("Least time between two fetches."),
        ] = None,
        timeout: Annotated[
            float | None,
            Doc("Seconds to wait for the provider before giving up."),
        ] = None,
        max_bytes: Annotated[
            int | None,
            Doc("Largest document accepted."),
        ] = None,
        max_keys: Annotated[
            int | None,
            Doc("Most keys accepted from one document."),
        ] = None,
        leeway: Annotated[
            int | None,
            Doc("Seconds of clock skew allowed on `exp`, `nbf` and `iat`."),
        ] = None,
        token_type: Annotated[
            Literal["at+jwt"] | None,
            Doc("Type every token must declare in its `typ` header."),
        ] = None,
        scope_claims: Annotated[
            str | Sequence[str] | None,
            Doc("Claims the granted scopes are read from, in order."),
        ] = None,
        required: Annotated[
            Sequence[str] | None,
            Doc("Further claims that must be present. `exp` always is."),
        ] = None,
        cache_size: Annotated[
            int | None,
            Doc("Verified tokens held in memory. Zero turns the cache off."),
        ] = None,
        cache_key: Annotated[
            Literal["sha256", "token"] | None,
            Doc("What the cache keys on: a digest, or the encoded token."),
        ] = None,
        cache_ttl: Annotated[
            int | timedelta | None,
            Doc(
                "How long a verified token stays cached, in whole seconds or"
                " as a `timedelta`. A float is refused. Zero turns the cache"
                " off."
            ),
        ] = None,
        fetch: Annotated[
            Fetcher | None,
            Doc("Fetcher to use. Defaults to one built on `httpx`."),
        ] = None,
        name: Annotated[
            str,
            Doc(
                "Instance name, which is the environment namespace:"
                " `GREL_JWTVERIFIER_{NAME}_`. The default instance reads"
                " `GREL_JWTVERIFIER_`."
            ),
        ] = "default",
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read environment variables. `None` follows the"
                " process-wide `GREL_ENV_LOAD` flag."
            ),
        ] = None,
    ) -> Self:
        """Build a verifier from an issuer, finding its keys in its metadata.

        Nothing is fetched here. Open the verifier with `async with`, or
        await `refresh`, before the first request. The issuer's RFC 8414
        authorization server metadata is read first, then its OpenID Connect
        discovery document. The one that answers must name this issuer
        exactly and an `https` JWKS endpoint, and every token must carry the
        issuer in `iss`.

        Example:
            ```python
            verifier = JWTVerifier.discover(
                "https://auth.example.com/", audience="orders-api"
            )

            async with verifier:
                claims = verifier.verify_header(authorization)
            ```

        Raises:
            SettingsValidationError: If a setting is refused, or a variable
                names the algorithm.
        """
        config, env_prefix = cls._resolve(
            DiscoveryConfig,
            name,
            audience=audience,
            env_load=env_load,
            issuer=issuer,
            algorithm=algorithm,
            ttl=ttl,
            retry_interval=retry_interval,
            timeout=timeout,
            max_bytes=max_bytes,
            max_keys=max_keys,
            leeway=leeway,
            token_type=token_type,
            scope_claims=scope_claims,
            required=required,
            cache_size=cache_size,
            cache_key=cache_key,
            cache_ttl=cache_ttl,
        )
        instance = cls.from_config(config, fetch=fetch, name=name)
        instance._track_reconfigure(env_prefix)  # noqa: SLF001
        return instance

    @staticmethod
    def _resolve[C: (JWTKeysConfig, JWKSConfig, DiscoveryConfig)](
        config_cls: type[C],
        name: str,
        *,
        audience: str | Sequence[str] | Unset | None,
        env_load: bool | None,
        **settings: object,
    ) -> tuple[C, str]:
        """Resolve a config from keywords and this verifier's own variables.

        Only the instance prefix is read, never the kind-wide one, so a
        variable meant for one verifier never retunes another.

        A single string passed in code is one value, never split on commas.
        `audience=None` is applied once the variables are read, so no
        variable can turn the audience check off. A variable naming the
        algorithm is refused rather than applied.

        Raises:
            SettingsValidationError: If a value is refused, or a variable
                names a setting only code chooses.
        """
        env_prefix, _ = env_prefixes("JWTVERIFIER", name)
        kwargs: dict[str, object] = dict(settings)
        if audience is None:
            kwargs["audience"] = [_NO_AUDIENCE]
        elif not isinstance(audience, Unset):
            kwargs["audience"] = audience
        for field_name in _ONE_OR_MANY:
            value = kwargs.get(field_name)
            if isinstance(value, str):
                kwargs[field_name] = [value]
        config = resolve_config(
            config_cls,
            explicit=None,
            kwargs=kwargs,
            env_prefix=env_prefix,
            env_load=env_load,
        )
        if (
            isinstance(config, _KeyPublishing)
            and settings.get("algorithm") is None
            and config.algorithm is not None
        ):
            msg = (
                f"{env_prefix}ALGORITHM names a signature algorithm, which only"
                " code chooses. Pass algorithm= instead."
            )
            raise SettingsValidationError(msg)
        if audience is None:
            config = config.model_copy(update={"audience": None})
        return config, env_prefix

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            JWTKeysConfig | JWKSConfig | DiscoveryConfig,
            Doc(
                "The keys, or where they are published, and the claim policy"
                " to enforce, taken as they are."
            ),
        ],
        *,
        fetch: Annotated[
            Fetcher | None,
            Doc(
                "Fetcher for a `JWKSConfig` or a `DiscoveryConfig`. Defaults"
                " to one built on `httpx`, and is refused for keys held in"
                " code."
            ),
        ] = None,
        name: Annotated[str, Doc("Instance name.")] = "default",
    ) -> Self:
        """Build a verifier from a configuration that is already whole.

        The one declarative door. What you pass is what runs: no environment
        variable is read, and the verifier is not registered for live reload.

        Raises:
            SettingsValidationError: If the core cannot read a key.
            TypeError: If `fetch` is given for keys held in code.
        """
        instance = cls.__new__(cls)
        instance._setup(config, fetch=fetch, name=name)  # noqa: SLF001
        return instance

    def _setup(
        self,
        config: JWTKeysConfig | JWKSConfig | DiscoveryConfig,
        *,
        fetch: Fetcher | None,
        name: str,
    ) -> None:
        """Hold the policy, and load the keys when they are held in code."""
        if fetch is not None and isinstance(config, JWTKeysConfig):
            msg = (
                "fetch= applies to keys published at an endpoint. These keys"
                " are held in code, so there is nothing to fetch."
            )
            raise TypeError(msg)
        self._name = name
        self._config = config
        self._reconfigure_lock = asyncio.Lock()
        compiled = _core()
        self._compiled = compiled
        self._error = compiled.CoreVerificationError
        self._digest = (
            compiled.sha256_digest if config.cache_key == "sha256" else None
        )
        self._cache_size = config.cache_size
        self._cache_ttl = nanoseconds(config.cache_ttl)
        self._leeway = config.leeway
        self._scope_claims = tuple(config.scope_claims)
        self._fetch: Fetcher = fetch or fetch_with_httpx
        self._document: bytes | None = None
        self._loaded_at: int | None = None
        self._attempted_at: float | None = None
        self._wants_keys = False
        self._inflight: asyncio.Task[bool] | None = None
        self._task: asyncio.Task[None] | None = None
        self._metadata_url: str | None = None
        # When the metadata was read, in monotonic nanoseconds, and the JWKS
        # URL it named.
        self._discovered: tuple[int, str] | None = None
        if isinstance(config, JWTKeysConfig):
            self._source: JWKSConfig | DiscoveryConfig | None = None
            self._ttl = 0
            self._keys: _KeySet | None = self._key_set(config)
            return
        self._source = config
        self._ttl = nanoseconds(config.ttl)
        self._keys = None

    def _key_set(self, config: JWTKeysConfig) -> _KeySet:
        """Parse every key in `config` into a key set with an empty cache."""
        try:
            verify = self._compiled.Verifier(
                [
                    (
                        key.kid,
                        key.algorithm,
                        key.key.get_secret_value(),
                        # The core reads a secret and a PEM through the same
                        # door, telling them apart by the algorithm.
                        "jwk" if key.format == "jwk" else "pem",
                    )
                    for key in config.keys
                ],
                audience=config.audience or None,
                issuer=config.issuer or None,
                leeway=config.leeway,
                required=config.enforced_claims(),
                token_type=config.token_type,
            ).verify
        except ValueError as error:
            # The core names the failure without quoting the key, which is
            # what makes this safe to render and to log.
            detail = f"keys: {error}"
            raise SettingsValidationError(detail) from None
        return _KeySet(verify)

    def _readable_key_set(self, config: JWTKeysConfig) -> _KeySet:
        """Build a key set from the published keys the core reads.

        A provider is free to publish a key the core does not read. Skipping
        it keeps the keys that do work, where failing the document would take
        authentication down over a key nothing was going to be verified with.
        Each key is tried on its own only once the whole set was refused, so a
        healthy document has its keys parsed once.

        Raises:
            SigningKeysUnavailableError: If the core reads none of the keys.
        """
        readable = []
        for key in config.keys:
            try:
                self._key_set(config.model_copy(update={"keys": [key]}))
            except SettingsValidationError:
                continue
            readable.append(key)
        if not readable:
            msg = (
                "jwks document holds no usable key: the core reads none of them"
            )
            raise SigningKeysUnavailableError(msg)
        return self._key_set(config.model_copy(update={"keys": readable}))

    @property
    def name(self) -> str:
        """The instance name."""
        return self._name

    @property
    def ready(self) -> bool:
        """Whether a key set is loaded. Always true for keys held in code."""
        return self._keys is not None

    @property
    def metadata_url(self) -> str | None:
        """The issuer metadata document discovery last read keys through.

        `None` for a verifier that does not discover, and until its first
        discovery succeeds.
        """
        return self._metadata_url

    @property
    def stale(self) -> bool:
        """Whether the next `refresh` would fetch.

        Never true for keys held in code. For keys a provider publishes, true
        before the first load, once `ttl` has passed, and once a token named
        a key the current set does not hold.
        """
        source = self._source
        if source is None:
            return False
        if self._keys is None or self._wants_keys:
            return True
        return (
            self._loaded_at is None
            or monotonic_ns() - self._loaded_at >= self._ttl
        )

    async def refresh(
        self,
        *,
        force: Annotated[
            bool, Doc("Fetch even when the current keys are still fresh.")
        ] = False,
    ) -> bool:
        """Fetch the published key set, and return whether the keys changed.

        Does nothing for keys held in code. For keys a provider publishes, it
        does nothing while they are fresh and never fetches more often than
        `retry_interval`. A failure raises and leaves the loaded keys in
        place.

        One fetch runs at a time. A caller arriving while one runs waits for
        it and gets its answer, so a burst of tokens naming a new key costs
        the provider one request. That makes it safe to await from a request
        that was refused with `unknown-key`, and to verify again when it
        returns `True`:

        ```python
        try:
            claims = verifier.verify(token)
        except TokenRejectedError as error:
            if error.reason is not TokenRejectedReason.UNKNOWN_KEY or not await verifier.refresh():
                raise
            claims = verifier.verify(token)
        ```

        Raises:
            SigningKeysUnavailableError: If the document cannot be fetched,
                or holds no usable key.
        """
        source = self._source
        if source is None:
            return False
        inflight = self._inflight
        if inflight is not None:
            return await asyncio.shield(inflight)
        if not force and not self.stale:
            return False
        now = monotonic()
        if (
            not force
            and self._attempted_at is not None
            and now - self._attempted_at < source.retry_interval
        ):
            return False
        self._attempted_at = now
        task = asyncio.create_task(self._load(source))
        self._inflight = task
        task.add_done_callback(self._settled)
        # Shielded, so a request that gives up waiting does not cancel the
        # fetch every other caller is waiting on.
        return await asyncio.shield(task)

    def _settled(self, task: asyncio.Task[bool]) -> None:
        """Let the next refresh fetch again, once this one has finished.

        The outcome is read here, so a fetch that failed after every caller
        stopped waiting is not reported as an exception nobody retrieved.
        """
        self._inflight = None
        if not task.cancelled():
            task.exception()

    async def _load(self, source: JWKSConfig | DiscoveryConfig) -> bool:
        """Fetch the key set, and swap the keys in when it changed."""
        url = (
            source.url
            if isinstance(source, JWKSConfig)
            else await self._discover(source)
        )
        document = await self._fetched(url, source)
        if document == self._document:
            # Same bytes, so the keys already loaded are the current ones.
            self._loaded_at = monotonic_ns()
            self._wants_keys = False
            return False

        config = _document_config(source, document)
        try:
            keys = self._key_set(config)
        except SettingsValidationError:
            # A document can parse and still hold a key the core refuses.
            keys = self._readable_key_set(config)

        # One assignment, so a thread reading it gets the old keys with their
        # cache or the new keys with an empty one, and never a mix.
        self._keys = keys
        self._document = document
        # Marked current only now. Doing it when the fetch returned would
        # call a document that failed to build a successful refresh, so a
        # provider serving a broken key set would stop the next attempt for a
        # whole `ttl` and clear the rotation signal that asked for it.
        self._loaded_at = monotonic_ns()
        self._wants_keys = False
        return True

    async def _discover(self, source: DiscoveryConfig) -> str:
        """Return the JWKS endpoint the issuer's metadata names.

        The metadata is read once per `ttl`, so a refresh a new `kid` asked
        for fetches the key set alone. The document that answered last is
        tried first, so a provider publishing only one of the two costs one
        request once it has been found.

        Raises:
            SigningKeysUnavailableError: If no metadata document can be
                fetched, or the one that answers names another issuer or no
                `https` key set.
        """
        discovered = self._discovered
        ttl = self._ttl
        if discovered is not None and monotonic_ns() - discovered[0] < ttl:
            return discovered[1]
        issuer = source.issuer[0]
        failures: list[str] = []
        for url in _metadata_urls(issuer, first=self._metadata_url):
            try:
                document = await self._fetched(url, source)
            except SigningKeysUnavailableError as error:
                failures.append(f"{url}: {error}")
                continue
            try:
                jwks_uri = _jwks_uri_of(document, issuer)
            except _UnusableMetadataError as error:
                # Nothing a document that fails here names is ever used, so
                # passing it over for the next one gives nothing away.
                failures.append(f"{url}: {error}")
                continue
            self._metadata_url = url
            self._discovered = (monotonic_ns(), jwks_uri)
            return jwks_uri
        if discovered is not None:
            # The metadata only says where the keys are, so its endpoint being
            # down says nothing about the key set. The last one it named is
            # fetched, rather than holding a rotation up until the metadata is
            # back. The metadata is tried again once `retry_interval` has
            # passed, so an unreachable host does not slow every refresh.
            logger.warning(
                "issuer metadata could not be read, refreshing the key set"
                " it last named: %s",
                ", ".join(failures),
            )
            # Stamped as if read `ttl - retry_interval` ago, so the metadata
            # is tried again once `retry_interval` has passed, under whatever
            # `ttl` is in effect by then.
            self._discovered = (
                monotonic_ns()
                - ttl
                + nanoseconds_from_seconds(source.retry_interval),
                discovered[1],
            )
            return discovered[1]
        msg = f"no issuer metadata could be read: {', '.join(failures)}"
        raise SigningKeysUnavailableError(msg)

    async def _fetched(self, url: str, source: _KeyPublishing) -> bytes:
        """Fetch `url` within the limits `source` sets.

        Raises:
            SigningKeysUnavailableError: Whatever the fetcher failed with.
        """
        try:
            return await self._fetch(
                url, timeout=source.timeout, max_bytes=source.max_bytes
            )
        except SigningKeysUnavailableError, DependencyNotFoundError:
            # A missing dependency is a broken install, not an outage, so it
            # stops the app at startup instead of being retried forever.
            raise
        except Exception as error:
            # A fetcher of the caller's own can fail in its own way. Left
            # unwrapped, that error would stop the app at startup and end the
            # background refresh for good, which only this one is handled for.
            msg = f"{url} could not be fetched: {type(error).__name__}"
            raise SigningKeysUnavailableError(msg) from error

    async def __aenter__(self) -> Self:
        """Load the published keys, then keep them fresh until exit.

        Keys held in code need nothing. A provider that cannot be reached
        does not stop the app: the verifier opens without keys, every
        verification raises `SigningKeysUnavailableError`, and the background
        refresh keeps trying every `retry_interval`.
        """
        source = self._source
        if source is None or self._task is not None:
            return self
        try:
            await self.refresh()
        except SigningKeysUnavailableError as error:
            logger.warning(
                "signing keys could not be loaded, retrying every %ss: %s",
                source.retry_interval,
                error,
            )
        except BaseException:
            # Opening was cancelled or failed, so nothing is left running.
            await self._stop()
            raise
        self._task = asyncio.create_task(self._keep_fresh(source))
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop refreshing, and abandon a fetch still running."""
        await self._stop()

    async def _stop(self) -> None:
        """Cancel the refresh loop and any fetch, then wait for them to end.

        Both are cancelled and forgotten before the wait, so a close that is
        itself cancelled still leaves nothing running and the verifier ready
        to open again.
        """
        tasks = {
            task for task in (self._task, self._inflight) if task is not None
        }
        self._task = None
        self._inflight = None
        for task in tasks:
            task.cancel()
        if tasks:
            # Waits for them to unwind without taking on their outcome, so a
            # failed fetch never fails the close, while a cancellation aimed
            # at the task closing the verifier still reaches it.
            await asyncio.wait(tasks)

    async def _keep_fresh(self, source: JWKSConfig | DiscoveryConfig) -> None:
        """Refresh once per `retry_interval` until cancelled.

        `refresh` fetches only when the keys are stale, so a pass while they
        are fresh costs nothing. Each pass waits out the interval the last
        fetch attempt began, whoever made it, so a refresh a request made
        never pushes the next pass a whole interval back, and a key the
        provider rotated in reaches the verifier within one interval of a
        token naming it. The interval is read again on every pass, so a
        reload paces the next one.
        """
        while True:
            source = self._source or source
            await sleep(self._until_next_pass(source))
            try:
                await self.refresh()
            except SigningKeysUnavailableError as error:
                logger.warning(
                    "signing keys could not be refreshed, keeping the loaded"
                    " keys: %s",
                    error,
                )
            except Exception:
                # Logged, never raised: an error nobody foresaw must not end
                # the refresh for good and leave the keys to go stale.
                logger.exception(
                    "signing keys could not be refreshed, keeping the loaded"
                    " keys"
                )

    def _until_next_pass(self, source: JWKSConfig | DiscoveryConfig) -> float:
        """Return the seconds the background refresh waits before its next pass.

        One interval, or the part of it left when the last fetch attempt was
        more recent than that. `refresh` refuses to fetch again inside the
        interval an attempt began, so waking at its end is the soonest the
        pass can fetch.
        """
        interval = source.retry_interval
        attempted = self._attempted_at
        if attempted is None:
            return interval
        remaining = attempted + interval - monotonic()
        return remaining if remaining > 0 else interval

    async def _apply_reconfigure(
        self, new_config: JWTKeysConfig | JWKSConfig | DiscoveryConfig
    ) -> None:
        """Take a new cache size and refresh pacing.

        Nothing else changes while the service runs. A new audience, issuer
        or key is refused, so the config a verifier reports is always the
        one it enforces.

        Raises:
            ValueError: If `new_config` changes a setting that only applies
                at startup.
        """
        current = self._config
        changed = sorted(
            name
            for name in type(current).model_fields
            if name in self._IMMUTABLE_RECONFIGURE_FIELDS
            and getattr(new_config, name) != getattr(current, name)
        )
        if changed:
            msg = f"only applies at startup: {', '.join(changed)}"
            raise ValueError(msg)
        shrunk = new_config.cache_size < self._cache_size
        self._cache_size = new_config.cache_size
        keys = self._keys
        if shrunk and keys is not None:
            # A smaller cache takes effect now rather than at the next store,
            # so turning it off stops answering from memory at once. The size
            # is set first, so a store running alongside already sees it. The
            # cache and its order are replaced in one assignment, so a store
            # running alongside writes to both of the old pair or both of the
            # new one.
            self._keys = replace(keys, cache={}, order=deque())
        if not isinstance(new_config, JWTKeysConfig):
            self._source = new_config
            self._ttl = nanoseconds(new_config.ttl)

    def verify(
        self,
        token: Annotated[str, Doc("The encoded JWT, with no scheme prefix.")],
    ) -> JWTClaims:
        """Return the claims of `token`, or raise `TokenRejectedError`.

        A token verified earlier in this process is answered from the cache
        until `cache_ttl` or its own `exp` passes, whichever comes first, so a
        cache hit is never staler than a full verification.

        Raises:
            TokenRejectedError: If the token does not verify.
            SigningKeysUnavailableError: If no key set has loaded yet.
        """
        keys = self._keys
        if keys is None:
            raise SigningKeysUnavailableError(_NOT_LOADED)
        key = self._key(token)
        cache = keys.cache
        cached = cache.get(key)
        if cached is not None:
            if cached[0] > time_ns():
                return cached[1]
            cache.pop(key, None)
        try:
            raw = keys.verify(token)
        except self._error as error:
            reason = error.args[0]
            if reason == TokenRejectedReason.UNKNOWN_KEY:
                # The provider has probably rotated. Mark the set stale so the
                # next refresh fetches, rather than fetching here, which would
                # put the provider on the request path.
                self._wants_keys = True
            raise TokenRejectedError(reason, subject=error.args[2]) from None
        _check_registered(raw, self._leeway)
        claims = _claims_of(raw, self._scope_claims)
        self._store(keys, key, claims)
        return claims

    def _key(self, token: str) -> str | bytes:
        """Return the cache key for `token`."""
        digest = self._digest
        return token if digest is None else digest(token)

    def verify_header(
        self,
        header: Annotated[
            str | None, Doc("The `Authorization` header value, or `None`.")
        ],
    ) -> JWTClaims:
        """Return the claims of the bearer token in `header`.

        The scheme is matched without regard to case, and the token read
        behind one or more spaces, as RFC 7235 asks.

        Raises:
            TokenRejectedError: With `scheme` when `header` carries no bearer
                token, or with the reason the token itself failed.
        """
        token = (header or "")[_BEARER_LENGTH:].lstrip(" ")
        if (
            not header
            or header[:_BEARER_LENGTH].lower() != _BEARER_LOWER
            or not token
        ):
            raise TokenRejectedError(TokenRejectedReason.SCHEME)
        return self.verify(token)

    def _store(
        self, keys: _KeySet, key: str | bytes, claims: JWTClaims
    ) -> None:
        """Cache `claims` until its deadline, making room when the cache is full.

        A token with no `exp` is never cached: nothing would bound how long
        the entry stays valid.

        Deadlines are written in insertion order, so the oldest key in the
        queue is the one most likely past its deadline. Making room takes
        from that end. The work lands here, never on a hit.
        """
        if not self._cache_size or claims.expires_at is None:
            return
        now = time_ns()
        deadline = min(
            (claims.expires_at + self._leeway) * NANOSECONDS_PER_SECOND,
            now + self._cache_ttl,
        )
        if deadline <= now:
            return
        cache = keys.cache
        order = keys.order
        size = self._cache_size
        while order:
            try:
                oldest = order.popleft()
            except IndexError:
                break
            entry = cache.get(oldest)
            if entry is not None and entry[0] > now and len(cache) < size:
                # Still live, and there is room. Put it back and stop.
                order.appendleft(oldest)
                break
            cache.pop(oldest, None)
        cache[key] = (deadline, claims)
        order.append(key)


def _document_config(
    source: JWKSConfig | DiscoveryConfig, document: bytes
) -> JWTKeysConfig:
    """Turn a fetched JWKS document into keys, refusing what it should."""
    try:
        parsed = json.loads(document)
    except ValueError, RecursionError:
        msg = "jwks document is not valid JSON"
        raise SigningKeysUnavailableError(msg) from None
    if not isinstance(parsed, dict):
        shape = "jwks document is not a JSON object"
        raise SigningKeysUnavailableError(shape)
    keys = parsed.get("keys")
    if not isinstance(keys, list) or not keys:
        msg = "jwks document carries no keys"
        raise SigningKeysUnavailableError(msg)
    if len(keys) > source.max_keys:
        msg = f"jwks document carries more than {source.max_keys} keys"
        raise SigningKeysUnavailableError(msg)
    policy = source.model_dump(exclude=set(_PUBLISHING_FIELDS))
    try:
        return JWTKeysConfig.from_jwks(
            parsed, algorithm=source.algorithm, **policy
        )
    except (SettingsValidationError, ValueError) as error:
        msg = f"jwks document holds no usable key: {error}"
        raise SigningKeysUnavailableError(msg) from None


def _metadata_urls(issuer: str, *, first: str | None) -> list[str]:
    """Return where `issuer` may publish its metadata, `first` leading.

    RFC 8414 authorization server metadata comes first, with the well-known
    segment inserted between the host and the issuer's path. OpenID Connect
    discovery follows, with the segment appended to the issuer.
    """
    parts = urlsplit(issuer)
    origin = f"https://{parts.netloc}"
    path = parts.path.rstrip("/")
    urls = [
        f"{origin}/.well-known/oauth-authorization-server{path}",
        f"{origin}{path}/.well-known/openid-configuration",
    ]
    # Stable, so the order above holds for every URL but `first`.
    urls.sort(key=lambda url: url != first)
    return urls


class _UnusableMetadataError(Exception):
    """A document this issuer's key set cannot be read from.

    Raised and caught inside discovery, so the next document is tried. It
    never reaches a caller.
    """


def _jwks_uri_of(document: bytes, issuer: str) -> str:
    """Return the JWKS endpoint an issuer's metadata names.

    The document must name `issuer` exactly, as RFC 8414 and OpenID Connect
    Discovery both require, and an `https` key set. A document answering for
    another issuer is never used, so a misrouted or hostile endpoint never
    chooses the keys.

    Raises:
        _UnusableMetadataError: If the document is not a JSON object naming
            this issuer and an `https` `jwks_uri`.
    """
    try:
        parsed = json.loads(document)
    except ValueError, RecursionError:
        not_json = "not valid JSON"
        raise _UnusableMetadataError(not_json) from None
    if not isinstance(parsed, dict):
        shape = "not a JSON object"
        raise _UnusableMetadataError(shape)
    named = parsed.get("issuer")
    if named is None:
        unnamed = "names no issuer"
        raise _UnusableMetadataError(unnamed)
    if named != issuer:
        other = f"answers for another issuer than {issuer}"
        raise _UnusableMetadataError(other)
    jwks_uri = parsed.get("jwks_uri")
    if jwks_uri is None:
        keyless = "names no jwks_uri"
        raise _UnusableMetadataError(keyless)
    if not isinstance(jwks_uri, str) or not jwks_uri.startswith("https://"):
        insecure = "names a jwks_uri that is not https"
        raise _UnusableMetadataError(insecure)
    return jwks_uri


def unverified_header(
    token: Annotated[str, Doc("The encoded JWT.")],
) -> dict[str, Any]:
    """Return the `alg` and `kid` of `token` without checking its signature.

    Nothing it returns is trustworthy. It routes a token to the right
    verifier, it never decides whether a token is valid, and it reads no key.

    Raises:
        TokenRejectedError: If `token` is not a well-formed JWS.
    """
    compiled = _core()
    try:
        header: dict[str, Any] = compiled.unverified_header(token)
    except compiled.CoreVerificationError as error:
        raise TokenRejectedError(error.args[0]) from None
    return header


def _core() -> Any:  # noqa: ANN401
    """Return the compiled verification core, or say how to install it."""
    try:
        # Imported here so the module loads without the core installed, and
        # the failure names the extra instead of breaking the import of
        # anything that reads `grelmicro.security`.
        import grelmicro_core  # noqa: PLC0415
    except ImportError:
        raise DependencyNotFoundError(module="grelmicro-core") from None
    return grelmicro_core
