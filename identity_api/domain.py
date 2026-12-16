"""Domain rules and administrative operations for tenants, users and role tiers.

There are no HTTP write endpoints in this service (SP03 adds authenticated ones), so these functions are the
administrative surface: the seed and the tests use them, and a thin command-line wrapper can be added later.
They take an open ``AsyncConnection`` and **never commit**: the caller owns the transaction, which is what lets the
start-up seed run inside the migration transaction and lets future callers (bookings, the audit trail) compose them
with their own work.

Each state-changing function marks where the security audit event is emitted once the audit foundation exists
(SP00 TASK-0.7). Role-tier changes in particular must be audited.
"""

import uuid
from dataclasses import dataclass
from typing import Mapping, Optional

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from identity_api.database import role_tiers, tenants, users

# The ladder inserted by migration 0001: (code, rank, display name, description). The migration keeps its own copy
# (a migration must not depend on application code); a test asserts the two agree. Ranks leave gaps for new tiers.
DEFAULT_ROLE_TIERS = (
    ("employee", 10, "Employee", "A traveler booking for themselves under the standard travel policy."),
    ("manager", 20, "Manager", "Approves out-of-policy bookings for their reports; higher spending limits."),
    ("director", 30, "Director", "Approves higher-value and exception bookings; department-level limits."),
    ("executive", 40, "Executive", "Highest tier: executive travel entitlements and final approvals."),
)

USER_STATUSES_SETTABLE = ("active", "disabled")


class UnknownRoleTier(KeyError):
    """Raised when a role tier code is not part of the ladder."""


@dataclass(frozen=True)
class RoleTierLadder:
    """The ordered ladder of role tiers: a mapping from tier code to rank (higher means more senior)."""

    ranks: Mapping[str, int]

    def rank_of(self, tier: str) -> int:
        try:
            return self.ranks[tier]
        except KeyError:
            raise UnknownRoleTier(tier) from None

    def at_least(self, user_tier: str, required_tier: str) -> bool:
        """True when ``user_tier`` is the same as or more senior than ``required_tier``.

        This is the rule behind "the approver must hold at least manager". Unknown tiers raise, they never pass.
        """
        return self.rank_of(user_tier) >= self.rank_of(required_tier)


def default_ladder() -> RoleTierLadder:
    """The ladder as shipped by the migration, for code and tests that need it without a database."""
    return RoleTierLadder({code: rank for code, rank, _name, _description in DEFAULT_ROLE_TIERS})


async def load_ladder(connection: AsyncConnection) -> RoleTierLadder:
    """Read the ladder from the database, which is the authority at runtime."""
    result = await connection.execute(select(role_tiers.c.code, role_tiers.c.rank))
    return RoleTierLadder({code: rank for code, rank in result})


def normalize_email(email: str) -> str:
    """Emails are stored trimmed and lowercase, so uniqueness per tenant is case-insensitive."""
    return email.strip().lower()


async def create_tenant(
    connection: AsyncConnection,
    *,
    slug: str,
    name: str,
    tenant_id: Optional[uuid.UUID] = None,
) -> uuid.UUID:
    values = {"slug": slug, "name": name}
    if tenant_id is not None:
        values["id"] = tenant_id
    result = await connection.execute(insert(tenants).values(**values).returning(tenants.c.id))
    # AUDIT (TASK-0.7): tenant.created
    return result.scalar_one()


async def create_user(
    connection: AsyncConnection,
    *,
    tenant_id: uuid.UUID,
    role_tier: str,
    email: str,
    display_name: str,
    user_id: Optional[uuid.UUID] = None,
) -> uuid.UUID:
    values = {
        "tenant_id": tenant_id,
        "role_tier": role_tier,
        "email": normalize_email(email),
        "display_name": display_name.strip(),
    }
    if user_id is not None:
        values["id"] = user_id
    result = await connection.execute(insert(users).values(**values).returning(users.c.id))
    # AUDIT (TASK-0.7): user.created
    return result.scalar_one()


async def change_role_tier(connection: AsyncConnection, user_id: uuid.UUID, new_tier: str) -> bool:
    """Move a user to another tier. Returns False if the user does not exist.

    An unknown tier fails with an integrity error (the foreign key), it is never silently accepted.
    """
    result = await connection.execute(
        update(users).where(users.c.id == user_id).values(role_tier=new_tier).returning(users.c.id)
    )
    # AUDIT (TASK-0.7): user.role_tier_changed, with the previous and new tier. Mandatory for the audit trail.
    return result.first() is not None


async def set_user_status(connection: AsyncConnection, user_id: uuid.UUID, status: str) -> bool:
    """Disable or re-enable a user. An erased user cannot be revived (its personal data is gone).

    Returns False if the user does not exist or is erased.
    """
    if status not in USER_STATUSES_SETTABLE:
        raise ValueError(f"status must be one of {USER_STATUSES_SETTABLE}, got {status!r}")
    result = await connection.execute(
        update(users)
        .where(users.c.id == user_id, users.c.status != "erased")
        .values(status=status)
        .returning(users.c.id)
    )
    # AUDIT (TASK-0.7): user.status_changed
    return result.first() is not None


async def erase_user(connection: AsyncConnection, user_id: uuid.UUID) -> bool:
    """Remove a user's personal data while keeping the identity row and its identifiers.

    The user's ID, tenant and tier survive, so records that reference the ID (bookings, audit events) stay valid and
    pseudonymous. Returns False if the user does not exist.
    """
    result = await connection.execute(
        update(users)
        .where(users.c.id == user_id)
        .values(status="erased", email=None, display_name=None)
        .returning(users.c.id)
    )
    # AUDIT (TASK-0.7): user.erased
    return result.first() is not None
