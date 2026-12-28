"""Tests for the one credential-name rule and for what describe() shows by it.

The rule masks every name a credential goes by and leaves the clear
harmless ones readable. Every grelmicro config field whose name reads as a
credential is a secret type or carries the internal public mark.
"""

from __future__ import annotations

import importlib
import pkgutil
import warnings
from types import SimpleNamespace
from typing import Annotated, Any, Literal, get_args, get_origin

import pytest
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    Field,
    Secret,
    SecretBytes,
    SecretStr,
)

import grelmicro
from grelmicro._config_report import PUBLIC, _public_fields
from grelmicro._describe import _config_of
from grelmicro._redact import is_credential_name, redact_text, redact_url
from grelmicro.types import SecretUrl

_SECRET = "hunter2SECRET"

_CREDENTIAL_NAMES = (
    "password",
    "db_password",
    "client_secret",
    "api_key",
    "access_token",
    "jwt",
    "seed",
    "totp_seed",
    "mfa_seed",
    "otp_seed",
    "pin",
    "pepper",
    "hmac",
    "hmac_key",
    "recovery_codes",
    "backup_codes",
    "kubeconfig",
    "slack_webhook_url",
    "webhook_url",
    "csrf_token",
    "csrf",
    "conn_string",
    "connection_string",
    "private_key",
    "passphrase",
)

_HARMLESS_NAMES = (
    "author",
    "authors",
    "authority",
    "oauth_issuer",
    "primary_key",
    "foreign_key",
    "tokenizer",
    "monkey",
    "keyboard",
    "compass",
    "region",
)
"""Names that hold no credential word, or only a reviewed harmless one."""

_HARMLESS_NUMBER_NAMES = (
    "max_tokens",
    "max_keys",
    "token_ttl",
    "session_ttl",
    "key_size",
    "webhook_timeout",
    "secret_length",
    "is_secret",
)
"""Names of a field that cannot hold text, shown by the looser rule."""

_TEXT_NAMES_STILL_MASKED = (
    "oauth",
    "oauth_data",
    "oauth_hash",
    "oauth_header",
    "oauth_value",
    "oauth_private",
    "oauth_private_key",
    "db_oauth_issuer",
    "secret_id",
    "authorization_code",
    "proxy_authorization",
    "api_authorization",
    "is_secret",
    "use_token",
    "token_param",
    "password_user",
    "use_password",
    "allow_pass",
    "token_endpoint",
    "cookie_name",
    "key_id",
    "secrets_dir",
    "session_id",
    "device_code",
    "code_verifier",
    "mfa_code",
    "otp_code",
    "access_code",
    "invite_code",
    "magic_link",
    "reset_link",
    "signing_key_url",
    "service_account_json",
    "api_key_name",
)
"""Names a text field may carry a credential under, whatever word sits around it."""


@pytest.mark.parametrize("name", _TEXT_NAMES_STILL_MASKED)
def test_a_public_word_never_unmasks_a_text_field(name: str) -> None:
    """A last word such as `id` or a first word such as `use` keeps a text field masked."""
    assert is_credential_name(name)


@pytest.mark.parametrize("name", _HARMLESS_NUMBER_NAMES)
def test_a_number_field_named_for_a_credential_count_is_shown(
    name: str,
) -> None:
    """A field that cannot hold text shows when its name counts or times a credential."""
    assert not is_credential_name(name, holds_text=False)


def test_a_number_pin_stays_masked() -> None:
    """A PIN is a number, so a numeric `pin` stays masked."""
    assert is_credential_name("pin", holds_text=False)
    assert is_credential_name("card_pin", holds_text=False)


@pytest.mark.parametrize("name", _CREDENTIAL_NAMES)
def test_a_credential_name_reads_as_one(name: str) -> None:
    """Every name a credential goes by is masked."""
    assert is_credential_name(name)


@pytest.mark.parametrize("name", _HARMLESS_NAMES)
def test_a_harmless_name_is_shown(name: str) -> None:
    """A name that says what a credential is, or counts them, is no credential."""
    assert not is_credential_name(name)


def _describe(model: BaseModel) -> Any:  # noqa: ANN401
    return _config_of(SimpleNamespace(_config=model))


def test_describe_masks_an_int_pin() -> None:
    """An `int` is masked by its name: a PIN is a number."""

    class Config(BaseModel):
        pin: int = 4821

    assert _describe(Config()) == {"pin": "***"}


def test_describe_shows_a_bool_or_literal_whatever_its_name() -> None:
    """A switch or a choice holds no credential, whatever its name says."""

    class Config(BaseModel):
        auth: bool = True
        secret_store: Literal["vault", "env"] = "vault"

    assert _describe(Config()) == {"auth": True, "secret_store": "vault"}


def test_describe_shows_a_field_marked_public() -> None:
    """The internal public mark shows a field the name rule would mask."""

    class Config(BaseModel):
        token: Annotated[str, PUBLIC] = "X-Token"

    assert _describe(Config()) == {"token": "X-Token"}


@pytest.mark.parametrize(
    "url",
    [
        f"https://hooks.slack.com/services/T0/B0/{_SECRET}",
        f"https://discord.com/api/webhooks/1/{_SECRET}",
        f"https://discordapp.com/api/v10/webhooks/1/{_SECRET}",
    ],
)
def test_a_webhook_url_hides_its_path(url: str) -> None:
    """A webhook URL whose path is the credential shows its host only."""

    class Config(BaseModel):
        notify: str = url

    shown = _describe(Config())

    assert _SECRET not in repr(shown)
    assert _SECRET not in redact_url(url)


@pytest.mark.parametrize(
    "text",
    [
        f"host=db user=app password=ab,{_SECRET}",
        f"host=db password=x&{_SECRET}",
        f"host=db password=x;{_SECRET}",
        f"password='a\\' {_SECRET}' host=db",
        f'password="a\\" {_SECRET}" host=db',
        f"password='unterminated {_SECRET}",
        f"a=1;token={_SECRET};b=2",
        f'{{"api_key": "{_SECRET}"}}',
        f"{{'password': '{_SECRET}'}}",
        f"password: {_SECRET}",
        f"Authorization: Bearer {_SECRET}",
        f"auth=Bearer {_SECRET}",
        f"curl -H 'X-Api-Key: {_SECRET}'",
    ],
    ids=[
        "comma",
        "ampersand",
        "semicolon",
        "quoted",
        "double-quoted",
        "unterminated",
        "pair-in-value",
        "json",
        "dict-repr",
        "yaml",
        "header",
        "bearer",
        "curl-header",
    ],
)
def test_redact_text_masks_a_libpq_value_to_its_end(text: str) -> None:
    """An unquoted value runs to whitespace; a quoted one past its escapes."""
    assert _SECRET not in redact_text(text)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (f"/callback?code={_SECRET}&state=xyz", "/callback?code=***&state=xyz"),
        (
            f"https://h/cb?code={_SECRET}&state=xyz",
            "https://h/cb?code=***&state=xyz",
        ),
        ("host=db port=5432", "host=db port=5432"),
        (
            '{"region": "eu", "mode": "fast"}',
            '{"region": "eu", "mode": "fast"}',
        ),
        ("https://h:8443/x", "https://h:8443/x"),
        ("basic authentication is off", "basic authentication is off"),
        ("host='db 1' port=5432", "host='db 1' port=5432"),
    ],
)
def test_redact_text_keeps_the_other_query_parameters(
    text: str, shown: str
) -> None:
    """In a URL query the value stops at the next parameter."""
    assert redact_text(text) == shown


# --- Every grelmicro config field ------------------------------------------


def _holds_secret(
    annotation: object, seen: frozenset[type] = frozenset()
) -> bool:
    """Return whether `annotation` is, holds or nests a secret type."""
    origin = get_origin(annotation) or annotation
    if isinstance(origin, type):
        if issubclass(origin, (Secret, SecretStr, SecretBytes, SecretUrl)):
            return True
        if issubclass(origin, BaseModel) and origin not in seen:
            return any(
                _holds_secret(info.annotation, seen | {origin})
                for info in origin.model_fields.values()
            )
    return any(_holds_secret(arg, seen) for arg in get_args(annotation))


_FEWEST_CONFIG_CLASSES = 50
"""Fewer config classes than this means the walk missed the package."""


def _config_classes() -> list[type[BaseModel]]:
    found: dict[str, type[BaseModel]] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for module in pkgutil.walk_packages(grelmicro.__path__, "grelmicro."):
            try:
                loaded = importlib.import_module(module.name)
            except ImportError:
                continue
            for value in vars(loaded).values():
                if (
                    isinstance(value, type)
                    and issubclass(value, BaseModel)
                    and value.__module__.startswith("grelmicro")
                ):
                    found[f"{value.__module__}.{value.__qualname__}"] = value
    return [found[key] for key in sorted(found)]


def test_the_walk_finds_grelmicro_config_classes() -> None:
    """The walk below reads the real config classes, not an empty list."""
    assert len(_config_classes()) > _FEWEST_CONFIG_CLASSES


def test_every_credential_looking_config_field_is_secret_or_marked() -> None:
    """A field whose name reads as a credential is a secret type or marked public."""
    offenders = []
    for model in _config_classes():
        public = _public_fields(model.model_construct())
        for name, info in model.model_fields.items():
            numeric = info.annotation in {int, float, int | None, float | None}
            if (
                is_credential_name(name, holds_text=not numeric)
                and not _holds_secret(info.annotation)
                and name not in public
            ):
                offenders.append(
                    f"{model.__module__}.{model.__qualname__}.{name}"
                )

    assert offenders == []


@pytest.mark.parametrize(
    "url",
    [
        f"https://hooks.slack.com:443/services/T0/B0/{_SECRET}",
        f"https://hooks.slack.com/triggers/E0/1/{_SECRET}",
        f"https://hooks.slack.com/workflows/T0/A0/1/{_SECRET}",
        f"https://HOOKS.SLACK.COM./services/T0/B0/{_SECRET}",
        f"https://canary.discord.com/api/webhooks/1/{_SECRET}",
        f"https://outlook.office.com/webhook/{_SECRET}",
        f"https://contoso.webhook.office.com/webhookb2/{_SECRET}",
        f"https://api.telegram.org/bot{_SECRET}/sendMessage",
    ],
    ids=[
        "port",
        "slack-trigger",
        "slack-workflow",
        "trailing-dot",
        "discord-canary",
        "teams",
        "teams-tenant",
        "telegram",
    ],
)
def test_a_capability_url_is_read_by_its_parsed_host(url: str) -> None:
    """The host is compared as a parser reads it, port, case and dot aside."""
    assert _SECRET not in redact_url(url)
    assert _SECRET not in redact_text(url)


@pytest.mark.parametrize(
    "text",
    [
        f"hooks.slack.com/services/T0/B0/{_SECRET}",
        f"\uff48\uff4f\uff4f\uff4b\uff53.slack.com/services/T0/B0/{_SECRET}",
        f"https://\uff48\uff4f\uff4f\uff4b\uff53.slack.com/services/T0/B0/{_SECRET}",
        f"https:\\\\hooks.slack.com\\services\\T0\\B0\\{_SECRET}",
        f"https://hooks%2Eslack.com/services/T0/B0/{_SECRET}",
        f"https://hooks%2eslack%2ecom/services/T0/B0/{_SECRET}",
        f"discord.com/api/webhooks/1/{_SECRET}",
        f"api.telegram.org/bot{_SECRET}/getMe",
    ],
    ids=[
        "no-scheme",
        "fullwidth-no-scheme",
        "fullwidth",
        "backslashes",
        "encoded-dot",
        "encoded-dots-lower",
        "discord-no-scheme",
        "telegram-no-scheme",
    ],
)
def test_a_capability_url_in_config_text_is_read_however_written(
    text: str,
) -> None:
    """A webhook URL in config text masks its path in any spelling of its host."""
    assert _SECRET not in redact_text(text)


@pytest.mark.parametrize(
    "path",
    [
        "//services/T0/B0/{s}",
        "/./services/T0/B0/{s}",
        "/%73ervices/T0/B0/{s}",
        "/SERVICES/T0/B0/{s}",
        "/services/../services/T0/B0/{s}",
    ],
    ids=["double-slash", "dot-segment", "encoded-letter", "upper", "dot-dot"],
)
@pytest.mark.parametrize(
    ("host", "prefix"),
    [
        ("hooks.slack.com", ""),
        ("discord.com", "/api/webhooks/1"),
        ("contoso.webhook.office.com", "/webhookb2"),
        ("api.telegram.org", "/bot"),
    ],
    ids=["slack", "discord", "teams", "telegram"],
)
def test_a_webhook_path_is_read_after_normalizing(
    host: str, prefix: str, path: str
) -> None:
    """A webhook path written with extra slashes, dot segments, escapes or case is masked."""
    if prefix:
        head = {
            "/api/webhooks/1": "API/WEBHOOKS/1/",
            "/webhookb2": "WEBHOOKB2/",
            "/bot": "BOT",
        }[prefix]
        path = path.replace("services/T0/B0/", head).replace(
            "SERVICES/T0/B0/", head
        )
        path = path.replace(
            "%73ervices/T0/B0/", f"%{ord(head[0].lower()):02x}{head[1:]}"
        )
    url = f"https://{host}{path.format(s=_SECRET)}"

    assert _SECRET not in redact_url(url)
    assert _SECRET not in redact_text(url)


@pytest.mark.parametrize(
    "text",
    [
        "post to hooks.slack.com when the build fails",
        "the discord.com server and the api.telegram.org bot list",
    ],
)
def test_a_webhook_host_named_in_text_keeps_the_text(text: str) -> None:
    """A webhook host named in a sentence, with no webhook path, shows as written."""
    assert redact_text(text) == text


def test_a_lookalike_host_keeps_its_path() -> None:
    """Only the webhook domain itself, or a subdomain of it, is read."""
    url = "https://evilhooks.slack.com.example/services/T0/B0/x"
    assert redact_url(url) == url


def test_a_webhook_host_keeps_a_path_outside_its_webhooks() -> None:
    """A webhook domain's other pages keep their path."""
    url = "https://hooks.slack.com/help/getting-started"
    assert redact_url(url) == url


@pytest.mark.parametrize(
    "text",
    [
        f"--password {_SECRET}",
        f"app --db-password '{_SECRET}' --verbose",
        f"mysql -uapp -p{_SECRET} db",
        f"mysqldump -h db -p'{_SECRET}' shop",
        f"--password -{_SECRET}",
        f"java -jar app.jar --spring.datasource.password {_SECRET}",
        f"redis-cli -h cache -a {_SECRET} ping",
        f"valkey-cli -a '{_SECRET}' ping",
        f"sshpass -p {_SECRET} ssh host",
        f"sshpass -p{_SECRET} ssh host",
        f"redis-server --requirepass {_SECRET}",
        f"requirepass {_SECRET}",
        f"  requirepass {_SECRET}",
        f"port 6379\nrequirepass {_SECRET}",
        f"masterauth {_SECRET}",
        f"redis-cli CONFIG SET requirepass {_SECRET}",
        f"redis-cli config set masterauth {_SECRET}",
        f"redis-cli -a{_SECRET}",
        f"mongosh -u app -p {_SECRET}",
        f"docker login -u app -p {_SECRET} registry.example",
        f"podman login -u app -p {_SECRET} registry.example",
        f"sqlcmd -S db -U sa -P {_SECRET}",
        f"az login -u app -p {_SECRET}",
        f"htpasswd -b users.htpasswd app {_SECRET}",
        f"htpasswd -nbB app {_SECRET}",
        f"lftp -u app,{_SECRET} ftp://files.example",
        f"smbclient -U app%{_SECRET} //files/share",
        f"ldapsearch -x -w {_SECRET} -D cn=admin",
    ],
)
def test_redact_text_masks_a_password_flag(text: str) -> None:
    """A command line's password flag is masked, spaced or glued to `-p`."""
    assert _SECRET not in redact_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "--verbose --port 5432",
        "ls -p /tmp",
        "mysql -h db shop",
        "--password --verbose",
        "redis-cli -h cache ping",
        "ssh -p 2222 host",
        "ssh -p 22 host",
        "-p 8080",
        "mkdir -p dir",
        "docker run -p 80:80 nginx",
        "docker login registry.example",
        "curl -u app api.example",
        "tar -P -cf out.tar dir",
        "mongosh --host db; ls -p /tmp",
        "the requirepass option",
        "set masterauth on the replica",
    ],
)
def test_redact_text_keeps_a_plain_command_line(text: str) -> None:
    """A flag that names no credential, and `-p` outside a MySQL client, show."""
    assert redact_text(text) == text


@pytest.mark.parametrize(
    "field",
    [
        Field(validation_alias="DB_PASSWORD"),
        Field(alias="api_token"),
        Field(validation_alias=AliasPath("db", "password")),
        Field(validation_alias=AliasChoices("region", "client_secret")),
        Field(
            validation_alias=AliasChoices("region", AliasPath("auth", "token"))
        ),
    ],
    ids=[
        "validation-alias",
        "alias",
        "alias-path",
        "alias-choices",
        "choice-path",
    ],
)
def test_a_field_read_from_a_credential_name_is_masked(field: object) -> None:
    """A plain field whose input name reads as a credential's is masked."""
    model = type(
        "C",
        (BaseModel,),
        {"__annotations__": {"region": str}, "region": field},
    )
    data: dict[str, object] = {
        "DB_PASSWORD": _SECRET,
        "api_token": _SECRET,
        "client_secret": _SECRET,
    }
    data |= {"db": {"password": _SECRET}, "auth": {"token": _SECRET}}
    config = model.model_validate(data)

    assert _SECRET not in repr(_config_of(SimpleNamespace(_config=config)))


def test_a_field_read_from_a_plain_alias_shows() -> None:
    """A plain field read under a plain alias keeps its value."""
    model = type(
        "C",
        (BaseModel,),
        {
            "__annotations__": {"region": str},
            "region": Field(
                validation_alias=AliasChoices(
                    "REGION", AliasPath("geo", "name")
                )
            ),
        },
    )
    config = model.model_validate({"REGION": "eu-west"})

    assert "eu-west" in repr(_config_of(SimpleNamespace(_config=config)))
