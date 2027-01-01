"""Idempotency keys for booking writes (TASK-2.4).

The raw key is hashed at the edge (the route) and never travels further. The claim, the booking change, the audit
event and the stored response share one transaction, so a key is either fully recorded or not recorded at all.
"""

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Table, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

# No caller identity until SP03, so every key shares one scope.
PRINCIPAL_SCOPE = "anonymous"

_KEY = re.compile(r"[A-Za-z0-9._:+/=-]{16,128}")
_LOCK_NOT_AVAILABLE = "55P03"


class ClaimBusy(Exception):
    """Another request holding the same key did not finish within lock_timeout."""


@dataclass(frozen=True)
class Idempotency:
    operation: str  # method and route template, for example "POST /bookings"
    key_hash: str
    fingerprint: str


def is_valid_key(value: str) -> bool:
    return _KEY.fullmatch(value) is not None


def hash_key(operation: str, key: str) -> str:
    """SHA-256 over length-prefixed parts, so no two (scope, operation, key) triples encode the same bytes."""
    digest = hashlib.sha256()
    for part in ("idempotency-key:v1", PRINCIPAL_SCOPE, operation, key):
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def request_fingerprint(operation: str, request: Mapping[str, Any]) -> str:
    """SHA-256 of the validated request (path parameters and body) in a canonical form."""
    canonical = json.dumps({"operation": operation, "request": dict(request)}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _matches(keys: Table, idem: Idempotency) -> tuple:
    return (
        keys.c.principal_scope == PRINCIPAL_SCOPE,
        keys.c.operation == idem.operation,
        keys.c.key_hash == idem.key_hash,
    )


async def claim(connection: AsyncConnection, keys: Table, idem: Idempotency) -> bool:
    """Take the key for this transaction. False means a committed request already owns it.

    A concurrent uncommitted claim makes this INSERT wait: if that transaction commits we get False, and if it rolls
    back we get True.
    """
    statement = (
        postgres_insert(keys)
        .values(
            principal_scope=PRINCIPAL_SCOPE,
            operation=idem.operation,
            key_hash=idem.key_hash,
            request_fingerprint=idem.fingerprint,
        )
        .on_conflict_do_nothing(index_elements=[keys.c.principal_scope, keys.c.operation, keys.c.key_hash])
        .returning(keys.c.key_hash)
    )
    try:
        result = await connection.execute(statement)
    except DBAPIError as error:
        # Only here does a lock timeout mean "same request in progress". Elsewhere it is a 503.
        if getattr(error.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            raise ClaimBusy from None
        raise
    return result.first() is not None


async def load(connection: AsyncConnection, keys: Table, idem: Idempotency) -> dict[str, Any]:
    result = await connection.execute(select(keys).where(*_matches(keys, idem)))
    return dict(result.mappings().one())


async def complete(
    connection: AsyncConnection,
    keys: Table,
    idem: Idempotency,
    *,
    booking_id: uuid.UUID,
    response_status: int,
    response_body: dict[str, Any],
    audit_event_id: uuid.UUID,
) -> None:
    await connection.execute(
        update(keys)
        .where(*_matches(keys, idem))
        .values(
            booking_id=booking_id,
            response_status=response_status,
            response_body=response_body,
            original_audit_event_id=audit_event_id,
        )
    )
