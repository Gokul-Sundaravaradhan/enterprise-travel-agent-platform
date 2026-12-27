-- DEVELOPMENT AND TEST ONLY. Never run this against a deployed database.
--
-- Throwaway passwords for the login roles created by scripts/db/audit_roles.sql, so local Docker Compose and the
-- automated tests can connect as the real least-privilege roles. Deployed environments set real passwords from
-- secrets instead (see the audit runbook).

ALTER ROLE travel_app_rt PASSWORD 'travel_rt_dev_password';
ALTER ROLE audit_signer PASSWORD 'audit_signer_dev_password';
