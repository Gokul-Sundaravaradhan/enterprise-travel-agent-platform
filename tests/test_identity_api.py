"""Tests for the identity REST API against a real PostgreSQL database (migrations and seed run in the lifespan)."""

import pytest
from fastapi.testclient import TestClient

from identity_api.app import app
from identity_api.domain import DEFAULT_ROLE_TIERS
from identity_api.ids import format_tenant_id, format_user_id
from identity_api.seed import (
    DEMO_TENANT_ID,
    DEMO_TENANT_NAME,
    DEMO_TENANT_SLUG,
    DEMO_USERS,
    DISABLED_EMPLOYEE_ID,
    MANAGER_ID,
)

pytestmark = pytest.mark.db

USER_KEYS = {"id", "tenant_id", "role_tier", "role_tier_rank", "status"}


@pytest.fixture(scope="module")
def client(postgres_url):
    # Using TestClient as a context manager runs the app's lifespan: migrations, then the demo seed.
    with TestClient(app) as test_client:
        yield test_client


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_when_the_database_answers(client):
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_role_tiers_are_listed_most_junior_first(client):
    response = client.get("/role-tiers")
    assert response.status_code == 200
    tiers = response.json()
    assert [tier["code"] for tier in tiers] == [code for code, *_rest in DEFAULT_ROLE_TIERS]
    assert [tier["rank"] for tier in tiers] == sorted(tier["rank"] for tier in tiers)
    assert set(tiers[0]) == {"code", "rank", "display_name", "description"}


def test_get_user_returns_identifiers_tier_and_status_only(client):
    response = client.get(f"/users/{format_user_id(MANAGER_ID)}")
    assert response.status_code == 200
    user = response.json()
    assert set(user) == USER_KEYS
    assert user["id"] == "usr_a0000000000040008000000000000002"
    assert user["tenant_id"] == format_tenant_id(DEMO_TENANT_ID)
    assert user["role_tier"] == "manager"
    assert user["role_tier_rank"] == 20
    assert user["status"] == "active"


def test_a_disabled_user_is_returned_with_its_status_not_hidden(client):
    response = client.get(f"/users/{format_user_id(DISABLED_EMPLOYEE_ID)}")
    assert response.status_code == 200
    assert response.json()["status"] == "disabled"


def test_get_tenant(client):
    response = client.get(f"/tenants/{format_tenant_id(DEMO_TENANT_ID)}")
    assert response.status_code == 200
    assert response.json() == {
        "id": format_tenant_id(DEMO_TENANT_ID),
        "slug": DEMO_TENANT_SLUG,
        "name": DEMO_TENANT_NAME,
        "status": "active",
    }


@pytest.mark.parametrize("path", ["/users", "/tenants"])
def test_there_is_no_list_endpoint(client, path):
    assert client.get(path).status_code in (404, 405)


def test_no_response_ever_contains_personal_data(client):
    # Every seeded user, every endpoint: no email address and no display name anywhere in the body.
    personal_values = [email for _id, _tier, email, _name, _status in DEMO_USERS]
    personal_values += [name for _id, _tier, _email, name, _status in DEMO_USERS]
    personal_values.append("@")

    tier_body = client.get("/role-tiers").text
    tenant_body = client.get(f"/tenants/{format_tenant_id(DEMO_TENANT_ID)}").text
    user_bodies = [client.get(f"/users/{format_user_id(user_id)}").text for user_id, *_rest in DEMO_USERS]

    for body in [tier_body, tenant_body, *user_bodies]:
        for value in personal_values:
            assert value not in body, f"{value!r} leaked in {body!r}"

    # The field names themselves must not appear in user or tenant responses either. (A role tier legitimately has
    # its own display_name, so that endpoint is excluded from this particular check.)
    for body in [tenant_body, *user_bodies]:
        assert "email" not in body
        assert "display_name" not in body


@pytest.mark.parametrize(
    "bad_id",
    [
        "not-an-id",
        "usr_123",
        "ten_a0000000000040008000000000000002",  # a tenant ID is not a user ID
        "usr_A0000000000040008000000000000002",
        "someone@example.com",
        "a0000000-0000-4000-8000-000000000002",
    ],
)
def test_malformed_and_unknown_ids_get_the_same_404(client, bad_id):
    unknown = client.get("/users/usr_ffffffffffffffffffffffffffffffff")
    malformed = client.get(f"/users/{bad_id}")
    assert unknown.status_code == malformed.status_code == 404
    assert unknown.json() == malformed.json() == {"detail": "Not found"}


def test_unknown_tenant_is_404(client):
    assert client.get("/tenants/ten_ffffffffffffffffffffffffffffffff").status_code == 404
    assert client.get("/tenants/not-an-id").status_code == 404


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_there_are_no_write_endpoints(client, method):
    user_path = f"/users/{format_user_id(MANAGER_ID)}"
    assert getattr(client, method)(user_path).status_code == 405
    assert getattr(client, method)("/users").status_code in (404, 405)
    assert getattr(client, method)("/role-tiers").status_code == 405


def test_starting_the_app_again_does_not_duplicate_the_seed_data(client):
    with TestClient(app) as second_instance:
        tiers = second_instance.get("/role-tiers").json()
        manager = second_instance.get(f"/users/{format_user_id(MANAGER_ID)}").json()
    assert len(tiers) == len(DEFAULT_ROLE_TIERS)
    assert manager["role_tier"] == "manager"
    assert client.get("/role-tiers").json() == tiers
