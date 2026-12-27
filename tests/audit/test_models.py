"""Unit tests for the typed audit events. No database needed."""

import uuid
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from common.audit.canonical import canonical_json, compute_record_hash
from common.audit.constants import STREAM_MODES
from common.audit.errors import AuditSchemaError
from common.audit.models import (
    EVENT_STREAMS,
    REQUIRED_SECTIONS,
    Action,
    Actor,
    Approval,
    Arguments,
    Authz,
    Correlation,
    Delegation,
    EventType,
    Principal,
    Resource,
    Result,
    StateDelta,
    build_event,
)
from tests.audit.helpers import (
    TENANT_ID,
    USER_ID,
    actor,
    approval_event,
    booking_event,
    correlation,
    denied_event,
    hex64,
    tool_call_event,
    user_principal,
)


def make_delegation(subject: str = USER_ID, **overrides) -> Delegation:
    return Delegation(
        jti="jti-123",
        issuer="https://issuer.example",
        audience="mcp:flight",
        subject=subject,
        scopes=["flight.book"],
        **{"act": ["agent:booking"], **overrides},
    )


# ---------------------------------------------------------------------------
# Valid events and the registry of event types
# ---------------------------------------------------------------------------
def test_valid_events_of_each_kind_can_be_built():
    tool_call_event()
    booking_event()
    denied_event()
    for status in ("requested", "granted", "denied", "expired"):
        approval_event(status)


def test_every_event_type_has_a_stream_and_every_stream_is_registered():
    assert set(EVENT_STREAMS) == set(EventType)
    assert set(EVENT_STREAMS.values()) <= set(STREAM_MODES)
    assert set(REQUIRED_SECTIONS) <= set(EventType)


def test_state_changing_and_authority_events_are_chained_and_tool_calls_are_batched():
    assert booking_event().stream == "booking" and booking_event().is_chained
    assert approval_event("granted").stream == "approval" and approval_event("granted").is_chained
    assert denied_event().stream == "authority" and denied_event().is_chained
    assert tool_call_event().stream == "toolcall" and not tool_call_event().is_chained


def test_the_event_type_can_be_given_as_a_string_or_the_enum():
    assert tool_call_event(event_type="tool_call").event_type is EventType.TOOL_CALL
    assert tool_call_event(event_type=EventType.TOOL_CALL).event_type is EventType.TOOL_CALL


def test_an_unknown_event_type_is_rejected():
    with pytest.raises(AuditSchemaError):
        tool_call_event(event_type="made.up.event")


def test_defaults_are_a_version_7_id_and_a_timezone_aware_time():
    event = tool_call_event()
    assert event.event_id.version == 7
    assert event.observed_at.tzinfo is not None


def test_a_naive_observation_time_is_rejected():
    with pytest.raises(AuditSchemaError):
        tool_call_event(observed_at=datetime(2026, 11, 19, 10, 0, 0))


def test_events_are_immutable():
    event = tool_call_event()
    with pytest.raises(ValidationError):
        event.outcome = "failed"


# ---------------------------------------------------------------------------
# The record that is hashed and stored
# ---------------------------------------------------------------------------
def test_the_record_has_the_envelope_and_only_the_sections_that_are_present():
    record = tool_call_event().to_record()
    assert {
        "event_id",
        "schema_version",
        "event_type",
        "outcome",
        "stream",
        "observed_at",
        "contains_free_text",
    } <= set(record)
    assert record["event_type"] == "tool_call"
    assert record["stream"] == "toolcall"
    assert record["schema_version"] == 1
    assert record["observed_at"].endswith("Z")
    assert record["contains_free_text"] is False
    for section in ("actor", "principal", "action", "result", "correlation"):
        assert section in record
    for section in ("delegation", "authz", "approval", "state_delta"):
        assert section not in record


def test_the_record_contains_no_none_values_and_is_canonically_serializable():
    record = booking_event().to_record()

    def walk(value):
        if isinstance(value, dict):
            for item in value.values():
                assert item is not None
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(record)
    canonical_json(record)  # raises on floats or unsupported types


def test_the_same_event_always_gives_the_same_record_hash():
    fixed = {"event_id": uuid.UUID(int=1), "observed_at": datetime(2026, 11, 19, 10, 0, 0, tzinfo=timezone.utc)}
    first = tool_call_event(**fixed).to_record()
    second = tool_call_event(**fixed).to_record()
    assert first == second
    assert compute_record_hash(first, seq=None, prev_hash=None) == compute_record_hash(second, seq=None, prev_hash=None)


# ---------------------------------------------------------------------------
# The closed schema
# ---------------------------------------------------------------------------
def test_an_unknown_field_on_the_event_is_rejected():
    with pytest.raises(AuditSchemaError):
        tool_call_event(surprise="x")


def test_an_unknown_field_inside_a_section_is_rejected():
    with pytest.raises(ValidationError):
        Actor(agent_id="agent:booking", surprise="x")


def test_floats_are_rejected_in_every_numeric_place():
    with pytest.raises(ValidationError):
        Result(status="ok", result_size=1.5)
    with pytest.raises(ValidationError):
        Arguments(safe={"seats": 1.5})
    with pytest.raises(ValidationError):
        StateDelta(table="flight.flights", row_id="1", changed=["price"], before={"price": 1.0}, after={"price": 2.0})


def test_loose_type_coercion_is_rejected():
    with pytest.raises(ValidationError):
        Result(status="ok", result_size="12")
    with pytest.raises(ValidationError):
        Correlation(request_id="r1", turn="3")


@pytest.mark.parametrize(
    "field,value",
    [
        ("request_id", "has spaces in it"),
        ("request_id", "someone@example.com"),
        ("request_id", ""),
        ("request_id", "x" * 129),
        ("run_id", "line\nbreak"),
        ("trace_id", "quote'inside"),
    ],
)
def test_free_text_and_email_shaped_values_cannot_go_in_identifier_fields(field, value):
    with pytest.raises(ValidationError):
        Correlation(**{"request_id": "ok", field: value})


def test_reason_codes_must_be_codes_not_sentences():
    Authz(decision="deny", reason_code="scope_violation")
    with pytest.raises(ValidationError):
        Authz(decision="deny", reason_code="The user asked for something not allowed")


def test_deny_listed_keys_cannot_get_into_an_event_through_clear_arguments():
    action = Action(
        server="flight",
        tool="search_flights",
        operation="search",
        arguments=Arguments(safe={"email": "x", "origin": "BLR"}),
    )
    with pytest.raises(AuditSchemaError):
        tool_call_event(action=action)


# ---------------------------------------------------------------------------
# Rules per event type
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "build,remove",
    [
        (tool_call_event, "result"),
        (tool_call_event, "action"),
        (booking_event, "state_delta"),
        (booking_event, "action"),
        (denied_event, "authz"),
    ],
)
def test_a_missing_required_section_is_rejected(build, remove):
    with pytest.raises(AuditSchemaError):
        build(**{remove: None})


def test_a_human_approval_event_needs_the_approval_section():
    with pytest.raises(AuditSchemaError):
        approval_event("granted", approval=None)


def test_the_outcome_must_match_the_kind_of_event():
    with pytest.raises(AuditSchemaError):
        denied_event(outcome="success")
    with pytest.raises(AuditSchemaError):
        approval_event("expired", outcome="success")
    with pytest.raises(AuditSchemaError):
        approval_event("denied", outcome="success")


def test_the_approval_status_must_match_the_event_type():
    wrong = Approval(approval_id="apr_" + "2" * 32, status="requested")
    with pytest.raises(AuditSchemaError):
        approval_event("granted", approval=wrong)


def test_lineage_needs_a_request_or_a_run():
    with pytest.raises(AuditSchemaError):
        tool_call_event(correlation=Correlation(thread_id="t1"))
    tool_call_event(correlation=Correlation(run_id="run-1"))


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------
def test_a_decision_must_name_the_approver_and_the_time():
    with pytest.raises(ValidationError):
        Approval(approval_id="apr_" + "2" * 32, status="denied")


def test_a_grant_must_be_bound_to_the_hash_of_the_approved_request():
    from common.audit.models import Approver

    with pytest.raises(ValidationError):
        Approval(
            approval_id="apr_" + "2" * 32,
            status="granted",
            approver=Approver(user_id=USER_ID, role="manager"),
            decided_at=1,
        )


@pytest.mark.parametrize("reason", ["call me at someone@example.com", "card 4111111111111111", "ref 123456789"])
def test_the_approver_reason_is_screened_for_addresses_and_long_numbers(reason):
    with pytest.raises(ValidationError, match="address or a long number"):
        _granted_with_reason(reason)


def test_a_clean_short_reason_is_allowed_and_flagged_as_free_text():
    event = approval_event("granted", approval=_granted_with_reason("within policy for the Q4 offsite"))
    assert event.contains_free_text is True
    assert event.to_record()["contains_free_text"] is True


def test_an_over_long_reason_is_rejected():
    with pytest.raises(ValidationError):
        Approval(approval_id="apr_" + "2" * 32, status="requested", reason="x" * 201)


def _granted_with_reason(reason: str) -> Approval:
    from common.audit.models import Approver

    return Approval(
        approval_id="apr_" + "2" * 32,
        status="granted",
        approver=Approver(user_id="usr_a0000000000040008000000000000003", role="manager"),
        decided_at=1_800_000_000,
        payload_hash=hex64(7),
        reason=reason,
    )


# ---------------------------------------------------------------------------
# Principals and delegation
# ---------------------------------------------------------------------------
def test_a_user_principal_needs_both_identifiers():
    with pytest.raises(ValidationError):
        Principal(kind="user", user_id=USER_ID)
    with pytest.raises(ValidationError):
        Principal(kind="user", tenant_id=TENANT_ID)


def test_only_a_user_principal_carries_user_identifiers():
    with pytest.raises(ValidationError):
        Principal(kind="system", user_id=USER_ID, tenant_id=TENANT_ID)
    Principal(kind="system")
    Principal(kind="eval")


def test_identifiers_must_be_the_opaque_prefixed_form():
    with pytest.raises(ValidationError):
        Principal(kind="user", user_id="someone@example.com", tenant_id=TENANT_ID)
    with pytest.raises(ValidationError):
        Principal(kind="user", user_id=TENANT_ID, tenant_id=TENANT_ID)


def test_a_delegation_must_belong_to_the_principal_user():
    tool_call_event(delegation=make_delegation())
    with pytest.raises(AuditSchemaError):
        tool_call_event(delegation=make_delegation(subject="usr_" + "9" * 32))
    with pytest.raises(AuditSchemaError):
        tool_call_event(principal=Principal(kind="system"), delegation=make_delegation())


def test_a_delegation_names_at_least_one_acting_agent():
    with pytest.raises(ValidationError):
        make_delegation(act=[])


# ---------------------------------------------------------------------------
# Clear arguments and state deltas are allow-listed
# ---------------------------------------------------------------------------
def action_with(server, tool, safe):
    return Action(server=server, tool=tool, operation="search", arguments=Arguments(safe=safe, hmac=hex64(2)))


def test_only_allow_listed_arguments_may_be_in_clear():
    tool_call_event(action=action_with("flight", "search_flights", {"origin": "BLR", "date": "2026-06-10"}))
    with pytest.raises(AuditSchemaError):
        tool_call_event(action=action_with("flight", "search_flights", {"seats": 2}))


def test_a_tool_with_no_allow_list_may_only_have_the_keyed_hash():
    tool_call_event(action=action_with("policy", "search_policy", {}))
    with pytest.raises(AuditSchemaError):
        tool_call_event(action=action_with("policy", "search_policy", {"query": "per_diem"}))


def delta(**overrides):
    fields = {
        "table": "flight.flights",
        "row_id": "1",
        "changed": ["seats_available"],
        "before": {"seats_available": 12},
        "after": {"seats_available": 11},
    }
    fields.update(overrides)
    return StateDelta(**fields)


def test_a_state_delta_must_list_exactly_the_fields_that_changed():
    booking_event(state_delta=delta())
    with pytest.raises(AuditSchemaError):
        booking_event(state_delta=delta(changed=["price"]))
    with pytest.raises(AuditSchemaError):
        booking_event(state_delta=delta(before={"seats_available": 12}, after={"seats_available": 12}))


def test_a_state_delta_is_limited_to_allow_listed_tables_and_fields():
    with pytest.raises(AuditSchemaError):
        booking_event(state_delta=delta(table="identity.tenants"))
    with pytest.raises(AuditSchemaError):
        booking_event(
            state_delta=delta(changed=["email"], before={"email": "a"}, after={"email": "b"}),
        )


# ---------------------------------------------------------------------------
# Error messages never echo values
# ---------------------------------------------------------------------------
def test_validation_errors_report_field_paths_not_the_rejected_values():
    sentinel = "SENTINEL-SECRET-4d1c"
    with pytest.raises(AuditSchemaError) as error:
        build_event(
            event_type="tool_call",
            outcome=sentinel,
            actor=actor(),
            principal=user_principal(),
            correlation=correlation(),
        )
    assert sentinel not in str(error.value)
    assert "outcome" in str(error.value)


def test_an_unknown_field_error_does_not_leak_its_value_either():
    sentinel = "SENTINEL-SECRET-77aa"
    with pytest.raises(AuditSchemaError) as error:
        build_event(
            event_type="tool_call",
            outcome="success",
            actor=actor(),
            principal=user_principal(),
            correlation=correlation(),
            surprise=sentinel,
        )
    assert sentinel not in str(error.value)


def test_resource_ids_cannot_carry_free_text():
    with pytest.raises(ValidationError):
        Resource(type="booking", id="a booking for Jane Doe")
