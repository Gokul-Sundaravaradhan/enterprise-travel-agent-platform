"""Integrity tests for the identity schema: the database itself must enforce its rules.

Every case runs in a transaction that is rolled back, so nothing persists. Each violation test sits next to a positive
control (valid values succeed), so a failure can only come from the rule under test.
"""

import pytest
from sqlalchemy.exc import IntegrityError

from tests.db_helpers import execute_sql, fetch_all, run_alembic

pytestmark = pytest.mark.db

T1 = "b0000000-0000-4000-8000-0000000000b1"
T2 = "b0000000-0000-4000-8000-0000000000b2"
U1 = "b0000000-0000-4000-8000-000000000001"
U2 = "b0000000-0000-4000-8000-000000000002"
U3 = "b0000000-0000-4000-8000-000000000003"


@pytest.fixture(scope="module")
def database_url(migrations_database_url):
    run_alembic("identity_api", migrations_database_url, "upgrade", "head")
    return migrations_database_url


def lit(value):
    """A SQL string literal, or NULL."""
    return "NULL" if value is None else "'" + value + "'"


def tenant(tenant_id=T1, slug="tenant-one", name="Tenant One", status="active"):
    return (
        f"INSERT INTO identity.tenants (id, slug, name, status) VALUES ('{tenant_id}', '{slug}', '{name}', '{status}')"
    )


def user(user_id=U1, tenant_id=T1, tier="employee", email="person@example.com", name="Person", status="active"):
    return (
        "INSERT INTO identity.users (id, tenant_id, role_tier, email, display_name, status) "
        f"VALUES ('{user_id}', '{tenant_id}', '{tier}', {lit(email)}, {lit(name)}, '{status}')"
    )


def tier(code="extra", rank=99, display_name="Extra", description="An extra tier"):
    return (
        "INSERT INTO identity.role_tiers (code, rank, display_name, description) "
        f"VALUES ('{code}', {rank}, '{display_name}', '{description}')"
    )


# ---------------------------------------------------------------------------
# What the migration alone provides
# ---------------------------------------------------------------------------
def test_the_migration_alone_provides_the_tiers_and_no_demo_data(database_url):
    tiers = fetch_all(database_url, "SELECT code, rank FROM identity.role_tiers ORDER BY rank")
    assert tiers == [("employee", 10), ("manager", 20), ("director", 30), ("executive", 40)]
    assert fetch_all(database_url, "SELECT count(*) FROM identity.tenants") == [(0,)]
    assert fetch_all(database_url, "SELECT count(*) FROM identity.users") == [(0,)]


# ---------------------------------------------------------------------------
# Positive controls
# ---------------------------------------------------------------------------
def test_a_valid_tenant_and_user_can_be_inserted(database_url):
    execute_sql(database_url, [tenant(), user()])


def test_the_same_email_is_allowed_in_two_different_tenants(database_url):
    execute_sql(
        database_url,
        [tenant(), tenant(tenant_id=T2, slug="tenant-two"), user(), user(user_id=U2, tenant_id=T2)],
    )


def test_any_number_of_erased_users_can_coexist(database_url):
    erased = {"email": None, "name": None, "status": "erased"}
    execute_sql(
        database_url, [tenant(), user(user_id=U1, **erased), user(user_id=U2, **erased), user(user_id=U3, **erased)]
    )


def test_personal_data_can_be_changed_on_an_existing_user(database_url):
    execute_sql(
        database_url,
        [tenant(), user(), f"UPDATE identity.users SET display_name = 'Renamed Person' WHERE id = '{U1}'"],
    )


# ---------------------------------------------------------------------------
# Violations, each of which the database must reject
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "statements",
    [
        pytest.param([tenant(slug="Bad_Slug")], id="tenant-slug-bad-characters"),
        pytest.param([tenant(slug="ab")], id="tenant-slug-too-short"),
        pytest.param([tenant(), tenant(tenant_id=T2)], id="tenant-slug-duplicate"),
        pytest.param([tenant(status="deleted")], id="tenant-bad-status"),
        pytest.param([tenant(name="   ")], id="tenant-empty-name"),
        pytest.param([user()], id="user-unknown-tenant"),
        pytest.param([tenant(), user(tier="intern")], id="user-unknown-role-tier"),
        pytest.param([tenant(), user(status="banned")], id="user-bad-status"),
        pytest.param([tenant(), user(email="Person@Example.com")], id="user-email-not-lowercase"),
        pytest.param([tenant(), user(email="not-an-email")], id="user-email-without-at-sign"),
        pytest.param([tenant(), user(email="two@@example.com")], id="user-email-two-at-signs"),
        pytest.param([tenant(), user(name="   ")], id="user-empty-display-name"),
        pytest.param([tenant(), user(status="erased")], id="erased-user-keeps-personal-data"),
        pytest.param([tenant(), user(email=None)], id="active-user-without-email"),
        pytest.param([tenant(), user(name=None)], id="active-user-without-display-name"),
        pytest.param([tenant(), user(), user(user_id=U2)], id="user-duplicate-email-in-tenant"),
        pytest.param([tier(code="Bad Code")], id="tier-bad-code-format"),
        pytest.param([tier(rank=0)], id="tier-rank-not-positive"),
        pytest.param([tier(code="clash", rank=10)], id="tier-duplicate-rank"),
    ],
)
def test_invalid_rows_are_rejected_by_the_database(database_url, statements):
    with pytest.raises(IntegrityError):
        execute_sql(database_url, statements)


def test_a_tenant_with_users_cannot_be_deleted(database_url):
    with pytest.raises(IntegrityError):
        execute_sql(database_url, [tenant(), user(), f"DELETE FROM identity.tenants WHERE id = '{T1}'"])


def test_a_role_tier_in_use_cannot_be_deleted(database_url):
    with pytest.raises(IntegrityError):
        execute_sql(database_url, [tenant(), user(), "DELETE FROM identity.role_tiers WHERE code = 'employee'"])


# ---------------------------------------------------------------------------
# The identity keys never change
# ---------------------------------------------------------------------------
def test_a_users_id_cannot_be_changed(database_url):
    new_id = "b0000000-0000-4000-8000-0000000000ff"
    with pytest.raises(IntegrityError):
        execute_sql(database_url, [tenant(), user(), f"UPDATE identity.users SET id = '{new_id}' WHERE id = '{U1}'"])


def test_a_users_tenant_cannot_be_changed(database_url):
    with pytest.raises(IntegrityError):
        execute_sql(
            database_url,
            [
                tenant(),
                tenant(tenant_id=T2, slug="tenant-two"),
                user(),
                f"UPDATE identity.users SET tenant_id = '{T2}' WHERE id = '{U1}'",
            ],
        )


# ---------------------------------------------------------------------------
# Indexes: the exact set, so a dropped index and an unreviewed new one both fail
# ---------------------------------------------------------------------------
EXPECTED_INDEXES = {
    "alembic_version_pkc",
    "pk_tenants",
    "uq_tenants_slug",
    "pk_role_tiers",
    "uq_role_tiers_rank",
    "pk_users",
    "uq_users_tenant_email_lower",
}


def test_the_identity_schema_has_exactly_the_reviewed_indexes(database_url):
    rows = fetch_all(database_url, "SELECT indexname FROM pg_indexes WHERE schemaname = 'identity'")
    assert {name for (name,) in rows} == EXPECTED_INDEXES


def test_the_email_index_is_unique_and_case_insensitive_per_tenant(database_url):
    definition = fetch_all(
        database_url,
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'identity' AND indexname = 'uq_users_tenant_email_lower'",
    )[0][0]
    assert "UNIQUE" in definition
    assert "lower(email)" in definition
    assert "tenant_id" in definition
