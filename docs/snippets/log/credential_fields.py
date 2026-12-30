"""Example: with masking turned on, a field named after a credential is masked."""

import logging

from grelmicro.log import configure

configure(format="json", credential_masking_enabled=True)

logging.getLogger(__name__).info(
    "login", extra={"user": "ada", "password": "example-value"}
)
