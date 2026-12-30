"""Tests for the two-connection start-up in common/db.py (migrate as the owner, serve as an unprivileged role).

The unit tests need no database. The database tests build fresh databases with the roles applied, so they prove the
real property: the service migrates with the owner connection, then serves requests as ``travel_app_rt``, which can
read and write business data but cannot create anything.
"""

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from common.db import get_migration_database_url, initialize_database, run_migrations_on_start
from flight_api.app import app as flight_app
from hotel_api.app import app as hotel_app
from identity_api.app import app as identity_app
from identity_api.database import MIGRATION_LOCK_KEY
from identity_api.seed import DEMO_USERS, seed_mock_data
from ops.migrate import migrate_all
from tests.db_helpers import RUNTIME_PASSWORD, RUNTIME_ROLE, apply_role_scripts, ensure_database, fetch_all, role_url

IDENTITY_MIGRATIONS = Path(__file__).resolve().parents[1] / "identity_api" / "migrations"


# ---------------------------------------------------------------------------
# Unit tests: configuration only
# ---------------------------------------------------------------------------
def test_the_migration_url_falls_back_to_the_database_url(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://runtime:pw@host/db")
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    assert get_migration_database_url() == "postgresql://runtime:pw@host/db"


def test_the_migration_url_can_be_set_separately(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://runtime:pw@host/db")
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql://owner:pw@host/db")
    assert get_migration_database_url() == "postgresql://owner:pw@host/db"


def test_an_empty_migration_url_counts_as_unset(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://runtime:pw@host/db")
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "")
    assert get_migration_database_url() == "postgresql://runtime:pw@host/db"


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, False), ("true", True), ("1", True), ("false", False), ("0", False)]
)
def test_running_migrations_on_start_defaults_to_false(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("RUN_MIGRATIONS_ON_START", raising=False)
    else:
        monkeypatch.setenv("RUN_MIGRATIONS_ON_START", raw)
    assert run_migrations_on_start() is expected


# ---------------------------------------------------------------------------
# Database tests
# ---------------------------------------------------------------------------
def fresh_database(postgres_url: str, suffix: str) -> str:
    base = make_url(postgres_url)
    url = base.set(database=f"{base.database}_{suffix}").render_as_string(hide_password=False)
    ensure_database(url, recreate=True)
    apply_role_scripts(url)
    return url


async def scalar(engine, sql: str):
    async with engine.connect() as connection:
        return (await connection.execute(text(sql))).scalar_one()


async def initialize(seed=seed_mock_data):
    return await initialize_database(migrations_dir=IDENTITY_MIGRATIONS, lock_key=MIGRATION_LOCK_KEY, seed=seed)


@pytest.mark.db
def test_the_service_migrates_as_the_owner_and_serves_as_the_unprivileged_role(postgres_url, monkeypatch):
    owner_url = fresh_database(postgres_url, "engines_split")
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_url)
    monkeypatch.setenv("DATABASE_URL", role_url(owner_url, RUNTIME_ROLE, RUNTIME_PASSWORD))
    monkeypatch.setenv("RUN_MIGRATIONS_ON_START", "true")

    async def work():
        engine = await initialize()
        try:
            assert await scalar(engine, "SELECT current_user") == RUNTIME_ROLE
            assert await scalar(engine, "SELECT count(*) FROM identity.role_tiers") == 4
            assert await scalar(engine, "SELECT count(*) FROM identity.users") == len(DEMO_USERS)

            # It can write business data...
            async with engine.connect() as connection:
                await connection.execute(
                    text("INSERT INTO identity.tenants (slug, name) VALUES ('runtime-write', 'Runtime Write')")
                )
                await connection.rollback()

            # ...and it cannot change the structure.
            async with engine.connect() as connection:
                with pytest.raises(ProgrammingError):
                    await connection.execute(text("CREATE TABLE identity.rogue (x integer)"))
        finally:
            await engine.dispose()

    asyncio.run(work())


@pytest.mark.db
def test_without_a_separate_migration_url_one_connection_does_both_jobs(postgres_url, monkeypatch):
    owner_url = fresh_database(postgres_url, "engines_single")
    monkeypatch.setenv("DATABASE_URL", owner_url)
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.setenv("RUN_MIGRATIONS_ON_START", "true")

    async def work():
        engine = await initialize()
        try:
            # The original behavior: the serving connection is the one that migrated.
            assert await scalar(engine, "SELECT current_user") == make_url(owner_url).username
            assert await scalar(engine, "SELECT count(*) FROM identity.role_tiers") == 4
        finally:
            await engine.dispose()

    asyncio.run(work())


@pytest.mark.db
@pytest.mark.parametrize("service_app", [flight_app, hotel_app, identity_app], ids=["flight", "hotel", "identity"])
def test_booting_a_service_does_not_migrate_by_default(postgres_url, monkeypatch, service_app):
    url = fresh_database(postgres_url, "engines_boot")
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.delenv("RUN_MIGRATIONS_ON_START", raising=False)

    with TestClient(service_app) as client:
        assert client.get("/ready").status_code == 200

    query = "SELECT count(*) FROM pg_namespace WHERE nspname IN ('flight', 'hotel', 'identity')"
    assert fetch_all(url, query)[0][0] == 0


@pytest.mark.db
def test_the_migration_job_migrates_every_schema_and_can_run_twice(postgres_url, monkeypatch):
    url = fresh_database(postgres_url, "engines_job")
    monkeypatch.delenv("SEED_MOCK_DATA", raising=False)

    asyncio.run(migrate_all(url))
    asyncio.run(migrate_all(url))

    query = "SELECT count(*) FROM pg_namespace WHERE nspname IN ('audit', 'flight', 'hotel', 'identity')"
    assert fetch_all(url, query)[0][0] == 4
    assert fetch_all(url, "SELECT count(*) FROM flight.flights")[0][0] > 0


@pytest.mark.db
def test_migration_and_seeding_are_skipped_when_disabled(postgres_url, monkeypatch):
    owner_url = fresh_database(postgres_url, "engines_skip")
    monkeypatch.setenv("DATABASE_URL", role_url(owner_url, RUNTIME_ROLE, RUNTIME_PASSWORD))
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_url)
    monkeypatch.setenv("RUN_MIGRATIONS_ON_START", "false")

    async def work():
        engine = await initialize()
        try:
            assert await scalar(engine, "SELECT 1") == 1
            assert await scalar(engine, "SELECT count(*) FROM pg_namespace WHERE nspname = 'identity'") == 0
        finally:
            await engine.dispose()

    asyncio.run(work())


@pytest.mark.db
def test_seeding_can_be_turned_off_while_migrations_still_run(postgres_url, monkeypatch):
    owner_url = fresh_database(postgres_url, "engines_noseed")
    monkeypatch.setenv("DATABASE_URL", role_url(owner_url, RUNTIME_ROLE, RUNTIME_PASSWORD))
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_url)
    monkeypatch.setenv("RUN_MIGRATIONS_ON_START", "true")

    async def work():
        engine = await initialize(seed=None)
        try:
            assert await scalar(engine, "SELECT count(*) FROM identity.role_tiers") == 4
            assert await scalar(engine, "SELECT count(*) FROM identity.users") == 0
        finally:
            await engine.dispose()

    asyncio.run(work())


@pytest.mark.db
def test_a_failed_migration_stops_start_up(postgres_url, monkeypatch):
    owner_url = fresh_database(postgres_url, "engines_failure")
    monkeypatch.setenv("DATABASE_URL", role_url(owner_url, RUNTIME_ROLE, RUNTIME_PASSWORD))
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_url)
    monkeypatch.setenv("RUN_MIGRATIONS_ON_START", "true")

    async def work():
        with pytest.raises(Exception):
            await initialize_database(
                migrations_dir=Path(__file__).parent / "no_such_migrations_folder",
                lock_key=MIGRATION_LOCK_KEY,
                seed=None,
            )

    asyncio.run(work())
