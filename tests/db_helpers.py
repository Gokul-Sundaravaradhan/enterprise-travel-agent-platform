"""Helpers for tests that talk to a real PostgreSQL server (no SQLite fallback; see TASK-2.1)."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, Union

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from common.db import build_engine

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# The scripts that create the least-privilege and audit roles. Both are idempotent. The second one sets throwaway
# passwords and is for development and tests only.
ROLES_SCRIPT = PROJECT_ROOT / "scripts" / "db" / "audit_roles.sql"
DEV_PASSWORDS_SCRIPT = PROJECT_ROOT / "scripts" / "db" / "dev_role_passwords.sql"

RUNTIME_ROLE = "travel_app_rt"
RUNTIME_PASSWORD = "travel_rt_dev_password"
SIGNER_ROLE = "audit_signer"
SIGNER_PASSWORD = "audit_signer_dev_password"

Statement = Union[str, tuple[str, Optional[dict[str, Any]]]]


def _asyncpg_dsn(url_text: str, database: str | None = None) -> str:
    """A plain postgresql:// DSN for asyncpg, optionally pointed at a different database."""
    url = make_url(url_text).set(drivername="postgresql")
    if database is not None:
        url = url.set(database=database)
    return url.render_as_string(hide_password=False)


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _ensure_database(url_text: str, recreate: bool) -> None:
    name = make_url(url_text).database
    # CREATE/DROP DATABASE must be issued from another database, so connect to the maintenance database.
    connection = await asyncpg.connect(_asyncpg_dsn(url_text, database="postgres"), timeout=5)
    try:
        exists = await connection.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if exists and recreate:
            await connection.execute(f"DROP DATABASE {_quote_identifier(name)} WITH (FORCE)")
            exists = False
        if not exists:
            await connection.execute(f"CREATE DATABASE {_quote_identifier(name)}")
    finally:
        await connection.close()


def ensure_database(url_text: str, *, recreate: bool = False) -> None:
    """Create the database named in the URL if it is missing (or drop and recreate it when asked).

    Fails the test run with an actionable message when PostgreSQL cannot be reached, instead of skipping, so a
    broken setup can never look like a pass.
    """
    try:
        asyncio.run(_ensure_database(url_text, recreate))
    except (OSError, asyncpg.PostgresError) as error:
        target = make_url(url_text).set(password="***").render_as_string(hide_password=False)
        pytest.fail(
            f"PostgreSQL is not reachable at {target} ({error!r}).\n"
            "Start it with:  docker compose up -d postgres\n"
            "or point TEST_DATABASE_URL at another server. For a run without a database use:\n"
            '  pytest -m "not db and not integration"',
            pytrace=False,
        )


def run_alembic(service: str, database_url: str, *args: str) -> None:
    """Run the real Alembic CLI for a service (for example ``flight_api``), exercising its env.py CLI path.

    Both connection variables are set, so a MIGRATION_DATABASE_URL in the developer's shell cannot redirect a test.
    """
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", f"{service}/alembic.ini", *args],
        cwd=PROJECT_ROOT,
        env={**os.environ, "DATABASE_URL": database_url, "MIGRATION_DATABASE_URL": database_url},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"alembic {' '.join(args)} failed for {service}:\n{result.stdout}\n{result.stderr}"


def fetch_all(database_url: str, sql: str) -> list[tuple]:
    """Run one query and return its rows as tuples."""

    async def _go() -> list[tuple]:
        engine = build_engine(database_url)
        try:
            async with engine.connect() as connection:
                result = await connection.execute(text(sql))
                return [tuple(row) for row in result]
        finally:
            await engine.dispose()

    return asyncio.run(_go())


def execute_sql(database_url: str, statements: list[str]) -> None:
    """Run statements in one transaction that is always rolled back, so tests never leave rows behind.

    A violated constraint raises ``sqlalchemy.exc.IntegrityError`` from the failing statement.
    """

    async def _go() -> None:
        engine = build_engine(database_url)
        try:
            async with engine.connect() as connection:
                for statement in statements:
                    await connection.execute(text(statement))
                await connection.rollback()
        finally:
            await engine.dispose()

    asyncio.run(_go())


# ---------------------------------------------------------------------------
# Helpers added for the audit trail tests (TASK-0.7)
# ---------------------------------------------------------------------------
def role_url(database_url: str, role: str, password: Optional[str]) -> str:
    """The same database addressed as a different login role."""
    return make_url(database_url).set(username=role, password=password).render_as_string(hide_password=False)


async def _run_sql_file(database_url: str, path: Path) -> None:
    # asyncpg's execute() without arguments uses the simple query protocol, which accepts a whole script.
    connection = await asyncpg.connect(_asyncpg_dsn(database_url), timeout=10)
    try:
        await connection.execute(path.read_text(encoding="utf-8"))
    finally:
        await connection.close()


def run_sql_file(database_url: str, path: Path) -> None:
    """Run a multi-statement SQL script against a database (as the user in the URL)."""
    asyncio.run(_run_sql_file(database_url, path))


def apply_role_scripts(database_url: str) -> None:
    """Create the roles, grants and default privileges, and set the throwaway development passwords."""
    run_sql_file(database_url, ROLES_SCRIPT)
    run_sql_file(database_url, DEV_PASSWORDS_SCRIPT)


def _normalise(statement: Statement) -> tuple[str, Optional[dict[str, Any]]]:
    if isinstance(statement, str):
        return statement, None
    return statement


def execute_params(
    database_url: str,
    statements: list[Statement],
    *,
    role: Optional[str] = None,
    commit: bool = False,
) -> None:
    """Run statements (optionally with bind parameters) in one transaction.

    ``role`` runs them under ``SET LOCAL ROLE`` (privilege checks then apply to that role even when the connection
    user is a superuser). The transaction is rolled back unless ``commit`` is true.
    """

    async def _go() -> None:
        engine = build_engine(database_url)
        try:
            async with engine.connect() as connection:
                if role is not None:
                    await connection.execute(text(f'SET LOCAL ROLE "{role}"'))
                for statement in statements:
                    sql, params = _normalise(statement)
                    await connection.execute(text(sql), params or {})
                if commit:
                    await connection.commit()
                else:
                    await connection.rollback()
        finally:
            await engine.dispose()

    asyncio.run(_go())


def fetch_params(
    database_url: str,
    sql: str,
    params: Optional[dict[str, Any]] = None,
    *,
    role: Optional[str] = None,
    setup: Optional[list[Statement]] = None,
) -> list[tuple]:
    """Run optional setup statements and then one query in one transaction; return the rows. Always rolls back."""

    async def _go() -> list[tuple]:
        engine = build_engine(database_url)
        try:
            async with engine.connect() as connection:
                if role is not None:
                    await connection.execute(text(f'SET LOCAL ROLE "{role}"'))
                for statement in setup or []:
                    setup_sql, setup_params = _normalise(statement)
                    await connection.execute(text(setup_sql), setup_params or {})
                result = await connection.execute(text(sql), params or {})
                rows = [tuple(row) for row in result]
                await connection.rollback()
                return rows
        finally:
            await engine.dispose()

    return asyncio.run(_go())
