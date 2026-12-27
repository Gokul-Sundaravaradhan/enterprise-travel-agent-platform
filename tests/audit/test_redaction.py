"""Unit tests for keyed hashing and forbidden-content detection. No database needed."""

import hashlib
import json

import pytest

from common.audit.canonical import canonical_bytes
from common.audit.errors import AuditConfigError, AuditSchemaError
from common.audit.redact import (
    ALLOW_DEV_KEYS_ENV,
    DENY_KEYS,
    MIN_PEPPER_BYTES,
    PEPPER_ENV,
    find_forbidden_keys,
    hash_arguments,
    hash_text,
    keyed_hash,
    load_pepper,
)

PEPPER = b"p" * 40
OTHER_PEPPER = b"q" * 40


# ---------------------------------------------------------------------------
# The pepper
# ---------------------------------------------------------------------------
def test_without_a_pepper_and_without_dev_keys_loading_fails(monkeypatch):
    monkeypatch.delenv(PEPPER_ENV, raising=False)
    monkeypatch.delenv(ALLOW_DEV_KEYS_ENV, raising=False)
    with pytest.raises(AuditConfigError):
        load_pepper()


def test_dev_keys_are_only_used_when_explicitly_allowed(monkeypatch):
    monkeypatch.delenv(PEPPER_ENV, raising=False)
    monkeypatch.setenv(ALLOW_DEV_KEYS_ENV, "true")
    pepper = load_pepper()
    assert len(pepper) >= MIN_PEPPER_BYTES


def test_a_configured_pepper_wins_over_the_dev_pepper(monkeypatch):
    monkeypatch.setenv(ALLOW_DEV_KEYS_ENV, "true")
    monkeypatch.setenv(PEPPER_ENV, "x" * 40)
    assert load_pepper() == b"x" * 40


def test_a_short_pepper_is_rejected(monkeypatch):
    monkeypatch.setenv(PEPPER_ENV, "too-short")
    with pytest.raises(AuditConfigError):
        load_pepper()


def test_the_error_message_does_not_contain_the_pepper(monkeypatch):
    monkeypatch.setenv(PEPPER_ENV, "short-secret-value")
    with pytest.raises(AuditConfigError) as error:
        load_pepper()
    assert "short-secret-value" not in str(error.value)


# ---------------------------------------------------------------------------
# Keyed hashes
# ---------------------------------------------------------------------------
def test_keyed_hash_is_deterministic_and_64_hex_digits():
    first = keyed_hash({"origin": "BLR"}, purpose="arguments", pepper=PEPPER)
    assert first == keyed_hash({"origin": "BLR"}, purpose="arguments", pepper=PEPPER)
    assert len(first) == 64
    int(first, 16)


def test_keyed_hash_depends_on_the_pepper_the_purpose_and_the_value():
    base = keyed_hash({"origin": "BLR"}, purpose="arguments", pepper=PEPPER)
    assert keyed_hash({"origin": "BLR"}, purpose="arguments", pepper=OTHER_PEPPER) != base
    assert keyed_hash({"origin": "BLR"}, purpose="result", pepper=PEPPER) != base
    assert keyed_hash({"origin": "DEL"}, purpose="arguments", pepper=PEPPER) != base


def test_keyed_hash_is_not_a_plain_hash_so_guessing_does_not_recover_values():
    value = {"origin": "BLR"}
    plain = hashlib.sha256(canonical_bytes({"purpose": "arguments", "value": value})).hexdigest()
    assert keyed_hash(value, purpose="arguments", pepper=PEPPER) != plain


def test_keyed_hash_key_order_does_not_matter():
    assert keyed_hash({"a": 1, "b": 2}, purpose="x", pepper=PEPPER) == keyed_hash(
        {"b": 2, "a": 1}, purpose="x", pepper=PEPPER
    )


def test_values_that_cannot_be_hashed_canonically_raise_a_schema_error():
    with pytest.raises(AuditSchemaError):
        keyed_hash({"price": 9.99}, purpose="arguments", pepper=PEPPER)


def test_hash_text_is_a_keyed_hash_of_the_text():
    assert hash_text("hello", purpose="prompt", pepper=PEPPER) == keyed_hash("hello", purpose="prompt", pepper=PEPPER)


# ---------------------------------------------------------------------------
# Tool arguments
# ---------------------------------------------------------------------------
def test_only_allow_listed_scalar_arguments_are_kept_in_clear():
    result = hash_arguments(
        {"origin": "BLR", "destination": "DEL", "traveler_note": "window seat", "nested": {"a": 1}},
        {"origin", "destination", "nested"},
        pepper=PEPPER,
    )
    # "nested" is on the allow-list but is not a scalar, and "traveler_note" is not on the list.
    assert result["safe"] == {"destination": "DEL", "origin": "BLR"}
    assert len(result["hmac"]) == 64


def test_the_hash_covers_every_argument_even_those_not_kept_in_clear():
    allowed = {"origin"}
    first = hash_arguments({"origin": "BLR", "other": "one"}, allowed, pepper=PEPPER)
    second = hash_arguments({"origin": "BLR", "other": "two"}, allowed, pepper=PEPPER)
    assert first["safe"] == second["safe"]
    assert first["hmac"] != second["hmac"]


def test_clear_arguments_are_listed_in_a_stable_order():
    result = hash_arguments(
        {"origin": "BLR", "destination": "DEL", "date": "2026-06-10"}, {"origin", "destination", "date"}, pepper=PEPPER
    )
    assert list(result["safe"]) == ["date", "destination", "origin"]


def test_sentinel_secret_and_personal_value_never_appear_in_what_would_be_stored():
    secret = "SENTINEL-SECRET-8f3a91"
    personal = "sentinel.person@example.com"
    result = hash_arguments(
        {"origin": "BLR", "api_key": secret, "note": personal, "passenger_email": personal},
        {"origin"},
        pepper=PEPPER,
    )
    stored = json.dumps(result)
    assert secret not in stored
    assert personal not in stored
    assert "api_key" not in stored


# ---------------------------------------------------------------------------
# Forbidden keys
# ---------------------------------------------------------------------------
def test_forbidden_keys_are_found_at_any_depth_with_their_paths():
    value = {"a": {"b": [{"password": "x"}, {"ok": 1}]}, "Authorization": "Bearer abc"}
    assert sorted(find_forbidden_keys(value)) == ["$.Authorization", "$.a.b[0].password"]


def test_matching_is_case_insensitive_and_exact():
    assert find_forbidden_keys({"EMAIL": "x"}) == ["$.EMAIL"]
    # Near misses that legitimately appear in events are not flagged.
    assert (
        find_forbidden_keys(
            {"message_id": "m1", "content_hash": "a" * 64, "payload_hash": "b" * 64, "email_domain": "x"}
        )
        == []
    )


def test_clean_values_have_no_forbidden_keys():
    assert find_forbidden_keys({"actor": {"agent_id": "agent:booking"}, "items": [1, 2, {"id": "x"}]}) == []


@pytest.mark.parametrize("key", sorted(DENY_KEYS))
def test_every_deny_list_key_is_detected(key):
    assert find_forbidden_keys({"section": {key: "value"}}) == [f"$.section.{key}"]
