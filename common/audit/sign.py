"""The daily signer: seal the batch streams, then sign a checkpoint for every stream with something new.

Run order: ensure partitions, one cheap query, and stop if nothing is newer than the last checkpoints. The signer's
own ``audit.checkpoint.signed`` events do not count as new, otherwise it would never be idle. They are covered by the
next checkpoint that real activity causes.

A stream whose stored rows do not verify is reported and not signed.

Connect as ``audit_signer``. Run it once a day, not more often (Neon compute allowance).
"""

import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from common.audit import chain
from common.audit.canonical import canonical_bytes, canonical_json, format_timestamp, sha256_hex, uuid7
from common.audit.constants import BATCH_STREAMS, CHAINED_STREAMS, GENESIS_HASH, SIGNER_LOCK_KEY
from common.audit.keys import SigningKey
from common.audit.models import Action, Actor, Correlation, Principal, Resource, build_event
from common.audit.partitions import default_partition_row_count, ensure_partitions
from common.audit.seal import DEFAULT_SETTLE_SECONDS, merkle_root, seal_stream
from common.audit.verify import Report, check_row_hash, load_rows, row_leaf

if TYPE_CHECKING:
    from common.audit.archive import ArchiveStore

logger = logging.getLogger(__name__)

SIZE_THRESHOLD_ENV = "AUDIT_SIZE_THRESHOLD_BYTES"
DEFAULT_SIZE_THRESHOLD_BYTES = 500 * 1024 * 1024

_HAS_NEW = """
SELECT EXISTS (
  SELECT 1 FROM audit.events e
  LEFT JOIN (SELECT stream, max(seq_to) AS done FROM audit.checkpoints GROUP BY stream) c ON c.stream = e.stream
  WHERE e.seq > coalesce(c.done, 0) AND (e.stream <> 'audit' OR e.event_type <> 'audit.checkpoint.signed'))
"""


@dataclass
class SignResult:
    idle: bool = False
    seals: int = 0
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    problems: list = field(default_factory=list)
    upload_failures: list[str] = field(default_factory=list)
    size_bytes: int = 0
    over_threshold: bool = False
    default_partition_rows: int = 0


async def append_system_event(
    connection: AsyncConnection,
    *,
    agent_id: str,
    event_type: str,
    operation: str,
    resource_type: str,
    resource_id: str,
    outcome: str = "success",
) -> None:
    """Write one of the audit trail's own (chained) events inside the current transaction."""
    event = build_event(
        event_type=event_type,
        outcome=outcome,
        actor=Actor(agent_id=agent_id),
        principal=Principal(kind="system"),
        action=Action(operation=operation, resource=Resource(type=resource_type, id=resource_id)),
        correlation=Correlation(run_id=str(uuid.uuid4())),
    )
    await chain.append(connection, event)


async def _build_checkpoint(connection: AsyncConnection, stream: str, key: SigningKey) -> tuple[Optional[dict], Report]:
    report = Report()
    previous = (
        await connection.execute(
            text(
                "SELECT seq_to, head_hash, document FROM audit.checkpoints WHERE stream = :stream "
                "ORDER BY seq_to DESC LIMIT 1"
            ),
            {"stream": stream},
        )
    ).first()
    done, head, document_hash = 0, GENESIS_HASH, GENESIS_HASH
    if previous is not None:
        done, head = previous.seq_to, previous.head_hash
        document_hash = sha256_hex(canonical_bytes(previous.document))

    if stream in CHAINED_STREAMS:
        rows = await load_rows(connection, stream=stream, after_seq=done)
        if not rows:
            return None, report
        expected = done + 1
        for row in rows:
            check_row_hash(row, report)
            if row["seq"] != expected or row["prev_hash"] != head:
                report.add(stream, expected, "chain_break")
                break
            expected, head = expected + 1, row["record_hash"]
        if not report.ok:
            return None, report
        seq_from, seq_to, count = rows[0]["seq"], rows[-1]["seq"], len(rows)
        root = merkle_root([row_leaf(row) for row in rows])
    else:
        seals = (
            await connection.execute(
                text(
                    "SELECT seq_from, seq_to, row_count, seal_hash FROM audit.seals "
                    "WHERE stream = :stream AND seq_to > :done ORDER BY seq_from"
                ),
                {"stream": stream, "done": done},
            )
        ).all()
        if not seals:
            return None, report
        seq_from, seq_to = seals[0].seq_from, seals[-1].seq_to
        count = sum(seal.row_count for seal in seals)
        head = seals[-1].seal_hash
        root = merkle_root([seal.seal_hash for seal in seals])

    document = {
        "version": 1,
        "stream": stream,
        "seq_from": seq_from,
        "seq_to": seq_to,
        "row_count": count,
        "head_hash": head,
        "merkle_root": root,
        "prev_checkpoint_hash": document_hash,
        "key_id": key.key_id,
        "created_at": format_timestamp(datetime.now(timezone.utc)),
    }
    checkpoint = {"id": str(uuid7()), "document": document, "signature": key.sign(canonical_bytes(document))}
    await connection.execute(
        text(
            "INSERT INTO audit.checkpoints (id, stream, seq_from, seq_to, row_count, head_hash, "
            "prev_checkpoint_hash, key_id, document, signature) VALUES (CAST(:id AS uuid), :stream, :seq_from, "
            ":seq_to, :row_count, :head_hash, :prev_checkpoint_hash, :key_id, CAST(:document AS jsonb), :signature)"
        ),
        {
            **{name: value for name, value in document.items() if name not in ("version", "merkle_root", "created_at")},
            "id": checkpoint["id"],
            "document": canonical_json(document),
            "signature": checkpoint["signature"],
        },
    )
    return checkpoint, report


async def run_signer(
    engine: AsyncEngine,
    key: SigningKey,
    *,
    store: Optional["ArchiveStore"] = None,
    settle_seconds: int = DEFAULT_SETTLE_SECONDS,
) -> SignResult:
    result = SignResult()
    async with engine.begin() as connection:
        await ensure_partitions(connection)

    async with engine.begin() as connection:
        await connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SIGNER_LOCK_KEY})
        result.size_bytes = (
            await connection.execute(
                text(
                    "SELECT CAST(coalesce(sum(pg_total_relation_size(inhrelid)), 0) AS bigint) FROM pg_inherits "
                    "WHERE inhparent = CAST('audit.events' AS regclass)"
                )
            )
        ).scalar_one()
        result.default_partition_rows = await default_partition_row_count(connection)
        if not (await connection.execute(text(_HAS_NEW))).scalar_one():
            result.idle = True
        else:
            for stream in BATCH_STREAMS:
                while await seal_stream(connection, stream, settle_seconds=settle_seconds) is not None:
                    result.seals += 1
            for stream in (*CHAINED_STREAMS, *BATCH_STREAMS):
                checkpoint, report = await _build_checkpoint(connection, stream, key)
                result.problems.extend(report.problems)
                if checkpoint is not None:
                    result.checkpoints.append(checkpoint)
            # After all checkpoints, so these events never fall inside the checkpoint that announces them.
            for checkpoint in result.checkpoints:
                await append_system_event(
                    connection,
                    agent_id="service:audit_signer",
                    event_type="audit.checkpoint.signed",
                    operation="create",
                    resource_type="audit.checkpoint",
                    resource_id=checkpoint["id"],
                )

    limit = int(os.getenv(SIZE_THRESHOLD_ENV, DEFAULT_SIZE_THRESHOLD_BYTES))
    result.over_threshold = result.size_bytes > limit
    if result.over_threshold:
        logger.error("audit events use %d bytes, above the threshold of %d", result.size_bytes, limit)
    if result.default_partition_rows:
        logger.warning("%d audit events are in the default partition", result.default_partition_rows)

    # External copies, only after the database commit.
    if store is not None:
        for checkpoint in result.checkpoints:
            document = checkpoint["document"]
            name = f"checkpoints/{document['stream']}/{document['seq_to']:020d}-{checkpoint['id']}.json"
            envelope = {"document": document, "signature": checkpoint["signature"]}
            try:
                store.put(name, canonical_bytes(envelope))
            except Exception as error:
                logger.error("checkpoint upload failed (%s): %s", type(error).__name__, name)
                result.upload_failures.append(name)
    return result


if __name__ == "__main__":
    from common.audit.cli import run_module

    run_module("sign")
