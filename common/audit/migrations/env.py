"""Alembic environment for the audit trail. The shared logic lives in common/alembic_env.py.

Everything this migration creates (including Alembic's own version table) is owned by ``audit_owner``: the shared
runner switches to that role with ``SET LOCAL ROLE`` after making sure the schema exists. The connecting user must
therefore be a member of ``audit_owner``, which scripts/db/audit_roles.sql arranges.
"""

from alembic import context

from common.alembic_env import run_migrations
from common.audit.constants import ROLE_OWNER, SCHEMA
from common.audit.tables import metadata

run_migrations(context, schema=SCHEMA, metadata=metadata, role=ROLE_OWNER)
