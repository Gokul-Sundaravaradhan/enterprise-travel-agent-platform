"""Create the identity schema: tenants, role tiers and users.

Revision ID: 0001
Revises:
Create Date: 2026-11-19

Written by hand and fully explicit on purpose: a migration must keep producing the same schema even after the
application's table definitions change, so it never imports them.

The four role tiers are inserted here because they are required reference data (users have a foreign key to them),
so they must exist even when the demo seed is switched off. Demo tenants and users are not created here.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "identity"

# (code, rank, display name, description). Ranks leave gaps for future tiers.
ROLE_TIERS = [
    ("employee", 10, "Employee", "A traveler booking for themselves under the standard travel policy."),
    ("manager", 20, "Manager", "Approves out-of-policy bookings for their reports; higher spending limits."),
    ("director", 30, "Director", "Approves higher-value and exception bookings; department-level limits."),
    ("executive", 40, "Executive", "Highest tier: executive travel entitlements and final approvals."),
]

# Keeps the identity keys immutable and maintains updated_at. Raising with SQLSTATE 23000 surfaces as an
# integrity error, like any other constraint violation.
USERS_BEFORE_UPDATE_FUNCTION = """
CREATE FUNCTION identity.users_before_update() RETURNS trigger AS $fn$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id THEN
    RAISE EXCEPTION 'identity.users.id is immutable' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
    RAISE EXCEPTION 'identity.users.tenant_id is immutable' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  NEW.updated_at := now();
  RETURN NEW;
END;
$fn$ LANGUAGE plpgsql
"""


def upgrade() -> None:
    op.create_table(
        "tenants",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'active'"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_tenants"),
        sa.UniqueConstraint("slug", name="uq_tenants_slug"),
        sa.CheckConstraint("slug ~ '^[a-z0-9-]{3,40}$'", name="ck_tenants_slug_format"),
        sa.CheckConstraint("status IN ('active', 'suspended')", name="ck_tenants_status"),
        sa.CheckConstraint("length(btrim(name)) > 0", name="ck_tenants_name_not_empty"),
        schema=SCHEMA,
    )

    op.create_table(
        "role_tiers",
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("code", name="pk_role_tiers"),
        sa.UniqueConstraint("rank", name="uq_role_tiers_rank"),
        sa.CheckConstraint("code ~ '^[a-z][a-z_]{1,31}$'", name="ck_role_tiers_code_format"),
        sa.CheckConstraint("rank > 0", name="ck_role_tiers_rank_positive"),
        schema=SCHEMA,
    )

    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("role_tier", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default=sa.text("'active'"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], [f"{SCHEMA}.tenants.id"], name="fk_users_tenant_id", ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["role_tier"], [f"{SCHEMA}.role_tiers.code"], name="fk_users_role_tier", ondelete="RESTRICT"
        ),
        sa.CheckConstraint("status IN ('active', 'disabled', 'erased')", name="ck_users_status"),
        sa.CheckConstraint("email IS NULL OR email = lower(email)", name="ck_users_email_lowercase"),
        sa.CheckConstraint("email IS NULL OR email ~ '^[^@\\s]+@[^@\\s]+$'", name="ck_users_email_shape"),
        sa.CheckConstraint(
            "display_name IS NULL OR length(btrim(display_name)) > 0",
            name="ck_users_display_name_not_empty",
        ),
        sa.CheckConstraint(
            "(status = 'erased' AND email IS NULL AND display_name IS NULL) "
            "OR (status <> 'erased' AND email IS NOT NULL AND display_name IS NOT NULL)",
            name="ck_users_pii_matches_status",
        ),
        schema=SCHEMA,
    )

    # The one hand-written index: unique email per tenant, case-insensitive. NULL emails (erased users) are distinct.
    op.create_index(
        "uq_users_tenant_email_lower",
        "users",
        ["tenant_id", sa.text("lower(email)")],
        unique=True,
        schema=SCHEMA,
    )

    op.execute(USERS_BEFORE_UPDATE_FUNCTION)
    op.execute(
        "CREATE TRIGGER trg_users_before_update BEFORE UPDATE ON identity.users "
        "FOR EACH ROW EXECUTE FUNCTION identity.users_before_update()"
    )

    tiers = sa.table(
        "role_tiers",
        sa.column("code", sa.Text()),
        sa.column("rank", sa.Integer()),
        sa.column("display_name", sa.Text()),
        sa.column("description", sa.Text()),
        schema=SCHEMA,
    )
    op.bulk_insert(
        tiers,
        [
            {"code": code, "rank": rank, "display_name": display_name, "description": description}
            for code, rank, display_name, description in ROLE_TIERS
        ],
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_users_before_update ON identity.users")
    op.execute("DROP FUNCTION IF EXISTS identity.users_before_update()")
    # Dropping a table drops its indexes; children go first because of the foreign keys.
    op.drop_table("users", schema=SCHEMA)
    op.drop_table("role_tiers", schema=SCHEMA)
    op.drop_table("tenants", schema=SCHEMA)
