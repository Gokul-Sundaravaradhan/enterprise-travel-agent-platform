"""Keyed hashing and forbidden-content detection for audit records.

The audit trail never stores raw prompts, raw results, secrets or personal data. Where a value must still be
verifiable ("was this the exact argument set that ran?"), it is stored as a **keyed hash**: an HMAC-SHA256 with a
secret pepper. A plain hash of a low-entropy value (a date, an airport code, a seat count) could be recovered by
guessing; the pepper stops that.

The pepper comes from ``AUDIT_HMAC_PEPPER`` (at least 32 bytes). Local development and tests may set
``AUDIT_ALLOW_DEV_KEYS=true`` to use a fixed, publicly known pepper; deployed environments never do.
"""

import hashlib
import hmac
import os
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from common.audit.canonical import canonical_bytes
from common.audit.errors import AuditConfigError, AuditSchemaError

PEPPER_ENV = "AUDIT_HMAC_PEPPER"
ALLOW_DEV_KEYS_ENV = "AUDIT_ALLOW_DEV_KEYS"
MIN_PEPPER_BYTES = 32

# Publicly known and therefore useless as a secret: it exists only so local runs and tests work without setup.
_DEV_PEPPER = b"dev-only-audit-pepper-not-a-secret-0001"

# Object keys that must never appear anywhere in an audit record, at any depth (exact, case-insensitive match).
# Free text is not part of the schema, so even a plausible-looking "message" or "text" key is rejected.
DENY_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "client_secret",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "set_cookie",
        "database_url",
        "dsn",
        "connection_string",
        "email",
        "display_name",
        "prompt",
        "completion",
        "content",
        "body",
        "raw",
        "text",
        "message",
        "payload",
    }
)


def _dev_keys_allowed() -> bool:
    return os.getenv(ALLOW_DEV_KEYS_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def load_pepper() -> bytes:
    """The HMAC pepper from the environment, or the public development pepper when that is explicitly allowed."""
    raw = os.getenv(PEPPER_ENV)
    if raw:
        pepper = raw.encode("utf-8")
        if len(pepper) < MIN_PEPPER_BYTES:
            raise AuditConfigError(f"{PEPPER_ENV} must be at least {MIN_PEPPER_BYTES} bytes")
        return pepper
    if _dev_keys_allowed():
        return _DEV_PEPPER
    raise AuditConfigError(f"{PEPPER_ENV} is not set (set {ALLOW_DEV_KEYS_ENV}=true for local development only)")


def keyed_hash(value: Any, *, purpose: str, pepper: Optional[bytes] = None) -> str:
    """HMAC-SHA256 of the canonical form of ``value``, as 64 hex digits.

    ``purpose`` is mixed into the message, so the same value hashed for different purposes (arguments, a user
    prompt, a result) gives unrelated hashes.
    """
    key = pepper if pepper is not None else load_pepper()
    try:
        message = canonical_bytes({"purpose": purpose, "value": value})
    except TypeError as error:
        raise AuditSchemaError(f"value cannot be hashed canonically: {error}") from error
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def hash_text(text: str, *, purpose: str, pepper: Optional[bytes] = None) -> str:
    """Keyed hash of a piece of text (a user prompt, a tool result) so the audit never holds the text itself."""
    return keyed_hash(text, purpose=purpose, pepper=pepper)


def hash_arguments(
    arguments: Mapping[str, Any],
    safe_fields: Iterable[str],
    *,
    pepper: Optional[bytes] = None,
) -> dict:
    """Split tool arguments into the allow-listed clear values and a keyed hash of the full argument set.

    Only scalar values of fields on the allow-list are kept in clear (airport codes, dates, quantities, never
    anything personal). The hash covers **all** arguments, so it can prove later that a given set was the one used.
    """
    allowed = set(safe_fields)
    safe = {
        key: value
        for key, value in sorted(arguments.items())
        if key in allowed and (value is None or isinstance(value, (str, int, bool)))
    }
    return {"safe": safe, "hmac": keyed_hash(dict(arguments), purpose="arguments", pepper=pepper)}


def find_forbidden_keys(value: Any, _path: str = "$") -> list[str]:
    """Paths of every object key in ``value`` that is on the deny list (at any depth)."""
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            here = f"{_path}.{key}"
            if isinstance(key, str) and key.lower() in DENY_KEYS:
                found.append(here)
            found.extend(find_forbidden_keys(item, here))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found.extend(find_forbidden_keys(item, f"{_path}[{index}]"))
    return found
