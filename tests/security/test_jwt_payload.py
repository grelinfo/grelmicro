"""How `JWTVerifier` reads the payload of a token whose signature verified.

Every token here is correctly signed, so what decides is the payload alone:
the JSON it holds, the numbers in it, and keys that appear twice. A refusal
must come with the same reason whatever reads the JSON, and the claims a
service gets must be the values pydantic reads from the same bytes.
"""

from __future__ import annotations

import importlib
from typing import Any, Final

import pytest
from pydantic_core import from_json

from grelmicro.security import (
    JWTKey,
    JWTKeysConfig,
    JWTVerifier,
    TokenRejectedError,
)
from tests.security.jwt_signing import Signer, b64u, b64u_json

AUDIENCE: Final = "grelmicro-api"
ISSUER: Final = "https://auth.grel.info/"
SIGNER: Final = Signer()
CORE: Any = importlib.import_module("grelmicro_core")
EXPIRES: Final = 4_102_444_800
"""2100-01-01, fixed so the test IDs that hold it are the same in every worker."""
BASE: Final = (
    f'"iss":"{ISSUER}","sub":"victim","aud":"{AUDIENCE}","exp":{EXPIRES}'
)


def verifier(**options: Any) -> JWTVerifier:  # noqa: ANN401
    """Return a verifier for HS256 tokens signed by `SIGNER`."""
    options.setdefault("audience", [AUDIENCE])
    options.setdefault("issuer", [ISSUER])
    return JWTVerifier.from_config(
        JWTKeysConfig(
            keys=[JWTKey(algorithm="HS256", key=SIGNER.public_pem("HS256"))],
            **options,
        )
    )


def signed(payload: str | bytes) -> str:
    """Return a correctly signed token carrying `payload` byte for byte."""
    raw = (
        payload.encode("utf-8", "surrogatepass")
        if isinstance(payload, str)
        else payload
    )
    message = f"{b64u_json({'alg': 'HS256', 'typ': 'JWT'})}.{b64u(raw)}"
    signature = SIGNER.signature("HS256", message.encode())
    return f"{message}.{b64u(signature)}"


def with_exp(value: str) -> str:
    """Return a claim set whose `exp` is the JSON text `value`."""
    return (
        f'{{"iss":"{ISSUER}","sub":"victim","aud":"{AUDIENCE}","exp":{value}}}'
    )


def refusal(payload: str | bytes, subject: JWTVerifier | None = None) -> str:
    """Assert the token carrying `payload` is refused, and return why."""
    with pytest.raises(TokenRejectedError) as caught:
        (subject or verifier()).verify(signed(payload))
    return caught.value.reason


def accepted(payload: str) -> dict[str, Any]:
    """Return the claims of the token carrying `payload`, as a plain dict."""
    return dict(verifier().verify(signed(payload)).claims)


class TestDuplicateRegisteredClaims:
    """A registered claim written twice is refused, whichever comes last.

    Two readers of one token that keep different copies of `exp` disagree on
    when it expires. Refusing the token leaves nothing to disagree on.
    """

    @pytest.mark.parametrize(
        ("name", "second"),
        [
            ("exp", "1"),
            ("nbf", "1"),
            ("iss", '"https://evil/"'),
            ("aud", '"other"'),
            ("sub", '"admin"'),
        ],
    )
    def test_a_repeated_registered_claim_is_malformed(
        self, name: str, second: str
    ) -> None:
        """The repeated copy can come before or after the first one."""
        first = f'"{name}":1,' if name == "nbf" else ""
        assert refusal(f'{{{first}{BASE},"{name}":{second}}}') == "malformed"

    def test_an_earlier_copy_is_refused_too(self) -> None:
        """A valid `exp` written last does not rescue an expired one first."""
        payload = f'{{"exp":1,{BASE}}}'

        assert refusal(payload) == "malformed"

    def test_a_repeated_custom_claim_keeps_the_last_copy(self) -> None:
        """Only the registered claims are guarded, as RFC 7519 lets a parser do."""
        assert (
            accepted(f'{{{BASE},"role":"user","role":"admin"}}')["role"]
            == "admin"
        )

    def test_a_repeated_nested_key_keeps_the_last_copy(self) -> None:
        """Nested objects follow the same rule."""
        claims = accepted(f'{{{BASE},"x":{{"a":1,"a":2}}}}')

        assert dict(claims["x"]) == {"a": 2}


class TestNumericDates:
    """`exp` and `nbf`, read the way `jsonwebtoken` reads a NumericDate."""

    @pytest.mark.parametrize("value", ["1e400", "-1e400", "NaN", "Infinity"])
    def test_a_number_json_cannot_hold_is_malformed(self, value: str) -> None:
        """Out of range or not a number is not JSON, so the payload is malformed."""
        assert refusal(with_exp(value)) == "malformed"

    @pytest.mark.parametrize(
        "value",
        ["18446744073709551616", "1.9e19", "1e300", "-1", "true", "null"],
    )
    def test_an_expiry_outside_an_unsigned_64_bit_number_is_missing(
        self, value: str
    ) -> None:
        """A required `exp` that cannot be read as a NumericDate is missing."""
        assert refusal(with_exp(value)) == "missing-claim"

    @pytest.mark.parametrize(
        "value", ["18446744073709551615", "1e19", f"{EXPIRES}.7"]
    )
    def test_an_expiry_inside_the_range_is_read(self, value: str) -> None:
        """The largest unsigned 64-bit number and a fraction both read."""
        claims = verifier().verify(signed(with_exp(value)))
        whole = int(value) if value.isdigit() else int(float(value))

        assert claims.expires_at == whole

    @pytest.mark.parametrize("value", ["-0.0", "1.5e9"])
    def test_an_expiry_in_the_past_is_expired(self, value: str) -> None:
        """Negative zero reads as zero, and a float in the past has passed."""
        assert refusal(with_exp(value)) == "expired"

    def test_a_start_that_is_not_a_number_is_invalid(self) -> None:
        """An `nbf` that is present must be a NumericDate."""
        assert refusal(f'{{{BASE},"nbf":"soon"}}') == "invalid"

    def test_a_fractional_start_in_the_past_passes(self) -> None:
        """A fraction is allowed in `nbf` as in `exp`."""
        assert accepted(f'{{{BASE},"nbf":1.5}}')["nbf"] == from_json("1.5")


class TestJsonSyntax:
    """The payload must be one JSON object and nothing else."""

    @pytest.mark.parametrize(
        "payload",
        [
            "",
            "[]",
            "[1]",
            f'[{EXPIRES},0,"victim","{ISSUER}","{AUDIENCE}"]',
            '"a"',
            "1",
            "null",
            "true",
            f"{{{BASE},}}",
            f"{{{BASE}}} x",
            f"\ufeff{{{BASE}}}",
            f'{{{BASE},"s":"a\x01b"}}',
            f'{{{BASE},"s":"\\ud800"}}',
            f'{{{BASE},"s":"\\udc00"}}',
            f'{{{BASE},"f":1e400}}',
            f'{{{BASE},"f":-1e400}}',
            f'{{{BASE},"f":[{{"g":1e400}}]}}',
            f'{{{BASE},"f":NaN}}',
        ],
    )
    def test_a_payload_that_is_not_one_object_is_malformed(
        self, payload: str
    ) -> None:
        """Arrays, scalars, trailing text, a BOM and lone surrogates."""
        assert refusal(payload) == "malformed"

    def test_invalid_utf8_is_malformed(self) -> None:
        """JSON text is UTF-8."""
        payload = f'{{{BASE},"s":"'.encode() + b'\xff"}'

        assert refusal(payload) == "malformed"

    def test_whitespace_around_the_object_is_allowed(self) -> None:
        """RFC 8259 allows insignificant whitespace."""
        assert accepted(f"  {{{BASE}}}\n")["sub"] == "victim"

    def test_nesting_up_to_126_levels_is_read(self) -> None:
        """A claim nested deeply, but within the limit, still reads."""
        assert "d" in accepted(f'{{{BASE},"d":{"[" * 126}{"]" * 126}}}')

    @pytest.mark.parametrize("depth", [127, 128, 1000])
    def test_nesting_past_the_limit_is_malformed(self, depth: int) -> None:
        """Deep nesting costs stack, and is refused before it is built."""
        payload = f'{{{BASE},"d":{"[" * depth}{"]" * depth}}}'

        assert refusal(payload) == "malformed"


class TestClaimValues:
    """The claims a service gets are what pydantic reads from the payload."""

    @pytest.mark.parametrize(
        "value",
        [
            "123456789012345678901234567890",
            "-123456789012345678901234567890",
            "9223372036854775808",
            "0.1",
            "1.0",
            "1e-400",
            '"Zürich ☕"',
            '"\\ud83d\\ude00"',
        ],
    )
    def test_a_claim_reads_as_pydantic_reads_it(self, value: str) -> None:
        """An integer of any size stays an exact `int`."""
        assert accepted(f'{{{BASE},"n":{value}}}')["n"] == from_json(value)

    def test_an_escaped_key_reads_as_its_text(self) -> None:
        """An escaped key reads as the text it spells."""
        assert accepted(f'{{{BASE},"\\u0072ole":"x"}}')["role"] == "x"


class TestReader:
    """The core hands the payload to a reader, and checks what it returns."""

    @staticmethod
    def core(reader: Any) -> Any:  # noqa: ANN401
        """Return a core verifier for `SIGNER`'s HS256 key, with `reader`."""
        return CORE.Verifier(
            [(None, "HS256", SIGNER.public_pem("HS256"), "pem")],
            audience=[AUDIENCE],
            issuer=[ISSUER],
            required=["exp", "sub"],
            reader=reader,
        )

    def test_a_reader_that_fails_makes_the_payload_malformed(self) -> None:
        """A reader that disagrees with the core ends as a refusal, not an error."""

        def fail(_payload: bytes) -> Any:  # noqa: ANN401
            raise ValueError

        with pytest.raises(CORE.CoreVerificationError) as caught:
            self.core(fail).verified_claims(signed(f"{{{BASE}}}"))

        assert caught.value.args[0] == "malformed"

    def test_a_reader_failing_for_another_reason_raises_that_error(
        self,
    ) -> None:
        """Only a payload the reader refuses is malformed, not a crash."""

        def fail(_payload: bytes) -> Any:  # noqa: ANN401
            raise MemoryError

        with pytest.raises(MemoryError):
            self.core(fail).verified_claims(signed(f"{{{BASE}}}"))

    def test_claims_that_are_not_a_dict_are_malformed(self) -> None:
        """The claims a reader returns must be an object."""
        with pytest.raises(CORE.CoreVerificationError) as caught:
            self.core(list).verified_claims(signed(f"{{{BASE}}}"))

        assert caught.value.args[0] == "malformed"

    def test_the_claims_checked_are_the_claims_returned(self) -> None:
        """The dict the reader built is the one the caller gets."""
        built: list[Any] = []

        def read(payload: bytes) -> Any:  # noqa: ANN401
            built.append(from_json(payload))
            return built[-1]

        assert (
            self.core(read).verified_claims(signed(f"{{{BASE}}}")) is built[0]
        )

    def test_a_verifier_without_a_reader_refuses_to_read(self) -> None:
        """`verified_claims` needs the reader the verifier was built with."""
        with pytest.raises(ValueError, match="without a reader"):
            self.core(None).verified_claims(signed(f"{{{BASE}}}"))

    def test_verify_still_builds_the_claims_for_older_releases(self) -> None:
        """Older grelmicro releases call `verify`, which reads the claims itself."""
        core = self.core(None)

        assert core.verify(signed(f"{{{BASE}}}"))["sub"] == "victim"
        with pytest.raises(CORE.CoreVerificationError) as caught:
            core.verify(signed(with_exp("1")))
        assert caught.value.args[0] == "expired"
