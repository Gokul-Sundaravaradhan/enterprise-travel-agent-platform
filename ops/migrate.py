"""Apply every schema migration over the owner connection: ``python -m ops.migrate``.

This is the only thing that changes the database structure in a deployed environment. It runs the audit migrations
(the same ``env.py`` that ``alembic -c common/audit/alembic.ini upgrade head`` uses, plus upcoming partitions), then
each service's migrations and mock-data seed. It reads ``MIGRATION_DATABASE_URL`` (else ``DATABASE_URL``), which must
be a direct connection. It is safe to run again: applied revisions are skipped.

The roles must exist first (``scripts/bootstrap_neon_audit_roles.py``). The audit migrations run first so that a
missing role fails before anything else changes.
"""

import asyncio
from pathlib import Path
from typing import Optional

from common.audit.migrate import migrate_audit
from common.db import build_engine, env_flag, get_migration_database_url, migrate_and_seed
from flight_api import database as flight_database
from flight_api.seed import seed_mock_data as seed_flights
from hotel_api import database as hotel_database
from hotel_api.seed import seed_mock_data as seed_hotels
from identity_api import database as identity_database

REPO_ROOT = Path(__file__).resolve().parents[1]

# Identity gets no seed: it is not deployed, and its mock data is demo users.
SERVICES = (
    ("flight_api", flight_database.MIGRATION_LOCK_KEY, seed_flights),
    ("hotel_api", hotel_database.MIGRATION_LOCK_KEY, seed_hotels),
    ("identity_api", identity_database.MIGRATION_LOCK_KEY, None),
)


async def migrate_all(database_url: Optional[str] = None) -> None:
    url = database_url or get_migration_database_url()
    await migrate_audit(url)
    print("audit: up to date")

    seed_enabled = env_flag("SEED_MOCK_DATA", default=True)
    engine = build_engine(url)
    try:
        for service, lock_key, seed in SERVICES:
            await migrate_and_seed(
                engine,
                migrations_dir=REPO_ROOT / service / "migrations",
                lock_key=lock_key,
                seed=seed if seed_enabled else None,
            )
            print(f"{service}: up to date")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(migrate_all())
