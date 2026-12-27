"""Hashing, chaining and inserting event rows.

A *row* is the JSON-compatible dict of insert parameters. The same shape is used for the direct insert and for the
disk spool. ``occurred_at`` is never part of it: the database clock assigns that, and the writer has no privilege on
the column. The insert has no ``RETURNING`` clause, because writers have no ``SELECT`` on events.

For a chained stream the position comes only from ``audit.next_chain_position()``, which locks the stream head until
the caller's transaction ends. Call :func:`append` late in a business transaction to keep that lock short.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional, Union

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from common.audit.canonical import canonical_json, compute_record_hash
from common.audit.constants import CHAINED_STREAMS, SCHEMA_VERSION
from common.audit.errors import AuditWriteError
from common.audit.models import SECTION_NAMES, AuditEvent

Executor = Union[AsyncConnection, AsyncSession]

_NEXT_POSITION = text("SELECT next_seq, prev_hash FROM audit.next_chain_position(:stream)")

_INSERT = text(
    """
    INSERT INTO audit.events
      (id, stream, seq, observed_at, prev_hash, record_hash, event_type, outcome, schema_version,
       contains_free_text, actor, principal, delegation, authz, approval, action, result, state_delta, correlation)
    VALUES
      (CAST(:id AS uuid), :stream, CAST(:seq AS bigint), CAST(:observed_at AS timestamptz),
       CAST(:prev_hash AS text), :record_hash, :event_type, :outcome, CAST(:schema_version AS smallint),
       CAST(:contains_free_text AS boolean), CAST(:actor AS jsonb), CAST(:principal AS jsonb),
       CAST(:delegation AS jsonb), CAST(:authz AS jsonb), CAST(:approval AS jsonb), CAST(:action AS jsonb),
       CAST(:result AS jsonb), CAST(:state_delta AS jsonb), CAST(:correlation AS jsonb))
    """
)


@dataclass(frozen=True)
class ChainPosition:
    seq: int
    prev_hash: str


def build_row(event: AuditEvent, *, seq: Optional[int] = None, prev_hash: Optional[str] = None) -> dict[str, Any]:
    """Insert parameters for ``event``. ``seq`` and ``prev_hash`` stay None for batch streams."""
    record = event.to_record()
    row: dict[str, Any] = {
        "id": record["event_id"],
        "stream": record["stream"],
        "seq": seq,
        "observed_at": record["observed_at"],
        "prev_hash": prev_hash,
        "record_hash": compute_record_hash(record, seq=seq, prev_hash=prev_hash),
        "event_type": record["event_type"],
        "outcome": record["outcome"],
        "schema_version": record["schema_version"],
        "contains_free_text": record["contains_free_text"],
    }
    for name in SECTION_NAMES:
        row[name] = canonical_json(record[name]) if name in record else None
    return row


def record_from_row(row: dict[str, Any]) -> dict[str, Any]:
    """The hashed record that a row was built from."""
    record: dict[str, Any] = {
        "event_id": row["id"],
        "schema_version": row.get("schema_version", SCHEMA_VERSION),
        "event_type": row["event_type"],
        "outcome": row["outcome"],
        "stream": row["stream"],
        "observed_at": row["observed_at"],
        "contains_free_text": row["contains_free_text"],
    }
    for name in SECTION_NAMES:
        if row.get(name) is not None:
            record[name] = json.loads(row[name])
    return record


async def insert_row(executor: Executor, row: dict[str, Any]) -> None:
    observed_at = datetime.fromisoformat(row["observed_at"].replace("Z", "+00:00"))
    await executor.execute(_INSERT, {**row, "observed_at": observed_at})


async def next_position(executor: Executor, stream: str) -> ChainPosition:
    """Lock the head of a chained stream and return the position the next event must take."""
    if stream not in CHAINED_STREAMS:
        raise AuditWriteError("only chained streams have a chain position")
    result = await executor.execute(_NEXT_POSITION, {"stream": stream})
    seq, prev_hash = result.one()
    return ChainPosition(seq=seq, prev_hash=prev_hash)


async def append(executor: Executor, event: AuditEvent) -> dict[str, Any]:
    """Add ``event`` as the next link of its chain, inside the caller's transaction. Returns the inserted row."""
    if not executor.in_transaction():
        raise AuditWriteError("a chained audit event must be written inside an open transaction")
    position = await next_position(executor, event.stream)
    row = build_row(event, seq=position.seq, prev_hash=position.prev_hash)
    await insert_row(executor, row)
    return row
