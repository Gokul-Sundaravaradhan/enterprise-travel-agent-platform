"""Shared pytest fixtures: a real PostgreSQL test database.

Local default: the Postgres service from docker-compose.yml (``docker compose up -d postgres``). The tests use their
own databases, never the development one:

- ``travel_agent_test`` for the API tests and the end-to-end tests,
- ``travel_agent_test_migrations`` (recreated empty every session) for the migration and integrity tests, so every
  run exercises the full migration path from zero,
- ``travel_agent_test_roles`` (recreated every session) with the least-privilege roles applied but no schemas, for
  the tests of the two-connection start-up,
- ``travel_agent_test_audit`` (recreated every session) with the roles applied and the audit schema migrated, for
  the audit trail tests.

Point ``TEST_DATABASE_URL`` at another server to override (CI uses a service container). The role scripts need a
superuser connection, which is what the Compose and CI Postgres users are.
"""

import asyncio
import os

import pytest
from sqlalchemy.engine import make_url

from tests.db_helpers import apply_role_scripts, ensure_database

DEFAULT_TEST_DATABASE_URL = "postgresql://travel:travel_dev_password@127.0.0.1:5432/travel_agent_test"


def _sibling_database_url(base_url: str, suffix: str) -> str:
    base = make_url(base_url)
    return base.set(database=f"{base.database}_{suffix}").render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def postgres_url():
    """URL of the shared test database. Also exported as DATABASE_URL so in-process apps and the uvicorn
    subprocesses started by the end-to-end tests connect to it."""
    url = os.getenv("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
    ensure_database(url)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATABASE_URL", url)
        # Services do not migrate on start by default; the API and end-to-end tests rely on it, so opt in.
        patch.setenv("RUN_MIGRATIONS_ON_START", "true")
        yield url


@pytest.fixture(scope="session")
def migrations_database_url(postgres_url):
    """URL of a database that is dropped and recreated empty at the start of every test session."""
    url = _sibling_database_url(postgres_url, "migrations")
    ensure_database(url, recreate=True)
    return url


@pytest.fixture(scope="session")
def roles_database_url(postgres_url):
    """A fresh database with the least-privilege roles applied and no application schemas yet."""
    url = _sibling_database_url(postgres_url, "roles")
    ensure_database(url, recreate=True)
    apply_role_scripts(url)
    return url


@pytest.fixture(scope="session")
def audit_database_url(postgres_url):
    """A fresh database with the roles applied and the audit schema migrated (as the owner connection)."""
    from common.audit.migrate import migrate_audit

    url = _sibling_database_url(postgres_url, "audit")
    ensure_database(url, recreate=True)
    apply_role_scripts(url)
    asyncio.run(migrate_audit(url))
    return url
