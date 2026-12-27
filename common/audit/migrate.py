"""Owner-path runner for the audit schema: ``python -m common.audit.migrate``.

The services connect as an unprivileged role and cannot run DDL, so they never migrate the audit schema. This runner
does it, using the owner connection (``MIGRATION_DATABASE_URL``, falling back to ``DATABASE_URL``). It is used by:

- developers, once per database (after ``scripts/db/audit_roles.sql``);
- the test fixtures;
- the migration job in deployed environments.

It also calls ``audit.ensure_partitions`` every time, so running it periodically keeps the upcoming months' partitions
in place even when no new migration exists.
"""

import asyncio
from pathlib import Path
from typing import Optional

from common.audit.constants import MIGRATION_LOCK_KEY
from common.audit.partitions import ensure_partitions
from common.db import build_engine, get_migration_database_url, migrate_and_seed

MIGRATIONS_DIR = Path(__file__).with_name("migrations")


async def migrate_audit(database_url: Optional[str] = None) -> int:
    """Apply pending audit migrations and make sure the upcoming partitions exist. Returns partitions created."""
    engine = build_engine(database_url or get_migration_database_url())
    try:
        await migrate_and_seed(engine, migrations_dir=MIGRATIONS_DIR, lock_key=MIGRATION_LOCK_KEY, seed=None)
        async with engine.begin() as connection:
            return await ensure_partitions(connection)
    finally:
        await engine.dispose()


def main() -> None:
    created = asyncio.run(migrate_audit())
    print(f"audit schema is up to date ({created} new partition(s) created)")


if __name__ == "__main__":
    main()
