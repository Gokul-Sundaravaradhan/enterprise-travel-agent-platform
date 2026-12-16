"""Opaque identifiers for tenants and users.

Rows are keyed by a random UUID in the database. At every boundary that leaves it (the REST API, and later tokens,
audit records and agent memory scopes) the identifier is a **prefixed string**: ``usr_<32 hex>`` for a user and
``ten_<32 hex>`` for a tenant. The prefix stops one kind of ID being used where another is expected, and nothing in
either form reveals or depends on a value a person can edit (an email address, a name).

Parsing is strict and returns ``None`` for anything malformed, so callers can answer a bad ID and an unknown ID
identically.
"""

import re
import uuid
from typing import Optional

USER_PREFIX = "usr_"
TENANT_PREFIX = "ten_"

_HEX32 = re.compile(r"[0-9a-f]{32}")


def _format(prefix: str, value: uuid.UUID) -> str:
    return prefix + value.hex


def _parse(prefix: str, text: object) -> Optional[uuid.UUID]:
    if not isinstance(text, str) or not text.startswith(prefix):
        return None
    digits = text[len(prefix) :]
    if not _HEX32.fullmatch(digits):
        return None
    return uuid.UUID(hex=digits)


def format_user_id(value: uuid.UUID) -> str:
    """``usr_`` followed by the 32 lowercase hex digits of the UUID."""
    return _format(USER_PREFIX, value)


def parse_user_id(text: object) -> Optional[uuid.UUID]:
    """The UUID behind a ``usr_`` ID, or None if the text is not exactly such an ID."""
    return _parse(USER_PREFIX, text)


def format_tenant_id(value: uuid.UUID) -> str:
    """``ten_`` followed by the 32 lowercase hex digits of the UUID."""
    return _format(TENANT_PREFIX, value)


def parse_tenant_id(text: object) -> Optional[uuid.UUID]:
    """The UUID behind a ``ten_`` ID, or None if the text is not exactly such an ID."""
    return _parse(TENANT_PREFIX, text)
