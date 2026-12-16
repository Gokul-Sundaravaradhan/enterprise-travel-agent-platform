"""Identity REST API: tenants, users and role tiers (async FastAPI on PostgreSQL).

Read-only on purpose. There is no authentication in front of this service yet (SP03), so it:

* returns **no personal data** (never an email address or a name),
* has **no write endpoints** and **no user list** (a list would let anyone enumerate identities),
* answers a malformed ID and an unknown ID with the **same 404**, so the ID format cannot be probed.

It must be deployed privately until callers authenticate.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from common.db import build_engine, check_ready, env_flag, get_connection, migrate_and_seed
from identity_api.database import MIGRATION_LOCK_KEY, role_tiers, tenants, user_select, users
from identity_api.ids import format_tenant_id, format_user_id, parse_tenant_id, parse_user_id
from identity_api.seed import seed_mock_data

# One pooled connection per request, injected into the endpoints below.
DbConnection = Annotated[AsyncConnection, Depends(get_connection)]

NOT_FOUND = "Not found"


class RoleTierOut(BaseModel):
    code: str
    rank: int
    display_name: str
    description: str


class TenantOut(BaseModel):
    id: str
    slug: str
    name: str
    status: str


class UserOut(BaseModel):
    """A user as this API exposes it: identifiers, tier and status. Deliberately no email and no display name."""

    id: str
    tenant_id: str
    role_tier: str
    role_tier_rank: int
    status: str


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create the engine, migrate and seed the database, then serve; dispose the engine on shutdown."""
    engine = build_engine()
    try:
        await migrate_and_seed(
            engine,
            migrations_dir=Path(__file__).with_name("migrations"),
            lock_key=MIGRATION_LOCK_KEY,
            seed=seed_mock_data if env_flag("SEED_MOCK_DATA", default=True) else None,
        )
    except BaseException:
        await engine.dispose()
        raise
    app.state.engine = engine
    try:
        yield
    finally:
        await engine.dispose()


app = FastAPI(title="Identity API", version="1.0.0", lifespan=lifespan)


@app.get("/health")
async def health() -> dict:
    """Liveness: the process is up. Deliberately does not touch the database."""
    return {"status": "ok"}


@app.get("/ready")
async def ready(request: Request) -> JSONResponse:
    """Readiness: the database answers a trivial query."""
    if await check_ready(request.app.state.engine):
        return JSONResponse({"status": "ready"})
    return JSONResponse({"status": "unavailable"}, status_code=503)


@app.get("/role-tiers", response_model=list[RoleTierOut])
async def list_role_tiers(connection: DbConnection) -> list[RoleTierOut]:
    """The role-tier ladder, most junior first."""
    result = await connection.execute(
        select(role_tiers.c.code, role_tiers.c.rank, role_tiers.c.display_name, role_tiers.c.description).order_by(
            role_tiers.c.rank
        )
    )
    return [RoleTierOut(**row) for row in result.mappings()]


@app.get("/tenants/{tenant_id}", response_model=TenantOut)
async def get_tenant(tenant_id: str, connection: DbConnection) -> TenantOut:
    """One tenant by its opaque ID."""
    parsed = parse_tenant_id(tenant_id)
    if parsed is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)

    result = await connection.execute(
        select(tenants.c.id, tenants.c.slug, tenants.c.name, tenants.c.status).where(tenants.c.id == parsed)
    )
    row = result.mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return TenantOut(id=format_tenant_id(row["id"]), slug=row["slug"], name=row["name"], status=row["status"])


@app.get("/users/{user_id}", response_model=UserOut)
async def get_user(user_id: str, connection: DbConnection) -> UserOut:
    """One user by its opaque ID: identifiers, tier and status only."""
    parsed = parse_user_id(user_id)
    if parsed is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)

    result = await connection.execute(user_select().where(users.c.id == parsed))
    row = result.mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return UserOut(
        id=format_user_id(row["id"]),
        tenant_id=format_tenant_id(row["tenant_id"]),
        role_tier=row["role_tier"],
        role_tier_rank=row["role_tier_rank"],
        status=row["status"],
    )
