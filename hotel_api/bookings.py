"""Hotel booking routes: the hotel side of the shared booking logic in common/booking."""

from pydantic import BaseModel, ConfigDict, Field

from common.booking.api import build_booking_router
from common.booking.service import MAX_QUANTITY, BookingSpec
from common.db import MAX_BIGINT
from hotel_api.database import bookings, hotel_offers, idempotency_keys


class HotelBookingRequest(BaseModel):
    # Strict and closed: no string or float coercion, and no client-supplied price.
    # offer_id is the `id` of a hotel result; `hotel_id` there means the property.
    model_config = ConfigDict(extra="forbid", strict=True)

    offer_id: int = Field(ge=1, le=MAX_BIGINT)
    rooms: int = Field(ge=1, le=MAX_QUANTITY)


SPEC = BookingSpec(
    domain="hotel",
    resource_field="offer_id",
    quantity_field="rooms",
    inventory=hotel_offers,
    bookings=bookings,
    keys=idempotency_keys,
    available_column="rooms_available",
    price_column="price_per_night",
    not_found="Hotel not found",
)

router = build_booking_router(SPEC, HotelBookingRequest)
