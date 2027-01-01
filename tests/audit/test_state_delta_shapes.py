"""Both state_delta shapes: one object (the original) and a [booking, inventory] pair. No database needed.

Verification of a stored chain holding both shapes is in tests/test_bookings.py.
"""

import pytest

from common.audit.chain import build_row, record_from_row
from common.audit.errors import AuditSchemaError
from common.audit.models import Correlation, StateDelta
from common.audit.verify import Report, check_row_hash, row_from_line, row_to_line
from tests.audit.helpers import booking_event, hex64


def booking_delta(domain: str = "flight") -> StateDelta:
    reference = "flight_id" if domain == "flight" else "offer_id"
    after = {"status": "confirmed", reference: 1, "quantity": 2, "unit_price": 100, "total_price": 200}
    return StateDelta(
        table=f"{domain}.bookings", row_id="bkg_" + "a" * 32, changed=sorted(after), before={}, after=after
    )


def inventory_delta(domain: str = "flight") -> StateDelta:
    table, column = (
        ("flight.flights", "seats_available") if domain == "flight" else ("hotel.hotel_offers", "rooms_available")
    )
    return StateDelta(table=table, row_id="1", changed=[column], before={column: 5}, after={column: 3})


@pytest.mark.parametrize("domain", ["flight", "hotel"])
def test_a_booking_and_inventory_pair_is_accepted_and_serialized_in_order(domain):
    record = booking_event(state_delta=[booking_delta(domain), inventory_delta(domain)]).to_record()
    assert [entry["table"] for entry in record["state_delta"]] == [
        booking_delta(domain).table,
        inventory_delta(domain).table,
    ]
    assert record["state_delta"][0]["before"] == {}


def test_the_single_object_shape_is_still_accepted():
    record = booking_event().to_record()
    assert record["state_delta"]["table"] == "flight.flights"


@pytest.mark.parametrize(
    "deltas",
    [
        pytest.param([booking_delta()], id="one-entry"),
        pytest.param([booking_delta(), inventory_delta(), inventory_delta()], id="three-entries"),
        pytest.param([inventory_delta(), booking_delta()], id="wrong-order"),
        pytest.param([booking_delta("flight"), inventory_delta("hotel")], id="mixed-domains"),
    ],
)
def test_other_list_shapes_are_rejected(deltas):
    with pytest.raises(AuditSchemaError):
        booking_event(state_delta=deltas)


def test_the_allow_list_applies_to_every_entry():
    leaking = StateDelta(
        table="flight.flights", row_id="1", changed=["user_id"], before={"user_id": "a"}, after={"user_id": "b"}
    )
    with pytest.raises(AuditSchemaError):
        booking_event(state_delta=[booking_delta(), leaking])


def unchanged(delta: StateDelta) -> StateDelta:
    return StateDelta(table=delta.table, row_id=delta.row_id, changed=[], before=delta.after, after=delta.after)


def replay_event(deltas, parent: str | None = "event-1"):
    return booking_event(
        event_type="booking.replayed",
        state_delta=deltas,
        correlation=Correlation(request_id="request-1", parent_event_id=parent),
    )


REPLAY_PAIR = [unchanged(booking_delta()), unchanged(inventory_delta())]


def test_a_replay_records_an_unchanged_pair_and_its_parent():
    record = replay_event(REPLAY_PAIR).to_record()
    assert record["stream"] == "booking"
    assert [entry["changed"] for entry in record["state_delta"]] == [[], []]
    assert record["correlation"]["parent_event_id"] == "event-1"


def test_a_replay_that_changes_state_or_lacks_a_parent_is_rejected():
    with pytest.raises(AuditSchemaError):
        replay_event([booking_delta(), inventory_delta()])
    with pytest.raises(AuditSchemaError):
        replay_event(REPLAY_PAIR, parent=None)


def test_only_a_replay_may_record_an_empty_change():
    with pytest.raises(AuditSchemaError):
        booking_event(state_delta=REPLAY_PAIR)


@pytest.mark.parametrize("paired", [False, True], ids=["single", "pair"])
def test_both_shapes_survive_the_row_and_archive_round_trips_with_a_stable_hash(paired):
    overrides = {"state_delta": [booking_delta(), inventory_delta()]} if paired else {}
    event = booking_event(**overrides)
    row = build_row(event, seq=1, prev_hash=hex64(0))
    assert record_from_row(row) == event.to_record()

    restored = row_from_line(row_to_line({**row, "occurred_at": row["observed_at"]}))
    report = Report()
    check_row_hash(restored, report)
    assert report.ok, report.problems
