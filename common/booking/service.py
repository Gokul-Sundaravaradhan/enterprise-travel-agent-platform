"""Create and cancel bookings: idempotency claim, row locks, inventory and the audit event in one transaction.

Lock order, everywhere: the idempotency claim, the booking row (cancel and replay), the inventory row, then the audit
stream head. Every lock is transaction-scoped, so this is safe behind a transaction-mode pooler.
"""

import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Optional

from sqlalchemy import Table, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from common.audit.context import AuditContext, bind_context, event_from_context
from common.audit.emitter import AuditEmitter
from common.audit.models import (
    SAFE_ARGUMENT_FIELDS,
    STATE_DELTA_FIELDS,
    Action,
    Actor,
    Arguments,
    Correlation,
    Principal,
    Resource,
    Result,
    Runtime,
    StateDelta,
)
from common.audit.redact import hash_arguments, keyed_hash
from common.booking import idempotency
from common.booking.idempotency import Idempotency

logger = logging.getLogger("common.booking")

MAX_QUANTITY = 9
MAX_INTEGER = 2**31 - 1  # the Postgres INTEGER price columns
DEFAULT_LOCK_TIMEOUT_MS = 3000

_BOOKING_ID = re.compile(r"bkg_([0-9a-f]{32})")


@dataclass(frozen=True)
class BookingSpec:
    """What differs between the flight and hotel domains. Everything else is shared."""

    domain: str  # "flight" or "hotel": also the schema and the audit tool server
    resource_field: str  # booking column and request field naming the inventory row
    quantity_field: str  # request field for the number of seats or rooms
    inventory: Table
    bookings: Table
    keys: Table
    available_column: str
    price_column: str
    not_found: str

    def price_multiplier(self, item: Mapping[str, Any]) -> int:
        """Nights for a hotel stay window, 1 for a flight."""
        if "check_in_date" in item:
            return (item["check_out_date"] - item["check_in_date"]).days
        return 1


class BookingError(Exception):
    """A request that cannot be honoured. Raising it rolls the transaction back."""

    def __init__(self, status_code: int, detail: str, *, retry_after: Optional[int] = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.retry_after = retry_after


@dataclass(frozen=True)
class Outcome:
    status_code: int
    body: dict[str, Any]
    replayed: bool = False


@dataclass(frozen=True)
class _Change:
    """What a successful create or cancel did, for the audit event and the stored response."""

    booking: dict[str, Any]
    deltas: list[StateDelta]
    lock_wait_ms: int


@dataclass(frozen=True)
class _Request:
    """How a request is described in the audit trail, whether it executes or replays."""

    operation: str  # "create" or "cancel"
    tool: str
    arguments: dict[str, Any]
    request_id: str


def format_booking_id(value: uuid.UUID) -> str:
    return f"bkg_{value.hex}"


def parse_booking_id(value: str) -> Optional[uuid.UUID]:
    """The UUID behind ``bkg_<32 lowercase hex>``, or None for anything else."""
    match = _BOOKING_ID.fullmatch(value)
    return uuid.UUID(hex=match.group(1)) if match else None


def booking_view(spec: BookingSpec, row: Mapping[str, Any]) -> dict[str, Any]:
    """The booking as the API returns it."""

    def stamp(value: Optional[datetime]) -> Optional[str]:
        return value.astimezone(timezone.utc).isoformat() if value else None

    return {
        "id": format_booking_id(row["id"]),
        "status": row["status"],
        spec.resource_field: row[spec.resource_field],
        "quantity": row["quantity"],
        "unit_price": row["unit_price"],
        "total_price": row["total_price"],
        "created_at": stamp(row["created_at"]),
        "cancelled_at": stamp(row["cancelled_at"]),
    }


# ---------------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------------
async def _set_lock_timeout(connection: AsyncConnection) -> None:
    milliseconds = int(os.getenv("BOOKING_LOCK_TIMEOUT_MS") or DEFAULT_LOCK_TIMEOUT_MS)
    # is_local = true: the setting ends with the transaction, never with the pooled session.
    await connection.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": f"{milliseconds}ms"})


async def _lock_row(
    connection: AsyncConnection, table: Table, row_id: Any, *, share: bool = False
) -> Optional[dict[str, Any]]:
    """FOR UPDATE, or FOR SHARE when the row is only read (replay)."""
    result = await connection.execute(select(table).where(table.c.id == row_id).with_for_update(read=share))
    row = result.mappings().first()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------
def _jsonable(row: Mapping[str, Any]) -> dict[str, Any]:
    def convert(value: Any) -> Any:
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        return str(value) if isinstance(value, uuid.UUID) else value

    return {key: convert(value) for key, value in row.items()}


def _delta(table: Table, row_id: str, before: Optional[dict[str, Any]], after: dict[str, Any]) -> StateDelta:
    """The allow-listed fields of one row before and after, plus keyed hashes of the full rows."""
    allowed = STATE_DELTA_FIELDS[table.fullname]
    old = {key: value for key, value in (before or {}).items() if key in allowed}
    new = {key: value for key, value in after.items() if key in allowed}
    return StateDelta(
        table=table.fullname,
        row_id=row_id,
        changed=sorted(key for key in old.keys() | new.keys() if old.get(key) != new.get(key)),
        before=old,
        after=new,
        before_hash=keyed_hash(_jsonable(before), purpose="state_row") if before is not None else None,
        after_hash=keyed_hash(_jsonable(after), purpose="state_row"),
    )


async def _record(
    engine: AsyncEngine,
    connection: AsyncConnection,
    spec: BookingSpec,
    request: _Request,
    idem: Idempotency,
    *,
    event_type: str,
    booking_id: str,
    deltas: list[StateDelta],
    parent_event_id: Optional[str] = None,
) -> uuid.UUID:
    """Append the audit event inside the caller's transaction. Any failure aborts the whole request."""
    txid = (await connection.execute(select(func.txid_current()))).scalar_one()
    context = AuditContext(
        actor=Actor(
            agent_id=f"service:{spec.domain}_api",
            runtime=Runtime(
                service=os.getenv("K_SERVICE") or f"{spec.domain}-api", revision=os.getenv("K_REVISION") or None
            ),
        ),
        # No caller authentication until SP03, so no user is claimed.
        principal=Principal(kind="system"),
        correlation=Correlation(
            request_id=request.request_id,
            db_txid=txid,
            idempotency_key_hash=idem.key_hash,
            parent_event_id=parent_event_id,
        ),
    )
    with bind_context(context):
        event = event_from_context(
            event_type,
            "success",
            action=Action(
                server=spec.domain,
                tool=request.tool,
                operation=request.operation,
                arguments=Arguments(
                    **hash_arguments(request.arguments, SAFE_ARGUMENT_FIELDS[f"{spec.domain}.{request.tool}"])
                ),
                resource=Resource(type="booking", id=booking_id),
            ),
            result=Result(status="ok"),
            state_delta=deltas,
        )
    await AuditEmitter(engine).record(event, tx=connection)
    return event.event_id


# ---------------------------------------------------------------------------
# Execute once, replay afterwards
# ---------------------------------------------------------------------------
async def _replay(
    engine: AsyncEngine, connection: AsyncConnection, spec: BookingSpec, request: _Request, idem: Idempotency
) -> Outcome:
    """Return the stored response and record that it was replayed. Nothing but the audit trail is written."""
    stored = await idempotency.load(connection, spec.keys, idem)
    if stored["request_fingerprint"] != idem.fingerprint:
        raise BookingError(422, "idempotency_key_reused")

    booking = await _lock_row(connection, spec.bookings, stored["booking_id"], share=True)
    resource_id = booking[spec.resource_field]
    item = await _lock_row(connection, spec.inventory, resource_id, share=True)
    booking_id = format_booking_id(booking["id"])
    await _record(
        engine,
        connection,
        spec,
        request,
        idem,
        event_type="booking.replayed",
        booking_id=booking_id,
        parent_event_id=str(stored["original_audit_event_id"]),
        deltas=[
            _delta(spec.bookings, booking_id, booking, booking),
            _delta(spec.inventory, str(resource_id), item, item),
        ],
    )
    return Outcome(stored["response_status"], stored["response_body"], replayed=True)


async def _execute_once(
    engine: AsyncEngine,
    spec: BookingSpec,
    request: _Request,
    idem: Idempotency,
    change: Callable[[AsyncConnection], Awaitable[_Change]],
    *,
    event_type: str,
    success_status: int,
    log_event: str,
) -> Outcome:
    lock_wait_ms = 0
    async with engine.begin() as connection:
        await _set_lock_timeout(connection)
        try:
            claimed = await idempotency.claim(connection, spec.keys, idem)
        except idempotency.ClaimBusy:
            raise BookingError(409, "idempotency_request_in_progress", retry_after=1) from None

        if claimed:
            done = await change(connection)
            lock_wait_ms = done.lock_wait_ms
            booking_id = format_booking_id(done.booking["id"])
            event_id = await _record(
                engine,
                connection,
                spec,
                request,
                idem,
                event_type=event_type,
                booking_id=booking_id,
                deltas=done.deltas,
            )
            outcome = Outcome(success_status, booking_view(spec, done.booking))
            await idempotency.complete(
                connection,
                spec.keys,
                idem,
                booking_id=done.booking["id"],
                response_status=outcome.status_code,
                response_body=outcome.body,
                audit_event_id=event_id,
            )
        else:
            outcome = await _replay(engine, connection, spec, request, idem)

    # Logged after the commit. Only the hash of the key is ever written.
    logger.info(
        "%s domain=%s booking_id=%s key_hash=%s lock_wait_ms=%d",
        "idempotent_replay" if outcome.replayed else log_event,
        spec.domain,
        outcome.body["id"],
        idem.key_hash,
        lock_wait_ms,
    )
    return outcome


# ---------------------------------------------------------------------------
# State changes
# ---------------------------------------------------------------------------
async def create_booking(
    engine: AsyncEngine,
    spec: BookingSpec,
    *,
    resource_id: int,
    quantity: int,
    idem: Idempotency,
    request_id: str,
) -> Outcome:
    async def change(connection: AsyncConnection) -> _Change:
        started = time.perf_counter()
        item = await _lock_row(connection, spec.inventory, resource_id)
        lock_wait_ms = round((time.perf_counter() - started) * 1000)
        if item is None:
            raise BookingError(404, spec.not_found)
        if item[spec.available_column] < quantity:
            raise BookingError(409, "insufficient_inventory")

        unit_price = item[spec.price_column]
        total_price = unit_price * spec.price_multiplier(item) * quantity
        if total_price > MAX_INTEGER:
            raise BookingError(422, "total_price_out_of_range")

        inventory = spec.inventory
        updated = await connection.execute(
            update(inventory)
            .where(inventory.c.id == resource_id)
            .values({spec.available_column: inventory.c[spec.available_column] - quantity})
            .returning(*inventory.c)
        )
        item_after = dict(updated.mappings().one())
        inserted = await connection.execute(
            insert(spec.bookings)
            .values(
                {
                    "id": uuid.uuid4(),
                    spec.resource_field: resource_id,
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "total_price": total_price,
                    "status": "confirmed",
                }
            )
            .returning(*spec.bookings.c)
        )
        booking = dict(inserted.mappings().one())
        deltas = [
            _delta(spec.bookings, format_booking_id(booking["id"]), None, booking),
            _delta(inventory, str(resource_id), item, item_after),
        ]
        return _Change(booking, deltas, lock_wait_ms)

    request = _Request(
        operation="create",
        tool=f"book_{spec.domain}",
        arguments={spec.resource_field: resource_id, spec.quantity_field: quantity},
        request_id=request_id,
    )
    return await _execute_once(
        engine,
        spec,
        request,
        idem,
        change,
        event_type="booking.created",
        success_status=201,
        log_event="booking_confirmed",
    )


async def cancel_booking(
    engine: AsyncEngine, spec: BookingSpec, *, booking_uuid: uuid.UUID, idem: Idempotency, request_id: str
) -> Outcome:
    booking_id = format_booking_id(booking_uuid)
    bookings, inventory = spec.bookings, spec.inventory

    async def change(connection: AsyncConnection) -> _Change:
        started = time.perf_counter()
        booking = await _lock_row(connection, bookings, booking_uuid)
        if booking is None:
            raise BookingError(404, "Booking not found")
        if booking["status"] == "cancelled":
            raise BookingError(409, "booking_already_cancelled")
        resource_id = booking[spec.resource_field]
        item = await _lock_row(connection, inventory, resource_id)
        lock_wait_ms = round((time.perf_counter() - started) * 1000)

        updated = await connection.execute(
            update(inventory)
            .where(inventory.c.id == resource_id)
            .values({spec.available_column: inventory.c[spec.available_column] + booking["quantity"]})
            .returning(*inventory.c)
        )
        item_after = dict(updated.mappings().one())
        cancelled = await connection.execute(
            update(bookings)
            .where(bookings.c.id == booking_uuid)
            .values(status="cancelled", cancelled_at=func.now())
            .returning(*bookings.c)
        )
        booking_after = dict(cancelled.mappings().one())
        deltas = [
            _delta(bookings, booking_id, booking, booking_after),
            _delta(inventory, str(resource_id), item, item_after),
        ]
        return _Change(booking_after, deltas, lock_wait_ms)

    request = _Request(
        operation="cancel", tool="cancel_booking", arguments={"booking_id": booking_id}, request_id=request_id
    )
    return await _execute_once(
        engine,
        spec,
        request,
        idem,
        change,
        event_type="booking.cancelled",
        success_status=200,
        log_event="booking_cancelled",
    )
