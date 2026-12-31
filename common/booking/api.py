"""The booking routes, built once and mounted by both services.

``BOOKINGS_ENABLED`` is off by default: there is no caller authentication until SP03, so a deployed service must not
accept writes unless someone turns them on deliberately.
"""

import logging
import uuid
from collections.abc import Awaitable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from common.audit.errors import AuditError
from common.booking.service import BookingError, BookingSpec, cancel_booking, create_booking, parse_booking_id
from common.db import env_flag

logger = logging.getLogger("common.booking")

# lock_not_available, deadlock_detected, serialization_failure, query_canceled
_RETRYABLE_SQLSTATES = frozenset({"55P03", "40P01", "40001", "57014"})


def configure_booking_logging() -> None:
    """Make the booking events visible under uvicorn until SP00 TASK-0.4 provides structured logging."""
    logger.setLevel(logging.INFO)
    if not logger.handlers and not logging.getLogger().handlers:
        logger.addHandler(logging.StreamHandler())


def require_bookings_enabled() -> None:
    """Runs before the handler, so a disabled service never touches the database."""
    if not env_flag("BOOKINGS_ENABLED", default=False):
        raise HTTPException(status_code=503, detail="bookings_disabled")


def _unavailable(detail: str) -> HTTPException:
    return HTTPException(status_code=503, detail=detail, headers={"Retry-After": "1"})


async def _run(operation: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    """Translate failures into responses. The transaction has already rolled back when one arrives here."""
    try:
        return await operation
    except BookingError as error:
        raise HTTPException(status_code=error.status_code, detail=error.detail) from None
    except AuditError as error:
        logger.error("booking_audit_failed error=%s", type(error).__name__)
        raise _unavailable("audit_unavailable") from None
    except DBAPIError as error:
        sqlstate = getattr(error.orig, "sqlstate", None)
        if sqlstate not in _RETRYABLE_SQLSTATES and not error.connection_invalidated:
            raise
        logger.warning("booking_unavailable sqlstate=%s", sqlstate)
        raise _unavailable("temporarily_unavailable") from None
    except (PoolTimeoutError, OSError) as error:
        logger.warning("booking_unavailable error=%s", type(error).__name__)
        raise _unavailable("temporarily_unavailable") from None


def build_booking_router(spec: BookingSpec, request_model: type[BaseModel]) -> APIRouter:
    configure_booking_logging()
    router = APIRouter(dependencies=[Depends(require_bookings_enabled)])

    @router.post("/bookings", status_code=201)
    async def create(body: request_model, request: Request) -> dict:
        return await _run(
            create_booking(
                request.app.state.engine,
                spec,
                resource_id=getattr(body, spec.resource_field),
                quantity=getattr(body, spec.quantity_field),
                request_id=str(uuid.uuid4()),
            )
        )

    # No body parameter: the path ID is the whole request.
    @router.post("/bookings/{booking_id}/cancel")
    async def cancel(booking_id: str, request: Request) -> dict:
        booking_uuid = parse_booking_id(booking_id)
        if booking_uuid is None:
            raise HTTPException(status_code=404, detail="Booking not found")
        return await _run(
            cancel_booking(request.app.state.engine, spec, booking_uuid=booking_uuid, request_id=str(uuid.uuid4()))
        )

    return router
