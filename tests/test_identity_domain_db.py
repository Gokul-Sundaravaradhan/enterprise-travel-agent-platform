"""Tests for the identity domain functions against a real PostgreSQL database.

Each test runs inside a transaction that is rolled back, so nothing persists.
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from common.db import build_engine
from identity_api.database import users
from identity_api.domain import (
    change_role_tier,
    create_tenant,
    create_user,
    default_ladder,
    erase_user,
    load_ladder,
    set_user_status,
)
from tests.db_helpers import run_alembic

pytestmark = pytest.mark.db


@pytest.fixture(scope="module")
def database_url(migrations_database_url):
    run_alembic("identity_api", migrations_database_url, "upgrade", "head")
    return migrations_database_url


def in_rolled_back_transaction(database_url, work):
    """Run ``work(connection)`` and roll everything back afterwards, returning the work's result."""

    async def _go():
        engine = build_engine(database_url)
        try:
            async with engine.connect() as connection:
                try:
                    return await work(connection)
                finally:
                    await connection.rollback()
        finally:
            await engine.dispose()

    return asyncio.run(_go())


async def make_user(connection, *, tier="employee", email="Person@Example.com", name="Person"):
    tenant_id = await create_tenant(connection, slug=f"t-{uuid.uuid4().hex[:12]}", name="Tenant")
    user_id = await create_user(connection, tenant_id=tenant_id, role_tier=tier, email=email, display_name=name)
    return tenant_id, user_id


async def fetch_user(connection, user_id):
    result = await connection.execute(select(users).where(users.c.id == user_id))
    return result.mappings().one()


def test_the_database_ladder_matches_the_shipped_default(database_url):
    async def work(connection):
        return await load_ladder(connection)

    assert in_rolled_back_transaction(database_url, work).ranks == default_ladder().ranks


def test_create_user_normalizes_the_email_and_defaults_to_active(database_url):
    async def work(connection):
        _tenant_id, user_id = await make_user(connection, email="  Mixed@Example.COM ", name="  Mixed Case  ")
        return await fetch_user(connection, user_id)

    row = in_rolled_back_transaction(database_url, work)
    assert row["email"] == "mixed@example.com"
    assert row["display_name"] == "Mixed Case"
    assert row["status"] == "active"
    assert row["role_tier"] == "employee"


def test_creating_the_same_email_twice_in_a_tenant_fails(database_url):
    async def work(connection):
        tenant_id, _user_id = await make_user(connection, email="same@example.com")
        await create_user(
            connection, tenant_id=tenant_id, role_tier="manager", email="SAME@example.com", display_name="Other"
        )

    with pytest.raises(IntegrityError):
        in_rolled_back_transaction(database_url, work)


def test_change_role_tier_moves_the_user_and_reports_it(database_url):
    async def work(connection):
        _tenant_id, user_id = await make_user(connection)
        changed = await change_role_tier(connection, user_id, "director")
        return changed, (await fetch_user(connection, user_id))["role_tier"]

    assert in_rolled_back_transaction(database_url, work) == (True, "director")


def test_change_role_tier_for_an_unknown_user_returns_false(database_url):
    async def work(connection):
        return await change_role_tier(connection, uuid.uuid4(), "manager")

    assert in_rolled_back_transaction(database_url, work) is False


def test_change_role_tier_to_an_unknown_tier_is_rejected(database_url):
    async def work(connection):
        _tenant_id, user_id = await make_user(connection)
        await change_role_tier(connection, user_id, "intern")

    with pytest.raises(IntegrityError):
        in_rolled_back_transaction(database_url, work)


def test_a_user_can_be_disabled_and_re_enabled(database_url):
    async def work(connection):
        _tenant_id, user_id = await make_user(connection)
        disabled = await set_user_status(connection, user_id, "disabled")
        status_after_disable = (await fetch_user(connection, user_id))["status"]
        enabled = await set_user_status(connection, user_id, "active")
        status_after_enable = (await fetch_user(connection, user_id))["status"]
        return disabled, status_after_disable, enabled, status_after_enable

    assert in_rolled_back_transaction(database_url, work) == (True, "disabled", True, "active")


def test_set_user_status_only_accepts_active_and_disabled(database_url):
    async def work(connection):
        _tenant_id, user_id = await make_user(connection)
        await set_user_status(connection, user_id, "erased")

    with pytest.raises(ValueError):
        in_rolled_back_transaction(database_url, work)


def test_erasing_removes_personal_data_but_keeps_the_identity(database_url):
    async def work(connection):
        tenant_id, user_id = await make_user(connection, tier="manager")
        erased = await erase_user(connection, user_id)
        return tenant_id, user_id, erased, await fetch_user(connection, user_id)

    tenant_id, user_id, erased, row = in_rolled_back_transaction(database_url, work)
    assert erased is True
    assert row["id"] == user_id
    assert row["tenant_id"] == tenant_id
    assert row["role_tier"] == "manager"
    assert row["status"] == "erased"
    assert row["email"] is None
    assert row["display_name"] is None


def test_an_erased_user_cannot_be_revived(database_url):
    async def work(connection):
        _tenant_id, user_id = await make_user(connection)
        await erase_user(connection, user_id)
        revived = await set_user_status(connection, user_id, "active")
        return revived, (await fetch_user(connection, user_id))["status"]

    assert in_rolled_back_transaction(database_url, work) == (False, "erased")


def test_erasing_an_unknown_user_returns_false(database_url):
    async def work(connection):
        return await erase_user(connection, uuid.uuid4())

    assert in_rolled_back_transaction(database_url, work) is False


def test_updated_at_is_maintained_by_the_database_on_change(database_url):
    long_ago = datetime(2000, 1, 1, tzinfo=timezone.utc)

    async def work(connection):
        tenant_id = await create_tenant(connection, slug=f"t-{uuid.uuid4().hex[:12]}", name="Tenant")
        user_id = uuid.uuid4()
        await connection.execute(
            insert(users).values(
                id=user_id,
                tenant_id=tenant_id,
                role_tier="employee",
                email="old@example.com",
                display_name="Old",
                created_at=long_ago,
                updated_at=long_ago,
            )
        )
        before = (await fetch_user(connection, user_id))["updated_at"]
        await change_role_tier(connection, user_id, "manager")
        return before, (await fetch_user(connection, user_id))["updated_at"]

    before, after = in_rolled_back_transaction(database_url, work)
    assert before == long_ago
    assert after > before
