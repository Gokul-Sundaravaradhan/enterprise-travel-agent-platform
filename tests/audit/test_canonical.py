"""Unit tests for canonical serialization, hashing and identifiers. No database needed."""

import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from common.audit.canonical import (
    canonical_bytes,
    canonical_json,
    compute_record_hash,
    format_timestamp,
    leaf_hash,
    sha256_hex,
    uuid7,
)
from common.audit.constants import GENESIS_HASH


def test_canonical_json_sorts_keys_and_is_compact():
    assert (
        canonical_json({"b": 1, "a": [2, 1], "c": {"z": None, "y": True}})
        == '{"a":[2,1],"b":1,"c":{"y":true,"z":null}}'
    )


def test_key_insertion_order_does_not_change_the_output():
    first = {"x": 1, "y": {"a": 1, "b": 2}}
    second = {"y": {"b": 2, "a": 1}, "x": 1}
    assert canonical_json(first) == canonical_json(second)


def test_non_ascii_text_is_kept_as_utf8_not_escaped():
    assert canonical_json({"name": "café"}) == '{"name":"café"}'
    assert canonical_bytes({"name": "café"}) == '{"name":"café"}'.encode("utf-8")


def test_booleans_and_integers_stay_distinct():
    assert canonical_json({"flag": True}) != canonical_json({"flag": 1})


@pytest.mark.parametrize(
    "value",
    [
        1.5,
        {"price": 9.99},
        [1, 2, [3.0]],
        {"nested": {"deeper": {"value": 0.1}}},
    ],
)
def test_floats_are_rejected_anywhere(value):
    with pytest.raises(TypeError):
        canonical_json(value)


@pytest.mark.parametrize(
    "value",
    [
        {1: "integer key"},
        {"when": datetime(2026, 1, 1, tzinfo=timezone.utc)},
        {"id": uuid.uuid4()},
        {"items": {1, 2}},
        {"data": b"bytes"},
    ],
)
def test_unsupported_types_are_rejected(value):
    with pytest.raises(TypeError):
        canonical_json(value)


def test_sha256_known_vector():
    assert sha256_hex(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


RECORD = {"event_type": "booking.created", "outcome": "success", "actor": {"agent_id": "agent:booking"}}


def test_record_hash_is_deterministic_and_matches_its_definition():
    expected = sha256_hex(canonical_bytes({"record": RECORD, "seq": 5, "prev_hash": GENESIS_HASH}))
    assert compute_record_hash(RECORD, seq=5, prev_hash=GENESIS_HASH) == expected
    assert compute_record_hash(RECORD, seq=5, prev_hash=GENESIS_HASH) == expected


def test_record_hash_does_not_depend_on_key_order():
    reordered = {"actor": {"agent_id": "agent:booking"}, "outcome": "success", "event_type": "booking.created"}
    assert compute_record_hash(RECORD, seq=1, prev_hash=None) == compute_record_hash(reordered, seq=1, prev_hash=None)


def test_changing_the_record_the_position_or_the_link_changes_the_hash():
    base = compute_record_hash(RECORD, seq=5, prev_hash=GENESIS_HASH)
    assert compute_record_hash({**RECORD, "outcome": "failed"}, seq=5, prev_hash=GENESIS_HASH) != base
    assert compute_record_hash(RECORD, seq=6, prev_hash=GENESIS_HASH) != base
    assert compute_record_hash(RECORD, seq=5, prev_hash="1" * 64) != base
    assert compute_record_hash(RECORD, seq=None, prev_hash=None) != base


def test_hashes_are_64_lowercase_hex_digits():
    value = compute_record_hash(RECORD, seq=1, prev_hash=GENESIS_HASH)
    assert len(value) == 64
    assert value == value.lower()
    int(value, 16)


def test_the_leaf_hash_binds_the_database_time_and_position():
    base = leaf_hash(seq=1, record_hash="a" * 64, occurred_at="2026-11-19T10:15:30.123456Z")
    assert leaf_hash(seq=1, record_hash="a" * 64, occurred_at="2026-11-19T10:15:31.123456Z") != base
    assert leaf_hash(seq=2, record_hash="a" * 64, occurred_at="2026-11-19T10:15:30.123456Z") != base
    assert leaf_hash(seq=1, record_hash="b" * 64, occurred_at="2026-11-19T10:15:30.123456Z") != base


def test_timestamps_are_utc_with_microseconds_and_a_trailing_z():
    ist = timezone(timedelta(hours=5, minutes=30))
    assert format_timestamp(datetime(2026, 11, 19, 15, 45, 30, 123456, tzinfo=ist)) == "2026-11-19T10:15:30.123456Z"
    assert format_timestamp(datetime(2026, 11, 19, 10, 15, 30, tzinfo=timezone.utc)) == "2026-11-19T10:15:30.000000Z"


def test_naive_timestamps_are_rejected():
    with pytest.raises(ValueError):
        format_timestamp(datetime(2026, 11, 19, 10, 15, 30))


def test_uuid7_has_version_7_and_the_standard_variant():
    value = uuid7()
    assert value.version == 7
    assert value.variant == uuid.RFC_4122


def test_uuid7_carries_the_current_time_in_milliseconds():
    milliseconds = uuid7().int >> 80
    assert abs(milliseconds - time.time() * 1000) < 5000


def test_uuid7_orders_by_creation_time():
    first = uuid7()
    time.sleep(0.01)
    second = uuid7()
    assert first < second


def test_uuid7_values_are_unique():
    assert len({uuid7() for _ in range(2000)}) == 2000
