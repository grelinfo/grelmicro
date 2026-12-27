"""Tests for JWT verification.

Tokens are signed by the suite's own signer rather than by a JWT library, so
a test can build the malformed and confused tokens a library refuses to emit.
The adversarial cases live in `test_jwt_security.py`.
"""

from __future__ import annotations

import inspect
import sys
import threading
import time
from collections import deque
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

import pytest
from pydantic import ValidationError

from grelmicro._config import reconfigure_all
from grelmicro._duration import NANOSECONDS_PER_SECOND
from grelmicro.errors import DependencyNotFoundError, SettingsValidationError
from grelmicro.security import (
    JWTClaims,
    JWTKey,
    JWTKeysConfig,
    JWTVerifier,
    Principal,
    TokenRejectedError,
    TokenRejectedReason,
    unverified_header,
)
from grelmicro.security.jwt import ALGORITHMS, BEARER_PREFIX
from tests._future import NO_ISSUER
from tests.security.jwt_signing import Signer, loaded

pytestmark = [pytest.mark.filterwarnings(NO_ISSUER)]

if TYPE_CHECKING:
    from collections.abc import Callable

AUDIENCE = "grelmicro-api"
ISSUER = "https://auth.grel.info/"
HOUR = 3600
DAY = 86400
CACHE_SIZE = 4
RACE_CACHE_SIZE = 8
RACE_THREADS = 12
RACE_TOKENS = 64
TTL = 300
SKEW = 60

SIGNER = Signer()
OTHER = Signer()

JWKS_URL = "https://auth.grel.info/.well-known/jwks.json"

EXTENSION = "https://example.com/ext"
"""A JWS header extension no verifier understands."""

FACTORIES = [
    pytest.param(
        lambda **settings: JWTVerifier.keys(
            JWTKey.pem(SIGNER.public_pem("RS256"), algorithm="RS256"),
            **settings,
        ),
        id="keys",
    ),
    pytest.param(
        lambda **settings: JWTVerifier.jwks(JWKS_URL, **settings), id="jwks"
    ),
    pytest.param(
        lambda **settings: JWTVerifier.discover(ISSUER, **settings),
        id="discover",
    ),
]
"""Each factory, taking the settings every one of them accepts."""

POLICY: dict[str, Any] = {
    "leeway": SKEW,
    "token_type": "at+jwt",
    "scope_claims": ["scp"],
    "required": ["exp", "jti"],
    "cache_size": CACHE_SIZE,
    "cache_key": "token",
}
"""A value other than the default for every claim policy keyword."""

PUBLISHING: dict[str, Any] = {
    "algorithm": "PS256",
    "retry_interval": 7.0,
    "timeout": 2.5,
    "max_bytes": 4096,
    "max_keys": 3,
}
"""A value other than the default for every fetch keyword."""


def claims(**overrides: Any) -> dict[str, Any]:  # noqa: ANN401
    """Return the suite's default claim set, with `overrides` applied."""
    now = int(time.time())
    base = {
        "iss": ISSUER,
        "sub": "user-1",
        "aud": AUDIENCE,
        "exp": now + HOUR,
        "iat": now,
        "jti": "token-1",
        "scope": "orders:read orders:write",
    }
    base.update(overrides)
    return base


def issue(algorithm: str = "RS256", **overrides: Any) -> str:  # noqa: ANN401
    """Return a signed token carrying the default claims."""
    header = overrides.pop("header", None)
    return SIGNER.token(claims(**overrides), algorithm=algorithm, header=header)


def build(
    algorithm: str = "RS256",
    *,
    kid: str | None = None,
    signer: Signer = SIGNER,
    **options: Any,  # noqa: ANN401
) -> JWTVerifier:
    """Return a verifier for `algorithm` with the suite's default policy."""
    options.setdefault("audience", [AUDIENCE])
    options.setdefault("issuer", [ISSUER])
    return JWTVerifier.from_config(
        JWTKeysConfig(
            keys=[
                JWTKey(
                    algorithm=algorithm,  # ty: ignore[invalid-argument-type]
                    key=signer.public_pem(algorithm),
                    kid=kid,
                )
            ],
            **options,
        )
    )


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Pin the clock the cache reads, so TTL tests never sleep.

    The `iat` check reads this clock too, so a token issued under it takes
    `iat=int(frozen[0])`. The core keeps its own view of the time for `exp`
    and `nbf`.
    """
    clock = [time.time()]
    monkeypatch.setattr("grelmicro.security.jwt.time", lambda: clock[0])
    monkeypatch.setattr(
        "grelmicro.security.jwt.time_ns",
        lambda: round(clock[0] * NANOSECONDS_PER_SECOND),
    )
    return clock


@pytest.mark.parametrize(
    "algorithm",
    [
        "HS256",
        "HS384",
        "HS512",
        "RS256",
        "RS512",
        "PS256",
        "ES256",
        "ES384",
        "EdDSA",
    ],
)
def test_verify_accepts_a_valid_token(algorithm: str) -> None:
    """Every supported algorithm verifies and returns its claims."""
    result = build(algorithm).verify(issue(algorithm))

    assert result.subject == "user-1"
    assert result.issuer == ISSUER
    assert result.audience == AUDIENCE
    assert result.token_id == "token-1"
    assert result.scopes == frozenset({"orders:read", "orders:write"})


def test_verify_lifts_the_registered_claims() -> None:
    """The named fields come from the raw claim set."""
    now = int(time.time())
    result = build().verify(issue(iat=now, exp=now + HOUR))

    assert result.issued_at == now
    assert result.expires_at == now + HOUR
    assert result.claims["scope"] == "orders:read orders:write"


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"exp": int(time.time()) - HOUR}, "expired"),
        ({"nbf": int(time.time()) + HOUR}, "not-yet-valid"),
        ({"aud": "somewhere-else"}, "audience"),
        ({"iss": "https://evil.example/"}, "issuer"),
        ({"exp": None}, "missing-claim"),
    ],
)
def test_claim_checks_reject(overrides: dict[str, Any], reason: str) -> None:
    """Each registered claim check refuses the token that violates it."""
    with pytest.raises(TokenRejectedError) as caught:
        build().verify(issue(**overrides))

    assert caught.value.reason == reason


def test_leeway_forgives_a_clock_that_runs_ahead() -> None:
    """A token just past `exp` is accepted inside the configured skew."""
    token = issue(exp=int(time.time()) - 10)

    assert build(leeway=SKEW).verify(token).subject == "user-1"


def test_naming_a_claim_does_not_drop_the_expiry_requirement() -> None:
    """`required` adds to the policy, it never replaces what it already has.

    Reading it the other way would mean an operator tightening a policy by
    naming a claim had quietly turned the expiry check off, and a token
    carrying no `exp` would then be accepted for as long as its key is
    published.
    """
    policy = JWTKeysConfig(
        keys=[JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256"))],
        audience=[AUDIENCE],
        required=["tenant"],
    )

    assert policy.enforced_claims() == ["exp", "sub", "tenant", "aud"]

    with pytest.raises(TokenRejectedError) as caught:
        JWTVerifier.from_config(policy).verify(issue(exp=None, tenant="acme"))
    assert caught.value.reason == "missing-claim"


def test_an_empty_required_list_still_requires_an_expiry() -> None:
    """There is no spelling of `required` that turns the expiry check off."""
    policy = JWTKeysConfig(
        keys=[JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256"))],
        audience=[AUDIENCE],
        required=[],
    )

    assert policy.enforced_claims() == ["exp", "sub", "aud"]

    with pytest.raises(TokenRejectedError):
        JWTVerifier.from_config(policy).verify(issue(exp=None))


def test_a_required_claim_written_as_null_is_absent() -> None:
    """`null` is not a value, and the registered claims are read that way."""
    verifier = build(required=["tenant"])

    with pytest.raises(TokenRejectedError) as caught:
        verifier.verify(issue(tenant=None))

    assert caught.value.reason == "missing-claim"


def test_a_claim_outside_the_registered_set_can_be_required() -> None:
    """`required` covers any claim, not only the ones RFC 7519 registers."""
    verifier = build(required=["exp", "tenant"])

    assert verifier.verify(issue(tenant="acme")).claims["tenant"] == "acme"

    with pytest.raises(TokenRejectedError) as caught:
        verifier.verify(issue())
    assert caught.value.reason == "missing-claim"


def test_an_audience_is_required_once_the_token_carries_one() -> None:
    """RFC 7519 refuses a token whose `aud` the service does not answer to."""
    verifier = JWTVerifier.from_config(
        JWTKeysConfig(
            keys=[JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256"))],
            audience=None,
        )
    )

    with pytest.raises(TokenRejectedError) as caught:
        verifier.verify(issue())

    assert caught.value.reason == "audience"


def test_declaring_an_audience_requires_the_claim() -> None:
    """A token that omits `aud` must not slip past a configured audience.

    Otherwise naming an audience would check the tokens that carry one and
    silently wave through the tokens that do not, which is the wrong way
    round.
    """
    with pytest.raises(TokenRejectedError) as caught:
        build().verify(issue(aud=None))

    assert caught.value.reason == "missing-claim"


def test_declaring_an_issuer_requires_the_claim() -> None:
    """The same for the issuer."""
    with pytest.raises(TokenRejectedError) as caught:
        build().verify(issue(iss=None))

    assert caught.value.reason == "missing-claim"


def test_a_token_with_no_audience_verifies_when_none_is_declared() -> None:
    """An AWS Cognito access token names the app in `client_id`, not `aud`.

    Setting `audience=None` is what accepts it, and is what the Cognito
    recipe in the docs does.
    """
    verifier = JWTVerifier.from_config(
        JWTKeysConfig(
            keys=[JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256"))],
            audience=None,
            issuer=[ISSUER],
        )
    )

    assert verifier.verify(issue(aud=None)).audience is None


def test_an_audience_list_matches_on_any_member() -> None:
    """`aud` may be an array, and one match is enough."""
    token = issue(aud=["other-api", AUDIENCE])

    assert build().verify(token).audience == ("other-api", AUDIENCE)


def test_jwt_verifier_from_config_name_given_is_kept() -> None:
    """`from_config` takes `name=` like the factories."""
    # Arrange
    config = JWTKeysConfig(
        keys=[JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256"))],
        audience=[AUDIENCE],
    )

    # Act
    verifier = JWTVerifier.from_config(config, name="partners")

    # Assert
    assert verifier.name == "partners"


def test_jwt_verifier_from_config_name_omitted_is_default() -> None:
    """`from_config` without `name=` names the verifier `default`."""
    # Arrange
    config = JWTKeysConfig(
        keys=[JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256"))],
        audience=[AUDIENCE],
    )

    # Act
    verifier = JWTVerifier.from_config(config)

    # Assert
    assert verifier.name == "default"


def test_jwt_verifier_keys_name_given_is_kept() -> None:
    """A factory hands its `name=` to the verifier it builds."""
    # Arrange
    key = JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256"))

    # Act
    verifier = JWTVerifier.keys(
        key, audience=AUDIENCE, name="partners", env_load=False
    )

    # Assert
    assert verifier.name == "partners"


class TestKeySelection:
    """Key selection by `kid`, and the rotation it exists to support."""

    def test_a_kid_selects_its_key(self) -> None:
        """A token names the key it was signed with."""
        verifier = JWTVerifier.from_config(
            JWTKeysConfig(
                keys=[
                    JWTKey(
                        algorithm="RS256",
                        key=SIGNER.public_pem("RS256"),
                        kid="current",
                    ),
                    JWTKey(
                        algorithm="RS256",
                        key=OTHER.public_pem("RS256"),
                        kid="previous",
                    ),
                ],
                audience=[AUDIENCE],
                issuer=[ISSUER],
            )
        )

        assert (
            verifier.verify(issue(header={"kid": "current"})).subject
            == "user-1"
        )

    def test_both_keys_of_a_rotation_stay_live(self) -> None:
        """A rotation does not reject the tokens issued before it."""
        verifier = JWTVerifier.from_config(
            JWTKeysConfig(
                keys=[
                    JWTKey(
                        algorithm="RS256",
                        key=SIGNER.public_pem("RS256"),
                        kid="new",
                    ),
                    JWTKey(
                        algorithm="RS256",
                        key=OTHER.public_pem("RS256"),
                        kid="old",
                    ),
                ],
                audience=[AUDIENCE],
                issuer=[ISSUER],
            )
        )
        old = OTHER.token(
            claims(sub="before"), algorithm="RS256", header={"kid": "old"}
        )

        assert verifier.verify(issue(header={"kid": "new"})).subject == "user-1"
        assert verifier.verify(old).subject == "before"

    def test_an_unknown_kid_is_rejected(self) -> None:
        """No configured key matches, so nothing verifies the token."""
        with pytest.raises(TokenRejectedError) as caught:
            build(kid="current").verify(issue(header={"kid": "rotated-away"}))

        assert caught.value.reason == "unknown-key"

    def test_a_token_without_a_kid_needs_a_default_key(self) -> None:
        """Two keyed keys and no default leaves nothing to try."""
        verifier = JWTVerifier.from_config(
            JWTKeysConfig(
                keys=[
                    JWTKey(
                        algorithm="RS256",
                        key=SIGNER.public_pem("RS256"),
                        kid="a",
                    ),
                    JWTKey(
                        algorithm="RS256",
                        key=OTHER.public_pem("RS256"),
                        kid="b",
                    ),
                ],
                audience=[AUDIENCE],
            )
        )

        with pytest.raises(TokenRejectedError) as caught:
            verifier.verify(issue())

        assert caught.value.reason == "unknown-key"

    def test_a_single_key_serves_a_token_that_names_it(self) -> None:
        """One key and a matching `kid` is the ordinary single-key setup."""
        assert build(kid="only").verify(issue(header={"kid": "only"})).subject


class TestJWKS:
    """Keys as an OIDC provider publishes them."""

    def test_a_jwk_carrying_its_alg_is_used(self) -> None:
        """AWS Cognito publishes `alg` on every key."""
        key = JWTKey.jwk(SIGNER.public_jwk("RS256", kid="cognito-1"))

        assert key.algorithm == "RS256"
        assert key.kid == "cognito-1"
        assert key.format == "jwk"

    def test_a_jwk_without_an_alg_infers_one(self) -> None:
        """Entra ID publishes signing keys with no `alg`."""
        key = JWTKey.jwk(
            SIGNER.public_jwk(alg=None, kid="entra-1", x5t="thumbprint")
        )

        assert key.algorithm == "RS256"
        assert key.kid == "entra-1"

    @pytest.mark.parametrize(
        ("jwk", "algorithm"),
        [
            ({"kty": "EC", "crv": "P-256"}, "ES256"),
            ({"kty": "EC", "crv": "P-384"}, "ES384"),
            ({"kty": "OKP", "crv": "Ed25519"}, "EdDSA"),
            ({"kty": "RSA", "crv": "P-256"}, "RS256"),
        ],
    )
    def test_the_inferred_algorithm_follows_the_type_and_curve(
        self, jwk: dict[str, str], algorithm: str
    ) -> None:
        """An elliptic curve key names its curve, an RSA key has none to read."""
        assert JWTKey.jwk(jwk).algorithm == algorithm

    def test_an_explicit_algorithm_fills_the_gap(self) -> None:
        """A caller can pin the algorithm the provider left out."""
        key = JWTKey.jwk(
            SIGNER.public_jwk(alg=None, kid="entra-1"), algorithm="PS256"
        )

        assert key.algorithm == "PS256"

    def test_a_jwk_of_an_unknown_type_is_refused(self) -> None:
        """Nothing can be inferred, so the caller has to say."""
        with pytest.raises(SettingsValidationError):
            JWTKey.jwk({"kty": "unheard-of", "kid": "x"})

    def test_a_symmetric_jwk_is_refused(self) -> None:
        """A JWK is a published key, so it never carries a shared secret."""
        with pytest.raises(ValidationError):
            JWTKey.jwk({"kty": "oct", "alg": "HS256", "k": "c2VjcmV0"})

    def test_a_jwks_builds_a_verifier(self) -> None:
        """A fetched JWKS document goes straight into a config."""
        jwks = {"keys": [SIGNER.public_jwk("RS256", kid="signing-1")]}
        verifier = JWTVerifier.from_config(
            JWTKeysConfig.from_jwks(jwks, audience=[AUDIENCE], issuer=[ISSUER])
        )

        token = issue(header={"kid": "signing-1"})

        assert verifier.verify(token).subject == "user-1"

    def test_a_jwks_pins_the_algorithm_it_is_given(self) -> None:
        """A key that names no `alg` takes the one passed, not the inferred one."""
        jwks = {"keys": [SIGNER.public_jwk(alg=None, kid="entra-1")]}

        config = JWTKeysConfig.from_jwks(
            jwks, algorithm="PS256", audience=[AUDIENCE]
        )

        assert [key.algorithm for key in config.keys] == ["PS256"]

    def test_a_document_without_keys_is_refused(self) -> None:
        """No `keys` member is a key set with nothing in it."""
        with pytest.raises(ValidationError):
            JWTKeysConfig.from_jwks({}, audience=[AUDIENCE])

    def test_a_symmetric_key_naming_another_alg_is_skipped(self) -> None:
        """A shared secret in a public document is refused whatever it claims."""
        jwks = {
            "keys": [
                {"kty": "oct", "alg": "RS256", "kid": "oct", "k": "c2VjcmV0"},
                SIGNER.public_jwk("RS256", kid="sig-1"),
            ]
        }

        config = JWTKeysConfig.from_jwks(jwks, audience=[AUDIENCE])

        assert [key.kid for key in config.keys] == ["sig-1"]

    def test_encryption_keys_are_skipped(self) -> None:
        """A signature is never verified with an encryption key."""
        jwks = {
            "keys": [
                SIGNER.public_jwk("RS256", kid="sig-1"),
                SIGNER.public_jwk("RS256", kid="enc-1", use="enc"),
            ]
        }

        config = JWTKeysConfig.from_jwks(jwks, audience=[AUDIENCE])

        assert [key.kid for key in config.keys] == ["sig-1"]

    def test_a_key_that_cannot_be_read_is_skipped(self) -> None:
        """One unreadable key must not take the whole key set down.

        A provider is free to publish a key type this does not read. Failing
        the document would stop authentication over a key nothing was going
        to be verified with anyway.
        """
        jwks = {
            "keys": [
                {"kty": "EC", "use": "sig", "kid": "no-curve"},
                SIGNER.public_jwk("RS256", kid="sig-1"),
            ]
        }

        config = JWTKeysConfig.from_jwks(jwks, audience=[AUDIENCE])

        assert [key.kid for key in config.keys] == ["sig-1"]

    def test_an_entry_that_is_not_a_key_is_skipped(self) -> None:
        """A document is untrusted input, so its shape is checked first."""
        jwks = {
            "keys": [
                "not-a-key",
                {"kty": ["RSA"], "alg": "RS256", "kid": "listed-type"},
                SIGNER.public_jwk("RS256", kid="sig-1"),
            ]
        }

        config = JWTKeysConfig.from_jwks(jwks, audience=[AUDIENCE])

        assert [key.kid for key in config.keys] == ["sig-1"]

    def test_a_jwks_with_no_usable_key_is_refused(self) -> None:
        """A verifier with no key can verify nothing."""
        with pytest.raises(ValidationError):
            JWTKeysConfig.from_jwks({"keys": []})


class TestKeys:
    """Building keys, and the key material a key refuses."""

    def test_a_pem_key_verifies(self) -> None:
        """A PEM given as text is read the same as one given as bytes."""
        key = JWTKey.pem(SIGNER.public_pem("ES256").decode(), algorithm="ES256")
        verifier = JWTVerifier.from_config(
            JWTKeysConfig(keys=[key], audience=[AUDIENCE], issuer=[ISSUER])
        )

        assert key.format == "pem"
        assert verifier.verify(issue("ES256")).subject == "user-1"

    def test_a_pem_key_answers_to_its_kid(self) -> None:
        """The `kid` given to `pem` is the one the key is selected by."""
        key = JWTKey.pem(
            SIGNER.public_pem("RS256"), algorithm="RS256", kid="2026-09"
        )

        assert key.kid == "2026-09"

    def test_a_secret_key_verifies(self) -> None:
        """A shared secret verifies the tokens it signed."""
        key = JWTKey.secret(SIGNER.secret, algorithm="HS512", kid="shared")
        verifier = JWTVerifier.from_config(
            JWTKeysConfig(keys=[key], audience=[AUDIENCE], issuer=[ISSUER])
        )

        assert key.format == "secret"
        token = issue("HS512", header={"kid": "shared"})
        assert verifier.verify(token).subject == "user-1"

    @pytest.mark.parametrize(
        ("algorithm", "size"), [("HS256", 32), ("HS384", 48), ("HS512", 64)]
    )
    def test_a_secret_as_long_as_its_hash_is_accepted(
        self, algorithm: Literal["HS256", "HS384", "HS512"], size: int
    ) -> None:
        """The hash output is the floor RFC 7518 sets, and it is enough."""
        assert JWTKey.secret(b"s" * size, algorithm=algorithm).kid is None

    @pytest.mark.parametrize(
        ("algorithm", "size"), [("HS256", 32), ("HS384", 48), ("HS512", 64)]
    )
    def test_a_secret_shorter_than_its_hash_is_refused(
        self, algorithm: Literal["HS256", "HS384", "HS512"], size: int
    ) -> None:
        """One byte short is a secret RFC 7518 forbids."""
        with pytest.raises(ValidationError, match="RFC 7518"):
            JWTKey.secret(b"s" * (size - 1), algorithm=algorithm)

    def test_a_pem_is_never_read_as_a_secret(self) -> None:
        """The HMAC confusion, refused where the key is written."""
        with pytest.raises(ValidationError, match="takes a secret"):
            JWTKey(
                algorithm="HS256",
                key=SIGNER.public_pem("RS256"),
                format="pem",
            )

    def test_a_secret_never_verifies_an_asymmetric_algorithm(self) -> None:
        """A secret goes with an `HS*` algorithm and nothing else."""
        with pytest.raises(ValidationError, match="takes a secret"):
            JWTKey(algorithm="RS256", key=SIGNER.secret, format="secret")

    @pytest.mark.parametrize("algorithm", ["HS256", "RS256"])
    def test_the_constructor_reads_the_format_from_the_algorithm(
        self, algorithm: Literal["HS256", "RS256"]
    ) -> None:
        """A key that arrives as data needs no format for the common case."""
        key = JWTKey(algorithm=algorithm, key=SIGNER.public_pem(algorithm))
        verifier = JWTVerifier.from_config(
            JWTKeysConfig(keys=[key], audience=[AUDIENCE])
        )

        assert key.format is None
        assert verifier.verify(issue(algorithm)).subject == "user-1"

    def test_the_key_never_appears_in_a_repr_or_a_dump(self) -> None:
        """Key material is a secret wherever the key is rendered."""
        secret = b"never-print-this-secret-0123456789abcdef"
        key = JWTKey.secret(secret, algorithm="HS256")

        for rendered in (
            repr(key),
            str(key),
            key.model_dump_json(),
            repr(JWTKeysConfig(keys=[key], audience=None)),
        ):
            assert secret.decode() not in rendered

    def test_a_key_cannot_be_changed_once_built(self) -> None:
        """A verified policy never changes under a verifier holding it."""
        key = JWTKey.pem(SIGNER.public_pem("RS256"), algorithm="RS256")

        with pytest.raises(ValidationError):
            key.kid = "other"  # ty: ignore[invalid-assignment]


class TestAuthorizationHeader:
    """Reading the bearer token out of an `Authorization` header."""

    def test_a_bearer_header_verifies(self) -> None:
        """The scheme is stripped and the token behind it is verified."""
        assert build().verify_header(f"{BEARER_PREFIX}{issue()}").subject

    @pytest.mark.parametrize("scheme", ["bearer", "BEARER", "BeArEr"])
    def test_the_scheme_is_read_without_regard_to_case(
        self, scheme: str
    ) -> None:
        """RFC 7235 makes the scheme case-insensitive, and proxies rewrite it."""
        assert build().verify_header(f"{scheme} {issue()}").subject

    @pytest.mark.parametrize(
        "header",
        [
            None,
            "",
            "Basic abc",
            "Bearer",
            "Bearer ",
            "Bearer   ",
            "BearerX token",
            "Bearer\ttoken",
        ],
    )
    def test_anything_else_is_rejected(self, header: str | None) -> None:
        """Only `Bearer <token>` carries a token."""
        with pytest.raises(TokenRejectedError) as caught:
            build().verify_header(header)

        assert caught.value.reason == "scheme"

    def test_several_spaces_after_the_scheme_are_accepted(self) -> None:
        """RFC 7235 allows one or more spaces between the scheme and the token."""
        assert build().verify_header(f"Bearer   {issue()}").subject

    def test_a_tab_after_the_spaces_stays_part_of_the_token(self) -> None:
        """RFC 6750 separates the scheme with spaces only, so a tab is refused."""
        with pytest.raises(TokenRejectedError):
            build().verify_header(f"Bearer \t{issue()}")


class TestUnverifiedHeader:
    """Reading the routing fields without trusting them."""

    def test_it_returns_alg_and_kid(self) -> None:
        """The header names the algorithm and the key."""
        header = unverified_header(issue(header={"kid": "current"}))

        assert header == {"alg": "RS256", "kid": "current"}

    def test_a_malformed_token_is_rejected(self) -> None:
        """There is no header to read."""
        with pytest.raises(TokenRejectedError) as caught:
            unverified_header("nonsense")

        assert caught.value.reason == "malformed"

    @pytest.mark.parametrize(
        "header",
        [
            pytest.param({"crit": ["exp"]}, id="crit-registered"),
            pytest.param(
                {"crit": [EXTENSION], EXTENSION: 1}, id="crit-extension"
            ),
            pytest.param({"b64": False}, id="b64-false"),
            pytest.param({"b64": "yes"}, id="b64-string"),
        ],
    )
    def test_a_critical_header_is_not_checked(
        self, header: dict[str, Any]
    ) -> None:
        """Only the verifier checks `crit` and `b64`, so the routing fields still read."""
        # Arrange
        token = issue(header={"kid": "current", **header})

        # Act
        read = unverified_header(token)

        # Assert
        assert read == {"alg": "RS256", "kid": "current"}

    def test_a_crit_that_is_not_a_list_is_rejected(self) -> None:
        """RFC 7515 defines `crit` as an array, so a string is no JWS header."""
        # Arrange
        token = issue(header={"crit": "b64", "b64": True})

        # Act
        with pytest.raises(TokenRejectedError) as caught:
            unverified_header(token)

        # Assert
        assert caught.value.reason == "malformed"


class TestCriticalHeader:
    """A signed token whose JWS header carries `crit` or `b64`."""

    @pytest.mark.parametrize(
        "header",
        [
            pytest.param({"crit": ["exp"]}, id="registered"),
            pytest.param({"crit": [EXTENSION], EXTENSION: 1}, id="extension"),
            pytest.param({"crit": []}, id="empty"),
            pytest.param({"crit": ["b64"]}, id="b64-absent"),
            pytest.param({"crit": ["b64", "b64"], "b64": True}, id="duplicate"),
        ],
    )
    def test_an_unknown_critical_header_is_rejected(
        self, header: dict[str, Any]
    ) -> None:
        """RFC 7515 refuses a token whose `crit` lists an extension not understood."""
        # Arrange
        token = issue(header=header)

        # Act
        with pytest.raises(TokenRejectedError) as caught:
            build().verify(token)

        # Assert
        assert caught.value.reason == "malformed"

    @pytest.mark.parametrize(
        "header",
        [
            pytest.param({"b64": False}, id="false"),
            pytest.param({"b64": "yes"}, id="string"),
            pytest.param({"crit": ["b64"], "b64": False}, id="critical-false"),
        ],
    )
    def test_a_b64_that_is_not_true_is_rejected(
        self, header: dict[str, Any]
    ) -> None:
        """An unencoded payload (RFC 7797) is not verified, and `b64` must be a boolean."""
        # Arrange
        token = issue(header=header)

        # Act
        with pytest.raises(TokenRejectedError) as caught:
            build().verify(token)

        # Assert
        assert caught.value.reason == "malformed"

    @pytest.mark.parametrize(
        "header",
        [
            pytest.param({"b64": True}, id="b64-true"),
            pytest.param(
                {"crit": ["b64"], "b64": True}, id="critical-b64-true"
            ),
        ],
    )
    def test_a_b64_that_is_true_is_accepted(
        self, header: dict[str, Any]
    ) -> None:
        """`b64: true` is the standard encoding, so `crit` naming it is understood."""
        # Arrange
        token = issue(header=header)

        # Act
        verified = build().verify(token)

        # Assert
        assert verified.subject == "user-1"


class TestCache:
    """The verified-token cache, which must never outlive what it caches."""

    def test_the_claims_handed_back_cannot_be_written_into(self) -> None:
        """A cached claim set is shared, so writing into it would reach others.

        Every request presenting the token gets the same object while it is
        cached, so a caller enriching or narrowing `raw` would change what a
        later request is authorized as.
        """
        verifier = build()
        token = issue()
        claims = verifier.verify(token)

        with pytest.raises(TypeError):
            # Both checkers refuse this, which is the point: the claim set
            # is read-only in the types as well as at runtime. The runtime
            # check stays, because a caller without a type checker is
            # exactly who this protects.
            claims.claims["scope"] = "admin"  # type: ignore[index]  # ty: ignore[invalid-assignment]

        assert verifier.verify(token).scopes == {
            "orders:read",
            "orders:write",
        }

    def test_nested_claims_cannot_be_written_into_either(self) -> None:
        """Roles inside an object claim reach every later request too."""
        verifier = build()
        token = issue(realm_access={"roles": ["reader"]}, aud=[AUDIENCE])
        claims = verifier.verify(token)

        with pytest.raises(AttributeError):
            claims.claims["realm_access"]["roles"].append("admin")
        with pytest.raises(TypeError):
            claims.claims["realm_access"]["roles"] = ["admin"]

        again = verifier.verify(token)
        assert again.claims["realm_access"]["roles"] == ("reader",)
        assert again.audience == (AUDIENCE,)

    def test_a_repeated_token_is_served_from_the_cache(self) -> None:
        """The second verification returns the very same claims object."""
        verifier = build()
        token = issue()

        assert verifier.verify(token) is verifier.verify(token)

    def test_an_entry_never_outlives_the_token(self) -> None:
        """The deadline is bounded by the token's own expiry plus the skew."""
        verifier = build(leeway=SKEW, cache_ttl=DAY)
        token = issue()

        result = verifier.verify(token)

        assert result.expires_at is not None
        deadline = loaded(verifier).cache[verifier._key(token)][0]
        assert deadline <= (result.expires_at + SKEW) * NANOSECONDS_PER_SECOND

    def test_the_ttl_bounds_a_long_lived_token(self) -> None:
        """A day-long token is held for the TTL, not for the day."""
        verifier = build(cache_ttl=TTL)
        token = issue(exp=int(time.time()) + DAY)

        verifier.verify(token)

        deadline = loaded(verifier).cache[verifier._key(token)][0]
        assert deadline <= time.time_ns() + TTL * NANOSECONDS_PER_SECOND
        assert deadline < (int(time.time()) + DAY) * NANOSECONDS_PER_SECOND

    def test_an_expired_entry_is_dropped_and_verified_again(
        self, frozen: list[float]
    ) -> None:
        """Past its deadline the entry goes, and the core answers instead."""
        verifier = build(cache_ttl=TTL)
        token = issue(iat=int(frozen[0]), exp=int(time.time()) + DAY)
        first = verifier.verify(token)

        frozen[0] += TTL + 1
        second = verifier.verify(token)

        assert first is not second
        assert len(loaded(verifier).cache) == 1

    def test_an_expired_entry_is_dropped_when_the_token_now_fails(
        self, frozen: list[float]
    ) -> None:
        """A dead entry goes before the token is verified again, pass or fail."""
        verifier = build(cache_ttl=TTL)
        token = issue(iat=int(frozen[0]), exp=int(time.time()) + DAY)
        verifier.verify(token)

        def refuse(_token: str) -> dict[str, Any]:
            reason = "expired"
            raise verifier._error(reason, reason, None)

        verifier._keys = replace(loaded(verifier), verify=refuse)
        frozen[0] += TTL + 1

        with pytest.raises(TokenRejectedError):
            verifier.verify(token)

        assert loaded(verifier).cache == {}

    def test_token_keys_hold_the_token_itself(self) -> None:
        """`cache_key="token"` keys the entry by the encoded token."""
        verifier = build(cache_key="token")
        token = issue()

        first = verifier.verify(token)

        assert verifier.verify(token) is first
        assert list(loaded(verifier).cache) == [token]

    def test_sha256_keys_are_the_default(self) -> None:
        """A verifier holds digests unless it is asked for raw tokens."""
        token = issue()
        default = build()
        default.verify(token)

        assert isinstance(next(iter(loaded(default).cache)), bytes)
        assert token not in loaded(default).cache

    def test_sha256_keys_keep_the_token_out_of_memory(self) -> None:
        """The entry is keyed by a digest, so no live token is held."""
        verifier = build(cache_key="sha256")
        token = issue()

        first = verifier.verify(token)

        assert verifier.verify(token) is first
        assert token not in loaded(verifier).cache
        assert len(loaded(verifier).cache) == 1

    def test_sha256_keys_still_expire(self, frozen: list[float]) -> None:
        """The deadline applies whichever key strategy is in use."""
        verifier = build(cache_key="sha256", cache_ttl=TTL)
        token = issue(iat=int(frozen[0]), exp=int(time.time()) + DAY)
        first = verifier.verify(token)

        frozen[0] += TTL + 1

        assert verifier.verify(token) is not first

    def test_two_tokens_never_share_a_digest_entry(self) -> None:
        """Distinct tokens hash to distinct keys."""
        verifier = build(cache_key="sha256")

        assert verifier.verify(issue(sub="alice")).subject == "alice"
        assert verifier.verify(issue(sub="bob")).subject == "bob"

    def test_a_claim_set_without_an_expiry_is_never_cached(self) -> None:
        """Nothing would bound how long the entry stays valid.

        No token reaches this now, because `exp` is always enforced. The
        guard stays because it is what makes the entry deadline safe, so it
        is checked directly rather than left to be true by accident.
        """
        verifier = build()
        undated = JWTClaims(
            claims={},
            subject="nobody",
            issuer=None,
            audience=None,
            expires_at=None,
            issued_at=None,
            token_id=None,
        )

        verifier._store(loaded(verifier), "any-key", undated)

        assert loaded(verifier).cache == {}

    def test_a_zero_size_cache_holds_nothing(self) -> None:
        """`cache_size=0` turns the cache off."""
        verifier = build(cache_size=0)
        verifier.verify(issue())

        assert loaded(verifier).cache == {}

    def test_jwt_verifier_cache_expired_claim_set_not_stored(self) -> None:
        """A deadline that has already passed is not worth storing."""
        # Arrange
        verifier = build()
        expired = JWTClaims(
            claims={},
            subject="nobody",
            issuer=None,
            audience=None,
            expires_at=int(time.time()) - HOUR,
            issued_at=None,
            token_id=None,
        )

        # Act
        verifier._store(loaded(verifier), "any-key", expired)

        # Assert
        assert loaded(verifier).cache == {}

    def test_jwt_verifier_zero_cache_ttl_holds_nothing(self) -> None:
        """`cache_ttl=0` turns the cache off."""
        # Arrange
        verifier = build(cache_ttl=0)

        # Act
        verifier.verify(issue())

        # Assert
        assert loaded(verifier).cache == {}

    def test_making_room_drains_expired_entries_first(
        self, frozen: list[float]
    ) -> None:
        """Dead entries are reclaimed before a live one is evicted."""
        verifier = build(cache_size=CACHE_SIZE, cache_ttl=TTL)
        for index in range(CACHE_SIZE):
            verifier.verify(
                issue(
                    sub=f"user-{index}",
                    iat=int(frozen[0]),
                    exp=int(time.time()) + DAY,
                )
            )
        assert len(loaded(verifier).cache) == CACHE_SIZE

        frozen[0] += TTL + 1
        verifier.verify(
            issue(sub="fresh", iat=int(frozen[0]), exp=int(time.time()) + DAY)
        )

        assert len(loaded(verifier).cache) == 1

    def test_a_full_cache_of_live_entries_evicts_the_oldest(self) -> None:
        """With nothing to drain, the oldest insertion makes room."""
        verifier = build(cache_size=CACHE_SIZE)
        # Addressed through `_key`, because the default cache holds digests.
        tokens = [issue(sub=f"user-{index}") for index in range(CACHE_SIZE)]
        for token in tokens:
            verifier.verify(token)

        verifier.verify(issue(sub="one-more"))

        assert len(loaded(verifier).cache) == CACHE_SIZE
        assert verifier._key(tokens[0]) not in loaded(verifier).cache


class TestCacheUnderThreads:
    """The cache is shared across a thread pool, so it must never raise.

    A `dict` cannot be walked while another thread writes to it, which is why
    the eviction order lives in a deque beside the cache and every operation
    on either is one the interpreter applies whole.
    """

    async def test_a_store_during_a_shrink_leaves_no_unevictable_entry(
        self,
    ) -> None:
        """A token cached while the cache shrinks can still be evicted."""
        verifier = build(cache_size=CACHE_SIZE)
        verifier.verify(issue(sub="before"))
        keys = loaded(verifier)
        late = issue(sub="during")

        class _StoringDuringClear(dict):  # type: ignore[type-arg]
            """A cache whose `clear` lets a worker thread store meanwhile."""

            def clear(self) -> None:
                super().clear()
                verifier.verify(late)

        object.__setattr__(keys, "cache", _StoringDuringClear(keys.cache))

        await verifier.reconfigure(
            verifier.config.model_copy(update={"cache_size": CACHE_SIZE - 1})
        )

        current = loaded(verifier)
        assert set(current.cache) <= set(current.order)

    def test_concurrent_verification_never_raises(self) -> None:
        """Twelve threads, a cache too small to hold them, nothing escapes."""
        verifier = build(
            cache_size=RACE_CACHE_SIZE, cache_ttl=timedelta(milliseconds=2)
        )
        tokens = [
            issue(sub=f"user-{index}").encode() for index in range(RACE_TOKENS)
        ]
        escaped: list[str] = []
        stop = threading.Event()

        def hammer() -> None:
            while not stop.is_set():
                for raw in tokens:
                    try:
                        verifier.verify(raw.decode())
                    except TokenRejectedError:
                        continue
                    except Exception as error:  # noqa: BLE001
                        escaped.append(type(error).__name__)
                        return

        workers = [threading.Thread(target=hammer) for _ in range(RACE_THREADS)]
        previous = sys.getswitchinterval()
        sys.setswitchinterval(1e-9)
        try:
            for worker in workers:
                worker.start()
            time.sleep(0.8)
            stop.set()
            for worker in workers:
                worker.join(timeout=5)
        finally:
            sys.setswitchinterval(previous)

        assert escaped == []
        assert len(loaded(verifier).cache) <= RACE_CACHE_SIZE

    def test_an_emptied_queue_stops_the_eviction_loop(self) -> None:
        """Another thread can drain the queue while this one is evicting."""

        class Drained(deque):  # type: ignore[type-arg]
            """A queue that is emptied the moment it is read from."""

            def popleft(self) -> object:
                raise IndexError

        verifier = build(cache_size=1)
        verifier.verify(issue(sub="first"))
        keys = loaded(verifier)
        verifier._keys = replace(keys, order=Drained(keys.order))

        second = issue(sub="second")
        verifier.verify(second)

        assert verifier._key(second) in loaded(verifier).cache


class TestConfiguration:
    """What the configuration refuses, and why."""

    def test_an_unsupported_algorithm_is_refused(self) -> None:
        """`none` is not a signature algorithm."""
        with pytest.raises(ValidationError):
            JWTKey(algorithm="none", key=SIGNER.public_pem("RS256"))  # ty: ignore[invalid-argument-type]

    def test_an_unknown_key_format_is_refused(self) -> None:
        """The core reads PEM and JWK, nothing else."""
        with pytest.raises(ValidationError):
            JWTKey(algorithm="RS256", key=b"x", format="der")  # ty: ignore[invalid-argument-type]

    def test_an_unknown_cache_key_strategy_is_refused(self) -> None:
        """The verifier keys by the token or by a digest, nothing else."""
        with pytest.raises(ValidationError):
            JWTKeysConfig(
                keys=[
                    JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256"))
                ],
                audience=AUDIENCE,
                cache_key="md5",
            )

    def test_an_empty_key_set_is_refused(self) -> None:
        """A verifier with no key can verify nothing."""
        with pytest.raises(ValidationError):
            JWTKeysConfig(keys=[], audience=AUDIENCE)

    def test_two_keys_claiming_one_kid_are_refused(self) -> None:
        """One of them would silently never be used."""
        with pytest.raises(ValidationError):
            JWTKeysConfig(
                keys=[
                    JWTKey(
                        algorithm="RS256",
                        key=SIGNER.public_pem("RS256"),
                        kid="same",
                    ),
                    JWTKey(
                        algorithm="RS256",
                        key=OTHER.public_pem("RS256"),
                        kid="same",
                    ),
                ],
                audience=AUDIENCE,
            )

    def test_two_keys_without_a_kid_are_refused(self) -> None:
        """Only one key can serve tokens that name none."""
        with pytest.raises(ValidationError):
            JWTKeysConfig(
                keys=[
                    JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256")),
                    JWTKey(algorithm="ES256", key=SIGNER.public_pem("ES256")),
                ],
                audience=AUDIENCE,
            )

    @pytest.mark.parametrize("setting", ["leeway", "cache_size", "cache_ttl"])
    def test_negative_settings_are_refused(self, setting: str) -> None:
        """None of these means anything below zero."""
        policy: dict[str, Any] = {
            "keys": [JWTKey(algorithm="RS256", key=SIGNER.public_pem("RS256"))],
            "audience": AUDIENCE,
            setting: -1,
        }

        with pytest.raises(ValidationError):
            JWTKeysConfig(**policy)

    def test_key_material_that_is_not_a_key_is_refused(self) -> None:
        """The failure names the setting, not a stack trace from the core."""
        with pytest.raises(SettingsValidationError):
            JWTVerifier.from_config(
                JWTKeysConfig(
                    keys=[JWTKey(algorithm="RS256", key=b"not a pem")],
                    audience=AUDIENCE,
                )
            )

    def test_a_jwk_that_is_not_a_key_is_refused(self) -> None:
        """Same for key material published as JSON."""
        with pytest.raises(SettingsValidationError):
            JWTVerifier.from_config(
                JWTKeysConfig(
                    keys=[JWTKey(algorithm="RS256", key=b"{}", format="jwk")],
                    audience=AUDIENCE,
                )
            )

    def test_every_accepted_algorithm_is_a_signature_algorithm(self) -> None:
        """`ALGORITHMS` is the set the core accepts, and `none` is not in it."""
        assert "none" not in ALGORITHMS
        for algorithm in ALGORITHMS:
            JWTKey(algorithm=algorithm, key=SIGNER.secret)


class TestConstruction:
    """How a verifier is built, and what building one insists on."""

    @staticmethod
    def key() -> JWTKey:
        """Return the suite's RSA key, built the way a caller builds one."""
        return JWTKey.pem(SIGNER.public_pem("RS256"), algorithm="RS256")

    def test_there_is_no_bare_constructor(self) -> None:
        """The factory names where the keys come from, so none is assumed."""
        with pytest.raises(TypeError, match=r"JWTVerifier\.keys"):
            JWTVerifier()

    def test_keys_takes_a_single_audience_and_issuer(self) -> None:
        """The common case needs no list around one value."""
        verifier = JWTVerifier.keys(
            self.key(), audience=AUDIENCE, issuer=ISSUER
        )

        assert verifier.verify(issue()).subject == "user-1"

    def test_keys_takes_several_audiences(self) -> None:
        """A token naming any accepted audience passes."""
        verifier = JWTVerifier.keys(
            self.key(), audience=["other-api", AUDIENCE]
        )

        assert verifier.verify(issue()).subject == "user-1"

    def test_a_single_string_is_one_value_even_with_a_comma(self) -> None:
        """Only a variable is split on commas, a keyword is taken whole."""
        verifier = JWTVerifier.keys(
            self.key(),
            audience="orders,admin",
            issuer="https://auth.grel.info/a,b",
            scope_claims="scope,scp",
            env_load=False,
        )

        assert verifier.config.audience == ["orders,admin"]
        assert verifier.config.issuer == ["https://auth.grel.info/a,b"]
        assert verifier.config.scope_claims == ["scope,scp"]

    def test_from_config_takes_a_config_as_it_is(self) -> None:
        """A config assembled elsewhere, from YAML or a vault, verifies."""
        config = JWTKeysConfig(
            keys=[self.key()], audience=AUDIENCE, issuer=ISSUER
        )

        assert config.audience == [AUDIENCE]
        assert config.issuer == [ISSUER]
        assert JWTVerifier.from_config(config).verify(issue()).subject == (
            "user-1"
        )

    def test_an_audience_must_be_given(self) -> None:
        """A resource server has to say which tokens were issued for it."""
        with pytest.raises(ValidationError, match="audience"):
            JWTKeysConfig(keys=[self.key()])  # ty: ignore[missing-argument]

    def test_an_empty_audience_is_refused(self) -> None:
        """An empty list says neither which audience nor none at all."""
        with pytest.raises(ValidationError, match="None to answer"):
            JWTKeysConfig(keys=[self.key()], audience=[])

    def test_none_answers_to_no_audience(self) -> None:
        """RFC 7519 refuses a token naming an audience the service is not."""
        verifier = JWTVerifier.keys(self.key(), audience=None)

        with pytest.raises(TokenRejectedError) as caught:
            verifier.verify(issue())

        assert caught.value.reason == "audience"
        assert verifier.verify(issue(aud=None)).subject == "user-1"


class TestErrors:
    """The error surface a caller branches on."""

    def test_an_unknown_reason_reads_as_invalid(self) -> None:
        """A tag this module does not know is never passed on unchecked."""
        error = TokenRejectedError("something-new")

        assert error.reason is TokenRejectedReason.INVALID
        assert str(error) == "The token is not valid."

    def test_a_reason_compares_equal_to_its_tag(self) -> None:
        """Code that branched on the string keeps working."""
        error = TokenRejectedError("expired")

        assert error.reason is TokenRejectedReason.EXPIRED
        assert error.reason == "expired"

    @pytest.mark.parametrize("reason", list(TokenRejectedReason))
    def test_every_reason_has_its_own_message(
        self, reason: TokenRejectedReason
    ) -> None:
        """No reason borrows the sentence of the generic one."""
        message = str(TokenRejectedError(reason))

        assert message.endswith(".")
        assert (reason is TokenRejectedReason.INVALID) == (
            message == "The token is not valid."
        )

    def test_a_missing_core_says_what_to_install(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The extra is named, so the fix is in the message."""
        monkeypatch.setitem(sys.modules, "grelmicro_core", None)

        with pytest.raises(DependencyNotFoundError, match="grelmicro-core"):
            build()


class TestClaims:
    """The claims the verifier hands back, and the scopes they grant."""

    def test_scopes_split_a_string_on_whitespace(self) -> None:
        """A scope claim is a space-delimited list, per RFC 6749."""
        claims = build().verify(issue(scope="a  b\tc"))

        assert claims.scopes == frozenset({"a", "b", "c"})

    def test_scopes_read_an_array_of_strings(self) -> None:
        """Okta writes `scp` as an array."""
        claims = build().verify(issue(scope=None, scp=["a", "b"]))

        assert claims.scopes == frozenset({"a", "b"})

    def test_scp_is_read_when_scope_is_absent(self) -> None:
        """Microsoft Entra ID writes `scp` as a string."""
        claims = build().verify(issue(scope=None, scp="a b"))

        assert claims.scopes == frozenset({"a", "b"})

    def test_the_first_claim_present_decides(self) -> None:
        """A `scope` of the wrong shape grants nothing, even beside `scp`."""
        claims = build().verify(issue(scope=42, scp="a"))

        assert claims.scopes == frozenset()

    @pytest.mark.parametrize("scope", [42, True, ["a", 1], {"a": "b"}])
    def test_a_claim_of_the_wrong_shape_grants_nothing(
        self,
        scope: Any,  # noqa: ANN401
    ) -> None:
        """Only a string or an array of strings grants a scope."""
        assert build().verify(issue(scope=scope)).scopes == frozenset()

    def test_no_scope_claim_grants_nothing(self) -> None:
        """A token that carries no scope claim is granted none."""
        assert build().verify(issue(scope=None)).scopes == frozenset()

    def test_the_claims_to_read_can_be_chosen(self) -> None:
        """A provider that writes `permissions` is read from there."""
        verifier = build(scope_claims=["permissions"])

        claims = verifier.verify(issue(permissions=["orders:read"]))

        assert claims.scopes == frozenset({"orders:read"})

    def test_a_single_claim_name_needs_no_list(self) -> None:
        """The factory takes one name the way it takes one audience."""
        verifier = JWTVerifier.keys(
            JWTKey.pem(SIGNER.public_pem("RS256"), algorithm="RS256"),
            audience=AUDIENCE,
            scope_claims="permissions",
        )

        claims = verifier.verify(issue(permissions="orders:write"))

        assert claims.scopes == frozenset({"orders:write"})

    def test_an_empty_list_of_scope_claims_is_refused(self) -> None:
        """A policy that reads no claim would grant no scope to anyone."""
        with pytest.raises(ValidationError, match="scope_claims"):
            JWTKeysConfig(
                keys=[
                    JWTKey.pem(SIGNER.public_pem("RS256"), algorithm="RS256")
                ],
                audience=AUDIENCE,
                scope_claims=[],
            )

    def test_the_claims_answer_for_the_caller(self) -> None:
        """A verified token is a `Principal`, and reads as Starlette's user."""
        claims = build().verify(issue())
        principal: Principal = claims

        assert principal.is_authenticated is True
        assert principal.subject == "user-1"
        assert principal.claims["jti"] == "token-1"
        assert claims.identity == claims.display_name == "user-1"

    def test_a_token_with_no_subject_is_rejected(self) -> None:
        """RFC 9068 requires `sub` of an access token, and a caller is keyed by it."""
        payload = claims()
        del payload["sub"]

        with pytest.raises(TokenRejectedError) as missing:
            build().verify(
                SIGNER.token(payload, algorithm="RS256", header=None)
            )
        with pytest.raises(TokenRejectedError) as empty:
            build().verify(issue(sub=None))

        assert missing.value.reason == "missing-claim"
        assert empty.value.reason == "missing-claim"

    def test_claims_with_no_subject_read_as_an_empty_identity(self) -> None:
        """Starlette reads these as strings, so a missing subject is empty."""
        verified = replace(build().verify(issue()), subject=None)

        assert verified.identity == ""
        assert verified.display_name == ""

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"sub": 42}, "missing-claim"),
            ({"jti": 7}, "malformed"),
            ({"iat": "yesterday"}, "invalid"),
            ({"iat": True}, "invalid"),
        ],
    )
    def test_a_registered_claim_of_the_wrong_type_is_rejected(
        self,
        overrides: dict[str, Any],
        reason: str,
    ) -> None:
        """RFC 7519 makes `sub` and `jti` strings and `iat` a number of seconds."""
        with pytest.raises(TokenRejectedError) as caught:
            build().verify(issue(**overrides))

        assert caught.value.reason == reason

    def test_a_token_with_no_issue_time_verifies(self) -> None:
        """`iat` is optional, so a token without one is read as having none."""
        assert build().verify(issue(iat=None)).issued_at is None

    def test_a_token_issued_in_the_future_is_not_yet_valid(self) -> None:
        """An `iat` past now and the leeway is refused, as an `nbf` there is."""
        issued = int(time.time()) + HOUR

        with pytest.raises(TokenRejectedError) as caught:
            build().verify(issue(iat=issued))

        assert caught.value.reason == "not-yet-valid"
        assert (
            build(leeway=2 * HOUR).verify(issue(iat=issued)).issued_at == issued
        )

    def test_an_issue_time_exactly_at_the_leeway_verifies(
        self, frozen: list[float]
    ) -> None:
        """Only an `iat` past now and the leeway is in the future."""
        frozen[0] = float(int(frozen[0]))
        issued = int(frozen[0]) + SKEW

        result = build(leeway=SKEW).verify(issue(iat=issued))

        assert result.issued_at == issued

    def test_a_fractional_time_reads_as_whole_seconds(self) -> None:
        """`expires_at` and `issued_at` round a fraction down, `claims` keeps it."""
        now = int(time.time())

        result = build().verify(issue(iat=now - 0.5, exp=now + HOUR + 0.5))

        assert result.issued_at == now - 1
        assert type(result.issued_at) is int
        assert result.expires_at == now + HOUR
        assert type(result.expires_at) is int
        assert result.claims["iat"] == now - 0.5
        assert result.claims["exp"] == now + HOUR + 0.5


class TestEnvironment:
    """Settings a deployment supplies, and the ones only code may choose."""

    @staticmethod
    def key() -> JWTKey:
        """Return the suite's RSA key, built the way a caller builds one."""
        return JWTKey.pem(SIGNER.public_pem("RS256"), algorithm="RS256")

    def test_the_environment_says_whose_tokens_to_trust(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A deployment names the audience and the issuer."""
        monkeypatch.setenv("GREL_ENV_LOAD", "1")
        monkeypatch.setenv("GREL_JWTVERIFIER_AUDIENCE", AUDIENCE)
        monkeypatch.setenv("GREL_JWTVERIFIER_ISSUER", ISSUER)

        verifier = JWTVerifier.keys(self.key())

        assert verifier.config.audience == [AUDIENCE]
        assert verifier.config.issuer == [ISSUER]
        assert verifier.verify(issue()).subject == "user-1"

    def test_a_list_is_written_with_commas_or_as_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both forms an operator writes by hand read the same."""
        monkeypatch.setenv("GREL_ENV_LOAD", "1")
        monkeypatch.setenv(
            "GREL_JWTVERIFIER_AUDIENCE", f'["other-api", "{AUDIENCE}"]'
        )
        monkeypatch.setenv("GREL_JWTVERIFIER_REQUIRED", "exp, jti")

        verifier = JWTVerifier.keys(self.key())

        assert verifier.config.audience == ["other-api", AUDIENCE]
        assert verifier.config.required == ["exp", "jti"]

    def test_a_keyword_wins_over_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What the code says is what runs."""
        monkeypatch.setenv("GREL_ENV_LOAD", "1")
        monkeypatch.setenv("GREL_JWTVERIFIER_AUDIENCE", "other-api")

        verifier = JWTVerifier.keys(self.key(), audience=AUDIENCE)

        assert verifier.config.audience == [AUDIENCE]

    def test_an_audience_nobody_supplies_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Left to the environment, the audience is still required."""
        monkeypatch.setenv("GREL_ENV_LOAD", "1")

        with pytest.raises(SettingsValidationError, match="audience"):
            JWTVerifier.keys(self.key())

    def test_only_code_answers_to_no_audience(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`None` in code wins over a variable naming an audience."""
        monkeypatch.setenv("GREL_ENV_LOAD", "1")
        monkeypatch.setenv("GREL_JWTVERIFIER_AUDIENCE", AUDIENCE)

        verifier = JWTVerifier.keys(self.key(), audience=None)

        assert verifier.config.audience is None

    def test_no_variable_turns_the_audience_check_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty variable is refused rather than read as no audience."""
        monkeypatch.setenv("GREL_ENV_LOAD", "1")
        monkeypatch.setenv("GREL_JWTVERIFIER_AUDIENCE", "")

        with pytest.raises(SettingsValidationError, match="audience"):
            JWTVerifier.keys(self.key())

    def test_a_named_verifier_reads_its_own_prefix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A second verifier is addressed by its name."""
        monkeypatch.setenv("GREL_ENV_LOAD", "1")
        monkeypatch.setenv("GREL_JWTVERIFIER_AUDIENCE", "default-api")
        monkeypatch.setenv("GREL_JWTVERIFIER_PARTNER_AUDIENCE", AUDIENCE)

        partner = JWTVerifier.keys(self.key(), name="partner")

        assert partner.config.audience == [AUDIENCE]

    def test_a_named_verifier_never_reads_the_kind_prefix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One verifier's trust settings never reach another."""
        monkeypatch.setenv("GREL_ENV_LOAD", "1")
        monkeypatch.setenv("GREL_JWTVERIFIER_AUDIENCE", AUDIENCE)

        with pytest.raises(SettingsValidationError, match="audience"):
            JWTVerifier.keys(self.key(), name="partner")

    @pytest.mark.parametrize("factory", FACTORIES)
    def test_env_load_false_reads_nothing(
        self,
        factory: Callable[..., JWTVerifier],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The per-call switch wins over the process-wide flag."""
        monkeypatch.setenv("GREL_ENV_LOAD", "1")
        monkeypatch.setenv("GREL_JWTVERIFIER_LEEWAY", "30")

        verifier = factory(audience=AUDIENCE, env_load=False)

        assert verifier.config.leeway == 0

    @pytest.mark.parametrize(
        ("factory", "settings"),
        [
            pytest.param(FACTORIES[0].values[0], POLICY, id="keys"),
            pytest.param(
                FACTORIES[1].values[0],
                {**POLICY, **PUBLISHING, "issuer": [ISSUER]},
                id="jwks",
            ),
            pytest.param(
                FACTORIES[2].values[0], {**POLICY, **PUBLISHING}, id="discover"
            ),
        ],
    )
    def test_every_keyword_reaches_the_config(
        self, factory: Callable[..., JWTVerifier], settings: dict[str, Any]
    ) -> None:
        """Each setting named in code is the one the verifier runs with."""
        verifier = factory(
            audience=AUDIENCE, env_load=False, name="tuned", **settings
        )

        assert verifier.name == "tuned"
        assert {
            setting: getattr(verifier.config, setting) for setting in settings
        } == settings

    async def test_a_mounted_file_resizes_the_cache_and_nothing_else(
        self,
    ) -> None:
        """A file tunes what a verification costs, never whose tokens pass."""
        verifier = JWTVerifier.keys(
            self.key(), audience=AUDIENCE, name="reloaded"
        )

        await reconfigure_all(
            {
                "GREL_JWTVERIFIER_RELOADED_CACHE_SIZE": "7",
                "GREL_JWTVERIFIER_RELOADED_AUDIENCE": "other-api",
                "GREL_JWTVERIFIER_RELOADED_LEEWAY": "600",
            }
        )

        assert verifier.config.cache_size == 7  # noqa: PLR2004
        assert verifier._cache_size == 7  # noqa: PLR2004
        assert verifier.config.audience == [AUDIENCE]
        assert verifier.config.leeway == 0

    def test_a_verifier_from_a_config_is_never_reloaded(self) -> None:
        """The declarative door is the whole truth, so no file reaches it."""
        verifier = JWTVerifier.from_config(
            JWTKeysConfig(keys=[self.key()], audience=AUDIENCE)
        )

        assert verifier._env_prefix is None

    def test_the_signature_says_the_audience_is_left_unset(self) -> None:
        """The default an editor and the API reference show reads as a name."""
        parameters = inspect.signature(JWTVerifier.jwks).parameters

        assert repr(parameters["audience"].default) == "UNSET"

    async def test_turning_the_cache_off_stops_answering_from_memory(
        self,
    ) -> None:
        """A live `cache_size` of zero drops what is already cached."""
        verifier = JWTVerifier.keys(self.key(), audience=AUDIENCE)
        token = issue()
        first = verifier.verify(token)

        await verifier.reconfigure(
            verifier.config.model_copy(update={"cache_size": 0})
        )

        assert verifier.verify(token) is not first

    async def test_a_reload_never_changes_whose_tokens_pass(self) -> None:
        """A config handed to reconfigure with a new audience is refused."""
        verifier = JWTVerifier.keys(self.key(), audience=AUDIENCE)
        changed = verifier.config.model_copy(update={"audience": ["other-api"]})

        with pytest.raises(ValueError, match="audience"):
            await verifier.reconfigure(changed)

        assert verifier.config.audience == [AUDIENCE]
