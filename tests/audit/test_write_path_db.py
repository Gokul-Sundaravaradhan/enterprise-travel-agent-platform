"""Write-path tests against real PostgreSQL: atomicity, concurrency, seals and spool recovery.

Unlike the schema tests these COMMIT, so ``clean_audit`` empties the trail afterwards. It refuses to start on a trail
that already holds data, so it can never delete anything these tests did not write.
"""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from common.audit import chain
from common.audit.canonical import compute_record_hash, format_timestamp, leaf_hash
from common.audit.constants import GENESIS_HASH
from common.audit.emitter import AuditEmitter, WriteStatus
from common.audit.errors import AuditWriteError
from common.audit.models import SECTION_NAMES, Approval, Approver, Authz
from common.audit.seal import compute_seal_hash, merkle_root, seal_stream
from common.audit.spool import Spool
from common.db import build_engine
from tests.audit.helpers import (
    APPROVAL_ID,
    APPROVER_ID,
    approval_event,
    booking_event,
    denied_event,
    hex64,
    insert_event,
    tool_call_event,
)


@asynccontextmanager
async def engine_for(url):
    engine = build_engine(url)
    try:
        yield engine
    finally:
        await engine.dispose()


async def execute(url, *statements):
    async with engine_for(url) as engine:
        async with engine.begin() as connection:
            for statement in statements:
                await connection.execute(text(statement))


async def query(url, sql, **params):
    async with engine_for(url) as engine:
        async with engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(text(sql), params)).mappings()]


async def stored_rows(owner_url, stream):
    """Rows of one stream in the insert-parameter shape, plus ``occurred_at``, in sequence order."""
    sections = ", ".join(f"CAST({name} AS text) AS {name}" for name in SECTION_NAMES)
    rows = await query(
        owner_url,
        "SELECT CAST(id AS text) AS id, stream, seq, prev_hash, record_hash, event_type, outcome, schema_version, "
        f"contains_free_text, observed_at, occurred_at, {sections} "
        "FROM audit.events WHERE stream = :stream ORDER BY seq",
        stream=stream,
    )
    for row in rows:
        row["observed_at"] = format_timestamp(row["observed_at"])
    return rows


def assert_valid_chain(rows):
    assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1))
    previous = GENESIS_HASH
    for row in rows:
        assert row["prev_hash"] == previous
        record = chain.record_from_row(row)
        assert compute_record_hash(record, seq=row["seq"], prev_hash=previous) == row["record_hash"]
        previous = row["record_hash"]


@pytest.fixture
def clean_audit(owner_url):
    found = asyncio.run(
        query(
            owner_url,
            "SELECT (SELECT count(*) FROM audit.events) + (SELECT count(*) FROM audit.seals) "
            "+ (SELECT count(*) FROM audit.stream_heads WHERE last_seq <> 0) AS used",
        )
    )
    assert found == [{"used": 0}], "these tests need an empty audit trail; refusing to delete existing data"
    yield
    asyncio.run(
        execute(
            owner_url,
            "TRUNCATE audit.events, audit.seals",
            "UPDATE audit.stream_heads SET last_seq = 0, last_hash = repeat('0', 64)",
        )
    )


@pytest.fixture
def business_table(owner_url):
    drop = "DROP SCHEMA IF EXISTS audit_test_biz CASCADE"
    asyncio.run(
        execute(
            owner_url,
            drop,
            "CREATE SCHEMA audit_test_biz",
            "CREATE TABLE audit_test_biz.bookings (id integer PRIMARY KEY)",
            "GRANT USAGE ON SCHEMA audit_test_biz TO travel_app_rt",
            "GRANT SELECT, INSERT ON audit_test_biz.bookings TO travel_app_rt",
        )
    )
    yield "audit_test_biz.bookings"
    asyncio.run(execute(owner_url, drop))


pytestmark = [pytest.mark.db, pytest.mark.usefixtures("clean_audit")]


# ---------------------------------------------------------------------------
# Same-transaction atomicity
# ---------------------------------------------------------------------------
class Boom(Exception):
    pass


@pytest.mark.parametrize("use_session", [False, True], ids=["connection", "session"])
@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
def test_the_business_row_and_the_audit_row_share_one_fate(
    owner_url, runtime_url, business_table, tmp_path, use_session, commit
):
    @asynccontextmanager
    async def transaction(engine):
        if use_session:
            async with AsyncSession(engine) as session, session.begin():
                yield session
        else:
            async with engine.begin() as connection:
                yield connection

    async def scenario():
        async with engine_for(runtime_url) as engine:
            emitter = AuditEmitter(engine, spool=Spool(tmp_path))
            try:
                async with transaction(engine) as tx:
                    await tx.execute(text(f"INSERT INTO {business_table} (id) VALUES (1)"))
                    receipt = await emitter.record(booking_event(), tx=tx)
                    assert receipt.status is WriteStatus.PENDING_COMMIT
                    if not commit:
                        raise Boom
            except Boom:
                pass
        business = await query(owner_url, f"SELECT id FROM {business_table}")
        return business, await stored_rows(owner_url, "booking")

    business, audit = asyncio.run(scenario())
    assert len(business) == len(audit) == (1 if commit else 0)
    assert_valid_chain(audit)


def test_a_failed_audit_insert_blocks_the_business_change(owner_url, runtime_url, business_table, tmp_path):
    # jsonb cannot hold a NUL character, so the database itself rejects this otherwise valid event.
    approval = Approval(
        approval_id=APPROVAL_ID,
        status="granted",
        approver=Approver(user_id=APPROVER_ID, role="manager"),
        decided_at=1,
        payload_hash=hex64(7),
        reason="bad\x00reason",
    )

    async def scenario():
        async with engine_for(runtime_url) as engine:
            emitter = AuditEmitter(engine, spool=Spool(tmp_path))
            with pytest.raises(AuditWriteError):
                async with engine.begin() as tx:
                    await tx.execute(text(f"INSERT INTO {business_table} (id) VALUES (1)"))
                    await emitter.record(approval_event("granted", approval=approval), tx=tx)
        return await query(owner_url, f"SELECT id FROM {business_table}"), await stored_rows(owner_url, "approval")

    assert asyncio.run(scenario()) == ([], [])


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------
def test_parallel_writers_produce_a_gapless_fork_free_chain(owner_url, runtime_url, tmp_path):
    writers = 12

    async def scenario():
        async with engine_for(runtime_url) as engine:
            emitter = AuditEmitter(engine, spool=Spool(tmp_path))

            async def write():
                async with engine.begin() as tx:
                    receipt = await emitter.record(booking_event(), tx=tx)
                    await asyncio.sleep(0.02)  # hold the head lock so the others really queue
                return receipt

            receipts = await asyncio.wait_for(asyncio.gather(*(write() for _ in range(writers))), timeout=60)
        return receipts, await stored_rows(owner_url, "booking")

    receipts, rows = asyncio.run(scenario())
    assert len(rows) == writers
    assert_valid_chain(rows)
    assert sorted(receipt.seq for receipt in receipts) == list(range(1, writers + 1))


def test_record_many_with_reversed_stream_order_does_not_deadlock(owner_url, runtime_url, tmp_path):
    writers = 12

    async def scenario():
        async with engine_for(runtime_url) as engine:
            emitter = AuditEmitter(engine, spool=Spool(tmp_path))

            async def write(reverse):
                events = [denied_event(), booking_event()]
                if reverse:
                    events.reverse()
                async with engine.begin() as tx:
                    receipts = await emitter.record_many(events, tx=tx)
                    await asyncio.sleep(0.02)
                assert [r.event_id for r in receipts] == [e.event_id for e in events]

            await asyncio.wait_for(asyncio.gather(*(write(n % 2 == 1) for n in range(writers))), timeout=60)
        return await stored_rows(owner_url, "authority"), await stored_rows(owner_url, "booking")

    for rows in asyncio.run(scenario()):
        assert len(rows) == writers
        assert_valid_chain(rows)


# ---------------------------------------------------------------------------
# Batch streams and seals
# ---------------------------------------------------------------------------
async def seal(signer_url, **options):
    async with engine_for(signer_url) as engine:
        async with engine.begin() as connection:
            return await seal_stream(connection, "toolcall", **options)


def assert_seal_matches(result, rows, previous_hash):
    leaves = [
        leaf_hash(seq=r["seq"], record_hash=r["record_hash"], occurred_at=format_timestamp(r["occurred_at"]))
        for r in rows
    ]
    fields = {
        "stream": "toolcall",
        "seq_from": rows[0]["seq"],
        "seq_to": rows[-1]["seq"],
        "row_count": len(rows),
        "merkle_root": merkle_root(leaves),
        "prev_seal_hash": previous_hash,
    }
    assert {name: getattr(result, name) for name in fields} == fields
    assert result.seal_hash == compute_seal_hash(**fields)


def test_batch_rows_are_sealed_and_the_seals_chain(owner_url, runtime_url, signer_url, tmp_path):
    async def scenario():
        async with engine_for(runtime_url) as engine:
            emitter = AuditEmitter(engine, spool=Spool(tmp_path))
            for _ in range(3):
                receipt = await emitter.record(tool_call_event())
                assert receipt.status is WriteStatus.WRITTEN and receipt.seq is None
        rows = await stored_rows(owner_url, "toolcall")
        assert len(rows) == 3
        for row in rows:
            assert row["prev_hash"] is None
            assert compute_record_hash(chain.record_from_row(row), seq=None, prev_hash=None) == row["record_hash"]

        assert await seal(signer_url) is None  # all inside the 5-minute window
        first = await seal(signer_url, settle_seconds=0, max_rows=2)
        second = await seal(signer_url, settle_seconds=0)
        assert_seal_matches(first, rows[:2], GENESIS_HASH)
        assert_seal_matches(second, rows[2:], first.seal_hash)
        assert await seal(signer_url, settle_seconds=0) is None
        stored = await query(owner_url, "SELECT seal_hash FROM audit.seals ORDER BY seq_to")
        assert [s["seal_hash"] for s in stored] == [first.seal_hash, second.seal_hash]

    asyncio.run(scenario())


@pytest.mark.parametrize("old_first", [True, False], ids=["old-then-recent", "recent-then-old"])
def test_the_watermark_stops_at_the_first_recent_row(owner_url, signer_url, old_first):
    def row(number, old):
        sql, params = insert_event(
            stream="toolcall", seq=None, prev_hash=None, event_type="tool_call", record_hash=hex64(number)
        )
        if old:
            # Only the superuser may choose occurred_at.
            sql = sql.replace("(id, stream, seq,", "(occurred_at, id, stream, seq,").replace(
                "VALUES\n  (CAST(:id", "VALUES\n  (clock_timestamp() - interval '1 hour', CAST(:id"
            )
        return sql, params

    async def scenario():
        async with engine_for(owner_url) as engine:
            for number, old in enumerate([old_first, not old_first], start=1):
                async with engine.begin() as connection:
                    await connection.execute(text(row(number, old)[0]), row(number, old)[1])
        return await seal(signer_url), await stored_rows(owner_url, "toolcall")

    result, rows = asyncio.run(scenario())
    if old_first:
        assert_seal_matches(result, rows[:1], GENESIS_HASH)
    else:
        assert result is None


# ---------------------------------------------------------------------------
# Degrade and recover
# ---------------------------------------------------------------------------
class FlakyEngine:
    def __init__(self, engine):
        self.engine = engine
        self.down = True

    def begin(self):
        if self.down:
            raise ConnectionRefusedError("database is down")
        return self.engine.begin()


def test_spooled_events_are_flushed_after_recovery(owner_url, runtime_url, tmp_path):
    events = [tool_call_event(), tool_call_event(event_type="agent.run.started")]

    async def scenario():
        async with engine_for(runtime_url) as engine:
            flaky = FlakyEngine(engine)
            emitter = AuditEmitter(flaky, spool=Spool(tmp_path))
            for event in events:
                assert (await emitter.record(event)).status is WriteStatus.SPOOLED

            for refused in (
                tool_call_event(event_type="audit.access"),
                tool_call_event(authz=Authz(decision="allow", tool_class="state_changing")),
            ):
                with pytest.raises(AuditWriteError):
                    await emitter.record(refused)

            still_down = await emitter.drain_spool()
            assert still_down.stopped_early and still_down.replayed == 0
            assert emitter.spool.size()[0] == 2

            flaky.down = False
            recovered = await emitter.drain_spool()
            assert (recovered.replayed, recovered.quarantined, recovered.stopped_early) == (2, 0, False)
            assert emitter.spool.size() == (0, 0)
        return await stored_rows(owner_url, "toolcall") + await stored_rows(owner_url, "orchestration")

    rows = asyncio.run(scenario())
    assert [row["id"] for row in rows] == [str(event.event_id) for event in events]
    for row, event in zip(rows, events):
        assert row["observed_at"] == format_timestamp(event.observed_at)
        assert json.loads(row["correlation"]) == {"request_id": "req-test-1"}
        assert compute_record_hash(chain.record_from_row(row), seq=None, prev_hash=None) == row["record_hash"]
