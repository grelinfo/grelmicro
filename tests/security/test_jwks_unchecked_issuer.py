"""A verifier on a published key set with no issuer, and the 0.47.0 refusal.

A key set many tenants share, such as one an identity provider publishes
for every tenant, signs tokens of every issuer. A verifier with no `issuer=`
accepts all of them. From 0.47.0 it raises `SettingsValidationError`. Until
then it warns once, where it is built. `issuer=[]` keeps it unchecked on
purpose, and a verifier on keys held in code, or one that discovers its
issuer, is not affected.
"""

import warnings

import pytest

from grelmicro.errors import Grelmicro047Warning
from grelmicro.security import JWKSConfig, JWTKey, JWTVerifier
from tests._warnings import first_warning, without_resource_warnings

pytestmark = [pytest.mark.timeout(10)]

URL = "https://idp.example.com/jwks"
AUDIENCE = "orders-api"
ISSUER = "https://idp.example.com/"


def test_a_key_set_with_no_issuer_warns_once_at_the_caller() -> None:
    """`jwks()` with no issuer warns at the line that built it."""
    with pytest.warns(Grelmicro047Warning) as caught:
        JWTVerifier.jwks(URL, audience=AUDIENCE, env_load=False)

    assert len(without_resource_warnings(caught)) == 1
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert "`JWTVerifier 'default'`" in message
    assert "from 0.47.0" in message
    assert "any issuer" in message
    assert "`issuer=[]`" in message
    assert first_warning(caught, Grelmicro047Warning).filename == __file__


def test_a_config_with_no_issuer_warns() -> None:
    """`from_config` warns for a key set config that names no issuer."""
    config = JWKSConfig(url=URL, audience=[AUDIENCE])

    with pytest.warns(Grelmicro047Warning, match="`JWTVerifier 'partners'`"):
        JWTVerifier.from_config(config, name="partners")


@pytest.mark.parametrize("issuer", [ISSUER, [ISSUER], []])
def test_an_issuer_given_in_code_does_not_warn(issuer: str | list[str]) -> None:
    """An issuer, or `issuer=[]` to accept any on purpose, stays silent."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        JWTVerifier.jwks(URL, audience=AUDIENCE, issuer=issuer, env_load=False)
        JWTVerifier.from_config(
            JWKSConfig(url=URL, audience=[AUDIENCE], issuer=issuer)
        )


def test_an_issuer_from_the_environment_does_not_warn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GREL_JWTVERIFIER_ISSUER` names the issuer as well as code does."""
    monkeypatch.setenv("GREL_JWTVERIFIER_ISSUER", ISSUER)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        JWTVerifier.jwks(URL, audience=AUDIENCE)


def test_keys_held_in_code_and_discovery_do_not_warn() -> None:
    """Keys in code are yours, and discovery always checks its issuer."""
    key = JWTKey.secret(b"s" * 32, algorithm="HS256")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        JWTVerifier.keys(key, audience=AUDIENCE, env_load=False)
        JWTVerifier.discover(ISSUER, audience=AUDIENCE, env_load=False)
