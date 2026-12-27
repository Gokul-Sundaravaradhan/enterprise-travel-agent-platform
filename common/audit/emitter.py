"""The write path: ``record`` an audit event.

Chained streams (state changes and authority) are written in the caller's transaction, so the event and the action
commit or roll back together. Any failure raises :class:`AuditWriteError` and the action must not proceed.

Batch streams are written in a separate short transaction. Tool-call and orchestration events degrade to the disk
spool when that write fails. Access events, and calls about state-changing tools, fail closed instead.
"""

import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncEngine

from common.audit import chain
from common.audit.constants import STREAM_ORCHESTRATION, STREAM_TOOLCALL
from common.audit.errors import AuditWriteError
from common.audit.models import AuditEvent
from common.audit.spool import DrainResult, Spool

logger = logging.getLogger(__name__)

DEGRADABLE_STREAMS = frozenset({STREAM_TOOLCALL, STREAM_ORCHESTRATION})
DEFAULT_WRITE_TIMEOUT_SECONDS = 2.0


class WriteStatus(StrEnum):
    PENDING_COMMIT = "pending_commit"  # in the caller's transaction, durable only when it commits
    WRITTEN = "written"
    SPOOLED = "spooled"
    LOST = "lost"


@dataclass(frozen=True)
class WriteReceipt:
    event_id: uuid.UUID
    stream: str
    status: WriteStatus
    record_hash: str
    seq: Optional[int] = None  # chained streams only; writers cannot read a batch sequence number back


def _must_fail_closed(event: AuditEvent) -> bool:
    if event.stream not in DEGRADABLE_STREAMS:
        return True
    return event.authz is not None and event.authz.tool_class == "state_changing"


class AuditEmitter:
    def __init__(
        self,
        engine: AsyncEngine,
        *,
        spool: Optional[Spool] = None,
        write_timeout_seconds: float = DEFAULT_WRITE_TIMEOUT_SECONDS,
    ) -> None:
        self._engine = engine
        self.spool = spool if spool is not None else Spool()
        self._write_timeout = write_timeout_seconds

    async def record(
        self,
        event: AuditEvent,
        *,
        tx: Optional[chain.Executor] = None,
        fail_closed: Optional[bool] = None,
    ) -> WriteReceipt:
        """Write one event.

        ``tx`` (an ``AsyncSession`` or ``AsyncConnection`` with an open transaction) is required for chained streams
        and not accepted for batch streams, whose failure must not abort the caller's transaction.
        ``fail_closed`` overrides the default for batch events. Chained events always fail closed.
        """
        if event.is_chained:
            if tx is None:
                raise AuditWriteError("a chained audit event needs the caller's transaction (tx)")
            if fail_closed is False:
                raise AuditWriteError("chained audit events cannot degrade")
            return await self._record_chained(event, tx)
        if tx is not None:
            raise AuditWriteError("batch audit events are written separately and do not take tx")
        return await self._record_batch(event, _must_fail_closed(event) if fail_closed is None else fail_closed)

    async def record_many(self, events: Sequence[AuditEvent], *, tx: chain.Executor) -> list[WriteReceipt]:
        """Write several chained events in one transaction. Receipts are in the order given.

        Stream heads are locked in name order, so two callers writing the same streams cannot deadlock. Use this
        rather than separate ``record`` calls when one transaction touches more than one stream.
        """
        if any(not event.is_chained for event in events):
            raise AuditWriteError("record_many takes chained events only")
        receipts: dict[int, WriteReceipt] = {}
        for index, event in sorted(enumerate(events), key=lambda item: item[1].stream):
            receipts[index] = await self._record_chained(event, tx)
        return [receipts[index] for index in range(len(events))]

    async def drain_spool(self, *, limit: int = 500) -> DrainResult:
        """Replay spooled events. Services call this at start-up and periodically."""
        return await self.spool.drain(self._insert_separately, limit=limit)

    async def _record_chained(self, event: AuditEvent, tx: chain.Executor) -> WriteReceipt:
        try:
            row = await chain.append(tx, event)
        except AuditWriteError:
            raise
        except Exception as error:
            # "from None": database error text includes the parameters, which must not reach logs.
            logger.error("chained audit write failed (%s, %s)", event.stream, type(error).__name__)
            raise AuditWriteError(f"audit write failed ({type(error).__name__})") from None
        return WriteReceipt(event.event_id, event.stream, WriteStatus.PENDING_COMMIT, row["record_hash"], row["seq"])

    async def _insert_in_own_transaction(self, row: dict[str, Any]) -> None:
        async with self._engine.begin() as connection:
            await chain.insert_row(connection, row)

    async def _insert_separately(self, row: dict[str, Any]) -> None:
        await asyncio.wait_for(self._insert_in_own_transaction(row), self._write_timeout)

    async def _record_batch(self, event: AuditEvent, fail_closed: bool) -> WriteReceipt:
        row = chain.build_row(event)
        status = WriteStatus.WRITTEN
        try:
            await self._insert_separately(row)
        except asyncio.CancelledError:
            if not fail_closed:
                self.spool.put(row)
            raise
        except Exception as error:
            logger.error("batch audit write failed (%s, %s)", event.stream, type(error).__name__)
            if fail_closed:
                raise AuditWriteError(f"audit write failed ({type(error).__name__})") from None
            status = WriteStatus.SPOOLED if self.spool.put(row) else WriteStatus.LOST
        return WriteReceipt(event.event_id, event.stream, status, row["record_hash"])
