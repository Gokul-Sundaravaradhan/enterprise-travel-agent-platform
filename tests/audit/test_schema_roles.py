"""Schema, roles and append-only tests for the audit trail, against a real PostgreSQL database.

The runtime tests connect as the actual login role the services use (``travel_app_rt``), not as a superuser, so a
passing test proves the privilege is really missing. Group roles (reader, maintenance, writer) are exercised with
``SET LOCAL ROLE`` from the superuser connection, which makes PostgreSQL check that role's privileges.
Every test runs in a rolled-back transaction.
"""

import asyncio
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import IntegrityError, ProgrammingError

from common.audit.constants import CHAINED_STREAMS, GENESIS_HASH, STREAM_MODES
from common.audit.partitions import default_partition_row_count, ensure_partitions, list_partitions
from common.db import build_engine
from tests.audit.helpers import hex64, insert_event
from tests.db_helpers import execute_params, fetch_all, fetch_params

pytestmark = pytest.mark.db

ROLE_NAMES = {"audit_owner", "audit_writer", "audit_reader", "audit_signer", "audit_maintenance", "travel_app_rt"}


def run_async(database_url, work):
    """Run ``work(connection)`` in a rolled-back transaction and return its result."""

    async def _go():
        engine = build_engine(database_url)
        try:
            async with engine.connect() as connection:
                try:
                    return await work(connection)
                finally:
                    await connection.rollback()
        finally:
            await engine.dispose()

    return asyncio.run(_go())


def expected_partition_names(months_ahead: int = 2) -> set[str]:
    now = datetime.now(timezone.utc)
    names = set()
    for offset in range(months_ahead + 1):
        index = now.month - 1 + offset
        names.add(f"events_y{now.year + index // 12}m{index % 12 + 1:02d}")
    return names


# ---------------------------------------------------------------------------
# Roles and ownership
# ---------------------------------------------------------------------------
def test_roles_exist_with_the_right_login_attributes_and_no_special_privileges(owner_url):
    rows = fetch_all(
        owner_url,
        "SELECT rolname, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb FROM pg_roles "
        "WHERE rolname IN ('audit_owner', 'audit_writer', 'audit_reader', 'audit_signer', "
        "'audit_maintenance', 'travel_app_rt')",
    )
    attributes = {
        name: (login, superuser, createrole, createdb) for name, login, superuser, createrole, createdb in rows
    }
    assert set(attributes) == ROLE_NAMES
    assert {name for name, (login, *_rest) in attributes.items() if login} == {"audit_signer", "travel_app_rt"}
    assert not any(
        superuser or createrole or createdb for _login, superuser, createrole, createdb in attributes.values()
    )


def test_the_runtime_role_can_write_audit_events_but_is_not_the_owner(owner_url):
    assert fetch_all(
        owner_url,
        "SELECT pg_has_role('travel_app_rt', 'audit_writer', 'member'), pg_has_role('travel_app_rt', 'audit_owner', 'member')",
    ) == [(True, False)]


def test_every_audit_object_is_owned_by_the_audit_owner(owner_url):
    assert fetch_all(owner_url, "SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname = 'audit'") == [
        ("audit_owner",)
    ]
    assert fetch_all(owner_url, "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'audit'") == [
        ("audit_owner",)
    ]
    assert fetch_all(owner_url, "SELECT DISTINCT viewowner FROM pg_views WHERE schemaname = 'audit'") == [
        ("audit_owner",)
    ]
    assert fetch_all(
        owner_url,
        "SELECT DISTINCT pg_get_userbyid(p.proowner) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'audit'",
    ) == [("audit_owner",)]
    assert fetch_all(
        owner_url,
        "SELECT DISTINCT pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'audit' AND c.relkind = 'S'",
    ) == [("audit_owner",)]


def test_the_expected_tables_exist(owner_url):
    rows = fetch_all(
        owner_url, "SELECT tablename FROM pg_tables WHERE schemaname = 'audit' AND tablename !~ '^events_'"
    )
    assert {name for (name,) in rows} == {
        "alembic_version",
        "streams",
        "stream_heads",
        "events",
        "seals",
        "checkpoints",
        "segments",
    }


def test_the_streams_and_their_modes_are_seeded(owner_url):
    assert fetch_all(owner_url, "SELECT stream, mode FROM audit.streams ORDER BY stream") == sorted(
        STREAM_MODES.items()
    )


def test_every_chained_stream_starts_at_the_genesis_head(owner_url):
    assert fetch_all(owner_url, "SELECT stream, last_seq, last_hash FROM audit.stream_heads ORDER BY stream") == [
        (stream, 0, GENESIS_HASH) for stream in sorted(CHAINED_STREAMS)
    ]


def test_no_function_can_be_called_by_a_role_that_was_not_granted_it(owner_url):
    assert fetch_all(
        owner_url,
        "SELECT has_function_privilege('audit_reader', 'audit.ensure_partitions(integer)', 'EXECUTE'), "
        "has_function_privilege('audit_writer', 'audit.ensure_partitions(integer)', 'EXECUTE')",
    ) == [(False, True)]


# ---------------------------------------------------------------------------
# Partitions
# ---------------------------------------------------------------------------
def test_the_current_and_next_two_months_and_a_default_partition_exist(owner_url):
    names = {
        name
        for (name,) in fetch_all(
            owner_url,
            "SELECT child.relname FROM pg_inherits i JOIN pg_class child ON child.oid = i.inhrelid "
            "JOIN pg_class parent ON parent.oid = i.inhparent JOIN pg_namespace ns ON ns.oid = parent.relnamespace "
            "WHERE ns.nspname = 'audit' AND parent.relname = 'events'",
        )
    }
    assert expected_partition_names() | {"events_default"} <= names


def test_ensure_partitions_is_idempotent_and_creates_only_what_is_missing(owner_url):
    assert fetch_params(owner_url, "SELECT audit.ensure_partitions(2)") == [(0,)]
    assert fetch_params(owner_url, "SELECT audit.ensure_partitions(5)") == [(3,)]  # rolled back afterwards


def test_the_writer_role_can_ensure_partitions_but_the_reader_cannot(owner_url):
    assert fetch_params(owner_url, "SELECT audit.ensure_partitions(2)", role="audit_writer") == [(0,)]
    with pytest.raises(ProgrammingError):
        fetch_params(owner_url, "SELECT audit.ensure_partitions(2)", role="audit_reader")


def test_the_python_partition_helpers(owner_url):
    async def work(connection):
        return (
            await list_partitions(connection),
            await default_partition_row_count(connection),
            await ensure_partitions(connection),
        )

    partitions, default_rows, created = run_async(owner_url, work)
    assert "events_default" in partitions
    assert default_rows == 0
    assert created == 0


def test_a_row_outside_every_partition_lands_in_the_default_partition(owner_url):
    sql, params = insert_event(seq=1, prev_hash=GENESIS_HASH, record_hash=hex64(1))
    # Only a superuser may supply occurred_at; the runtime role has no privilege on that column.
    with_old_date = sql.replace("(id, stream, seq,", "(occurred_at, id, stream, seq,").replace(
        "VALUES\n  (CAST(:id", "VALUES\n  (TIMESTAMPTZ '2000-01-01 00:00:00+00', CAST(:id"
    )
    rows = fetch_params(
        owner_url,
        "SELECT count(*) FROM audit.events WHERE tableoid = CAST('audit.events_default' AS regclass)",
        setup=[(with_old_date, params)],
    )
    assert rows == [(1,)]


# ---------------------------------------------------------------------------
# What the runtime role can do: append, and nothing else
# ---------------------------------------------------------------------------
def test_the_runtime_role_can_append_consecutive_links_to_a_chained_stream(runtime_url):
    first = insert_event(seq=1, prev_hash=GENESIS_HASH, record_hash=hex64(1))
    second = insert_event(seq=2, prev_hash=hex64(1), record_hash=hex64(2))
    execute_params(runtime_url, [first, second])


def test_the_chain_head_advances_with_each_insert(owner_url, runtime_url):
    first = insert_event(seq=1, prev_hash=GENESIS_HASH, record_hash=hex64(1))
    second = insert_event(seq=2, prev_hash=hex64(1), record_hash=hex64(2))
    rows = fetch_params(
        owner_url, "SELECT last_seq, last_hash FROM audit.stream_heads WHERE stream = 'booking'", setup=[first, second]
    )
    assert rows == [(2, hex64(2))]


@pytest.mark.parametrize(
    "statements",
    [
        pytest.param([insert_event(seq=2, prev_hash=GENESIS_HASH)], id="skips-a-sequence-number"),
        pytest.param([insert_event(seq=1, prev_hash=hex64(5))], id="wrong-previous-hash"),
        pytest.param([insert_event(seq=1, prev_hash=None)], id="chained-event-without-a-link"),
        pytest.param(
            [insert_event(seq=1, prev_hash=GENESIS_HASH), insert_event(seq=1, prev_hash=GENESIS_HASH)],
            id="replays-a-sequence-number",
        ),
        pytest.param([insert_event(stream="no_such_stream", seq=1)], id="unknown-stream"),
    ],
)
def test_a_chained_insert_that_is_not_the_next_link_is_rejected(runtime_url, statements):
    with pytest.raises(IntegrityError):
        execute_params(runtime_url, statements)


def test_batch_streams_get_their_sequence_from_the_database_whatever_the_writer_sends(owner_url, runtime_url):
    one = insert_event(stream="toolcall", seq=999, prev_hash=None, event_type="tool_call", record_hash=hex64(11))
    two = insert_event(stream="toolcall", seq=None, prev_hash=None, event_type="tool_call", record_hash=hex64(12))
    rows = fetch_params(
        owner_url, "SELECT seq FROM audit.events WHERE stream = 'toolcall' ORDER BY seq", setup=[one, two]
    )
    assert len(rows) == 2
    assert rows[0][0] != 999
    assert rows[1][0] == rows[0][0] + 1


def test_a_batch_event_cannot_carry_a_chain_link(runtime_url):
    with pytest.raises(IntegrityError):
        execute_params(
            runtime_url, [insert_event(stream="toolcall", seq=None, prev_hash=hex64(1), event_type="tool_call")]
        )


def test_next_chain_position_returns_the_genesis_position_then_follows_the_inserts(runtime_url):
    sql = "SELECT next_seq, prev_hash FROM audit.next_chain_position('booking')"
    assert fetch_params(runtime_url, sql) == [(1, GENESIS_HASH)]
    first = insert_event(seq=1, prev_hash=GENESIS_HASH, record_hash=hex64(1))
    assert fetch_params(runtime_url, sql, setup=[first]) == [(2, hex64(1))]


@pytest.mark.parametrize("stream", ["toolcall", "no_such_stream"])
def test_next_chain_position_refuses_batch_and_unknown_streams(runtime_url, stream):
    with pytest.raises(IntegrityError):
        fetch_params(
            runtime_url, "SELECT next_seq, prev_hash FROM audit.next_chain_position(:stream)", {"stream": stream}
        )


def test_the_occurred_time_comes_from_the_database_clock(owner_url, runtime_url):
    rows = fetch_params(
        owner_url,
        "SELECT occurred_at >= now() AND occurred_at <= clock_timestamp() FROM audit.events WHERE stream = 'booking'",
        setup=[insert_event(seq=1, prev_hash=GENESIS_HASH, record_hash=hex64(1))],
    )
    assert rows == [(True,)]


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param("UPDATE audit.events SET outcome = 'failed'", id="update-events"),
        pytest.param("DELETE FROM audit.events", id="delete-events"),
        pytest.param("TRUNCATE audit.events", id="truncate-events"),
        pytest.param("SELECT count(*) FROM audit.events", id="read-events"),
        pytest.param("SELECT * FROM audit.stream_heads", id="read-heads"),
        pytest.param("UPDATE audit.stream_heads SET last_seq = 99", id="update-heads"),
        pytest.param(
            "INSERT INTO audit.stream_heads (stream, last_seq, last_hash) VALUES ('rogue', 0, repeat('0', 64))",
            id="insert-heads",
        ),
        pytest.param("DELETE FROM audit.checkpoints", id="delete-checkpoints"),
        pytest.param("CREATE TABLE audit.rogue (x integer)", id="create-table-in-audit"),
        pytest.param("CREATE TABLE public.rogue (x integer)", id="create-table-in-public"),
        pytest.param("CREATE SCHEMA rogue", id="create-schema"),
        pytest.param("ALTER TABLE audit.events DISABLE TRIGGER USER", id="disable-the-triggers"),
    ],
)
def test_the_runtime_role_can_do_nothing_but_append(runtime_url, sql):
    with pytest.raises(ProgrammingError):
        execute_params(runtime_url, [sql])


def test_the_runtime_role_cannot_choose_the_event_time(runtime_url):
    sql, params = insert_event(seq=1, prev_hash=GENESIS_HASH, record_hash=hex64(1))
    with_time = sql.replace("(id, stream, seq,", "(occurred_at, id, stream, seq,").replace(
        "VALUES\n  (CAST(:id", "VALUES\n  (TIMESTAMPTZ '2000-01-01 00:00:00+00', CAST(:id"
    )
    with pytest.raises(ProgrammingError):
        execute_params(runtime_url, [(with_time, params)])


# ---------------------------------------------------------------------------
# Even the owner cannot rewrite history by accident, and doing it on purpose is deliberate and detectable
# ---------------------------------------------------------------------------
def test_a_trigger_rejects_updates_and_deletes_even_for_the_owner(owner_url):
    first = insert_event(seq=1, prev_hash=GENESIS_HASH, record_hash=hex64(1))
    with pytest.raises(IntegrityError):
        execute_params(owner_url, [first, "UPDATE audit.events SET outcome = 'failed' WHERE stream = 'booking'"])
    with pytest.raises(IntegrityError):
        execute_params(owner_url, [first, "DELETE FROM audit.events WHERE stream = 'booking'"])


def test_tampering_by_the_owner_requires_the_deliberate_step_of_disabling_the_trigger(owner_url):
    # This documents the limit that makes the hash chain and the signed checkpoints necessary: a privileged insider
    # CAN rewrite a row after disabling the trigger, and the verifier (Batch 3) is what detects it.
    first = insert_event(seq=1, prev_hash=GENESIS_HASH, record_hash=hex64(1))
    execute_params(
        owner_url,
        [
            first,
            "ALTER TABLE audit.events DISABLE TRIGGER USER",
            "UPDATE audit.events SET outcome = 'failed' WHERE stream = 'booking'",
        ],
    )


# ---------------------------------------------------------------------------
# Row constraints
# ---------------------------------------------------------------------------
def _with(sql_and_params, **changes):
    sql, params = sql_and_params
    return sql, {**params, **changes}


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"record_hash": "not-a-hash"}, id="bad-record-hash"),
        pytest.param({"record_hash": hex64(0xABC).upper()}, id="uppercase-record-hash"),
        pytest.param({"outcome": "weird"}, id="bad-outcome"),
        pytest.param({"event_type": "Bad Type"}, id="bad-event-type"),
        pytest.param({"actor": json.dumps("a string, not an object")}, id="actor-not-an-object"),
        pytest.param({"correlation": json.dumps([1, 2])}, id="correlation-not-an-object"),
    ],
)
def test_malformed_rows_are_rejected_by_the_database(runtime_url, changes):
    row = _with(insert_event(seq=1, prev_hash=GENESIS_HASH, record_hash=hex64(1)), **changes)
    with pytest.raises(IntegrityError):
        execute_params(runtime_url, [row])


# ---------------------------------------------------------------------------
# The other roles
# ---------------------------------------------------------------------------
def test_the_reader_sees_events_only_through_the_view(owner_url):
    assert fetch_params(owner_url, "SELECT count(*) FROM audit.v_events", role="audit_reader") == [(0,)]
    with pytest.raises(ProgrammingError):
        fetch_params(owner_url, "SELECT count(*) FROM audit.events", role="audit_reader")


def test_the_maintenance_role_has_no_direct_table_access_in_this_batch(owner_url):
    with pytest.raises(ProgrammingError):
        fetch_params(owner_url, "SELECT count(*) FROM audit.events", role="audit_maintenance")


def test_the_signer_can_read_events_and_record_checkpoints_but_not_change_events(signer_url):
    checkpoint = (
        "INSERT INTO audit.checkpoints (id, stream, seq_from, seq_to, row_count, head_hash, prev_checkpoint_hash, "
        "key_id, document, signature) VALUES (CAST(:id AS uuid), 'booking', 1, 1, 1, :head, :prev, 'key-1', "
        "CAST(:document AS jsonb), 'signature')",
        {
            "id": "0194f3a2-0000-7000-8000-000000000001",
            "head": hex64(1),
            "prev": GENESIS_HASH,
            "document": json.dumps({"stream": "booking"}),
        },
    )
    assert fetch_params(signer_url, "SELECT count(*) FROM audit.events") == [(0,)]
    execute_params(signer_url, [checkpoint])
    with pytest.raises(ProgrammingError):
        execute_params(signer_url, ["UPDATE audit.events SET outcome = 'failed'"])
    with pytest.raises(ProgrammingError):
        execute_params(signer_url, ["DELETE FROM audit.checkpoints"])


def test_the_signer_can_record_its_own_events_in_the_audit_stream(signer_url):
    execute_params(
        signer_url,
        [insert_event(stream="audit", seq=1, prev_hash=GENESIS_HASH, event_type="audit.checkpoint.signed")],
    )
