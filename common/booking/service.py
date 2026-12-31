"""Create and cancel bookings: row locks, inventory and the audit event in one transaction.

Lock order, everywhere: the booking row (cancel only), then the inventory row, then the audit stream head. Every lock
is transaction-scoped, so this is safe behind a transaction-mode pooler.
"""

import logging
import os
import re
import time
import uuid
from collections.abc import Mapping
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

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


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


async def _lock_row(connection: AsyncConnection, table: Table, row_id: Any) -> Optional[dict[str, Any]]:
    result = await connection.execute(select(table).where(table.c.id == row_id).with_for_update())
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
    *,
    event_type: str,
    operation: str,
    tool: str,
    arguments: dict[str, Any],
    request_id: str,
    booking_id: str,
    deltas: list[StateDelta],
) -> None:
    """Append the audit event inside the caller's transaction. Any failure aborts the booking change."""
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
        correlation=Correlation(request_id=request_id, db_txid=txid),
    )
    with bind_context(context):
        event = event_from_context(
            event_type,
            "success",
            action=Action(
                server=spec.domain,
                tool=tool,
                operation=operation,
                arguments=Arguments(**hash_arguments(arguments, SAFE_ARGUMENT_FIELDS[f"{spec.domain}.{tool}"])),
                resource=Resource(type="booking", id=booking_id),
            ),
            result=Result(status="ok"),
            state_delta=deltas,
        )
    await AuditEmitter(engine).record(event, tx=connection)


# ---------------------------------------------------------------------------
# State changes
# ---------------------------------------------------------------------------
async def create_booking(
    engine: AsyncEngine, spec: BookingSpec, *, resource_id: int, quantity: int, request_id: str
) -> dict[str, Any]:
    async with engine.begin() as connection:
        await _set_lock_timeout(connection)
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
        booking_id = format_booking_id(booking["id"])

        await _record(
            engine,
            connection,
            spec,
            event_type="booking.created",
            operation="create",
            tool=f"book_{spec.domain}",
            arguments={spec.resource_field: resource_id, spec.quantity_field: quantity},
            request_id=request_id,
            booking_id=booking_id,
            deltas=[
                _delta(spec.bookings, booking_id, None, booking),
                _delta(inventory, str(resource_id), item, item_after),
            ],
        )

    logger.info("booking_confirmed domain=%s booking_id=%s lock_wait_ms=%d", spec.domain, booking_id, lock_wait_ms)
    return booking_view(spec, booking)


async def cancel_booking(
    engine: AsyncEngine, spec: BookingSpec, *, booking_uuid: uuid.UUID, request_id: str
) -> dict[str, Any]:
    booking_id = format_booking_id(booking_uuid)
    bookings, inventory = spec.bookings, spec.inventory
    async with engine.begin() as connection:
        await _set_lock_timeout(connection)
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

        await _record(
            engine,
            connection,
            spec,
            event_type="booking.cancelled",
            operation="cancel",
            tool="cancel_booking",
            arguments={"booking_id": booking_id},
            request_id=request_id,
            booking_id=booking_id,
            deltas=[
                _delta(bookings, booking_id, booking, booking_after),
                _delta(inventory, str(resource_id), item, item_after),
            ],
        )

    logger.info("booking_cancelled domain=%s booking_id=%s lock_wait_ms=%d", spec.domain, booking_id, lock_wait_ms)
    return booking_view(spec, booking_after)
