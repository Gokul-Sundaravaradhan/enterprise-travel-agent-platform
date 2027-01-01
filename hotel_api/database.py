"""Table definitions for the hotel service (schema ``hotel`` in the shared Postgres database).

These SQLAlchemy Core definitions mirror migration ``0001``. Queries are built from them, and Alembic uses the
metadata for autogenerate. Always change the schema through a new Alembic revision, never by editing 0001.
"""

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import Select

# Every table of this service lives in its own Postgres schema, qualified explicitly in code (the connection's
# search_path is never relied on). Alembic keeps this service's version history in the same schema.
SCHEMA = "hotel"

# Advisory-lock key that serializes this service's start-up migrations (the flight service uses a different key).
MIGRATION_LOCK_KEY = 7_202_602

metadata = MetaData(schema=SCHEMA)

# The property itself: what stays true regardless of which dates are on offer.
hotels = Table(
    "hotels",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("name", Text, nullable=False),
    Column("city", Text, nullable=False),
    Column("area", Text, nullable=False),
    Column("rating", Float, nullable=False),
    UniqueConstraint("name", "city", name="uq_hotels_name_city"),
    CheckConstraint("rating >= 0 AND rating <= 5", name="ck_hotels_rating_range"),
)
Index("ix_hotels_city_upper", func.upper(hotels.c.city))

# A bookable stay window with a price and an inventory count. This is the unit that bookings will lock and
# decrement (TASK-2.3), and the `id` the REST API exposes for a hotel result.
hotel_offers = Table(
    "hotel_offers",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column(
        "hotel_id",
        BigInteger,
        ForeignKey("hotel.hotels.id", name="fk_hotel_offers_hotel_id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("check_in_date", Date, nullable=False),
    Column("check_out_date", Date, nullable=False),
    Column("price_per_night", Integer, nullable=False),
    Column("rooms_available", Integer, nullable=False),
    UniqueConstraint("hotel_id", "check_in_date", "check_out_date", name="uq_hotel_offers_hotel_dates"),
    CheckConstraint("check_out_date > check_in_date", name="ck_hotel_offers_checkout_after_checkin"),
    CheckConstraint("price_per_night >= 0", name="ck_hotel_offers_price_non_negative"),
    CheckConstraint("rooms_available >= 0", name="ck_hotel_offers_rooms_non_negative"),
    Index("ix_hotel_offers_hotel_checkin", "hotel_id", "check_in_date"),
)


bookings = Table(
    "bookings",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column(
        "offer_id",
        BigInteger,
        ForeignKey("hotel.hotel_offers.id", name="fk_bookings_offer_id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("quantity", Integer, nullable=False),
    Column("unit_price", Integer, nullable=False),
    Column("total_price", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("user_id", Uuid, nullable=True),
    Column("tenant_id", Uuid, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("cancelled_at", DateTime(timezone=True), nullable=True),
    CheckConstraint("quantity > 0", name="ck_bookings_quantity_positive"),
    CheckConstraint("unit_price >= 0 AND total_price >= 0", name="ck_bookings_prices_non_negative"),
    CheckConstraint("status IN ('confirmed', 'cancelled')", name="ck_bookings_status"),
    CheckConstraint("(status = 'cancelled') = (cancelled_at IS NOT NULL)", name="ck_bookings_cancelled_at"),
    CheckConstraint("(user_id IS NULL) = (tenant_id IS NULL)", name="ck_bookings_owner"),
    Index("ix_bookings_offer_id", "offer_id"),
)


# Keys are stored only as SHA-256 hashes. booking_id and the response columns are NULL only while the request's own
# transaction is open (migration 0003 enforces that at commit).
idempotency_keys = Table(
    "idempotency_keys",
    metadata,
    Column("principal_scope", Text, primary_key=True),
    Column("operation", Text, primary_key=True),
    Column("key_hash", Text, primary_key=True),
    Column("request_fingerprint", Text, nullable=False),
    Column(
        "booking_id",
        Uuid,
        ForeignKey("hotel.bookings.id", name="fk_idempotency_keys_booking_id", ondelete="RESTRICT"),
        nullable=True,
    ),
    Column("response_status", Integer, nullable=True),
    Column("response_body", JSONB, nullable=True),
    Column("original_audit_event_id", Uuid, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
)


def offer_select() -> Select:
    """The flat hotel shape the REST API returns: each offer joined to its property."""
    return select(
        hotel_offers.c.id,
        hotel_offers.c.hotel_id,
        hotels.c.name,
        hotels.c.city,
        hotels.c.area,
        hotel_offers.c.check_in_date,
        hotel_offers.c.check_out_date,
        hotel_offers.c.price_per_night,
        hotel_offers.c.rooms_available,
        hotels.c.rating,
    ).select_from(hotel_offers.join(hotels, hotel_offers.c.hotel_id == hotels.c.id))
