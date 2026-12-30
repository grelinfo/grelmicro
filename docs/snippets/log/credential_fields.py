"""Example: a field named after a credential is masked."""

import logging

from grelmicro.log import configure

configure(format="json")

password = "s3cret"  # noqa: S105 - an example credential
logging.getLogger(__name__).info(
    "login", extra={"user": "ada", "password": password}
)
