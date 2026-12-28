"""Shared fixtures and builders for the integrity, archive and query tests.

These tests COMMIT and then empty the audit tables. The fixture refuses to start on a trail that already has data.
"""

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import text

from common.audit import chain
from common.audit.emitter import AuditEmitter
from common.audit.keys import KeyRing, SigningKey
from common.audit.sign import run_signer
from common.audit.spool import Spool
from common.audit.verify import verify_database
from common.db import build_engine
from tests.audit.helpers import booking_event, tool_call_event


@asynccontextmanager
async def engine_for(url):
    engine = build_engine(url)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _execute(url, statements):
    async with engine_for(url) as engine:
        async with engine.begin() as connection:
            for statement in statements:
                await connection.execute(text(statement))


def execute(url, *statements):
    asyncio.run(_execute(url, statements))


def query(url, sql, **params):
    async def run():
        async with engine_for(url) as engine:
            async with engine.connect() as connection:
                return [dict(row) for row in (await connection.execute(text(sql), params)).mappings()]

    return asyncio.run(run())


def tamper(owner_url, statement):
    """Change protected rows as the superuser, with triggers switched off for this transaction only."""
    execute(owner_url, "SET LOCAL session_replication_role = replica", statement)


def new_key():
    return SigningKey(Ed25519PrivateKey.generate())


def ring_of(*keys):
    ring = KeyRing()
    for key in keys:
        ring.add(key.public_key)
    return ring


def private_base64(private_key):
    return base64.b64encode(private_key.private_bytes_raw()).decode("ascii")


def seed(runtime_url, spool_dir, count=3):
    """``count`` chained booking events and ``count`` batch tool-call events, written by the runtime role."""

    async def run():
        async with engine_for(runtime_url) as engine:
            emitter = AuditEmitter(engine, spool=Spool(spool_dir))
            for _ in range(count):
                async with engine.begin() as tx:
                    await emitter.record(booking_event(), tx=tx)
                await emitter.record(tool_call_event())

    asyncio.run(run())


def sign(signer_url, key, **options):
    async def run():
        async with engine_for(signer_url) as engine:
            return await run_signer(engine, key, settle_seconds=0, **options)

    return asyncio.run(run())


def verify(signer_url, keyring, **options):
    async def run():
        async with engine_for(signer_url) as engine:
            return await verify_database(engine, keyring, **options)

    return asyncio.run(run())


def past_month(months_ago=3):
    today = datetime.now(timezone.utc).date()
    index = today.year * 12 + today.month - 1 - months_ago
    return date(index // 12, index % 12 + 1, 1)


def partition_of(month):
    return f"events_y{month.year:04d}m{month.month:02d}"


_BACKDATED_INSERT = text(
    """
    INSERT INTO audit.events
      (occurred_at, id, stream, seq, observed_at, prev_hash, record_hash, event_type, outcome, schema_version,
       contains_free_text, actor, principal, delegation, authz, approval, action, result, state_delta, correlation)
    VALUES
      (CAST(:occurred_at AS timestamptz), CAST(:id AS uuid), :stream, CAST(:seq AS bigint),
       CAST(:observed_at AS timestamptz), CAST(:prev_hash AS text), :record_hash, :event_type, :outcome,
       CAST(:schema_version AS smallint), CAST(:contains_free_text AS boolean), CAST(:actor AS jsonb),
       CAST(:principal AS jsonb), CAST(:delegation AS jsonb), CAST(:authz AS jsonb), CAST(:approval AS jsonb),
       CAST(:action AS jsonb), CAST(:result AS jsonb), CAST(:state_delta AS jsonb), CAST(:correlation AS jsonb))
    """
)


def seed_past(owner_url, month, count=3):
    """Valid chained and batch events dated inside a past month. Only the superuser can choose ``occurred_at``."""

    async def run():
        async with engine_for(owner_url) as engine:
            start = datetime(month.year, month.month, 10, tzinfo=timezone.utc)
            for number in range(count):
                for event in (booking_event(), tool_call_event()):
                    async with engine.begin() as connection:
                        position = None
                        if event.is_chained:
                            position = await chain.next_position(connection, event.stream)
                        row = chain.build_row(
                            event,
                            seq=position.seq if position else None,
                            prev_hash=position.prev_hash if position else None,
                        )
                        row["observed_at"] = datetime.fromisoformat(row["observed_at"].replace("Z", "+00:00"))
                        row["occurred_at"] = start + timedelta(seconds=number)
                        await connection.execute(_BACKDATED_INSERT, row)

    asyncio.run(run())


@pytest.fixture
def clean_trail(owner_url):
    found = query(
        owner_url,
        "SELECT (SELECT count(*) FROM audit.events) + (SELECT count(*) FROM audit.seals) "
        "+ (SELECT count(*) FROM audit.checkpoints) + (SELECT count(*) FROM audit.segments) "
        "+ (SELECT count(*) FROM audit.stream_heads WHERE last_seq <> 0) AS used",
    )
    assert found == [{"used": 0}], "these tests need an empty audit trail; refusing to delete existing data"
    yield
    execute(
        owner_url,
        "TRUNCATE audit.events, audit.seals, audit.checkpoints, audit.segments",
        "UPDATE audit.stream_heads SET last_seq = 0, last_hash = repeat('0', 64)",
    )


@pytest.fixture
def old_partition(owner_url, clean_trail):
    """An attached partition for a month three months ago, owned by audit_owner like the real ones."""
    month = past_month()
    following = past_month(2)
    drop = f"DROP TABLE IF EXISTS audit.{partition_of(month)}"
    execute(
        owner_url,
        drop,
        "SET LOCAL ROLE audit_owner",
        f"CREATE TABLE audit.{partition_of(month)} PARTITION OF audit.events "
        f"FOR VALUES FROM ('{month} 00:00:00+00') TO ('{following} 00:00:00+00')",
    )
    yield month
    execute(owner_url, drop)


@pytest.fixture
def audit_env(monkeypatch, tmp_path, signer_url, runtime_url):
    monkeypatch.setenv("AUDIT_ALLOW_DEV_KEYS", "true")
    monkeypatch.delenv("AUDIT_SIGNING_KEY", raising=False)
    monkeypatch.delenv("AUDIT_ALLOW_REFERENCE_ACTION", raising=False)
    monkeypatch.setenv("AUDIT_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("AUDIT_PUBLIC_KEYS_DIR", str(tmp_path / "security"))
    monkeypatch.setenv("AUDIT_ARCHIVE_URI", str(tmp_path / "archive"))
    monkeypatch.setenv("AUDIT_SIGNER_DATABASE_URL", signer_url)
    monkeypatch.setenv("DATABASE_URL", runtime_url)
    return tmp_path
