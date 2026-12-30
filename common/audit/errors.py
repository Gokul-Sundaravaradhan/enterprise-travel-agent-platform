"""Exceptions raised by the audit trail. None of their messages may contain secrets or personal data."""


class AuditError(Exception):
    """Base class for audit trail errors."""


class AuditConfigError(AuditError):
    """A required setting (a key, a pepper, a connection) is missing or invalid."""


class AuditSchemaError(AuditError):
    """An event does not conform to the typed schema (unknown field, bad value, forbidden content)."""


class AuditWriteError(AuditError):
    """An audit record could not be written. For state-changing actions this must stop the action."""


class AuditIntegrityError(AuditError):
    """Verification found that the stored audit trail does not match its hashes, seals or signatures."""
