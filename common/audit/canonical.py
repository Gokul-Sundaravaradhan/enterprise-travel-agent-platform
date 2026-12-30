"""Canonical serialization, hashing and identifiers for audit records.

Every hash in the audit trail is computed from the bytes produced here, so verification is reproducible across
processes and versions. The canonical form is JSON with sorted keys, no insignificant whitespace and UTF-8 text.

It is stricter than JSON on purpose: floats are rejected (their text form is not stable across runtimes, and audit
events have no use for them), and only strings, integers, booleans, null, lists and dictionaries with string keys
are accepted. Datetimes and UUIDs must be converted by the caller, using :func:`format_timestamp` and ``str()``.
"""

import hashlib
import json
import os
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Optional


def _check(value: Any, path: str) -> None:
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        raise TypeError(f"floats are not allowed in audit records (at {path})")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"object keys must be strings (at {path})")
            _check(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check(item, f"{path}[{index}]")
        return
    raise TypeError(f"unsupported type {type(value).__name__} in audit record (at {path})")


def canonical_json(value: Any) -> str:
    """The canonical JSON text of ``value``: sorted keys, compact separators, no floats."""
    _check(value, "$")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def canonical_bytes(value: Any) -> bytes:
    """The canonical JSON of ``value`` as UTF-8 bytes."""
    return canonical_json(value).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    """SHA-256 of ``data`` as 64 lowercase hex digits."""
    return hashlib.sha256(data).hexdigest()


def compute_record_hash(record: Mapping[str, Any], *, seq: Optional[int], prev_hash: Optional[str]) -> str:
    """The hash that identifies one audit record and binds it to its place in a chain.

    ``record`` is the event as built by the typed model (without ``seq`` and ``prev_hash``). For a chained stream
    ``seq`` and ``prev_hash`` are the position the database granted, so changing a record, or moving it, changes
    its hash and every hash after it. For a batch stream both are None (the database assigns the sequence number
    later) and integrity comes from the Merkle seal instead.
    """
    return sha256_hex(canonical_bytes({"record": record, "seq": seq, "prev_hash": prev_hash}))


def leaf_hash(*, seq: int, record_hash: str, occurred_at: str) -> str:
    """The leaf a signed checkpoint or seal commits to: the record plus the database-assigned time and position.

    ``occurred_at`` is assigned by the database clock at insert and cannot be part of the record hash (it is not
    known beforehand), so it is bound here instead; changing a stored timestamp then changes the leaf.
    """
    return sha256_hex(canonical_bytes({"seq": seq, "record_hash": record_hash, "occurred_at": occurred_at}))


def format_timestamp(value: datetime) -> str:
    """A timezone-aware datetime as UTC ISO 8601 text with microseconds and a trailing Z."""
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def uuid7() -> uuid.UUID:
    """A time-ordered (version 7) UUID: 48 bits of Unix milliseconds followed by random bits.

    Python 3.11 has no ``uuid.uuid7``. Ordering by event ID follows creation time to the millisecond, which keeps
    the primary key index append-friendly.
    """
    milliseconds = time.time_ns() // 1_000_000
    random_bits = os.urandom(10)
    rand_a = int.from_bytes(random_bits[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(random_bits[2:], "big") & ((1 << 62) - 1)
    value = (milliseconds << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return uuid.UUID(int=value)
