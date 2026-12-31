"""Add flight.bookings (TASK-2.3).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-31

Additive only, so the revision that is still serving keeps working while this runs.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "flight"

# The explicit grant covers a database where the default privileges from scripts/db/audit_roles.sql were not applied.
# Those defaults also give DELETE, so it is revoked: a booking is cancelled, never deleted.
GRANT_RUNTIME = """
DO $grant$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'travel_app_rt') THEN
    GRANT USAGE ON SCHEMA flight TO travel_app_rt;
    GRANT SELECT, INSERT, UPDATE ON flight.bookings TO travel_app_rt;
    REVOKE DELETE ON flight.bookings FROM travel_app_rt;
  END IF;
END
$grant$
"""


def upgrade() -> None:
    op.create_table(
        "bookings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("flight_id", sa.BigInteger(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.Integer(), nullable=False),
        sa.Column("total_price", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_bookings"),
        sa.ForeignKeyConstraint(
            ["flight_id"], [f"{SCHEMA}.flights.id"], name="fk_bookings_flight_id", ondelete="RESTRICT"
        ),
        sa.CheckConstraint("quantity > 0", name="ck_bookings_quantity_positive"),
        sa.CheckConstraint("unit_price >= 0 AND total_price >= 0", name="ck_bookings_prices_non_negative"),
        sa.CheckConstraint("status IN ('confirmed', 'cancelled')", name="ck_bookings_status"),
        sa.CheckConstraint("(status = 'cancelled') = (cancelled_at IS NOT NULL)", name="ck_bookings_cancelled_at"),
        sa.CheckConstraint("(user_id IS NULL) = (tenant_id IS NULL)", name="ck_bookings_owner"),
        schema=SCHEMA,
    )
    op.create_index("ix_bookings_flight_id", "bookings", ["flight_id"], schema=SCHEMA)
    op.execute(GRANT_RUNTIME)


def downgrade() -> None:
    # Destroys every booking. For development only.
    op.drop_table("bookings", schema=SCHEMA)
