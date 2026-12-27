"""Month partitions of ``audit.events``.

Events are partitioned by month on the database clock so a closed month can be archived and detached as a unit.
Two safety nets keep a missing partition from ever stopping a booking (state-changing actions fail closed if the
audit insert fails):

1. A DEFAULT partition catches any row whose month has no partition yet.
2. ``audit.ensure_partitions`` (a security-definer function owned by ``audit_owner``) creates the current month and a
   few months ahead. The migration, the daily signer and every service start-up call it.

Rows landing in the DEFAULT partition mean step 2 did not run in time. The signer warns when it finds any
(:func:`default_partition_row_count`), because creating that month's partition later would then have to move them.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from common.audit.constants import PARTITION_MONTHS_AHEAD


async def ensure_partitions(connection: AsyncConnection, months_ahead: int = PARTITION_MONTHS_AHEAD) -> int:
    """Create the current month's partition and ``months_ahead`` more if missing. Returns how many were created."""
    result = await connection.execute(text("SELECT audit.ensure_partitions(:months)"), {"months": months_ahead})
    return result.scalar_one()


async def list_partitions(connection: AsyncConnection) -> list[str]:
    """Names of every partition of ``audit.events`` (including the default one), sorted."""
    result = await connection.execute(
        text(
            "SELECT child.relname "
            "FROM pg_inherits i "
            "JOIN pg_class child ON child.oid = i.inhrelid "
            "JOIN pg_class parent ON parent.oid = i.inhparent "
            "JOIN pg_namespace ns ON ns.oid = parent.relnamespace "
            "WHERE ns.nspname = 'audit' AND parent.relname = 'events' "
            "ORDER BY child.relname"
        )
    )
    return [name for (name,) in result]


async def default_partition_row_count(connection: AsyncConnection) -> int:
    """How many events sit in the DEFAULT partition. Anything above zero is a warning sign.

    Counted through the parent table (filtering on the physical table), so a role that can read the parent but not
    each partition, such as the signer, can still run it.
    """
    result = await connection.execute(
        text("SELECT count(*) FROM audit.events WHERE tableoid = CAST('audit.events_default' AS regclass)")
    )
    return result.scalar_one()
