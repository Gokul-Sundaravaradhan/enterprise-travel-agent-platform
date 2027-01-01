"""Typed audit events.

An event is a strict, closed schema: unknown fields, floats, loose type coercion, free text and any key on the
deny list are all rejected at construction. That is the privacy control: nothing can be written to the audit trail
that the schema does not describe, so a careless call site cannot leak a secret or personal data into it.

Four sections answer the four audit questions (see docs/06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md):

- WHO: ``actor`` (the agent, its model, prompt and runtime)
- UNDER WHOSE AUTHORITY: ``principal`` (the delegating user), ``delegation`` (the token claims), ``authz`` (the
  decision), ``approval`` (the human approval evidence)
- WHAT: ``action``, ``result`` and ``state_delta`` (the before and after of what changed)
- WHEN AND LINEAGE: ``correlation`` plus the envelope (the database assigns the authoritative time)
"""

import re
import uuid
from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from common.audit.canonical import format_timestamp, uuid7
from common.audit.constants import (
    SCHEMA_VERSION,
    STREAM_ACCESS,
    STREAM_APPROVAL,
    STREAM_AUDIT,
    STREAM_AUTHORITY,
    STREAM_BOOKING,
    STREAM_CONFIG,
    STREAM_MODES,
    STREAM_ORCHESTRATION,
    STREAM_TOOLCALL,
    MODE_CHAINED,
)
from common.audit.errors import AuditSchemaError
from common.audit.redact import find_forbidden_keys

# ---------------------------------------------------------------------------
# Constrained value types. Patterns deliberately exclude spaces, quotes and "@", so free text (and an email
# address) cannot be smuggled into a field meant for an identifier.
# ---------------------------------------------------------------------------
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:/+=-]+$")]
Name = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_.-]*$")]
SafeKey = Annotated[str, StringConstraints(min_length=1, max_length=41, pattern=r"^[a-z][a-z0-9_]*$")]
ScalarStr = Annotated[str, StringConstraints(max_length=64, pattern=r"^[A-Za-z0-9_.:/+=-]*$")]
Hex64 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
UserId = Annotated[str, StringConstraints(pattern=r"^usr_[0-9a-f]{32}$")]
TenantId = Annotated[str, StringConstraints(pattern=r"^ten_[0-9a-f]{32}$")]
ApprovalId = Annotated[str, StringConstraints(pattern=r"^apr_[0-9a-f]{32}$")]
AgentId = Annotated[str, StringConstraints(pattern=r"^(agent|service|system):[a-z0-9_.-]{1,64}$")]
ReasonCode = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,63}$")]
ControlId = Annotated[str, StringConstraints(pattern=r"^C-[0-9]{2}$")]
TableName = Annotated[str, StringConstraints(pattern=r"^[a-z_]+\.[a-z_]+$")]
ResourceType = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_.]*$")]
Scalar = Union[bool, int, ScalarStr, None]

# Arguments that may be stored in clear, per tool ("<server>.<tool>"). Anything else appears only inside the keyed
# hash. A tool that is not listed here has no clear arguments at all. Reviewed like code.
SAFE_ARGUMENT_FIELDS: dict[str, frozenset] = {
    "flight.search_flights": frozenset({"origin", "destination", "date"}),
    "flight.get_flight": frozenset({"flight_id"}),
    "flight.book_flight": frozenset({"flight_id", "seats"}),
    "hotel.search_hotels": frozenset({"city", "check_in_date"}),
    "hotel.get_hotel": frozenset({"hotel_id"}),
    "hotel.book_hotel": frozenset({"offer_id", "rooms"}),
    "flight.cancel_booking": frozenset({"booking_id"}),
    "hotel.cancel_booking": frozenset({"booking_id"}),
}

# Fields that may appear in a before and after state delta, per table. Inventory counts, status and tier only;
# never personal data and never secrets.
STATE_DELTA_FIELDS: dict[str, frozenset] = {
    "flight.flights": frozenset({"seats_available", "price"}),
    "hotel.hotel_offers": frozenset({"rooms_available", "price_per_night"}),
    "flight.bookings": frozenset({"status", "flight_id", "quantity", "unit_price", "total_price"}),
    "hotel.bookings": frozenset({"status", "offer_id", "quantity", "unit_price", "total_price"}),
    "booking.approvals": frozenset({"status"}),
    "identity.users": frozenset({"role_tier", "status"}),
    "memory.preferences": frozenset({"key", "version"}),
}

# A two-entry state delta is one booking and the inventory it draws on, in that order.
BOOKING_INVENTORY_TABLES: dict[str, str] = {
    "flight.bookings": "flight.flights",
    "hotel.bookings": "hotel.hotel_offers",
}

_LONG_DIGIT_RUN = re.compile(r"[0-9]{9,}")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


# ---------------------------------------------------------------------------
# WHO
# ---------------------------------------------------------------------------
class Runtime(_Strict):
    service: Name
    revision: Optional[Identifier] = None


class ModelInfo(_Strict):
    provider: Name
    model_id: Identifier
    digest: Optional[Identifier] = None
    router_decision_id: Optional[Identifier] = None


class Actor(_Strict):
    agent_id: AgentId
    agent_role: Optional[Name] = None
    graph_node: Optional[Name] = None
    model: Optional[ModelInfo] = None
    prompt_version: Optional[Identifier] = None
    tool_manifest_hash: Optional[Identifier] = None
    runtime: Optional[Runtime] = None


# ---------------------------------------------------------------------------
# UNDER WHOSE AUTHORITY
# ---------------------------------------------------------------------------
class Principal(_Strict):
    """The party on whose behalf the action ran: a user, the system itself, or an evaluation harness."""

    kind: Literal["user", "system", "eval"]
    user_id: Optional[UserId] = None
    tenant_id: Optional[TenantId] = None
    role_tier: Optional[Name] = None
    session_id: Optional[Identifier] = None

    @model_validator(mode="after")
    def _kind_matches_identity(self) -> "Principal":
        if self.kind == "user" and (self.user_id is None or self.tenant_id is None):
            raise ValueError("a user principal needs user_id and tenant_id")
        if self.kind != "user" and (self.user_id is not None or self.tenant_id is not None):
            raise ValueError("only a user principal carries user_id and tenant_id")
        return self


class Delegation(_Strict):
    """The claims of the on-behalf-of token that authorized the call (never the token itself)."""

    jti: Identifier
    issuer: Identifier
    audience: Identifier
    subject: UserId
    act: Annotated[list[AgentId], Field(min_length=1, max_length=8)]
    scopes: Annotated[list[Name], Field(max_length=32)]
    auth_assurance: Optional[Name] = None
    issued_at: Optional[Annotated[int, Field(ge=0)]] = None
    expires_at: Optional[Annotated[int, Field(ge=0)]] = None


class Authz(_Strict):
    decision: Literal["allow", "deny", "require_approval"]
    policy_rule: Optional[Identifier] = None
    tool_class: Optional[Literal["read_only", "state_changing"]] = None
    control_id: Optional[ControlId] = None
    reason_code: Optional[ReasonCode] = None


class Approver(_Strict):
    user_id: UserId
    role: Name


class Approval(_Strict):
    """Evidence of a human approval, bound to the exact request by its hash."""

    approval_id: ApprovalId
    status: Literal["requested", "granted", "denied", "expired"]
    approver: Optional[Approver] = None
    decided_at: Optional[Annotated[int, Field(ge=0)]] = None
    expires_at: Optional[Annotated[int, Field(ge=0)]] = None
    payload_hash: Optional[Hex64] = None
    policy_rule: Optional[Identifier] = None
    reason_code: Optional[ReasonCode] = None
    # The only free text the schema allows: a short approver reason, limited and screened for the obvious.
    reason: Optional[Annotated[str, StringConstraints(min_length=1, max_length=200)]] = None

    @model_validator(mode="after")
    def _decision_is_complete(self) -> "Approval":
        if self.status in ("granted", "denied") and (self.approver is None or self.decided_at is None):
            raise ValueError("a decision needs the approver and the decision time")
        if self.status == "granted" and self.payload_hash is None:
            raise ValueError("a grant must be bound to the hash of the approved request")
        if self.reason is not None and ("@" in self.reason or _LONG_DIGIT_RUN.search(self.reason)):
            raise ValueError("the approver reason must not contain an address or a long number")
        return self


# ---------------------------------------------------------------------------
# WHAT
# ---------------------------------------------------------------------------
class Arguments(_Strict):
    safe: dict[SafeKey, Scalar] = Field(default_factory=dict)
    hmac: Optional[Hex64] = None


class Resource(_Strict):
    type: ResourceType
    id: Optional[Identifier] = None
    ids: Optional[Annotated[list[Identifier], Field(max_length=50)]] = None


class Action(_Strict):
    server: Optional[Name] = None
    tool: Optional[Name] = None
    operation: Literal["create", "update", "cancel", "delete", "read", "search", "approve", "deny", "execute"]
    arguments: Optional[Arguments] = None
    resource: Optional[Resource] = None


class Result(_Strict):
    status: Literal["ok", "error", "denied"]
    error_code: Optional[ReasonCode] = None
    result_size: Optional[Annotated[int, Field(ge=0)]] = None
    result_hash: Optional[Hex64] = None


class StateDelta(_Strict):
    table: TableName
    row_id: Identifier
    # Empty only for booking.replayed, which records unchanged state (enforced on the event).
    changed: Annotated[list[SafeKey], Field(max_length=16)]
    before: dict[SafeKey, Scalar]
    after: dict[SafeKey, Scalar]
    before_hash: Optional[Hex64] = None
    after_hash: Optional[Hex64] = None


# ---------------------------------------------------------------------------
# WHEN AND LINEAGE
# ---------------------------------------------------------------------------
class PromptRef(_Strict):
    message_id: Identifier
    content_hash: Hex64


class Correlation(_Strict):
    request_id: Optional[Identifier] = None
    trace_id: Optional[Identifier] = None
    span_id: Optional[Identifier] = None
    run_id: Optional[Identifier] = None
    thread_id: Optional[Identifier] = None
    turn: Optional[Annotated[int, Field(ge=0)]] = None
    step_id: Optional[Identifier] = None
    plan_hash: Optional[Identifier] = None
    tool_call_id: Optional[Identifier] = None
    user_prompt_ref: Optional[PromptRef] = None
    downstream_request_id: Optional[Identifier] = None
    db_txid: Optional[Annotated[int, Field(ge=0)]] = None
    idempotency_key_hash: Optional[Hex64] = None
    parent_event_id: Optional[Identifier] = None


# ---------------------------------------------------------------------------
# The event
# ---------------------------------------------------------------------------
class EventType(StrEnum):
    AGENT_RUN_STARTED = "agent.run.started"
    AGENT_RUN_ENDED = "agent.run.ended"
    AGENT_PLAN_VALIDATED = "agent.plan.validated"
    AGENT_PLAN_REJECTED = "agent.plan.rejected"
    TOOL_CALL = "tool_call"
    TOOL_CALL_REQUESTED = "tool_call.requested"
    AUTHZ_DENIED = "authz.denied"
    GUARDRAIL_BLOCKED = "guardrail.blocked"
    HITL_REQUESTED = "hitl.requested"
    HITL_GRANTED = "hitl.granted"
    HITL_DENIED = "hitl.denied"
    HITL_EXPIRED = "hitl.expired"
    BOOKING_CREATED = "booking.created"
    BOOKING_MODIFIED = "booking.modified"
    BOOKING_CANCELLED = "booking.cancelled"
    BOOKING_REPLAYED = "booking.replayed"
    MEMORY_WRITTEN = "memory.written"
    MEMORY_DELETED = "memory.deleted"
    CONFIG_KILL_SWITCH_CHANGED = "config.kill_switch.changed"
    CONFIG_TOOL_POLICY_CHANGED = "config.tool_policy.changed"
    AUDIT_CHECKPOINT_SIGNED = "audit.checkpoint.signed"
    AUDIT_VERIFIED = "audit.verified"
    AUDIT_EXPORTED = "audit.exported"
    AUDIT_ACCESS = "audit.access"


# Which stream each event type is written to. Chained streams carry state-changing and authority events.
EVENT_STREAMS: dict[EventType, str] = {
    EventType.AGENT_RUN_STARTED: STREAM_ORCHESTRATION,
    EventType.AGENT_RUN_ENDED: STREAM_ORCHESTRATION,
    EventType.AGENT_PLAN_VALIDATED: STREAM_ORCHESTRATION,
    EventType.AGENT_PLAN_REJECTED: STREAM_ORCHESTRATION,
    EventType.TOOL_CALL: STREAM_TOOLCALL,
    EventType.TOOL_CALL_REQUESTED: STREAM_AUTHORITY,
    EventType.AUTHZ_DENIED: STREAM_AUTHORITY,
    EventType.GUARDRAIL_BLOCKED: STREAM_AUTHORITY,
    EventType.HITL_REQUESTED: STREAM_APPROVAL,
    EventType.HITL_GRANTED: STREAM_APPROVAL,
    EventType.HITL_DENIED: STREAM_APPROVAL,
    EventType.HITL_EXPIRED: STREAM_APPROVAL,
    EventType.BOOKING_CREATED: STREAM_BOOKING,
    EventType.BOOKING_MODIFIED: STREAM_BOOKING,
    EventType.BOOKING_CANCELLED: STREAM_BOOKING,
    EventType.BOOKING_REPLAYED: STREAM_BOOKING,
    EventType.MEMORY_WRITTEN: STREAM_AUTHORITY,
    EventType.MEMORY_DELETED: STREAM_AUTHORITY,
    EventType.CONFIG_KILL_SWITCH_CHANGED: STREAM_CONFIG,
    EventType.CONFIG_TOOL_POLICY_CHANGED: STREAM_CONFIG,
    EventType.AUDIT_CHECKPOINT_SIGNED: STREAM_AUDIT,
    EventType.AUDIT_VERIFIED: STREAM_AUDIT,
    EventType.AUDIT_EXPORTED: STREAM_AUDIT,
    EventType.AUDIT_ACCESS: STREAM_ACCESS,
}

# Sections an event type must carry, beyond the always-required actor, principal and correlation.
REQUIRED_SECTIONS: dict[EventType, tuple] = {
    EventType.TOOL_CALL: ("action", "result"),
    EventType.TOOL_CALL_REQUESTED: ("action", "authz"),
    EventType.AUTHZ_DENIED: ("authz",),
    EventType.GUARDRAIL_BLOCKED: ("authz",),
    EventType.HITL_REQUESTED: ("approval",),
    EventType.HITL_GRANTED: ("approval",),
    EventType.HITL_DENIED: ("approval",),
    EventType.HITL_EXPIRED: ("approval",),
    EventType.BOOKING_CREATED: ("action", "state_delta"),
    EventType.BOOKING_MODIFIED: ("action", "state_delta"),
    EventType.BOOKING_CANCELLED: ("action", "state_delta"),
    EventType.BOOKING_REPLAYED: ("action", "state_delta"),
    EventType.MEMORY_WRITTEN: ("action",),
    EventType.MEMORY_DELETED: ("action",),
    EventType.CONFIG_KILL_SWITCH_CHANGED: ("action",),
    EventType.CONFIG_TOOL_POLICY_CHANGED: ("action",),
}

_HITL_STATUS = {
    EventType.HITL_REQUESTED: "requested",
    EventType.HITL_GRANTED: "granted",
    EventType.HITL_DENIED: "denied",
    EventType.HITL_EXPIRED: "expired",
}

_DENIED_OUTCOME = {EventType.AUTHZ_DENIED, EventType.GUARDRAIL_BLOCKED, EventType.HITL_DENIED}

SECTION_NAMES = (
    "actor",
    "principal",
    "delegation",
    "authz",
    "approval",
    "action",
    "result",
    "state_delta",
    "correlation",
)


class AuditEvent(_Strict):
    """One audit event. The database assigns the authoritative time (``occurred_at``) when it is inserted."""

    event_id: uuid.UUID = Field(default_factory=uuid7)
    # Accepts the enum member or its string value (the one field where strict mode is relaxed, for convenience).
    event_type: Annotated[EventType, Field(strict=False)]
    outcome: Literal["success", "denied", "failed", "pending"]
    observed_at: AwareDatetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    actor: Actor
    principal: Principal
    delegation: Optional[Delegation] = None
    authz: Optional[Authz] = None
    approval: Optional[Approval] = None
    action: Optional[Action] = None
    result: Optional[Result] = None
    # One object (the original shape) or a [booking, inventory] pair.
    state_delta: Optional[Union[StateDelta, Annotated[list[StateDelta], Field(min_length=2, max_length=2)]]] = None
    correlation: Correlation

    # -- derived properties -------------------------------------------------
    @property
    def stream(self) -> str:
        return EVENT_STREAMS[self.event_type]

    @property
    def is_chained(self) -> bool:
        return STREAM_MODES[self.stream] == MODE_CHAINED

    @property
    def contains_free_text(self) -> bool:
        return self.approval is not None and self.approval.reason is not None

    # -- cross-field rules --------------------------------------------------
    @model_validator(mode="after")
    def _required_sections_are_present(self) -> "AuditEvent":
        for section in REQUIRED_SECTIONS.get(self.event_type, ()):
            if getattr(self, section) is None:
                raise ValueError(f"{self.event_type.value} requires the {section} section")
        return self

    @model_validator(mode="after")
    def _outcome_matches_the_event(self) -> "AuditEvent":
        if self.event_type in _DENIED_OUTCOME and self.outcome != "denied":
            raise ValueError(f"{self.event_type.value} must have outcome denied")
        if self.event_type == EventType.HITL_EXPIRED and self.outcome != "failed":
            raise ValueError("hitl.expired must have outcome failed")
        return self

    @model_validator(mode="after")
    def _approval_status_matches_the_event(self) -> "AuditEvent":
        expected = _HITL_STATUS.get(self.event_type)
        if expected is not None and self.approval is not None and self.approval.status != expected:
            raise ValueError(f"{self.event_type.value} requires approval status {expected}")
        return self

    @model_validator(mode="after")
    def _lineage_is_present(self) -> "AuditEvent":
        if self.correlation.request_id is None and self.correlation.run_id is None:
            raise ValueError("correlation needs a request_id or a run_id")
        return self

    @model_validator(mode="after")
    def _delegation_belongs_to_the_principal(self) -> "AuditEvent":
        if self.delegation is not None:
            if self.principal.kind != "user" or self.delegation.subject != self.principal.user_id:
                raise ValueError("the delegation subject must be the principal user")
        return self

    @model_validator(mode="after")
    def _only_allow_listed_arguments_are_in_clear(self) -> "AuditEvent":
        arguments = self.action.arguments if self.action is not None else None
        if arguments is None or not arguments.safe:
            return self
        key = f"{self.action.server}.{self.action.tool}"
        allowed = SAFE_ARGUMENT_FIELDS.get(key, frozenset())
        unexpected = sorted(set(arguments.safe) - allowed)
        if unexpected:
            raise ValueError(f"arguments {unexpected} are not on the clear-text allow-list for {key}")
        return self

    @model_validator(mode="after")
    def _state_delta_is_allow_listed_and_consistent(self) -> "AuditEvent":
        if self.state_delta is None:
            return self
        if isinstance(self.state_delta, list):
            booking, inventory = self.state_delta
            if BOOKING_INVENTORY_TABLES.get(booking.table) != inventory.table:
                raise ValueError("a two-entry state delta is a booking table followed by its inventory table")
            deltas = self.state_delta
        else:
            deltas = [self.state_delta]
        for delta in deltas:
            allowed = STATE_DELTA_FIELDS.get(delta.table)
            if allowed is None:
                raise ValueError(f"state deltas are not allowed for table {delta.table}")
            fields = set(delta.before) | set(delta.after)
            if not fields <= allowed:
                raise ValueError(f"fields {sorted(fields - allowed)} are not allowed for {delta.table}")
            actually_changed = sorted(name for name in fields if delta.before.get(name) != delta.after.get(name))
            if sorted(delta.changed) != actually_changed:
                raise ValueError("changed must list exactly the fields whose before and after values differ")
        return self

    @model_validator(mode="after")
    def _only_a_replay_records_unchanged_state(self) -> "AuditEvent":
        if self.state_delta is None:
            return self
        deltas = self.state_delta if isinstance(self.state_delta, list) else [self.state_delta]
        if self.event_type != EventType.BOOKING_REPLAYED:
            if any(not delta.changed for delta in deltas):
                raise ValueError("changed must not be empty")
            return self
        if not isinstance(self.state_delta, list) or any(delta.changed for delta in deltas):
            raise ValueError("a replay records an unchanged booking and inventory pair")
        if self.correlation.parent_event_id is None:
            raise ValueError("a replay needs the parent_event_id of the original event")
        return self

    @model_validator(mode="after")
    def _nothing_forbidden_anywhere(self) -> "AuditEvent":
        forbidden = find_forbidden_keys(self.to_record())
        if forbidden:
            raise ValueError(f"forbidden keys present: {forbidden}")
        return self

    # -- serialization ------------------------------------------------------
    def to_record(self) -> dict:
        """The event as the plain JSON-compatible dict that is hashed and stored (no sequence number or hashes)."""
        record: dict[str, Any] = {
            "event_id": str(self.event_id),
            "schema_version": SCHEMA_VERSION,
            "event_type": self.event_type.value,
            "outcome": self.outcome,
            "stream": self.stream,
            "observed_at": format_timestamp(self.observed_at),
            "contains_free_text": self.contains_free_text,
        }
        for name in SECTION_NAMES:
            section = getattr(self, name)
            if isinstance(section, list):
                record[name] = [item.model_dump(mode="json", exclude_none=True) for item in section]
            elif section is not None:
                record[name] = section.model_dump(mode="json", exclude_none=True)
        return record


def schema_error_summary(error: ValidationError) -> str:
    """Field paths and error types only. Pydantic's own text echoes the rejected VALUES, which could be secrets."""
    parts = []
    for item in error.errors(include_input=False, include_url=False, include_context=False):
        location = ".".join(str(part) for part in item["loc"]) or "event"
        parts.append(f"{location}: {item['type']}")
    return "; ".join(parts)


def build_event(**fields: Any) -> AuditEvent:
    """Construct an :class:`AuditEvent`, raising :class:`AuditSchemaError` with a message that holds no values."""
    try:
        return AuditEvent(**fields)
    except ValidationError as error:
        raise AuditSchemaError(f"invalid audit event: {schema_error_summary(error)}") from None
