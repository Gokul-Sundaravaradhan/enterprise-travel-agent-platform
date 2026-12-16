"""Alembic environment for identity_api. All logic is shared in common/alembic_env.py."""

from alembic import context

from common.alembic_env import run_migrations
from identity_api.database import SCHEMA, metadata

run_migrations(context, schema=SCHEMA, metadata=metadata)
