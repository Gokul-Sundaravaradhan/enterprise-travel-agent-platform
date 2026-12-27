"""Constants shared by every part of the audit trail: schema, lock keys, roles, streams and the genesis hash."""

# The Postgres schema that holds the audit trail (one schema per component, like flight, hotel and identity).
SCHEMA = "audit"

# Advisory-lock keys. Flight, hotel and identity use 7_202_601, 7_202_602 and 7_202_603.
MIGRATION_LOCK_KEY = 7_202_604
SIGNER_LOCK_KEY = 7_202_605

# Version of the event schema. Part of every record, so the canonical form can evolve without invalidating old rows.
SCHEMA_VERSION = 1

# The "previous hash" of the first event in every chained stream.
GENESIS_HASH = "0" * 64

# Database roles (created by scripts/db/audit_roles.sql).
ROLE_OWNER = "audit_owner"
ROLE_WRITER = "audit_writer"
ROLE_READER = "audit_reader"
ROLE_SIGNER = "audit_signer"
ROLE_MAINTENANCE = "audit_maintenance"
ROLE_RUNTIME = "travel_app_rt"

# Streams. A CHAINED stream links every event to the previous one at insert time (state-changing and authority
# events: low volume, strongest guarantee). A BATCH stream is inserted without a link and sealed in batches by the
# daily signer (high-volume read-only and orchestration events).
STREAM_AUTHORITY = "authority"
STREAM_BOOKING = "booking"
STREAM_APPROVAL = "approval"
STREAM_CONFIG = "config"
STREAM_AUDIT = "audit"
STREAM_TOOLCALL = "toolcall"
STREAM_ORCHESTRATION = "orchestration"
STREAM_ACCESS = "access"

MODE_CHAINED = "chained"
MODE_BATCH = "batch"

STREAM_MODES = {
    STREAM_AUTHORITY: MODE_CHAINED,
    STREAM_BOOKING: MODE_CHAINED,
    STREAM_APPROVAL: MODE_CHAINED,
    STREAM_CONFIG: MODE_CHAINED,
    STREAM_AUDIT: MODE_CHAINED,
    STREAM_TOOLCALL: MODE_BATCH,
    STREAM_ORCHESTRATION: MODE_BATCH,
    STREAM_ACCESS: MODE_BATCH,
}

CHAINED_STREAMS = tuple(name for name, mode in STREAM_MODES.items() if mode == MODE_CHAINED)
BATCH_STREAMS = tuple(name for name, mode in STREAM_MODES.items() if mode == MODE_BATCH)

# How many months ahead of the current one partitions are created (current month plus this many).
PARTITION_MONTHS_AHEAD = 2
