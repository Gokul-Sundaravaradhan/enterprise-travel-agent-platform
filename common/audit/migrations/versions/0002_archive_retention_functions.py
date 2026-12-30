"""Archive retention: functions to mark a segment verified and to detach an archived partition.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-28

Only the owner may update ``audit.segments`` or alter ``audit.events``, so the two steps run as security-definer
functions. They are granted to different roles: the signer records a verification, maintenance removes the data.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MARK_VERIFIED_FUNCTION = """
CREATE FUNCTION audit.mark_segment_verified(p_month date, p_content_hash text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  UPDATE audit.segments SET verified_at = coalesce(verified_at, clock_timestamp())
  WHERE month = p_month AND content_hash = p_content_hash;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no matching audit segment' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
END;
$fn$
"""

# Refuses unless the month is closed, its segment is verified and the partition holds exactly the archived rows.
DETACH_PARTITION_FUNCTION = """
CREATE FUNCTION audit.detach_partition(p_month date, p_content_hash text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET lock_timeout = '5s' AS $fn$
DECLARE
  partition_name text := format('events_y%sm%s', to_char(p_month, 'YYYY'), to_char(p_month, 'MM'));
  segment record;
  live_rows bigint;
BEGIN
  IF date_trunc('month', CAST(p_month AS timestamp)) >= date_trunc('month', timezone('UTC', now())) THEN
    RAISE EXCEPTION 'only a closed month can be detached' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  SELECT s.row_count, s.content_hash, s.verified_at, s.detached_at INTO segment
  FROM audit.segments s WHERE s.month = CAST(date_trunc('month', CAST(p_month AS timestamp)) AS date) FOR UPDATE;
  IF NOT FOUND OR segment.content_hash IS DISTINCT FROM p_content_hash OR segment.verified_at IS NULL
     OR segment.detached_at IS NOT NULL THEN
    RAISE EXCEPTION 'no verified, attached audit segment for this month'
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
    WHERE i.inhparent = CAST('audit.events' AS regclass) AND c.relname = partition_name
  ) THEN
    RAISE EXCEPTION 'the month has no partition' USING ERRCODE = 'integrity_constraint_violation';
  END IF;

  LOCK TABLE audit.events IN ACCESS EXCLUSIVE MODE;
  EXECUTE format('SELECT count(*) FROM audit.%I', partition_name) INTO live_rows;
  IF live_rows <> segment.row_count THEN
    RAISE EXCEPTION 'partition row count differs from the archived segment'
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  EXECUTE format('ALTER TABLE audit.events DETACH PARTITION audit.%I', partition_name);
  EXECUTE format('DROP TABLE audit.%I', partition_name);
  UPDATE audit.segments SET detached_at = clock_timestamp()
  WHERE month = CAST(date_trunc('month', CAST(p_month AS timestamp)) AS date);
END;
$fn$
"""


def upgrade() -> None:
    op.execute(MARK_VERIFIED_FUNCTION)
    op.execute(DETACH_PARTITION_FUNCTION)
    for signature in ("audit.mark_segment_verified(date, text)", "audit.detach_partition(date, text)"):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION audit.mark_segment_verified(date, text) TO audit_signer")
    op.execute("GRANT EXECUTE ON FUNCTION audit.detach_partition(date, text) TO audit_maintenance")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS audit.detach_partition(date, text)")
    op.execute("DROP FUNCTION IF EXISTS audit.mark_segment_verified(date, text)")
