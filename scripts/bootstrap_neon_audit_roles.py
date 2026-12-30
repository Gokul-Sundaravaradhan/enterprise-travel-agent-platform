"""One-time, idempotent role bootstrap for a Neon database.

Run it as the Neon project owner over the DIRECT (not pooled) connection, with the URL in MIGRATION_DATABASE_URL, and
BEFORE the first ``alembic upgrade head``: the audit migration grants to these roles and runs as ``audit_owner``, so
they must exist first. It is safe to run again at any time.

    python scripts/bootstrap_neon_audit_roles.py --prepare-nologin
    # reset each role's password with the Neon CLI (the script prints the commands)
    python scripts/bootstrap_neon_audit_roles.py --enable-login

The roles are created with SQL, so none of them joins ``neon_superuser``. All grants come from
``scripts/db/audit_roles.sql`` (roles, memberships, business schemas) and the audit migrations (audit objects).

Neon cannot reset the password of a role that has none, so each login role is created with a random throwaway
password while it cannot log in. That value is never shown or stored here, and the reset replaces it.
"""

import argparse
import asyncio
import os
import secrets
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg

LOGIN_ROLES = ("travel_app_rt", "audit_signer", "audit_maintenance")
ROLES_SCRIPT = Path(__file__).resolve().parent / "db" / "audit_roles.sql"
URL_ENV = "MIGRATION_DATABASE_URL"


class BootstrapError(Exception):
    """The roles are not in the required state."""


def asyncpg_url(url: str) -> str:
    """Accept the URL forms Neon and SQLAlchemy use."""
    parts = urlsplit(url)
    if parts.scheme.split("+")[0] not in ("postgres", "postgresql"):
        raise BootstrapError(f"{URL_ENV} must be a postgresql URL")
    if "-pooler" in (parts.hostname or ""):
        raise BootstrapError(f"{URL_ENV} points at the pooler; use the direct connection")
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
    return urlunsplit(("postgresql", parts.netloc, parts.path, urlencode(query), ""))


async def _role_exists(connection: asyncpg.Connection, role: str) -> bool:
    return await connection.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role) is not None


async def assert_unprivileged(connection: asyncpg.Connection) -> None:
    """Fail if a service role is missing, a superuser or (directly or indirectly) in neon_superuser."""
    has_neon = await _role_exists(connection, "neon_superuser")
    for role in LOGIN_ROLES:
        superuser = await connection.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = $1", role)
        if superuser is None:
            raise BootstrapError(f"role {role} does not exist; run --prepare-nologin first")
        if superuser:
            raise BootstrapError(f"role {role} is a superuser")
        if has_neon and await connection.fetchval("SELECT pg_has_role($1::name, 'neon_superuser', 'member')", role):
            raise BootstrapError(
                f"role {role} is a member of neon_superuser. It was probably created in the Neon Console or API: "
                "delete it there and run this script again"
            )


async def prepare_nologin(connection: asyncpg.Connection) -> list[str]:
    """Create missing login roles as NOLOGIN, apply audit_roles.sql and verify. Existing roles are not altered."""
    created = []
    async with connection.transaction():
        for role in LOGIN_ROLES:
            if await _role_exists(connection, role):
                continue
            # URL-safe characters only, so it needs no quoting; the suffix satisfies Neon's strength check.
            throwaway = secrets.token_urlsafe(32) + "aA1!"
            await connection.execute(f"CREATE ROLE {role} NOLOGIN PASSWORD '{throwaway}'")
            created.append(role)
        await connection.execute(ROLES_SCRIPT.read_text(encoding="utf-8"))
        await assert_unprivileged(connection)
    return created


async def enable_login(connection: asyncpg.Connection) -> None:
    async with connection.transaction():
        await assert_unprivileged(connection)
        for role in LOGIN_ROLES:
            await connection.execute(f"ALTER ROLE {role} LOGIN")
        await assert_unprivileged(connection)


def next_steps() -> str:
    lines = ["Next, give each role its real password (Neon generates and prints it; it never appears in SQL):"]
    lines += [f"  neon roles reset-password {role} --project-id <project-id> --branch main" for role in LOGIN_ROLES]
    lines.append("Then allow logins, either with this script's --enable-login or in psql as the owner:")
    lines += [f"  ALTER ROLE {role} LOGIN;" for role in LOGIN_ROLES]
    return "\n".join(lines)


async def run(url: str, prepare: bool) -> None:
    connection = await asyncpg.connect(asyncpg_url(url))
    try:
        if prepare:
            created = await prepare_nologin(connection)
            print(f"created as NOLOGIN: {', '.join(created) or 'none (all exist and were left unchanged)'}")
            if created:
                print(next_steps())
            else:
                print("No passwords or LOGIN settings were changed. To finish a first setup:\n" + next_steps())
        else:
            await enable_login(connection)
            print(f"LOGIN enabled: {', '.join(LOGIN_ROLES)}")
        print("verified: no service role is a superuser or a member of neon_superuser")
    finally:
        await connection.close()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Create the audit and runtime roles on Neon.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare-nologin", action="store_true", help="create roles and grants without logins")
    mode.add_argument("--enable-login", action="store_true", help="allow logins after passwords are reset")
    args = parser.parse_args(argv)

    # Never an argument: a URL with a password would stay in shell history.
    url = os.environ.get(URL_ENV)
    if not url:
        print(f"error: set {URL_ENV} to the owner's direct connection URL", file=sys.stderr)
        return 2
    try:
        asyncio.run(run(url, args.prepare_nologin))
    except BootstrapError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (OSError, asyncpg.PostgresError) as error:
        print(f"error: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
