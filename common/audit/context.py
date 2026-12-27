"""Request-scoped audit context, so call sites never assemble audit fields by hand.

The context lives in a :class:`contextvars.ContextVar`: every asyncio task gets its own copy at creation, so
concurrent requests cannot see each other's principal or lineage. Bind it with :func:`bind_context`, which always
restores the previous value. Threads started by hand do not inherit it (``asyncio.to_thread`` does).
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Optional

from pydantic import ValidationError

from common.audit.errors import AuditSchemaError
from common.audit.models import (
    Actor,
    AuditEvent,
    Correlation,
    Delegation,
    Principal,
    build_event,
    schema_error_summary,
)


@dataclass(frozen=True)
class AuditContext:
    """WHO, UNDER WHOSE AUTHORITY and LINEAGE for the work in progress. The session ID is on the principal."""

    actor: Actor
    principal: Principal
    correlation: Correlation
    delegation: Optional[Delegation] = None

    def with_correlation(self, **changes: Any) -> "AuditContext":
        """A copy with some correlation fields replaced. The result is validated like a new one."""
        fields = {name: getattr(self.correlation, name) for name in Correlation.model_fields}
        fields.update(changes)
        try:
            correlation = Correlation(**fields)
        except ValidationError as error:
            raise AuditSchemaError(f"invalid correlation: {schema_error_summary(error)}") from None
        return replace(self, correlation=correlation)


_CURRENT: ContextVar[Optional[AuditContext]] = ContextVar("audit_context", default=None)


def current_context() -> Optional[AuditContext]:
    return _CURRENT.get()


def require_context() -> AuditContext:
    context = _CURRENT.get()
    if context is None:
        raise AuditSchemaError("no audit context is bound")
    return context


@contextmanager
def bind_context(context: AuditContext) -> Iterator[AuditContext]:
    """Make ``context`` current for the duration of the block."""
    token = _CURRENT.set(context)
    try:
        yield context
    finally:
        _CURRENT.reset(token)


@contextmanager
def correlation_scope(**changes: Any) -> Iterator[AuditContext]:
    """Narrow the lineage for a block, for example ``correlation_scope(step_id="s2", tool_call_id="tc-9")``."""
    with bind_context(require_context().with_correlation(**changes)) as context:
        yield context


@contextmanager
def child_of(parent_event_id: uuid.UUID) -> Iterator[AuditContext]:
    """Events built inside the block record ``parent_event_id`` as their parent."""
    with correlation_scope(parent_event_id=str(parent_event_id)) as context:
        yield context


def event_from_context(event_type: str, outcome: str, **sections: Any) -> AuditEvent:
    """Build an event from the current context plus the sections that describe what happened.

    ``sections`` may override a context value (for example ``actor`` for a particular graph node).
    """
    context = require_context()
    fields: dict[str, Any] = {
        "event_type": event_type,
        "outcome": outcome,
        "actor": context.actor,
        "principal": context.principal,
        "delegation": context.delegation,
        "correlation": context.correlation,
    }
    fields.update(sections)
    return build_event(**fields)
