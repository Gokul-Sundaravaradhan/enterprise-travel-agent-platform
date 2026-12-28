"""A synthetic booking journey for measuring the audit trail: bytes per event and overhead per transaction.

It writes REAL, permanent events, so it only runs when ``AUDIT_ALLOW_REFERENCE_ACTION=true`` (never set that in
production). The "business" table is a temporary table. ``fail_audit`` shows that a rejected audit insert stops the
business change.
"""

import os
import statistics
import time
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from common.audit.canonical import canonical_bytes
from common.audit.emitter import AuditEmitter
from common.audit.errors import AuditConfigError, AuditWriteError
from common.audit.models import (
    Action,
    Actor,
    Approval,
    Approver,
    Arguments,
    AuditEvent,
    Correlation,
    Principal,
    PromptRef,
    Resource,
    Result,
    StateDelta,
    build_event,
)
from common.audit.redact import hash_arguments, hash_text, keyed_hash

ALLOW_ENV = "AUDIT_ALLOW_REFERENCE_ACTION"

_CREATE = text("CREATE TEMPORARY TABLE IF NOT EXISTS audit_reference (id text PRIMARY KEY)")
_INSERT = text("INSERT INTO audit_reference (id) VALUES (:id)")
_APPROVER = Approver(user_id="usr_" + "0" * 32, role="reference")


def _journey(correlation: Correlation, approval_reason: str | None = None) -> dict[str, AuditEvent]:
    """The events of one synthetic booking, keyed by step."""
    approval_id = "apr_" + uuid.uuid4().hex
    arguments = {"origin": "BLR", "destination": "DEL", "date": "2026-06-10"}
    request_hash = keyed_hash(arguments, purpose="approval")

    def event(event_type: str, outcome: str = "success", **sections: Any) -> AuditEvent:
        return build_event(
            event_type=event_type,
            outcome=outcome,
            actor=Actor(agent_id="service:reference_action"),
            principal=Principal(kind="system"),
            correlation=correlation,
            **sections,
        )

    def approval(status: str, **extra: Any) -> Approval:
        return Approval(approval_id=approval_id, status=status, payload_hash=request_hash, **extra)

    search = Action(
        server="flight",
        tool="search_flights",
        operation="search",
        arguments=Arguments(**hash_arguments(arguments, arguments)),
    )
    return {
        "started": event("agent.run.started"),
        "search": event("tool_call", action=search, result=Result(status="ok", result_size=3)),
        "requested": event("hitl.requested", "pending", approval=approval("requested")),
        "granted": event(
            "hitl.granted",
            approval=approval("granted", approver=_APPROVER, decided_at=int(time.time()), reason=approval_reason),
        ),
        "booked": event(
            "booking.created",
            action=Action(
                server="flight",
                tool="book_flight",
                operation="create",
                resource=Resource(type="booking", id=correlation.run_id),
            ),
            state_delta=StateDelta(
                table="flight.flights",
                row_id="reference",
                changed=["seats_available"],
                before={"seats_available": 2},
                after={"seats_available": 1},
            ),
        ),
        "ended": event("agent.run.ended"),
    }


def _correlation() -> Correlation:
    run_id = str(uuid.uuid4())
    prompt = PromptRef(message_id=run_id, content_hash=hash_text(run_id, purpose="user_prompt"))
    return Correlation(run_id=run_id, user_prompt_ref=prompt)


async def run_reference_action(engine: AsyncEngine, *, journeys: int = 20, fail_audit: bool = False) -> dict[str, Any]:
    """Run ``journeys`` synthetic bookings as the runtime role and report sizes and median transaction times."""
    if os.getenv(ALLOW_ENV, "").strip().lower() != "true":
        raise AuditConfigError(f"the reference action writes permanent events; set {ALLOW_ENV}=true to allow it")
    emitter = AuditEmitter(engine)
    async with engine.connect() as connection:
        await connection.execute(_CREATE)
        await connection.commit()

        if fail_audit:
            row_id = str(uuid.uuid4())
            # jsonb cannot hold a NUL character, so the database rejects this approval event.
            events = _journey(_correlation(), approval_reason="forced\x00failure")
            try:
                async with connection.begin():
                    await connection.execute(_INSERT, {"id": row_id})
                    await emitter.record(events["granted"], tx=connection)
            except AuditWriteError:
                pass
            count = await connection.execute(
                text("SELECT count(*) FROM audit_reference WHERE id = :id"), {"id": row_id}
            )
            return {"business_change_committed": count.scalar_one() != 0}

        sizes: dict[str, int] = {}
        plain: list[float] = []
        audited: list[float] = []
        for _ in range(max(1, journeys)):
            events = _journey(_correlation())
            for step, item in events.items():
                sizes[step] = len(canonical_bytes(item.to_record()))

            started = time.perf_counter()
            async with connection.begin():
                await connection.execute(_INSERT, {"id": str(uuid.uuid4())})
            plain.append(time.perf_counter() - started)

            for step in ("started", "search"):
                await emitter.record(events[step])
            async with connection.begin():
                await emitter.record_many([events["requested"], events["granted"]], tx=connection)

            started = time.perf_counter()
            async with connection.begin():
                await connection.execute(_INSERT, {"id": str(uuid.uuid4())})
                await emitter.record(events["booked"], tx=connection)
            audited.append(time.perf_counter() - started)
            await emitter.record(events["ended"])

    baseline, with_audit = statistics.median(plain) * 1000, statistics.median(audited) * 1000
    return {
        "journeys": len(audited),
        "record_bytes_by_step": sizes,
        "record_bytes_per_journey": sum(sizes.values()),
        "median_ms_without_audit": round(baseline, 2),
        "median_ms_with_audit": round(with_audit, 2),
        "median_overhead_ms": round(with_audit - baseline, 2),
    }


if __name__ == "__main__":
    from common.audit.cli import run_module

    run_module("reference_action")
