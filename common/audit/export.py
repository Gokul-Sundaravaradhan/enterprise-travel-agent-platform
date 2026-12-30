"""Monthly export of a closed month to a signed archive segment. Connect as ``audit_signer``.

A month is exported only when it is complete and provable: its rows verify, every batch row is sealed and every row
is covered by a checkpoint (run the signer first). The output is deterministic, so a failed run can be repeated.
"""

import gzip
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from common.audit.canonical import canonical_bytes, canonical_json, sha256_hex, uuid7
from common.audit.constants import BATCH_STREAMS, CHAINED_STREAMS, SIGNER_LOCK_KEY, STREAM_AUDIT
from common.audit.errors import AuditIntegrityError, AuditWriteError
from common.audit.keys import SigningKey
from common.audit.sign import append_system_event
from common.audit.verify import Report, check_row_hash, load_rows, month_name, row_to_line, summarize

if TYPE_CHECKING:
    from common.audit.archive import ArchiveStore

# A month is closed this long after it ends, so no transaction is still committing into it.
CLOSE_GRACE = timedelta(hours=1)


def month_bounds(month: date) -> tuple[datetime, datetime]:
    start = datetime(month.year, month.month, 1, tzinfo=timezone.utc)
    end = datetime(month.year + month.month // 12, month.month % 12 + 1, 1, tzinfo=timezone.utc)
    return start, end


async def export_month(engine: AsyncEngine, store: "ArchiveStore", key: SigningKey, month: date) -> dict[str, Any]:
    """Export one month and record it in ``audit.segments``. Returns the manifest; repeat calls return the same one."""
    month = month.replace(day=1)
    name = month_name(month)
    start, end = month_bounds(month)
    async with engine.begin() as connection:
        await connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SIGNER_LOCK_KEY})
        existing = (
            await connection.execute(text("SELECT manifest FROM audit.segments WHERE month = :month"), {"month": month})
        ).first()
        if existing is not None:
            return existing.manifest
        now = (await connection.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if now < end + CLOSE_GRACE:
            raise AuditWriteError(f"month {name} is not closed yet")

        rows = await load_rows(connection, start=start, end=end)
        if not rows:
            raise AuditWriteError(f"month {name} has no events")
        report = Report()
        for row in rows:
            check_row_hash(row, report)
        for before, after in zip(rows, rows[1:]):
            if before["stream"] == after["stream"] and after["stream"] in CHAINED_STREAMS:
                if after["seq"] != before["seq"] + 1 or after["prev_hash"] != before["record_hash"]:
                    report.add(after["stream"], after["seq"], "chain_break")
        if not report.ok:
            first = report.problems[0]
            raise AuditIntegrityError(f"refusing to archive {name}: {first.code} at {first.stream} seq {first.seq}")

        checkpointed = dict(
            (await connection.execute(text("SELECT stream, max(seq_to) FROM audit.checkpoints GROUP BY stream"))).all()
        )
        seals = [
            dict(row)
            for row in (
                await connection.execute(
                    text(
                        "SELECT stream, seq_from, seq_to, row_count, merkle_root, prev_seal_hash, seal_hash "
                        "FROM audit.seals ORDER BY stream, seq_from"
                    )
                )
            ).mappings()
        ]
        for row in rows:
            stream, seq = row["stream"], row["seq"]
            if stream in BATCH_STREAMS and not any(
                s["stream"] == stream and s["seq_from"] <= seq <= s["seq_to"] for s in seals
            ):
                raise AuditWriteError(f"month {name} has unsealed rows in {stream}; run the signer first")
            announcement = stream == STREAM_AUDIT and row["event_type"] == "audit.checkpoint.signed"
            if seq > checkpointed.get(stream, 0) and not announcement:
                raise AuditWriteError(f"month {name} has rows in {stream} with no checkpoint; run the signer first")

        streams = summarize(rows)
        data = gzip.compress("".join(row_to_line(row) + "\n" for row in rows).encode("utf-8"), mtime=0)
        data_object = f"{name}/events.ndjson.gz"
        manifest = {
            "version": 1,
            "month": name,
            "row_count": len(rows),
            "content_hash": sha256_hex(data),
            "data_object": data_object,
            "streams": streams,
            "seals": [
                seal
                for seal in seals
                if seal["stream"] in streams
                and seal["seq_from"] <= streams[seal["stream"]]["seq_to"]
                and seal["seq_to"] >= streams[seal["stream"]]["seq_from"]
            ],
            "key_id": key.key_id,
        }
        signature = key.sign(canonical_bytes(manifest))
        store.put(data_object, data)
        store.put(f"{name}/manifest.json", canonical_bytes({"document": manifest, "signature": signature}))

        await connection.execute(
            text(
                "INSERT INTO audit.segments (id, month, row_count, content_hash, archive_uri, manifest, signature) "
                "VALUES (CAST(:id AS uuid), :month, :row_count, :content_hash, :uri, CAST(:manifest AS jsonb), "
                ":signature)"
            ),
            {
                "id": str(uuid7()),
                "month": month,
                "row_count": len(rows),
                "content_hash": manifest["content_hash"],
                "uri": store.uri(name),
                "manifest": canonical_json(manifest),
                "signature": signature,
            },
        )
        await append_system_event(
            connection,
            agent_id="service:audit_export",
            event_type="audit.exported",
            operation="create",
            resource_type="audit.segment",
            resource_id=name,
        )
    return manifest


if __name__ == "__main__":
    from common.audit.cli import run_module

    run_module("export")
