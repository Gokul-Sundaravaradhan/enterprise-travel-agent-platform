"""Booking and cancellation on both services, against real PostgreSQL (TASK-2.3).

The services connect as the unprivileged ``travel_app_rt`` role to a database of their own, so inventory changes
here never affect the other tests. Concurrency tests run two separate uvicorn processes, like two Cloud Run instances.
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from common.audit.emitter import AuditEmitter
from common.audit.keys import KeyRing
from common.audit.verify import verify_database
from common.db import build_engine
from flight_api.app import app as flight_app
from hotel_api.app import app as hotel_app
from ops.migrate import migrate_all
from tests.audit.helpers import booking_event
from tests.db_helpers import (
    PROJECT_ROOT,
    RUNTIME_PASSWORD,
    RUNTIME_ROLE,
    apply_role_scripts,
    ensure_database,
    execute_params,
    fetch_all,
    fetch_params,
    role_url,
    run_alembic,
)


@dataclass(frozen=True)
class Case:
    domain: str
    app: FastAPI
    inventory: str
    available: str
    price_column: str
    price: int  # seeded price of inventory row 1
    resource_field: str
    quantity_field: str

    def body(self, quantity: int = 1, resource_id: int = 1) -> dict[str, int]:
        return {self.resource_field: resource_id, self.quantity_field: quantity}


CASES = [
    Case("flight", flight_app, "flight.flights", "seats_available", "price", 6800, "flight_id", "seats"),
    Case("hotel", hotel_app, "hotel.hotel_offers", "rooms_available", "price_per_night", 4200, "offer_id", "rooms"),
]


@pytest.fixture(params=CASES, ids=lambda case: case.domain)
def case(request) -> Case:
    return request.param


def sibling_url(base_url: str, suffix: str) -> str:
    base = make_url(base_url)
    return base.set(database=f"{base.database}_{suffix}").render_as_string(hide_password=False)


@pytest.fixture(scope="module")
def database(postgres_url):
    """Owner URL of a fresh database with roles, audit schema, service schemas and mock data."""
    url = sibling_url(postgres_url, "bookings")
    ensure_database(url, recreate=True)
    apply_role_scripts(url)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("SEED_MOCK_DATA", "true")
        asyncio.run(migrate_all(url))
    return url


def service_settings(database_url: str) -> dict[str, str]:
    return {
        "DATABASE_URL": role_url(database_url, RUNTIME_ROLE, RUNTIME_PASSWORD),
        "RUN_MIGRATIONS_ON_START": "false",
        "BOOKINGS_ENABLED": "true",
        "AUDIT_ALLOW_DEV_KEYS": "true",
        "BOOKING_LOCK_TIMEOUT_MS": "15000",
    }


@pytest.fixture
def service(database, monkeypatch) -> str:
    """Point in-process apps at the bookings database. Returns the owner URL, for set-up and assertions."""
    for name, value in service_settings(database).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AUDIT_HMAC_PEPPER", raising=False)
    return database


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
async def with_client(app: FastAPI, work):
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await work(client)


def post(case: Case, path: str, body: Any = None) -> httpx.Response:
    async def work(client):
        return await client.post(path, json=body)

    return asyncio.run(with_client(case.app, work))


def book(case: Case, quantity: int = 1, resource_id: int = 1) -> httpx.Response:
    return post(case, "/bookings", case.body(quantity, resource_id))


def cancel(case: Case, booking_id: str) -> httpx.Response:
    return post(case, f"/bookings/{booking_id}/cancel")


def reset(database_url: str, case: Case, stock: int, price: int | None = None) -> None:
    execute_params(
        database_url,
        [
            (
                f"UPDATE {case.inventory} SET {case.available} = :stock, {case.price_column} = :price WHERE id = 1",
                {"stock": stock, "price": case.price if price is None else price},
            )
        ],
        commit=True,
    )


def state(database_url: str, case: Case) -> tuple[int, int, int]:
    """(units available, bookings, booking audit events)."""
    return fetch_all(
        database_url,
        f"SELECT (SELECT {case.available} FROM {case.inventory} WHERE id = 1), "
        f"(SELECT count(*) FROM {case.domain}.bookings), "
        "(SELECT count(*) FROM audit.events WHERE stream = 'booking')",
    )[0]


def events_for(database_url: str, booking_id: str) -> list[dict[str, Any]]:
    rows = fetch_params(
        database_url,
        "SELECT event_type, CAST(state_delta AS text), CAST(action AS text), CAST(principal AS text), "
        "CAST(correlation AS text) FROM audit.events WHERE action -> 'resource' ->> 'id' = :id ORDER BY seq",
        {"id": booking_id},
    )
    names = ("state_delta", "action", "principal", "correlation")
    return [{"event_type": row[0], **{n: json.loads(v) for n, v in zip(names, row[1:])}} for row in rows]


@contextmanager
def failing_trigger(database_url: str, table: str, *, at_commit: bool = False):
    """Make every insert into ``table`` fail, either at once or when the transaction commits."""
    kind = "CONSTRAINT TRIGGER" if at_commit else "TRIGGER"
    timing = "AFTER INSERT" if at_commit else "BEFORE INSERT"
    deferral = "DEFERRABLE INITIALLY DEFERRED" if at_commit else ""
    execute_params(
        database_url,
        [
            "CREATE OR REPLACE FUNCTION public.test_fail() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN RAISE EXCEPTION 'forced by a test'; END $$",
            f"CREATE {kind} trg_test_fail {timing} ON {table} {deferral} "
            "FOR EACH ROW EXECUTE FUNCTION public.test_fail()",
        ],
        commit=True,
    )
    try:
        yield
    finally:
        execute_params(database_url, [f"DROP TRIGGER trg_test_fail ON {table}"], commit=True)


async def holding_lock(database_url: str, lock_sql: str, app: FastAPI, path: str, body: Any, release_after: float):
    """Send a request while another connection holds a row lock. Returns (finished while locked, response)."""

    async def work(client):
        holder = build_engine(database_url)
        try:
            async with holder.connect() as connection:
                await connection.execute(text(lock_sql))
                request = asyncio.create_task(client.post(path, json=body))
                await asyncio.sleep(release_after)
                finished_while_locked = request.done()
                await connection.rollback()
                return finished_while_locked, await request
        finally:
            await holder.dispose()

    return await with_client(app, work)


def inventory_lock(case: Case) -> str:
    return f"SELECT id FROM {case.inventory} WHERE id = 1 FOR UPDATE"


AUDIT_HEAD_LOCK = "SELECT stream FROM audit.stream_heads WHERE stream = 'booking' FOR UPDATE"


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------
class Untouchable:
    def __getattr__(self, name):
        raise AssertionError("the database must not be touched while bookings are disabled")


@pytest.mark.parametrize("setting", [None, "false"])
def test_writes_are_disabled_by_default_without_touching_the_database(case, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("BOOKINGS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BOOKINGS_ENABLED", setting)
    monkeypatch.setattr(case.app.state, "engine", Untouchable(), raising=False)
    client = TestClient(case.app)  # not used as a context manager, so no lifespan and no engine
    for path, body in (("/bookings", case.body()), (f"/bookings/bkg_{'a' * 32}/cancel", None)):
        response = client.post(path, json=body)
        assert (response.status_code, response.json()) == (503, {"detail": "bookings_disabled"})


def test_cancel_declares_no_request_body(case):
    operation = case.app.openapi()["paths"]["/bookings/{booking_id}/cancel"]["post"]
    assert "requestBody" not in operation
    assert [parameter["name"] for parameter in operation["parameters"]] == ["booking_id"]


@pytest.mark.db
@pytest.mark.parametrize(
    "change",
    [{"unit_price": 1}, {"total_price": 1}, {"quantity": "2"}, {"quantity": 2.0}, {"quantity": 0}, {"quantity": 10}],
)
def test_invalid_bodies_are_rejected(case, service, change):
    body = case.body()
    for key, value in change.items():
        body[case.quantity_field if key == "quantity" else key] = value
    assert post(case, "/bookings", body).status_code == 422


@pytest.mark.db
@pytest.mark.parametrize(
    "booking_id",
    [
        "1",
        "bkg_",
        "bkg_" + "g" * 32,
        "BKG_" + "a" * 32,
        "00000000-0000-4000-8000-000000000000",
        "bkg_" + "a" * 32 + "%0A",
        "bkg_" + "a" * 32,
    ],
)
def test_malformed_and_unknown_booking_ids_are_404(case, service, booking_id):
    response = cancel(case, booking_id)
    assert (response.status_code, response.json()) == (404, {"detail": "Booking not found"})


@pytest.mark.db
def test_an_unknown_resource_is_404(case, service):
    assert book(case, resource_id=999_999).status_code == 404


# ---------------------------------------------------------------------------
# Booking, cancelling and the audit record
# ---------------------------------------------------------------------------
@pytest.mark.db
def test_create_and_cancel_move_inventory_and_record_both_states(case, service):
    reset(service, case, 5)
    created = book(case, 2)
    assert created.status_code == 201
    booking = created.json()
    assert booking["id"].startswith("bkg_") and len(booking["id"]) == 36
    assert (booking["status"], booking["quantity"]) == ("confirmed", 2)
    assert (booking["unit_price"], booking["total_price"]) == (case.price, case.price * 2)
    assert state(service, case)[0] == 3

    # A body sent to cancel is ignored: only the path ID counts.
    cancelled = post(case, f"/bookings/{booking['id']}/cancel", {case.quantity_field: 99})
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled" and cancelled.json()["cancelled_at"]
    assert state(service, case)[0] == 5

    again = cancel(case, booking["id"])
    assert (again.status_code, again.json()) == (409, {"detail": "booking_already_cancelled"})
    assert state(service, case)[0] == 5

    first, second = events_for(service, booking["id"])
    assert [first["event_type"], second["event_type"]] == ["booking.created", "booking.cancelled"]
    for event, stock in ((first, (5, 3)), (second, (3, 5))):
        booking_delta, inventory_delta = event["state_delta"]
        assert booking_delta["table"] == f"{case.domain}.bookings"
        assert booking_delta["row_id"] == event["action"]["resource"]["id"] == booking["id"]
        assert inventory_delta["table"] == case.inventory
        assert (inventory_delta["before"][case.available], inventory_delta["after"][case.available]) == stock
        assert inventory_delta["changed"] == [case.available]
        assert event["principal"] == {"kind": "system"}
        assert event["correlation"]["db_txid"] > 0

    assert first["state_delta"][0]["before"] == {}
    assert first["state_delta"][0]["after"]["status"] == "confirmed"
    assert second["state_delta"][0]["before"]["status"] == "confirmed"
    assert second["state_delta"][0]["after"]["status"] == "cancelled"
    assert second["state_delta"][0]["changed"] == ["status"]


@pytest.mark.db
def test_more_than_is_available_is_refused_and_changes_nothing(case, service):
    reset(service, case, 1)
    before = state(service, case)
    response = book(case, 2)
    assert (response.status_code, response.json()) == (409, {"detail": "insufficient_inventory"})
    assert state(service, case) == before


@pytest.mark.db
def test_a_total_beyond_the_price_column_type_is_refused(case, service):
    reset(service, case, 5, price=2_000_000_000)
    try:
        response = book(case, 2)
        assert (response.status_code, response.json()) == (422, {"detail": "total_price_out_of_range"})
    finally:
        reset(service, case, 5)


@pytest.mark.db
def test_a_hotel_total_counts_every_night(service):
    hotel = CASES[1]
    execute_params(
        service,
        [
            "INSERT INTO hotel.hotel_offers (hotel_id, check_in_date, check_out_date, price_per_night, "
            "rooms_available) VALUES (1, DATE '2027-01-01', DATE '2027-01-04', 1000, 5)"
        ],
        commit=True,
    )
    offer_id = fetch_all(service, "SELECT id FROM hotel.hotel_offers WHERE check_in_date = DATE '2027-01-01'")[0][0]
    booking = book(hotel, 2, resource_id=offer_id).json()
    assert (booking["unit_price"], booking["total_price"]) == (1000, 6000)


# ---------------------------------------------------------------------------
# Atomicity
# ---------------------------------------------------------------------------
@pytest.mark.db
def test_a_failed_audit_write_rolls_back_create_and_cancel(case, service):
    reset(service, case, 5)
    booking_id = book(case).json()["id"]
    before = state(service, case)
    with failing_trigger(service, "audit.events"):
        for response in (book(case), cancel(case, booking_id)):
            assert (response.status_code, response.json()) == (503, {"detail": "audit_unavailable"})
    assert state(service, case) == before
    assert cancel(case, booking_id).status_code == 200


@pytest.mark.db
def test_a_failed_commit_leaves_no_audit_event(case, service):
    reset(service, case, 5)
    before = state(service, case)
    with failing_trigger(service, f"{case.domain}.bookings", at_commit=True):
        assert book(case).status_code == 500
    assert state(service, case) == before


# ---------------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------------
@pytest.mark.db
def test_a_booking_waits_for_the_inventory_row_lock(case, service):
    reset(service, case, 5)
    finished_while_locked, response = asyncio.run(
        holding_lock(service, inventory_lock(case), case.app, "/bookings", case.body(), release_after=1.0)
    )
    assert not finished_while_locked
    assert response.status_code == 201


@pytest.mark.db
@pytest.mark.parametrize(
    ("lock", "detail"), [("inventory", "temporarily_unavailable"), ("audit_head", "audit_unavailable")]
)
def test_a_lock_timeout_is_503_and_changes_nothing(case, service, monkeypatch, lock, detail):
    monkeypatch.setenv("BOOKING_LOCK_TIMEOUT_MS", "300")
    reset(service, case, 5)
    before = state(service, case)
    lock_sql = inventory_lock(case) if lock == "inventory" else AUDIT_HEAD_LOCK
    finished_while_locked, response = asyncio.run(
        holding_lock(service, lock_sql, case.app, "/bookings", case.body(), release_after=2.0)
    )
    assert finished_while_locked
    assert (response.status_code, response.json()) == (503, {"detail": detail})
    assert response.headers["retry-after"] == "1"
    assert state(service, case) == before


# ---------------------------------------------------------------------------
# Concurrency across two processes
# ---------------------------------------------------------------------------
def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def two_instances(case, database):
    processes, urls = [], []
    env = {**os.environ, **service_settings(database)}
    env.pop("AUDIT_HMAC_PEPPER", None)
    try:
        for _ in range(2):
            port = free_port()
            processes.append(
                subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", f"{case.domain}_api.app:app", "--port", str(port)],
                    cwd=PROJECT_ROOT,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
            urls.append(f"http://127.0.0.1:{port}")
        for url, process in zip(urls, processes):
            deadline = time.time() + 30
            while True:
                try:
                    if requests.get(f"{url}/ready", timeout=1).status_code == 200:
                        break
                except requests.RequestException:
                    pass
                assert process.poll() is None and time.time() < deadline, "the API did not start"
                time.sleep(0.25)
        yield urls
    finally:
        for process in processes:
            process.terminate()
            process.wait(timeout=10)


def in_parallel(urls: list[str], path: str, body: Any, count: int) -> list[int]:
    def send(index: int) -> int:
        return requests.post(f"{urls[index % len(urls)]}{path}", json=body, timeout=60).status_code

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(send, range(count)))


@pytest.mark.db
@pytest.mark.integration
@pytest.mark.parametrize("stock", [1, 5])
def test_parallel_requests_never_oversell(case, database, two_instances, stock):
    reset(database, case, stock)
    _, bookings_before, events_before = state(database, case)
    statuses = in_parallel(two_instances, "/bookings", case.body(), 20)
    assert sorted(statuses) == [201] * stock + [409] * (20 - stock)
    assert state(database, case) == (0, bookings_before + stock, events_before + stock)


@pytest.mark.db
@pytest.mark.integration
def test_parallel_cancels_release_inventory_once(case, database, two_instances):
    reset(database, case, 5)
    booking_id = requests.post(f"{two_instances[0]}/bookings", json=case.body(2), timeout=30).json()["id"]
    statuses = in_parallel(two_instances, f"/bookings/{booking_id}/cancel", None, 8)
    assert sorted(statuses) == [200] + [409] * 7
    assert state(database, case)[0] == 5
    assert [e["event_type"] for e in events_for(database, booking_id)] == ["booking.created", "booking.cancelled"]


# ---------------------------------------------------------------------------
# Roles, and verification of a chain holding both delta shapes
# ---------------------------------------------------------------------------
@pytest.mark.db
def test_the_migrations_grant_the_runtime_role_without_default_privileges(postgres_url, roles_database_url):
    # roles_database_url ensures the cluster-wide role exists. This database never ran the role scripts, so only
    # the migration's own grant can give the role anything.
    url = sibling_url(postgres_url, "grants")
    ensure_database(url, recreate=True)
    for name in ("flight", "hotel"):
        run_alembic(f"{name}_api", url, "upgrade", "head")
        granted = fetch_all(
            url,
            "SELECT "
            + ", ".join(
                f"has_table_privilege('{RUNTIME_ROLE}', '{name}.bookings', '{privilege}')"
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE")
            ),
        )[0]
        assert granted == (True, True, True, False)


@pytest.mark.db
def test_the_runtime_role_cannot_delete_bookings_even_with_default_privileges(case, service):
    # This database ran the role scripts before migrating, so the default privileges offered DELETE.
    table = f"{case.domain}.bookings"
    privileges = "SELECT " + ", ".join(
        f"has_table_privilege('{RUNTIME_ROLE}', '{table}', '{privilege}')"
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE")
    )

    def assert_no_delete():
        assert fetch_all(service, privileges)[0] == (True, True, True, False)
        with pytest.raises(ProgrammingError, match="permission denied"):
            execute_params(service, [f"DELETE FROM {table}"], role=RUNTIME_ROLE)

    assert_no_delete()  # after the migration
    apply_role_scripts(service)  # the bootstrap re-runs on every Compose start, with a blanket GRANT
    assert_no_delete()


@pytest.mark.db
def test_a_chain_holding_both_delta_shapes_verifies(case, service):
    reset(service, case, 5)
    cancel(case, book(case).json()["id"])

    async def add_single_shape_then_verify():
        engine = build_engine(service)
        try:
            async with engine.begin() as connection:
                await AuditEmitter(engine).record(booking_event(), tx=connection)
            return await verify_database(engine, KeyRing(), streams=["booking"])
        finally:
            await engine.dispose()

    report = asyncio.run(add_single_shape_then_verify())
    assert report.ok, report.problems
    shapes = fetch_all(
        service, "SELECT DISTINCT jsonb_typeof(state_delta) FROM audit.events WHERE stream = 'booking' ORDER BY 1"
    )
    assert shapes == [("array",), ("object",)]
