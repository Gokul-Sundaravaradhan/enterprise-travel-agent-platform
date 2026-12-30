"""Fixtures for the audit trail tests: the same audit database addressed as different roles."""

import pytest

from tests.db_helpers import RUNTIME_PASSWORD, RUNTIME_ROLE, SIGNER_PASSWORD, SIGNER_ROLE, role_url


@pytest.fixture(scope="session")
def owner_url(audit_database_url):
    """The audit database as the superuser that applied the migration (the 'database owner' in these tests)."""
    return audit_database_url


@pytest.fixture(scope="session")
def runtime_url(audit_database_url):
    """The audit database as the services' unprivileged runtime role."""
    return role_url(audit_database_url, RUNTIME_ROLE, RUNTIME_PASSWORD)


@pytest.fixture(scope="session")
def signer_url(audit_database_url):
    """The audit database as the signer job's login role."""
    return role_url(audit_database_url, SIGNER_ROLE, SIGNER_PASSWORD)
