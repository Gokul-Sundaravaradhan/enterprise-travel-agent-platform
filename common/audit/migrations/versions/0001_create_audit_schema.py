"""Create the audit schema: events (monthly partitions), streams, chain heads, seals, checkpoints and segments.

Revision ID: 0001
Revises:
Create Date: 2026-11-19

Written by hand and fully explicit on purpose: a migration must keep producing the same schema even after the
application's table definitions change, so it never imports them.

Runs as ``audit_owner`` (the shared runner does ``SET LOCAL ROLE``), so every object below is owned by that role and
the services, which connect as an unprivileged role, can only do what the grants at the end allow:

- the runtime role can INSERT events, and only the listed columns (``occurred_at`` is not among them, so the
  database clock is authoritative and the application cannot backdate an event);
- nobody but the owner can UPDATE, DELETE or TRUNCATE events, and a trigger rejects UPDATE and DELETE even for the
  owner (tampering then needs a deliberate, visible step: disabling the trigger);
- chain heads are changed only by the insert trigger, which runs with the owner's rights.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "audit"

# (stream, mode, description). A migration keeps its own copy of reference data.
STREAMS = [
    ("authority", "chained", "Authorization decisions, blocked actions, tool-call requests and memory changes"),
    ("booking", "chained", "Bookings, modifications and cancellations, with before and after state"),
    ("approval", "chained", "Human approval requests and decisions"),
    ("config", "chained", "Kill switches and tool policy changes"),
    ("audit", "chained", "The audit trail's own events: checkpoints, verification, exports"),
    ("toolcall", "batch", "Tool-call outcomes (high volume, sealed in batches)"),
    ("orchestration", "batch", "Agent run and plan events (high volume, sealed in batches)"),
    ("access", "batch", "Reads of the audit trail itself"),
]

# The only columns a writer may supply. occurred_at is deliberately absent.
WRITABLE_EVENT_COLUMNS = (
    "id, stream, seq, observed_at, prev_hash, record_hash, event_type, outcome, schema_version, "
    "contains_free_text, actor, principal, delegation, authz, approval, action, result, state_delta, correlation"
)

ENSURE_PARTITIONS_FUNCTION = """
CREATE FUNCTION audit.ensure_partitions(months_ahead integer DEFAULT 2) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  month_start date;
  month_end date;
  partition_name text;
  created integer := 0;
BEGIN
  FOR i IN 0..months_ahead LOOP
    month_start := CAST(date_trunc('month', timezone('UTC', now())) + make_interval(months => i) AS date);
    month_end := CAST(month_start + interval '1 month' AS date);
    partition_name := format('events_y%sm%s', to_char(month_start, 'YYYY'), to_char(month_start, 'MM'));
    IF NOT EXISTS (
      SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'audit' AND c.relname = partition_name
    ) THEN
      EXECUTE format(
        'CREATE TABLE audit.%I PARTITION OF audit.events FOR VALUES FROM (%L) TO (%L)',
        partition_name,
        to_char(month_start, 'YYYY-MM-DD') || ' 00:00:00+00',
        to_char(month_end, 'YYYY-MM-DD') || ' 00:00:00+00'
      );
      created := created + 1;
    END IF;
  END LOOP;
  RETURN created;
END;
$fn$
"""

# Validates and records a row's place in its stream. Row triggers on a partitioned table fire on the partition the
# row is routed to, so this cannot change occurred_at (the partition key); the database clock is protected by the
# column grants instead.
EVENTS_BEFORE_INSERT_FUNCTION = """
CREATE FUNCTION audit.events_before_insert() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  stream_mode text;
  head_seq bigint;
  head_hash text;
BEGIN
  SELECT s.mode INTO stream_mode FROM audit.streams s WHERE s.stream = NEW.stream;
  IF stream_mode IS NULL THEN
    RAISE EXCEPTION 'unknown audit stream' USING ERRCODE = 'integrity_constraint_violation';
  END IF;

  IF stream_mode = 'chained' THEN
    -- Lock the stream head, then require the row to be exactly the next link. Two concurrent writers to one stream
    -- serialize here, and a rolled-back writer leaves the head untouched, so the chain has no gaps or forks.
    SELECT h.last_seq, h.last_hash INTO head_seq, head_hash
    FROM audit.stream_heads h WHERE h.stream = NEW.stream FOR UPDATE;
    IF head_seq IS NULL OR NEW.seq IS DISTINCT FROM head_seq + 1 OR NEW.prev_hash IS DISTINCT FROM head_hash THEN
      RAISE EXCEPTION 'audit chain position mismatch' USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    UPDATE audit.stream_heads
    SET last_seq = NEW.seq, last_hash = NEW.record_hash, updated_at = clock_timestamp()
    WHERE stream = NEW.stream;
  ELSE
    IF NEW.prev_hash IS NOT NULL THEN
      RAISE EXCEPTION 'batch streams are not chained' USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    -- Batch rows get their sequence number from the database, whatever the writer supplied.
    NEW.seq := nextval('audit.batch_seq');
  END IF;
  RETURN NEW;
END;
$fn$
"""

EVENTS_REJECT_MUTATION_FUNCTION = """
CREATE FUNCTION audit.events_reject_mutation() RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION 'audit events are append-only' USING ERRCODE = 'restrict_violation';
END;
$fn$
"""

# Used by the emitter: lock a chained stream and learn the position the next event must take.
NEXT_CHAIN_POSITION_FUNCTION = """
CREATE FUNCTION audit.next_chain_position(p_stream text) RETURNS TABLE (next_seq bigint, prev_hash text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  RETURN QUERY
    SELECT h.last_seq + 1, h.last_hash FROM audit.stream_heads h WHERE h.stream = p_stream FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'unknown or unchained audit stream' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
END;
$fn$
"""

EVENTS_VIEW = """
CREATE VIEW audit.v_events AS
SELECT id, stream, seq, occurred_at, observed_at, prev_hash, record_hash, event_type, outcome, schema_version,
       contains_free_text, actor, principal, delegation, authz, approval, action, result, state_delta, correlation
FROM audit.events
"""


def upgrade() -> None:
    op.create_table(
        "streams",
        sa.Column("stream", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("stream", name="pk_streams"),
        sa.CheckConstraint("stream ~ '^[a-z][a-z0-9_]{1,31}$'", name="ck_streams_name_format"),
        sa.CheckConstraint("mode IN ('chained', 'batch')", name="ck_streams_mode"),
        schema=SCHEMA,
    )

    op.create_table(
        "stream_heads",
        sa.Column("stream", sa.Text(), nullable=False),
        sa.Column("last_seq", sa.BigInteger(), nullable=False),
        sa.Column("last_hash", sa.Text(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("stream", name="pk_stream_heads"),
        sa.CheckConstraint("last_seq >= 0", name="ck_stream_heads_seq_non_negative"),
        sa.CheckConstraint("last_hash ~ '^[0-9a-f]{64}$'", name="ck_stream_heads_hash_format"),
        schema=SCHEMA,
    )

    op.create_table(
        "events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("stream", sa.Text(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column(
            "occurred_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False
        ),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("prev_hash", sa.Text(), nullable=True),
        sa.Column("record_hash", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.SmallInteger(), nullable=False),
        sa.Column("contains_free_text", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("actor", postgresql.JSONB(), nullable=False),
        sa.Column("principal", postgresql.JSONB(), nullable=False),
        sa.Column("delegation", postgresql.JSONB(), nullable=True),
        sa.Column("authz", postgresql.JSONB(), nullable=True),
        sa.Column("approval", postgresql.JSONB(), nullable=True),
        sa.Column("action", postgresql.JSONB(), nullable=True),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("state_delta", postgresql.JSONB(), nullable=True),
        sa.Column("correlation", postgresql.JSONB(), nullable=False),
        # A partitioned table's primary key must include the partition key. Uniqueness of (stream, seq) across
        # months is guaranteed by the locked chain head (chained streams) and the sequence (batch streams), and
        # checked by the verifier.
        sa.PrimaryKeyConstraint("occurred_at", "stream", "seq", name="pk_events"),
        sa.CheckConstraint("stream ~ '^[a-z][a-z0-9_]{1,31}$'", name="ck_events_stream_format"),
        sa.CheckConstraint("event_type ~ '^[a-z][a-z0-9_.]{2,63}$'", name="ck_events_event_type_format"),
        sa.CheckConstraint("outcome IN ('success', 'denied', 'failed', 'pending')", name="ck_events_outcome"),
        sa.CheckConstraint("schema_version >= 1", name="ck_events_schema_version"),
        sa.CheckConstraint("record_hash ~ '^[0-9a-f]{64}$'", name="ck_events_record_hash_format"),
        sa.CheckConstraint("prev_hash IS NULL OR prev_hash ~ '^[0-9a-f]{64}$'", name="ck_events_prev_hash_format"),
        sa.CheckConstraint(
            "jsonb_typeof(actor) = 'object' AND jsonb_typeof(principal) = 'object' "
            "AND jsonb_typeof(correlation) = 'object'",
            name="ck_events_required_sections_are_objects",
        ),
        schema=SCHEMA,
        postgresql_partition_by="RANGE (occurred_at)",
    )
    op.create_index("ix_events_stream_seq", "events", ["stream", "seq"], schema=SCHEMA)
    op.create_index(
        "ix_events_principal_user",
        "events",
        [sa.text("(principal ->> 'user_id')"), "occurred_at"],
        schema=SCHEMA,
    )
    # Catches any row whose month has no partition yet, so a missing partition can never stop an action.
    op.execute("CREATE TABLE audit.events_default PARTITION OF audit.events DEFAULT")

    op.execute("CREATE SEQUENCE audit.batch_seq")

    op.create_table(
        "seals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("stream", sa.Text(), nullable=False),
        sa.Column("seq_from", sa.BigInteger(), nullable=False),
        sa.Column("seq_to", sa.BigInteger(), nullable=False),
        sa.Column("row_count", sa.BigInteger(), nullable=False),
        sa.Column("merkle_root", sa.Text(), nullable=False),
        sa.Column("prev_seal_hash", sa.Text(), nullable=False),
        sa.Column("seal_hash", sa.Text(), nullable=False),
        sa.Column("sealed_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_seals"),
        sa.UniqueConstraint("stream", "seq_to", name="uq_seals_stream_seq_to"),
        sa.CheckConstraint("seq_to >= seq_from AND row_count > 0", name="ck_seals_range"),
        schema=SCHEMA,
    )

    op.create_table(
        "checkpoints",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("stream", sa.Text(), nullable=False),
        sa.Column("seq_from", sa.BigInteger(), nullable=False),
        sa.Column("seq_to", sa.BigInteger(), nullable=False),
        sa.Column("row_count", sa.BigInteger(), nullable=False),
        sa.Column("head_hash", sa.Text(), nullable=False),
        sa.Column("prev_checkpoint_hash", sa.Text(), nullable=False),
        sa.Column("key_id", sa.Text(), nullable=False),
        sa.Column("document", postgresql.JSONB(), nullable=False),
        sa.Column("signature", sa.Text(), nullable=False),
        sa.Column("signed_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_checkpoints"),
        sa.UniqueConstraint("stream", "seq_to", name="uq_checkpoints_stream_seq_to"),
        sa.CheckConstraint("seq_to >= seq_from AND row_count > 0", name="ck_checkpoints_range"),
        schema=SCHEMA,
    )

    op.create_table(
        "segments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("row_count", sa.BigInteger(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("archive_uri", sa.Text(), nullable=False),
        sa.Column("manifest", postgresql.JSONB(), nullable=False),
        sa.Column("signature", sa.Text(), nullable=False),
        sa.Column(
            "exported_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False
        ),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("detached_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_segments"),
        sa.UniqueConstraint("month", name="uq_segments_month"),
        sa.CheckConstraint("row_count >= 0", name="ck_segments_row_count"),
        schema=SCHEMA,
    )

    # Functions and triggers.
    op.execute(ENSURE_PARTITIONS_FUNCTION)
    op.execute(EVENTS_BEFORE_INSERT_FUNCTION)
    op.execute(EVENTS_REJECT_MUTATION_FUNCTION)
    op.execute(NEXT_CHAIN_POSITION_FUNCTION)
    op.execute(
        "CREATE TRIGGER trg_events_before_insert BEFORE INSERT ON audit.events "
        "FOR EACH ROW EXECUTE FUNCTION audit.events_before_insert()"
    )
    op.execute(
        "CREATE TRIGGER trg_events_reject_mutation BEFORE UPDATE OR DELETE ON audit.events "
        "FOR EACH ROW EXECUTE FUNCTION audit.events_reject_mutation()"
    )

    # Reference data: the streams, and the genesis head of every chained stream.
    streams_table = sa.table(
        "streams",
        sa.column("stream", sa.Text()),
        sa.column("mode", sa.Text()),
        sa.column("description", sa.Text()),
        schema=SCHEMA,
    )
    op.bulk_insert(
        streams_table,
        [{"stream": stream, "mode": mode, "description": description} for stream, mode, description in STREAMS],
    )
    op.execute(
        "INSERT INTO audit.stream_heads (stream, last_seq, last_hash) "
        "SELECT stream, 0, repeat('0', 64) FROM audit.streams WHERE mode = 'chained'"
    )

    # Partitions for the current month and the next two.
    op.execute("SELECT audit.ensure_partitions(2)")

    op.execute(EVENTS_VIEW)

    # Privileges. Nothing is granted to PUBLIC.
    op.execute("REVOKE ALL ON SCHEMA audit FROM PUBLIC")
    op.execute("GRANT USAGE ON SCHEMA audit TO audit_writer, audit_reader, audit_signer, audit_maintenance")

    op.execute(f"GRANT INSERT ({WRITABLE_EVENT_COLUMNS}) ON audit.events TO audit_writer, audit_signer")
    op.execute(
        "GRANT SELECT ON audit.events, audit.streams, audit.stream_heads, audit.seals, audit.checkpoints, "
        "audit.segments TO audit_signer"
    )
    op.execute("GRANT INSERT ON audit.seals, audit.checkpoints, audit.segments TO audit_signer")
    op.execute("GRANT SELECT ON audit.v_events TO audit_reader")

    for signature in ("audit.ensure_partitions(integer)", "audit.next_chain_position(text)"):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION audit.events_before_insert() FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION audit.events_reject_mutation() FROM PUBLIC")
    op.execute(
        "GRANT EXECUTE ON FUNCTION audit.ensure_partitions(integer) TO audit_writer, audit_signer, audit_maintenance"
    )
    op.execute("GRANT EXECUTE ON FUNCTION audit.next_chain_position(text) TO audit_writer, audit_signer")


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS audit.v_events")
    op.execute("DROP TRIGGER IF EXISTS trg_events_reject_mutation ON audit.events")
    op.execute("DROP TRIGGER IF EXISTS trg_events_before_insert ON audit.events")
    op.execute("DROP FUNCTION IF EXISTS audit.next_chain_position(text)")
    op.execute("DROP FUNCTION IF EXISTS audit.events_reject_mutation()")
    op.execute("DROP FUNCTION IF EXISTS audit.events_before_insert()")
    op.execute("DROP FUNCTION IF EXISTS audit.ensure_partitions(integer)")
    op.drop_table("segments", schema=SCHEMA)
    op.drop_table("checkpoints", schema=SCHEMA)
    op.drop_table("seals", schema=SCHEMA)
    # Dropping the partitioned parent drops every partition, including the default one.
    op.drop_table("events", schema=SCHEMA)
    op.execute("DROP SEQUENCE IF EXISTS audit.batch_seq")
    op.drop_table("stream_heads", schema=SCHEMA)
    op.drop_table("streams", schema=SCHEMA)
