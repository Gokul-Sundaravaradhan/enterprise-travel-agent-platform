"""Forensic read queries. Every read is itself recorded as ``audit.access``, before any row is returned.

Reads run as ``audit_reader`` through ``audit.v_events``. The access event is written by the normal emitter (the
reader cannot insert) and fails closed: if it cannot be recorded, nothing is read. Only the hot window is searched;
archived months are not. The access event holds a keyed hash of the filters, so ``AUDIT_HMAC_PEPPER`` is needed.
"""

import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from common.audit.constants import ROLE_READER
from common.audit.emitter import AuditEmitter
from common.audit.models import Action, Actor, Arguments, Correlation, Principal, Resource, build_event
from common.audit.redact import keyed_hash

DEFAULT_LIMIT = 500
MAX_LIMIT = 10_000

_CORRELATION_FIELDS = ("request_id", "trace_id", "run_id", "thread_id")


@dataclass(frozen=True)
class Filters:
    request_id: Optional[str] = None
    trace_id: Optional[str] = None
    run_id: Optional[str] = None
    thread_id: Optional[str] = None
    agent_id: Optional[str] = None
    user_id: Optional[str] = None
    message_hash: Optional[str] = None
    since: Optional[datetime] = None
    until: Optional[datetime] = None

    def described(self) -> dict[str, str]:
        return {
            name: value.isoformat() if isinstance(value, datetime) else value
            for name, value in asdict(self).items()
            if value is not None
        }


def _where(filters: Filters) -> tuple[list[str], dict[str, Any]]:
    expressions = {name: f"correlation ->> '{name}' = :{name}" for name in _CORRELATION_FIELDS}
    expressions.update(
        agent_id="actor ->> 'agent_id' = :agent_id",
        user_id="principal ->> 'user_id' = :user_id",
        message_hash="correlation -> 'user_prompt_ref' ->> 'content_hash' = :message_hash",
        since="occurred_at >= :since",
        until="occurred_at < :until",
    )
    clauses, params = [], {}
    for name, expression in expressions.items():
        value = getattr(filters, name)
        if value is not None:
            clauses.append(expression)
            params[name] = value
    return clauses, params


class AuditQueries:
    def __init__(
        self,
        reader_engine: AsyncEngine,
        emitter: AuditEmitter,
        *,
        principal: Optional[Principal] = None,
        agent_id: str = "service:audit_query",
    ) -> None:
        self._reader = reader_engine
        self._emitter = emitter
        self._principal = principal or Principal(kind="system")
        self._agent_id = agent_id

    async def _record_access(self, described: dict[str, str]) -> None:
        event = build_event(
            event_type="audit.access",
            outcome="success",
            actor=Actor(agent_id=self._agent_id),
            principal=self._principal,
            action=Action(
                operation="search",
                arguments=Arguments(hmac=keyed_hash(described, purpose="audit.query")),
                resource=Resource(type="audit.events"),
            ),
            correlation=Correlation(request_id=str(uuid.uuid4())),
        )
        await self._emitter.record(event, fail_closed=True)

    async def _select(self, clauses: list[str], params: dict[str, Any], limit: int) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM audit.v_events WHERE "
            + " AND ".join(clauses)
            + " ORDER BY occurred_at, stream, seq LIMIT :limit"
        )
        async with self._reader.begin() as connection:
            await connection.execute(text(f"SET LOCAL ROLE {ROLE_READER}"))
            result = await connection.execute(text(sql), {**params, "limit": max(1, min(limit, MAX_LIMIT))})
            return [dict(row) for row in result.mappings()]

    async def search(self, filters: Filters, *, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
        """Events matching all the filters, oldest first. At least one filter is required."""
        clauses, params = _where(filters)
        if not clauses:
            raise ValueError("give at least one filter")
        await self._record_access(filters.described())
        return await self._select(clauses, params, limit)

    async def lineage(self, message_hash: str, *, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
        """Everything in the runs and requests that started from one user message."""
        await self._record_access({"lineage": message_hash})
        seed = "SELECT correlation ->> '{0}' FROM audit.v_events WHERE " + (
            "correlation -> 'user_prompt_ref' ->> 'content_hash' = :message_hash AND correlation ->> '{0}' IS NOT NULL"
        )
        clause = (
            "(correlation -> 'user_prompt_ref' ->> 'content_hash' = :message_hash "
            f"OR correlation ->> 'run_id' IN ({seed.format('run_id')}) "
            f"OR correlation ->> 'request_id' IN ({seed.format('request_id')}))"
        )
        return await self._select([clause], {"message_hash": message_hash}, limit)


if __name__ == "__main__":
    from common.audit.cli import run_module

    run_module("queries")
