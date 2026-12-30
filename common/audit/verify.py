"""The verifier: recompute every hash, link, seal and signature.

Rows are read in one ``REPEATABLE READ`` transaction, so concurrent writers cannot cause false alarms. The
connection needs ``SELECT`` on events, stream heads, seals, checkpoints and segments, which is the signer role
(``audit_reader`` sees only the events view).

Months that were detached are read back from the archive. Months past retention, whose segment has expired, are
bridged using the signed manifest kept in ``audit.segments``.
"""

import gzip
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from common.audit.canonical import (
    canonical_bytes,
    canonical_json,
    compute_record_hash,
    format_timestamp,
    leaf_hash,
    sha256_hex,
)
from common.audit.chain import record_from_row
from common.audit.constants import BATCH_STREAMS, CHAINED_STREAMS, GENESIS_HASH, STREAM_MODES
from common.audit.keys import KeyRing
from common.audit.models import SECTION_NAMES
from common.audit.seal import compute_seal_hash, merkle_root

if TYPE_CHECKING:
    from common.audit.archive import ArchiveStore

DEFAULT_RETENTION_MONTHS = 12


@dataclass(frozen=True)
class Problem:
    stream: str
    seq: int
    code: str
    detail: str = ""


@dataclass
class Report:
    problems: list[Problem] = field(default_factory=list)
    rows_checked: int = 0
    seals_checked: int = 0
    checkpoints_checked: int = 0

    @property
    def ok(self) -> bool:
        return not self.problems

    def add(self, stream: str, seq: int, code: str, detail: str = "") -> None:
        self.problems.append(Problem(stream, seq, code, detail))


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------
async def load_rows(
    connection: AsyncConnection,
    *,
    stream: Optional[str] = None,
    after_seq: Optional[int] = None,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Events in the row shape of :mod:`common.audit.chain` plus ``occurred_at``, ordered by stream and sequence."""
    clauses, params = ["TRUE"], {}
    for clause, name, value in (
        ("stream = :stream", "stream", stream),
        ("seq > :after_seq", "after_seq", after_seq),
        ("occurred_at >= :start", "start", start),
        ("occurred_at < :end", "end", end),
    ):
        if value is not None:
            clauses.append(clause)
            params[name] = value
    sections = ", ".join(f"CAST({name} AS text) AS {name}" for name in SECTION_NAMES)
    result = await connection.execute(
        text(
            "SELECT CAST(id AS text) AS id, stream, seq, prev_hash, record_hash, event_type, outcome, "
            f"schema_version, contains_free_text, observed_at, occurred_at, {sections} FROM audit.events "
            f"WHERE {' AND '.join(clauses)} ORDER BY stream, seq, occurred_at"
        ),
        params,
    )
    rows = []
    for mapping in result.mappings():
        row = dict(mapping)
        row["observed_at"] = format_timestamp(row["observed_at"])
        row["occurred_at"] = format_timestamp(row["occurred_at"])
        for name in SECTION_NAMES:
            if row[name] is not None:
                # Postgres formats jsonb with spaces; the archive holds the canonical form.
                try:
                    row[name] = canonical_json(json.loads(row[name]))
                except TypeError:
                    pass  # not canonical (a float was planted): the hash check reports it
        rows.append(row)
    return rows


def row_to_line(row: dict[str, Any]) -> str:
    """One archive line. Sections are JSON objects; absent ones are left out."""
    item = {key: value for key, value in row.items() if key not in SECTION_NAMES}
    item.update({name: json.loads(row[name]) for name in SECTION_NAMES if row.get(name) is not None})
    return canonical_json(item)


def row_from_line(line: str) -> dict[str, Any]:
    row = json.loads(line)
    for name in SECTION_NAMES:
        row[name] = canonical_json(row[name]) if name in row else None
    return row


def row_leaf(row: dict[str, Any]) -> str:
    return leaf_hash(seq=row["seq"], record_hash=row["record_hash"], occurred_at=row["occurred_at"])


def check_row_hash(row: dict[str, Any], report: Report) -> None:
    stream = row["stream"]
    chained = stream in CHAINED_STREAMS
    report.rows_checked += 1
    try:
        found = compute_record_hash(
            record_from_row(row),
            seq=row["seq"] if chained else None,
            prev_hash=row["prev_hash"] if chained else None,
        )
    except (TypeError, ValueError) as error:
        report.add(stream, row["seq"], "unhashable_record", type(error).__name__)
        return
    if found != row["record_hash"]:
        report.add(stream, row["seq"], "record_hash_mismatch", f"expected {found}, found {row['record_hash']}")
    if not chained and row["prev_hash"] is not None:
        report.add(stream, row["seq"], "batch_row_with_chain_link")


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-stream ranges and commitments of an archive segment. ``rows`` are ordered by stream and sequence."""
    grouped: dict[str, list] = {}
    for row in rows:
        grouped.setdefault(row["stream"], []).append(row)
    return {
        stream: {
            "seq_from": items[0]["seq"],
            "seq_to": items[-1]["seq"],
            "row_count": len(items),
            "first_prev_hash": items[0]["prev_hash"],
            "last_record_hash": items[-1]["record_hash"],
            "merkle_root": merkle_root([row_leaf(row) for row in items]),
        }
        for stream, items in grouped.items()
    }


# ---------------------------------------------------------------------------
# Archive segments
# ---------------------------------------------------------------------------
def month_name(month: date) -> str:
    return f"{month.year:04d}-{month.month:02d}"


def verify_segment(
    store: "ArchiveStore", month: str, keyring: KeyRing
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], Report]:
    """Verify one archived month on its own (no database). Returns the manifest document, the rows and the report."""
    report = Report()
    try:
        envelope = json.loads(store.get(f"{month}/manifest.json"))
        document, signature = envelope["document"], envelope["signature"]
        if not keyring.verify(document["key_id"], canonical_bytes(document), signature):
            report.add("archive", 0, "bad_manifest_signature", month)
        data = store.get(document["data_object"])
        if sha256_hex(data) != document["content_hash"]:
            report.add("archive", 0, "content_hash_mismatch", month)
        rows = [row_from_line(line) for line in gzip.decompress(data).decode("utf-8").split("\n") if line]
        for row in rows:
            check_row_hash(row, report)
        if len(rows) != document["row_count"] or summarize(rows) != document["streams"]:
            report.add("archive", 0, "manifest_does_not_match_rows", month)
        for stream, items in _by_stream(rows).items():
            if stream in CHAINED_STREAMS:
                for before, after in zip(items, items[1:]):
                    if after["seq"] != before["seq"] + 1 or after["prev_hash"] != before["record_hash"]:
                        report.add(stream, after["seq"], "chain_break", month)
    except (OSError, KeyError, TypeError, ValueError, EOFError) as error:
        report.add("archive", 0, "unreadable_segment", f"{month}: {type(error).__name__}")
        return None, [], report
    return document, rows, report


def _by_stream(rows: Sequence[dict[str, Any]]) -> dict[str, list]:
    grouped: dict[str, list] = {}
    for row in sorted(rows, key=lambda item: (item["stream"], item["seq"])):
        grouped.setdefault(row["stream"], []).append(row)
    return grouped


def _expired(month: date, retention_months: int) -> bool:
    today = datetime.now(timezone.utc).date()
    age = (today.year - month.year) * 12 + today.month - month.month
    return age > retention_months


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def _check_chain(stream: str, rows: list, pruned: dict[int, dict], report: Report) -> tuple[int, str]:
    """Walk one chain from genesis. Returns the last sequence and hash reached."""
    expected, previous, index = 1, GENESIS_HASH, 0
    while index < len(rows) or expected in pruned:
        if expected in pruned and (index >= len(rows) or rows[index]["seq"] != expected):
            gap = pruned[expected]
            if gap["first_prev_hash"] != previous:
                report.add(stream, expected, "chain_break", f"expected {previous} at pruned segment")
            expected, previous = gap["seq_to"] + 1, gap["last_record_hash"]
            continue
        row = rows[index]
        index += 1
        if row["seq"] < expected:
            report.add(stream, row["seq"], "duplicate_sequence")
            continue
        if row["seq"] > expected:
            report.add(stream, expected, "missing_row", f"next row present is {row['seq']}")
        elif row["prev_hash"] != previous:
            report.add(stream, row["seq"], "chain_break", f"expected {previous}, found {row['prev_hash']}")
        expected, previous = row["seq"] + 1, row["record_hash"]
    return expected - 1, previous


def _overlaps(ranges: list, seq_from: int, seq_to: int) -> bool:
    return any(start <= seq_to and end >= seq_from for start, end in ranges)


def _check_seals(stream: str, seals: list, rows: list, pruned: list, report: Report) -> None:
    previous, covered = GENESIS_HASH, set()
    for seal in seals:
        report.seals_checked += 1
        fields = {
            name: seal[name] for name in ("stream", "seq_from", "seq_to", "row_count", "merkle_root", "prev_seal_hash")
        }
        if seal["prev_seal_hash"] != previous:
            report.add(stream, seal["seq_from"], "seal_chain_break")
        if compute_seal_hash(**fields) != seal["seal_hash"]:
            report.add(stream, seal["seq_from"], "seal_hash_mismatch")
        previous = seal["seal_hash"]
        inside = [row for row in rows if seal["seq_from"] <= row["seq"] <= seal["seq_to"]]
        covered.update(row["seq"] for row in inside)
        if _overlaps(pruned, seal["seq_from"], seal["seq_to"]):
            continue
        if len(inside) != seal["row_count"]:
            report.add(stream, seal["seq_from"], "sealed_row_count_mismatch", f"{len(inside)} of {seal['row_count']}")
        elif merkle_root([row_leaf(row) for row in inside]) != seal["merkle_root"]:
            report.add(stream, seal["seq_from"], "merkle_root_mismatch")
    if seals:
        for row in rows:
            if row["seq"] <= seals[-1]["seq_to"] and row["seq"] not in covered:
                report.add(stream, row["seq"], "row_not_covered_by_a_seal")


def _check_checkpoints(
    stream: str,
    checkpoints: list,
    rows: list,
    seals: list,
    pruned: list,
    keyring: KeyRing,
    report: Report,
    check_data: bool,
) -> None:
    previous_hash, previous_to = GENESIS_HASH, 0
    by_seq = {row["seq"]: row for row in rows}
    for checkpoint in checkpoints:
        report.checkpoints_checked += 1
        document = checkpoint["document"]
        first, last = checkpoint["seq_from"], checkpoint["seq_to"]
        if not keyring.verify(checkpoint["key_id"], canonical_bytes(document), checkpoint["signature"]):
            report.add(stream, first, "bad_checkpoint_signature", f"key {checkpoint['key_id']}")
        columns = ("stream", "seq_from", "seq_to", "row_count", "head_hash", "prev_checkpoint_hash", "key_id")
        if any(document.get(name) != checkpoint[name] for name in columns):
            report.add(stream, first, "checkpoint_columns_differ_from_signed_document")
        if checkpoint["prev_checkpoint_hash"] != previous_hash:
            report.add(stream, first, "checkpoint_chain_break")
        contiguous = first == previous_to + 1 if stream in CHAINED_STREAMS else first > previous_to
        if not contiguous:
            report.add(stream, first, "checkpoint_range_gap")
        previous_hash, previous_to = sha256_hex(canonical_bytes(document)), last
        if not check_data or _overlaps(pruned, first, last):
            continue
        if stream in CHAINED_STREAMS:
            inside = [by_seq[seq] for seq in range(first, last + 1) if seq in by_seq]
            matches = (
                len(inside) == checkpoint["row_count"] == last - first + 1
                and inside[-1]["record_hash"] == checkpoint["head_hash"]
                and merkle_root([row_leaf(row) for row in inside]) == document.get("merkle_root")
            )
        else:
            inside = [seal for seal in seals if seal["seq_from"] >= first and seal["seq_to"] <= last]
            matches = (
                bool(inside)
                and sum(seal["row_count"] for seal in inside) == checkpoint["row_count"]
                and inside[-1]["seal_hash"] == checkpoint["head_hash"]
                and merkle_root([seal["seal_hash"] for seal in inside]) == document.get("merkle_root")
            )
        if not matches:
            report.add(stream, first, "checkpoint_does_not_match_data")


async def _fetch(connection: AsyncConnection, sql: str) -> list[dict[str, Any]]:
    return [dict(row) for row in (await connection.execute(text(sql))).mappings()]


async def verify_connection(
    connection: AsyncConnection,
    keyring: KeyRing,
    *,
    store: Optional["ArchiveStore"] = None,
    streams: Optional[Sequence[str]] = None,
    checkpoints_only: bool = False,
    retention_months: int = DEFAULT_RETENTION_MONTHS,
) -> Report:
    report = Report()
    selected = list(streams or STREAM_MODES)
    for unknown in set(selected) - set(STREAM_MODES):
        report.add(unknown, 0, "unknown_stream")
    selected = [name for name in selected if name in STREAM_MODES]

    checkpoints = await _fetch(
        connection,
        "SELECT stream, seq_from, seq_to, row_count, head_hash, prev_checkpoint_hash, key_id, document, signature "
        "FROM audit.checkpoints ORDER BY stream, seq_to",
    )
    if checkpoints_only:
        for stream in selected:
            mine = [c for c in checkpoints if c["stream"] == stream]
            _check_checkpoints(stream, mine, [], [], [], keyring, report, check_data=False)
        return report

    rows = await load_rows(connection)
    pruned: dict[str, dict[int, dict]] = {}
    segments = await _fetch(
        connection, "SELECT month, manifest, signature, detached_at FROM audit.segments ORDER BY month"
    )
    for segment in segments:
        if segment["detached_at"] is None:
            continue
        month, manifest = month_name(segment["month"]), segment["manifest"]
        if not keyring.verify(manifest.get("key_id", ""), canonical_bytes(manifest), segment["signature"]):
            report.add("archive", 0, "bad_manifest_signature", month)
        if store is not None and store.exists(f"{month}/manifest.json"):
            document, archived, segment_report = verify_segment(store, month, keyring)
            report.problems.extend(segment_report.problems)
            if document is not None and document != manifest:
                report.add("archive", 0, "archived_manifest_differs_from_database", month)
            rows.extend(archived)
        elif _expired(segment["month"], retention_months):
            for stream, summary in manifest["streams"].items():
                pruned.setdefault(stream, {})[summary["seq_from"]] = summary
        else:
            report.add("archive", 0, "archived_segment_unavailable", month)

    seals = await _fetch(
        connection,
        "SELECT stream, seq_from, seq_to, row_count, merkle_root, prev_seal_hash, seal_hash "
        "FROM audit.seals ORDER BY stream, seq_from",
    )
    heads = {
        h["stream"]: h for h in await _fetch(connection, "SELECT stream, last_seq, last_hash FROM audit.stream_heads")
    }

    grouped = _by_stream(rows)
    for stream in selected:
        mine = grouped.get(stream, [])
        for row in mine:
            check_row_hash(row, report)
        gaps = pruned.get(stream, {})
        ranges = [(gap["seq_from"], gap["seq_to"]) for gap in gaps.values()]
        stream_seals = [s for s in seals if s["stream"] == stream]
        if stream in CHAINED_STREAMS:
            last_seq, last_hash = _check_chain(stream, mine, gaps, report)
            head = heads.get(stream)
            if head is None or (head["last_seq"], head["last_hash"]) != (last_seq, last_hash):
                report.add(stream, last_seq + 1, "stream_head_mismatch", "rows are missing or were added at the end")
        elif stream in BATCH_STREAMS:
            _check_seals(stream, stream_seals, mine, ranges, report)
        _check_checkpoints(
            stream,
            [c for c in checkpoints if c["stream"] == stream],
            mine,
            stream_seals,
            ranges,
            keyring,
            report,
            check_data=True,
        )
    report.problems.sort(key=lambda problem: (problem.stream, problem.seq))
    return report


async def verify_database(engine: AsyncEngine, keyring: KeyRing, **options: Any) -> Report:
    async with engine.connect() as connection:
        connection = await connection.execution_options(isolation_level="REPEATABLE READ")
        async with connection.begin():
            return await verify_connection(connection, keyring, **options)


if __name__ == "__main__":
    from common.audit.cli import run_module

    run_module("verify")
