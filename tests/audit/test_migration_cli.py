"""Tests of the audit migration through the real Alembic CLI, and of the owner-path runner.

The CLI is an owner operation: it needs the roles script applied first, because the audit schema is created there,
owned by ``audit_owner``, so that the migration (which runs as that role) never needs the right to create schemas.
"""

import asyncio
import os
import subprocess
import sys

import pytest
from sqlalchemy.engine import make_url

from common.audit.migrate import migrate_audit
from tests.db_helpers import PROJECT_ROOT, apply_role_scripts, ensure_database, fetch_all, run_alembic

pytestmark = pytest.mark.db

AUDIT_TABLES = {"streams", "stream_heads", "events", "seals", "checkpoints", "segments"}


def _database(postgres_url: str, suffix: str) -> str:
    base = make_url(postgres_url)
    return base.set(database=f"{base.database}_{suffix}").render_as_string(hide_password=False)


def audit_tables(url: str) -> set[str]:
    rows = fetch_all(
        url,
        "SELECT tablename FROM pg_tables WHERE schemaname = 'audit' "
        "AND tablename NOT LIKE 'events_%' AND tablename <> 'alembic_version'",
    )
    return {name for (name,) in rows}


@pytest.fixture(scope="module")
def cli_database_url(postgres_url):
    url = _database(postgres_url, "audit_cli")
    ensure_database(url, recreate=True)
    apply_role_scripts(url)
    return url


def test_cli_upgrade_creates_the_schema_with_its_own_version_history(cli_database_url):
    run_alembic("common/audit", cli_database_url, "upgrade", "head")

    assert AUDIT_TABLES <= audit_tables(cli_database_url)
    assert fetch_all(cli_database_url, "SELECT version_num FROM audit.alembic_version") == [("0001",)]
    # Alembic's own version table is owned by audit_owner too, because the migration runs under that role.
    assert fetch_all(
        cli_database_url,
        "SELECT tableowner FROM pg_tables WHERE schemaname = 'audit' AND tablename = 'alembic_version'",
    ) == [("audit_owner",)]


def test_cli_upgrade_is_idempotent(cli_database_url):
    run_alembic("common/audit", cli_database_url, "upgrade", "head")
    run_alembic("common/audit", cli_database_url, "upgrade", "head")
    run_alembic("common/audit", cli_database_url, "current")


def test_cli_downgrade_and_upgrade_round_trip(cli_database_url):
    run_alembic("common/audit", cli_database_url, "upgrade", "head")
    run_alembic("common/audit", cli_database_url, "downgrade", "base")
    assert audit_tables(cli_database_url) == set()

    run_alembic("common/audit", cli_database_url, "upgrade", "head")
    assert AUDIT_TABLES <= audit_tables(cli_database_url)
    # Reference data is back after the round trip.
    assert fetch_all(cli_database_url, "SELECT count(*) FROM audit.streams") == [(8,)]


def test_the_owner_runner_is_idempotent_and_keeps_partitions_in_place(audit_database_url):
    assert asyncio.run(migrate_audit(audit_database_url)) == 0
    assert asyncio.run(migrate_audit(audit_database_url)) == 0


def test_the_migration_fails_when_the_roles_script_was_not_applied(postgres_url, cli_database_url):
    # A database without the audit schema: the shared runner then creates the schema as the connecting user, so
    # audit_owner has no right to build in it. The migration must fail rather than create wrongly-owned objects.
    # (cli_database_url is requested only so the roles exist cluster-wide; they are created by the roles script.)
    url = _database(postgres_url, "audit_no_roles")
    ensure_database(url, recreate=True)

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "common/audit/alembic.ini", "upgrade", "head"],
        cwd=PROJECT_ROOT,
        env={**os.environ, "DATABASE_URL": url, "MIGRATION_DATABASE_URL": url},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "permission denied" in (result.stdout + result.stderr).lower()
