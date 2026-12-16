"""Idempotent demo data for the identity service.

Applied at start-up inside the same transaction and advisory lock as the migrations (see
``common.db.migrate_and_seed``). The role tiers are **not** seeded here: they are required reference data and are
inserted by migration 0001, so they exist even when this seed is switched off.

The demo tenant and users use **fixed, documented IDs** so tests, mock mode and later token fixtures can refer to
them. They include users in elevated tiers, which is exactly why **deployed environments must set
``SEED_MOCK_DATA=false``**: known demo identities must never exist in production. The email domain is the reserved
``.example`` TLD, so no real address is involved.
"""

import uuid

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from identity_api.database import tenants, users

DEMO_TENANT_ID = uuid.UUID("a0000000-0000-4000-8000-0000000000a0")
DEMO_TENANT_SLUG = "demo-corp"
DEMO_TENANT_NAME = "Demo Corporation"

EMPLOYEE_ID = uuid.UUID("a0000000-0000-4000-8000-000000000001")
MANAGER_ID = uuid.UUID("a0000000-0000-4000-8000-000000000002")
DIRECTOR_ID = uuid.UUID("a0000000-0000-4000-8000-000000000003")
EXECUTIVE_ID = uuid.UUID("a0000000-0000-4000-8000-000000000004")
DISABLED_EMPLOYEE_ID = uuid.UUID("a0000000-0000-4000-8000-000000000005")

# (user id, role tier, email, display name, status)
DEMO_USERS = (
    (EMPLOYEE_ID, "employee", "employee@demo.example", "Demo Employee", "active"),
    (MANAGER_ID, "manager", "manager@demo.example", "Demo Manager", "active"),
    (DIRECTOR_ID, "director", "director@demo.example", "Demo Director", "active"),
    (EXECUTIVE_ID, "executive", "executive@demo.example", "Demo Executive", "active"),
    (DISABLED_EMPLOYEE_ID, "employee", "former.employee@demo.example", "Former Employee", "disabled"),
)


async def seed_mock_data(connection: AsyncConnection) -> None:
    """Insert the demo tenant, then its users. Every insert is ``ON CONFLICT DO NOTHING``."""
    await connection.execute(
        insert(tenants).values(id=DEMO_TENANT_ID, slug=DEMO_TENANT_SLUG, name=DEMO_TENANT_NAME).on_conflict_do_nothing()
    )
    await connection.execute(
        insert(users)
        .values(
            [
                {
                    "id": user_id,
                    "tenant_id": DEMO_TENANT_ID,
                    "role_tier": role_tier,
                    "email": email,
                    "display_name": display_name,
                    "status": status,
                }
                for user_id, role_tier, email, display_name, status in DEMO_USERS
            ]
        )
        .on_conflict_do_nothing()
    )
