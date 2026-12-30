"""Shared builders for the audit trail tests: valid events, and SQL for inserting raw rows."""

import json
import uuid
from typing import Any, Optional

from common.audit.constants import GENESIS_HASH
from common.audit.models import (
    Action,
    Actor,
    Approval,
    Approver,
    Arguments,
    AuditEvent,
    Authz,
    Correlation,
    Principal,
    Resource,
    Result,
    StateDelta,
    build_event,
)

USER_ID = "usr_a0000000000040008000000000000002"
TENANT_ID = "ten_a00000000000400080000000000000a0"
APPROVER_ID = "usr_a0000000000040008000000000000003"
APPROVAL_ID = "apr_" + "1" * 32


def hex64(number: int) -> str:
    """A well-formed 64-digit hash that is easy to tell apart in assertions."""
    return f"{number:064x}"


# ---------------------------------------------------------------------------
# Typed events (what application code builds)
# ---------------------------------------------------------------------------
def actor(**overrides: Any) -> Actor:
    return Actor(agent_id="agent:booking", **overrides)


def user_principal() -> Principal:
    return Principal(kind="user", user_id=USER_ID, tenant_id=TENANT_ID, role_tier="employee")


def correlation(**overrides: Any) -> Correlation:
    return Correlation(**{"request_id": "req-test-1", **overrides})


def tool_call_event(**overrides: Any) -> AuditEvent:
    """A valid read-only tool call event (a batch stream event). Keyword overrides replace whole sections."""
    fields: dict[str, Any] = {
        "event_type": "tool_call",
        "outcome": "success",
        "actor": actor(),
        "principal": user_principal(),
        "action": Action(
            server="flight",
            tool="search_flights",
            operation="search",
            arguments=Arguments(safe={"origin": "BLR", "destination": "DEL"}, hmac=hex64(1)),
        ),
        "result": Result(status="ok", result_size=12),
        "correlation": correlation(),
    }
    fields.update(overrides)
    return build_event(**fields)


def booking_event(**overrides: Any) -> AuditEvent:
    """A valid booking event (a chained stream event) with a before and after inventory delta."""
    fields: dict[str, Any] = {
        "event_type": "booking.created",
        "outcome": "success",
        "actor": actor(),
        "principal": user_principal(),
        "action": Action(
            server="flight",
            tool="book_flight",
            operation="create",
            resource=Resource(type="booking", id="bk_1"),
        ),
        "state_delta": StateDelta(
            table="flight.flights",
            row_id="1",
            changed=["seats_available"],
            before={"seats_available": 12},
            after={"seats_available": 11},
        ),
        "correlation": correlation(),
    }
    fields.update(overrides)
    return build_event(**fields)


def approval_event(status: str = "granted", **overrides: Any) -> AuditEvent:
    """A valid human-approval event for the given status."""
    event_types = {
        "requested": "hitl.requested",
        "granted": "hitl.granted",
        "denied": "hitl.denied",
        "expired": "hitl.expired",
    }
    outcomes = {"requested": "pending", "granted": "success", "denied": "denied", "expired": "failed"}
    approval_fields: dict[str, Any] = {"approval_id": APPROVAL_ID, "status": status}
    if status in ("granted", "denied"):
        approval_fields.update(
            approver=Approver(user_id=APPROVER_ID, role="manager"),
            decided_at=1_800_000_000,
            payload_hash=hex64(7),
        )
    fields: dict[str, Any] = {
        "event_type": event_types[status],
        "outcome": outcomes[status],
        "actor": actor(),
        "principal": user_principal(),
        "approval": Approval(**approval_fields),
        "correlation": correlation(),
    }
    fields.update(overrides)
    return build_event(**fields)


def denied_event(**overrides: Any) -> AuditEvent:
    fields: dict[str, Any] = {
        "event_type": "authz.denied",
        "outcome": "denied",
        "actor": actor(),
        "principal": user_principal(),
        "authz": Authz(decision="deny", control_id="C-09", reason_code="scope_violation"),
        "correlation": correlation(),
    }
    fields.update(overrides)
    return build_event(**fields)


# ---------------------------------------------------------------------------
# Raw rows (what the database tests insert directly, as the runtime role would)
# ---------------------------------------------------------------------------
INSERT_EVENT = """
INSERT INTO audit.events
  (id, stream, seq, prev_hash, record_hash, event_type, outcome, schema_version, observed_at, actor, principal,
   correlation)
VALUES
  (CAST(:id AS uuid), :stream, :seq, :prev_hash, :record_hash, :event_type, :outcome, 1, now(),
   CAST(:actor AS jsonb), CAST(:principal AS jsonb), CAST(:correlation AS jsonb))
"""


def insert_event(
    *,
    stream: str = "booking",
    seq: Optional[int] = 1,
    prev_hash: Optional[str] = GENESIS_HASH,
    record_hash: Optional[str] = None,
    event_type: str = "booking.created",
    outcome: str = "success",
) -> tuple[str, dict[str, Any]]:
    """A (sql, params) pair that inserts one minimal, valid row. Defaults are the first link of the booking stream."""
    return (
        INSERT_EVENT,
        {
            "id": str(uuid.uuid4()),
            "stream": stream,
            "seq": seq,
            "prev_hash": prev_hash,
            "record_hash": record_hash or hex64(seq or 1),
            "event_type": event_type,
            "outcome": outcome,
            "actor": json.dumps({"agent_id": "agent:booking"}),
            "principal": json.dumps({"kind": "system"}),
            "correlation": json.dumps({"request_id": "req-test-1"}),
        },
    )
