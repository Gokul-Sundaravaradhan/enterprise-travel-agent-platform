"""Table definitions for the identity service (schema ``identity`` in the shared Postgres database).

These SQLAlchemy Core definitions mirror migration ``0001``. Queries are built from them, and Alembic uses the
metadata for autogenerate. Always change the schema through a new Alembic revision, never by editing 0001.

Design rules recorded here because the schema enforces them:

* ``users.id`` and ``users.tenant_id`` never change (a trigger in the migration rejects it).
* Personal data (``email``, ``display_name``) must agree with ``status``: an ``erased`` user has none, every other
  user has both.
* Role tiers are rows with a ``rank``, not a Postgres enum, so the ladder is data.
"""

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    select,
    text,
)
from sqlalchemy.sql import Select

# Every table of this service lives in its own Postgres schema, qualified explicitly in code.
SCHEMA = "identity"

# Advisory-lock key serializing this service's start-up migrations (flight uses 7_202_601, hotel 7_202_602).
MIGRATION_LOCK_KEY = 7_202_603

metadata = MetaData(schema=SCHEMA)

tenants = Table(
    "tenants",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=text("gen_random_uuid()")),
    # A stable, human-readable label for config, logs and admin tooling; not the opaque ID and not the editable name.
    Column("slug", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("slug", name="uq_tenants_slug"),
    CheckConstraint("slug ~ '^[a-z0-9-]{3,40}$'", name="ck_tenants_slug_format"),
    CheckConstraint("status IN ('active', 'suspended')", name="ck_tenants_status"),
    CheckConstraint("length(btrim(name)) > 0", name="ck_tenants_name_not_empty"),
)

role_tiers = Table(
    "role_tiers",
    metadata,
    Column("code", Text, primary_key=True),
    Column("rank", Integer, nullable=False),
    Column("display_name", Text, nullable=False),
    Column("description", Text, nullable=False),
    UniqueConstraint("rank", name="uq_role_tiers_rank"),
    CheckConstraint("code ~ '^[a-z][a-z_]{1,31}$'", name="ck_role_tiers_code_format"),
    CheckConstraint("rank > 0", name="ck_role_tiers_rank_positive"),
)

users = Table(
    "users",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=text("gen_random_uuid()")),
    Column(
        "tenant_id",
        Uuid,
        ForeignKey("identity.tenants.id", name="fk_users_tenant_id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column(
        "role_tier",
        Text,
        ForeignKey("identity.role_tiers.code", name="fk_users_role_tier", ondelete="RESTRICT"),
        nullable=False,
    ),
    # Stored for later use (notifications, TASK-2.5) and never returned by this service's API.
    Column("email", Text, nullable=True),
    Column("display_name", Text, nullable=True),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("status IN ('active', 'disabled', 'erased')", name="ck_users_status"),
    CheckConstraint("email IS NULL OR email = lower(email)", name="ck_users_email_lowercase"),
    CheckConstraint("email IS NULL OR email ~ '^[^@\\s]+@[^@\\s]+$'", name="ck_users_email_shape"),
    CheckConstraint(
        "display_name IS NULL OR length(btrim(display_name)) > 0",
        name="ck_users_display_name_not_empty",
    ),
    CheckConstraint(
        "(status = 'erased' AND email IS NULL AND display_name IS NULL) "
        "OR (status <> 'erased' AND email IS NOT NULL AND display_name IS NOT NULL)",
        name="ck_users_pii_matches_status",
    ),
)

# The one index written by hand: unique email per tenant, case-insensitively. A UNIQUE constraint cannot take an
# expression, so this is a unique index. NULL emails (erased users) are distinct, so any number can coexist.
Index("uq_users_tenant_email_lower", users.c.tenant_id, func.lower(users.c.email), unique=True)


def user_select() -> Select:
    """The shape the API returns for a user: identifiers, tier with its rank, and status. No personal data."""
    return select(
        users.c.id,
        users.c.tenant_id,
        users.c.role_tier,
        role_tiers.c.rank.label("role_tier_rank"),
        users.c.status,
    ).select_from(users.join(role_tiers, users.c.role_tier == role_tiers.c.code))
