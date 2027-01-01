"""The booking routes, built once and mounted by both services.

``BOOKINGS_ENABLED`` is off by default: there is no caller authentication until SP03, so a deployed service must not
accept writes unless someone turns them on deliberately.
"""

import logging
import uuid
from collections.abc import Awaitable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from common.audit.errors import AuditError
from common.booking.idempotency import Idempotency, hash_key, is_valid_key, request_fingerprint
from common.booking.service import (
    BookingError,
    BookingSpec,
    Outcome,
    cancel_booking,
    create_booking,
    parse_booking_id,
)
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


CREATE_OPERATION = "POST /bookings"
CANCEL_OPERATION = "POST /bookings/{booking_id}/cancel"

# The header is read by hand (below), so it is declared here for the OpenAPI document only.
_KEY_PARAMETER = {
    "parameters": [
        {
            "name": "Idempotency-Key",
            "in": "header",
            "required": True,
            "schema": {"type": "string", "minLength": 16, "maxLength": 128},
        }
    ]
}


def _idempotency(request: Request, operation: str, fields: dict[str, Any]) -> Idempotency:
    """Validate the key and hash it at once. FastAPI's own validation would echo a rejected header value."""
    values = request.headers.getlist("idempotency-key")
    if len(values) != 1 or not is_valid_key(values[0]):
        raise HTTPException(status_code=400, detail="invalid_idempotency_key")
    return Idempotency(operation, hash_key(operation, values[0]), request_fingerprint(operation, fields))


async def _run(operation: Awaitable[Outcome]) -> JSONResponse:
    """Translate failures into responses. The transaction has already rolled back when one arrives here."""
    try:
        outcome = await operation
    except BookingError as error:
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after else None
        raise HTTPException(status_code=error.status_code, detail=error.detail, headers=headers) from None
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

    headers = {"Idempotent-Replayed": "true"} if outcome.replayed else None
    return JSONResponse(status_code=outcome.status_code, content=outcome.body, headers=headers)


def build_booking_router(spec: BookingSpec, request_model: type[BaseModel]) -> APIRouter:
    configure_booking_logging()
    router = APIRouter(dependencies=[Depends(require_bookings_enabled)])

    @router.post("/bookings", status_code=201, openapi_extra=_KEY_PARAMETER)
    async def create(body: request_model, request: Request) -> JSONResponse:
        resource_id = getattr(body, spec.resource_field)
        quantity = getattr(body, spec.quantity_field)
        idem = _idempotency(request, CREATE_OPERATION, body.model_dump())
        return await _run(
            create_booking(
                request.app.state.engine,
                spec,
                resource_id=resource_id,
                quantity=quantity,
                idem=idem,
                request_id=str(uuid.uuid4()),
            )
        )

    # No body parameter: the path ID is the whole request.
    @router.post("/bookings/{booking_id}/cancel", openapi_extra=_KEY_PARAMETER)
    async def cancel(booking_id: str, request: Request) -> JSONResponse:
        idem = _idempotency(request, CANCEL_OPERATION, {"booking_id": booking_id})
        booking_uuid = parse_booking_id(booking_id)
        if booking_uuid is None:
            raise HTTPException(status_code=404, detail="Booking not found")
        return await _run(
            cancel_booking(
                request.app.state.engine,
                spec,
                booking_uuid=booking_uuid,
                idem=idem,
                request_id=str(uuid.uuid4()),
            )
        )

    return router
