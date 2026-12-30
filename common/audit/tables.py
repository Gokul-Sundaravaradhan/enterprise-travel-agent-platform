"""Table definitions for the audit trail (schema ``audit`` in the shared Postgres database).

These SQLAlchemy Core definitions mirror migration ``0001``. The emitter, signer and verifier build their queries
from them, and Alembic uses the metadata for autogenerate. Always change the schema through a new Alembic revision,
never by editing 0001. Everything in this schema is owned by ``audit_owner``; the services only ever see it through
the privileges granted in the migration.
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Index,
    MetaData,
    SmallInteger,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from common.audit.constants import SCHEMA

metadata = MetaData(schema=SCHEMA)

# The registry of streams and their integrity mode. New streams are added by migration, never at runtime.
streams = Table(
    "streams",
    metadata,
    Column("stream", Text, primary_key=True),
    Column("mode", Text, nullable=False),
    Column("description", Text, nullable=False),
    CheckConstraint("stream ~ '^[a-z][a-z0-9_]{1,31}$'", name="ck_streams_name_format"),
    CheckConstraint("mode IN ('chained', 'batch')", name="ck_streams_mode"),
)

# The latest position of each chained stream. Only the database's insert trigger changes it.
stream_heads = Table(
    "stream_heads",
    metadata,
    Column("stream", Text, primary_key=True),
    Column("last_seq", BigInteger, nullable=False),
    Column("last_hash", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")),
    CheckConstraint("last_seq >= 0", name="ck_stream_heads_seq_non_negative"),
    CheckConstraint("last_hash ~ '^[0-9a-f]{64}$'", name="ck_stream_heads_hash_format"),
)

# The events, partitioned by month on the database clock. The primary key must include the partition key.
events = Table(
    "events",
    metadata,
    Column("id", Uuid, nullable=False),
    Column("stream", Text, nullable=False),
    Column("seq", BigInteger, nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")),
    Column("observed_at", DateTime(timezone=True), nullable=False),
    Column("prev_hash", Text, nullable=True),
    Column("record_hash", Text, nullable=False),
    Column("event_type", Text, nullable=False),
    Column("outcome", Text, nullable=False),
    Column("schema_version", SmallInteger, nullable=False),
    Column("contains_free_text", Boolean, nullable=False, server_default=text("false")),
    Column("actor", JSONB, nullable=False),
    Column("principal", JSONB, nullable=False),
    Column("delegation", JSONB, nullable=True),
    Column("authz", JSONB, nullable=True),
    Column("approval", JSONB, nullable=True),
    Column("action", JSONB, nullable=True),
    Column("result", JSONB, nullable=True),
    Column("state_delta", JSONB, nullable=True),
    Column("correlation", JSONB, nullable=False),
    CheckConstraint("stream ~ '^[a-z][a-z0-9_]{1,31}$'", name="ck_events_stream_format"),
    CheckConstraint("event_type ~ '^[a-z][a-z0-9_.]{2,63}$'", name="ck_events_event_type_format"),
    CheckConstraint("outcome IN ('success', 'denied', 'failed', 'pending')", name="ck_events_outcome"),
    CheckConstraint("schema_version >= 1", name="ck_events_schema_version"),
    CheckConstraint("record_hash ~ '^[0-9a-f]{64}$'", name="ck_events_record_hash_format"),
    CheckConstraint("prev_hash IS NULL OR prev_hash ~ '^[0-9a-f]{64}$'", name="ck_events_prev_hash_format"),
    CheckConstraint(
        "jsonb_typeof(actor) = 'object' AND jsonb_typeof(principal) = 'object' AND jsonb_typeof(correlation) = 'object'",
        name="ck_events_required_sections_are_objects",
    ),
    postgresql_partition_by="RANGE (occurred_at)",
)
Index("ix_events_stream_seq", events.c.stream, events.c.seq)
Index("ix_events_principal_user", text("(principal ->> 'user_id')"), events.c.occurred_at)

# Merkle seals over batches of rows in the high-volume streams, chained to the previous seal.
seals = Table(
    "seals",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("stream", Text, nullable=False),
    Column("seq_from", BigInteger, nullable=False),
    Column("seq_to", BigInteger, nullable=False),
    Column("row_count", BigInteger, nullable=False),
    Column("merkle_root", Text, nullable=False),
    Column("prev_seal_hash", Text, nullable=False),
    Column("seal_hash", Text, nullable=False),
    Column("sealed_at", DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")),
    UniqueConstraint("stream", "seq_to", name="uq_seals_stream_seq_to"),
    CheckConstraint("seq_to >= seq_from AND row_count > 0", name="ck_seals_range"),
)

# Signed checkpoints: the exact signed document and its Ed25519 signature.
checkpoints = Table(
    "checkpoints",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("stream", Text, nullable=False),
    Column("seq_from", BigInteger, nullable=False),
    Column("seq_to", BigInteger, nullable=False),
    Column("row_count", BigInteger, nullable=False),
    Column("head_hash", Text, nullable=False),
    Column("prev_checkpoint_hash", Text, nullable=False),
    Column("key_id", Text, nullable=False),
    Column("document", JSONB, nullable=False),
    Column("signature", Text, nullable=False),
    Column("signed_at", DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")),
    UniqueConstraint("stream", "seq_to", name="uq_checkpoints_stream_seq_to"),
    CheckConstraint("seq_to >= seq_from AND row_count > 0", name="ck_checkpoints_range"),
)

# Archive manifest: which month was exported, its hash and signature, and whether the partition has been detached.
segments = Table(
    "segments",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("month", Date, nullable=False),
    Column("row_count", BigInteger, nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("archive_uri", Text, nullable=False),
    Column("manifest", JSONB, nullable=False),
    Column("signature", Text, nullable=False),
    Column("exported_at", DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")),
    Column("verified_at", DateTime(timezone=True), nullable=True),
    Column("detached_at", DateTime(timezone=True), nullable=True),
    UniqueConstraint("month", name="uq_segments_month"),
    CheckConstraint("row_count >= 0", name="ck_segments_row_count"),
)
