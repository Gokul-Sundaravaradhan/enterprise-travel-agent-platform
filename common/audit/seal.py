"""Merkle seals over the batch streams, each chained to the previous seal of its stream.

Sealing reads events and inserts into ``audit.seals``, so it runs on the signer's connection, not the services'.

The tree follows RFC 6962: leaves and inner nodes are hashed with different prefixes, and an odd subtree is split at
the largest power of two rather than duplicating the last leaf.

Sequence numbers are assigned before commit, so a slow writer can commit a lower number after a higher one is
visible. To avoid sealing past such a row, only rows older than a settle window are sealed, and a seal stops at the
first row that is still too recent.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from common.audit.canonical import canonical_bytes, format_timestamp, leaf_hash, sha256_hex, uuid7
from common.audit.constants import BATCH_STREAMS, GENESIS_HASH, SIGNER_LOCK_KEY
from common.audit.errors import AuditWriteError

DEFAULT_SETTLE_SECONDS = 300
DEFAULT_MAX_ROWS = 10_000


@dataclass(frozen=True)
class Seal:
    id: str
    stream: str
    seq_from: int
    seq_to: int
    row_count: int
    merkle_root: str
    prev_seal_hash: str
    seal_hash: str


def _root(nodes: Sequence[bytes]) -> bytes:
    if len(nodes) == 1:
        return nodes[0]
    split = 1
    while split * 2 < len(nodes):
        split *= 2
    return hashlib.sha256(b"\x01" + _root(nodes[:split]) + _root(nodes[split:])).digest()


def merkle_root(leaves: Sequence[str]) -> str:
    """The Merkle root of leaf hashes given as hex, in sequence order."""
    if not leaves:
        raise ValueError("a Merkle tree needs at least one leaf")
    return _root([hashlib.sha256(b"\x00" + bytes.fromhex(leaf)).digest() for leaf in leaves]).hex()


def compute_seal_hash(
    *, stream: str, seq_from: int, seq_to: int, row_count: int, merkle_root: str, prev_seal_hash: str
) -> str:
    return sha256_hex(
        canonical_bytes(
            {
                "stream": stream,
                "seq_from": seq_from,
                "seq_to": seq_to,
                "row_count": row_count,
                "merkle_root": merkle_root,
                "prev_seal_hash": prev_seal_hash,
            }
        )
    )


async def seal_stream(
    connection: AsyncConnection,
    stream: str,
    *,
    settle_seconds: int = DEFAULT_SETTLE_SECONDS,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> Optional[Seal]:
    """Seal the next settled, unsealed rows of one batch stream. Returns None when there is nothing to seal.

    The caller owns the transaction. Call again to seal a backlog larger than ``max_rows``.
    """
    if stream not in BATCH_STREAMS:
        raise AuditWriteError("only batch streams are sealed")
    if not connection.in_transaction():
        raise AuditWriteError("sealing must run inside an open transaction")

    # One sealer per stream at a time. The two-key form is separate from the single-key signer lock.
    await connection.execute(
        text("SELECT pg_advisory_xact_lock(:key, hashtext(:stream))"), {"key": SIGNER_LOCK_KEY, "stream": stream}
    )
    previous = (
        await connection.execute(
            text("SELECT seq_to, seal_hash FROM audit.seals WHERE stream = :stream ORDER BY seq_to DESC LIMIT 1"),
            {"stream": stream},
        )
    ).first()
    after_seq, prev_seal_hash = previous if previous is not None else (0, GENESIS_HASH)

    result = await connection.execute(
        text(
            "SELECT seq, record_hash, occurred_at, "
            "occurred_at <= clock_timestamp() - make_interval(secs => CAST(:settle AS double precision)) AS settled "
            "FROM audit.events WHERE stream = :stream AND seq > :after ORDER BY seq LIMIT :limit"
        ),
        {"stream": stream, "after": after_seq, "settle": settle_seconds, "limit": max_rows},
    )
    sequences: list[int] = []
    leaves: list[str] = []
    for seq, record_hash, occurred_at, settled in result:
        if not settled:
            break
        sequences.append(seq)
        leaves.append(leaf_hash(seq=seq, record_hash=record_hash, occurred_at=format_timestamp(occurred_at)))
    if not sequences:
        return None

    fields = {
        "stream": stream,
        "seq_from": sequences[0],
        "seq_to": sequences[-1],
        "row_count": len(sequences),
        "merkle_root": merkle_root(leaves),
        "prev_seal_hash": prev_seal_hash,
    }
    seal = Seal(id=str(uuid7()), seal_hash=compute_seal_hash(**fields), **fields)
    await connection.execute(
        text(
            "INSERT INTO audit.seals "
            "(id, stream, seq_from, seq_to, row_count, merkle_root, prev_seal_hash, seal_hash) "
            "VALUES (CAST(:id AS uuid), :stream, :seq_from, :seq_to, :row_count, :merkle_root, "
            ":prev_seal_hash, :seal_hash)"
        ),
        {"id": seal.id, "seal_hash": seal.seal_hash, **fields},
    )
    return seal
