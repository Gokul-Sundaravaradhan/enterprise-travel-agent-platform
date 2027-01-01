"""Add flight.idempotency_keys (TASK-2.4).

Revision ID: 0003
Revises: 0002
Create Date: 2027-01-01

Additive only, so the revision that is still serving keeps working while this runs.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "flight"

# A claim is inserted before its outcome is known, so these columns cannot be NOT NULL, and PostgreSQL cannot defer
# NOT NULL or CHECK. A deferred constraint trigger enforces completeness at COMMIT instead. It re-reads the row,
# because NEW holds the row as it was when the trigger was queued (the bare claim).
COMPLETENESS_FUNCTION = """
CREATE FUNCTION flight.assert_idempotency_key_complete() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF EXISTS (
    SELECT 1 FROM flight.idempotency_keys
    WHERE principal_scope = NEW.principal_scope AND operation = NEW.operation AND key_hash = NEW.key_hash
      AND (booking_id IS NULL OR response_status IS NULL OR response_body IS NULL
           OR original_audit_event_id IS NULL)
  ) THEN
    RAISE EXCEPTION 'incomplete idempotency claim' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NULL;
END
$fn$
"""

COMPLETENESS_TRIGGER = """
CREATE CONSTRAINT TRIGGER trg_idempotency_keys_complete
AFTER INSERT OR UPDATE ON flight.idempotency_keys
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION flight.assert_idempotency_key_complete()
"""

# DELETE is revoked because the default privileges from scripts/db/audit_roles.sql give it.
GRANT_RUNTIME = """
DO $grant$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'travel_app_rt') THEN
    GRANT USAGE ON SCHEMA flight TO travel_app_rt;
    GRANT SELECT, INSERT, UPDATE ON flight.idempotency_keys TO travel_app_rt;
    REVOKE DELETE ON flight.idempotency_keys FROM travel_app_rt;
  END IF;
END
$grant$
"""


def upgrade() -> None:
    op.create_table(
        "idempotency_keys",
        sa.Column("principal_scope", sa.Text(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("key_hash", sa.Text(), nullable=False),
        sa.Column("request_fingerprint", sa.Text(), nullable=False),
        sa.Column("booking_id", sa.Uuid(), nullable=True),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("response_body", postgresql.JSONB(), nullable=True),
        sa.Column("original_audit_event_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        # NOT DEFERRABLE (the default), so it can arbitrate INSERT ... ON CONFLICT.
        sa.PrimaryKeyConstraint("principal_scope", "operation", "key_hash", name="pk_idempotency_keys"),
        sa.ForeignKeyConstraint(
            ["booking_id"], [f"{SCHEMA}.bookings.id"], name="fk_idempotency_keys_booking_id", ondelete="RESTRICT"
        ),
        schema=SCHEMA,
    )
    op.execute(COMPLETENESS_FUNCTION)
    op.execute(COMPLETENESS_TRIGGER)
    op.execute(GRANT_RUNTIME)


def downgrade() -> None:
    # Forgets every key, so earlier requests could be executed again. For development only.
    op.drop_table("idempotency_keys", schema=SCHEMA)
    op.execute("DROP FUNCTION flight.assert_idempotency_key_complete()")
