"""Unit tests for the opaque tenant and user identifiers. No database needed."""

import uuid

import pytest

from identity_api.ids import (
    TENANT_PREFIX,
    USER_PREFIX,
    format_tenant_id,
    format_user_id,
    parse_tenant_id,
    parse_user_id,
)

SAMPLE = uuid.UUID("a0000000-0000-4000-8000-000000000002")


def test_user_id_has_the_prefix_and_32_hex_digits():
    text = format_user_id(SAMPLE)
    assert text == "usr_a0000000000040008000000000000002"
    assert text.startswith(USER_PREFIX)
    assert len(text) == len(USER_PREFIX) + 32


def test_tenant_id_has_the_prefix_and_32_hex_digits():
    text = format_tenant_id(SAMPLE)
    assert text == "ten_a0000000000040008000000000000002"
    assert text.startswith(TENANT_PREFIX)


def test_ids_round_trip():
    for value in (SAMPLE, uuid.uuid4(), uuid.uuid4()):
        assert parse_user_id(format_user_id(value)) == value
        assert parse_tenant_id(format_tenant_id(value)) == value


def test_a_user_id_is_not_a_tenant_id():
    assert parse_tenant_id(format_user_id(SAMPLE)) is None
    assert parse_user_id(format_tenant_id(SAMPLE)) is None


@pytest.mark.parametrize(
    "text",
    [
        "",
        "usr_",
        "usr_123",
        "usr_" + "a" * 31,
        "usr_" + "a" * 33,
        "usr_" + "A" * 32,  # uppercase hex is not the canonical form
        "usr_" + "g" * 32,  # not hex
        "USR_" + "a" * 32,  # the prefix is case-sensitive
        " usr_" + "a" * 32,  # no surrounding whitespace
        "usr_" + "a" * 32 + " ",
        "usr_" + "a" * 32 + "\n",  # a trailing newline must not slip through
        "usr_a0000000-0000-4000-8000-000000000002",  # the dashed form is not accepted
        "a" * 32,
        "someone@example.com",  # an email is never an identifier
    ],
)
def test_malformed_ids_are_rejected(text):
    assert parse_user_id(text) is None
    assert parse_tenant_id(text.replace("usr_", "ten_").replace("USR_", "TEN_")) is None


@pytest.mark.parametrize("value", [None, 123, b"usr_" + b"a" * 32, ["usr_" + "a" * 32]])
def test_non_string_input_is_rejected(value):
    assert parse_user_id(value) is None
    assert parse_tenant_id(value) is None
