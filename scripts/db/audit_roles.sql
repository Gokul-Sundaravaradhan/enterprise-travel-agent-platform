-- Roles, grants and default privileges for the audit trail (SP00 TASK-0.7) and the least-privilege runtime role.
--
-- Pure SQL (no psql meta-commands) and idempotent, so it can run on every start. It contains NO passwords:
--   * local development and tests set throwaway passwords with scripts/db/dev_role_passwords.sql;
--   * deployed environments set real passwords from secrets (see the audit runbook).
--
-- Run it as the database owner (locally the Compose superuser, on Neon the project owner role), in EACH database that
-- hosts the services: roles are cluster-wide, but grants and default privileges are per database.
--
-- NEON NOTE: roles created through the Neon console, CLI or API join neon_superuser. This script creates roles with
-- SQL instead, which does not, so the runtime role stays unprivileged.

DO $roles$
BEGIN
  -- Group roles that hold privileges. None of them can log in.
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_owner') THEN
    CREATE ROLE audit_owner NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_writer') THEN
    CREATE ROLE audit_writer NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_reader') THEN
    CREATE ROLE audit_reader NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_maintenance') THEN
    CREATE ROLE audit_maintenance NOLOGIN;
  END IF;

  -- Login roles. audit_signer is what the daily signer job connects as. travel_app_rt is what the services connect
  -- as at runtime: it can read and write the business schemas, append audit events, and do nothing else.
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_signer') THEN
    CREATE ROLE audit_signer LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'travel_app_rt') THEN
    CREATE ROLE travel_app_rt LOGIN;
  END IF;
END
$roles$;

-- The runtime role appends audit events through audit_writer.
GRANT audit_writer TO travel_app_rt;

-- The migration role (this script's user) needs to act as the audit owner and as the maintenance role.
GRANT audit_owner TO CURRENT_USER;
GRANT audit_maintenance TO CURRENT_USER;

-- The audit schema is created here, owned by audit_owner, so that the audit migration (which runs as audit_owner)
-- never needs the right to create schemas in the database.
CREATE SCHEMA IF NOT EXISTS audit AUTHORIZATION audit_owner;

-- Runtime access to the business schemas for objects the migration role creates LATER (the services migrate at
-- start-up, after this script has run). Objects the audit owner creates are not affected, because the creator
-- differs, so the audit tables never receive these grants.
ALTER DEFAULT PRIVILEGES GRANT USAGE ON SCHEMAS TO travel_app_rt;
ALTER DEFAULT PRIVILEGES GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO travel_app_rt;
ALTER DEFAULT PRIVILEGES GRANT USAGE, SELECT ON SEQUENCES TO travel_app_rt;

-- Runtime access to business schemas that already exist (re-running this script after the services have migrated).
DO $grants$
DECLARE
  schema_name text;
BEGIN
  FOREACH schema_name IN ARRAY ARRAY['flight', 'hotel', 'identity'] LOOP
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = schema_name) THEN
      EXECUTE format('GRANT USAGE ON SCHEMA %I TO travel_app_rt', schema_name);
      EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO travel_app_rt', schema_name);
      EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO travel_app_rt', schema_name);
    END IF;
  END LOOP;
END
$grants$;

-- Bookings are cancelled and idempotency keys are remembered: neither is ever deleted. The grants above include
-- DELETE, so take it back on every run.
DO $bookings$
DECLARE
  table_name text;
BEGIN
  FOREACH table_name IN ARRAY ARRAY[
    'flight.bookings', 'hotel.bookings', 'flight.idempotency_keys', 'hotel.idempotency_keys'
  ] LOOP
    IF to_regclass(table_name) IS NOT NULL THEN
      EXECUTE format('REVOKE DELETE ON %s FROM travel_app_rt', table_name);
    END IF;
  END LOOP;
END
$bookings$;
