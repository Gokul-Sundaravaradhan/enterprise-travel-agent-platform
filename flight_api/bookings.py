"""Flight booking routes: the flight side of the shared booking logic in common/booking."""

from pydantic import BaseModel, ConfigDict, Field

from common.booking.api import build_booking_router
from common.booking.service import MAX_QUANTITY, BookingSpec
from common.db import MAX_BIGINT
from flight_api.database import bookings, flights, idempotency_keys


class FlightBookingRequest(BaseModel):
    # Strict and closed: no string or float coercion, and no client-supplied price.
    model_config = ConfigDict(extra="forbid", strict=True)

    flight_id: int = Field(ge=1, le=MAX_BIGINT)
    seats: int = Field(ge=1, le=MAX_QUANTITY)


SPEC = BookingSpec(
    domain="flight",
    resource_field="flight_id",
    quantity_field="seats",
    inventory=flights,
    bookings=bookings,
    keys=idempotency_keys,
    available_column="seats_available",
    price_column="price",
    not_found="Flight not found",
)

router = build_booking_router(SPEC, FlightBookingRequest)
