"""Archive storage and safe partition retention.

Storage is create-only: writing different content to an existing name fails. Retention detaches and drops a month's
partition only after its segment was read back from storage, verified and compared row for row with the database.
The database functions in migration 0002 check the recorded verification and the row count again.
"""

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from common.audit.constants import ROLE_MAINTENANCE
from common.audit.errors import AuditConfigError, AuditIntegrityError, AuditWriteError
from common.audit.export import export_month, month_bounds
from common.audit.keys import KeyRing, SigningKey
from common.audit.sign import append_system_event
from common.audit.verify import load_rows, month_name, verify_segment

DEFAULT_HOT_DAYS = 30
ARCHIVE_URI_ENV = "AUDIT_ARCHIVE_URI"
DEFAULT_ARCHIVE_URI = "audit-archive"


class ArchiveStore(Protocol):
    def put(self, name: str, data: bytes) -> None: ...

    def get(self, name: str) -> bytes:
        """Raises ``FileNotFoundError`` when there is no such object."""
        ...

    def exists(self, name: str) -> bool: ...

    def uri(self, name: str) -> str: ...


def _conflict(name: str) -> AuditWriteError:
    return AuditWriteError(f"archive object {name} already exists with different content")


class MemoryStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, name: str, data: bytes) -> None:
        if self.objects.setdefault(name, data) != data:
            raise _conflict(name)

    def get(self, name: str) -> bytes:
        if name not in self.objects:
            raise FileNotFoundError(name)
        return self.objects[name]

    def exists(self, name: str) -> bool:
        return name in self.objects

    def uri(self, name: str) -> str:
        return f"memory://{name}"


class LocalStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, name: str) -> Path:
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise AuditWriteError("archive object name leaves the archive directory")
        return path

    def put(self, name: str, data: bytes) -> None:
        path = self._path(name)
        if path.exists():
            if path.read_bytes() != data:
                raise _conflict(name)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, path)

    def get(self, name: str) -> bytes:
        return self._path(name).read_bytes()

    def exists(self, name: str) -> bool:
        return self._path(name).is_file()

    def uri(self, name: str) -> str:
        return str(self.root / name)


class GcsStore:
    def __init__(self, bucket: str, prefix: str = "") -> None:
        from google.cloud import storage  # imported lazily: only deployed environments need it

        self._bucket = storage.Client().bucket(bucket)
        self._prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""

    def put(self, name: str, data: bytes) -> None:
        from google.api_core.exceptions import PreconditionFailed

        try:
            self._bucket.blob(self._prefix + name).upload_from_string(data, if_generation_match=0)
        except PreconditionFailed:
            if self.get(name) != data:
                raise _conflict(name) from None

    def get(self, name: str) -> bytes:
        from google.api_core.exceptions import NotFound

        try:
            return self._bucket.blob(self._prefix + name).download_as_bytes()
        except NotFound:
            raise FileNotFoundError(name) from None

    def exists(self, name: str) -> bool:
        return self._bucket.blob(self._prefix + name).exists()

    def uri(self, name: str) -> str:
        return f"gs://{self._bucket.name}/{self._prefix}{name}"


def open_store(uri: str | None = None) -> ArchiveStore:
    """``gs://bucket/prefix`` or a local directory."""
    value = uri or os.getenv(ARCHIVE_URI_ENV) or DEFAULT_ARCHIVE_URI
    if value.startswith("gs://"):
        bucket, _, prefix = value[5:].partition("/")
        if not bucket:
            raise AuditConfigError("the archive URI has no bucket name")
        return GcsStore(bucket, prefix)
    return LocalStore(Path(value))


async def archive_month(
    signer_engine: AsyncEngine,
    maintenance_engine: AsyncEngine,
    store: ArchiveStore,
    key: SigningKey,
    keyring: KeyRing,
    month: date,
    *,
    hot_days: int = DEFAULT_HOT_DAYS,
    detach: bool = True,
) -> str:
    """Export, verify and (when older than the hot window) detach one month.

    Returns ``verified``, ``detached`` or ``already_detached``.
    """
    month = month.replace(day=1)
    name = month_name(month)
    start, end = month_bounds(month)
    async with signer_engine.connect() as connection:
        row = (
            await connection.execute(
                text("SELECT detached_at FROM audit.segments WHERE month = :month"), {"month": month}
            )
        ).first()
    if row is not None and row.detached_at is not None:
        return "already_detached"

    manifest = await export_month(signer_engine, store, key, month)
    document, archived, report = verify_segment(store, name, keyring)
    if not report.ok or document != manifest:
        raise AuditIntegrityError(f"the archived segment for {name} does not verify")

    async with signer_engine.begin() as connection:
        live = await load_rows(connection, start=start, end=end)
        by_position = lambda item: (item["stream"], item["seq"])  # noqa: E731
        if sorted(live, key=by_position) != sorted(archived, key=by_position):
            raise AuditIntegrityError(f"the archived segment for {name} differs from the database")
        await connection.execute(
            text("SELECT audit.mark_segment_verified(:month, :hash)"),
            {"month": month, "hash": manifest["content_hash"]},
        )
        signed = dict(
            (await connection.execute(text("SELECT stream, max(seq_to) FROM audit.checkpoints GROUP BY stream"))).all()
        )
        # Once the partition is gone the signer cannot checkpoint its rows, so every row must be covered first.
        uncovered = any(item["seq"] > signed.get(item["stream"], 0) for item in live)

    if not detach or uncovered or end > datetime.now(timezone.utc) - timedelta(days=hot_days):
        return "verified"

    async def announce(outcome: str) -> None:
        async with signer_engine.begin() as connection:
            await append_system_event(
                connection,
                agent_id="service:audit_maintenance",
                event_type="audit.exported",
                operation="delete",
                resource_type="audit.partition",
                resource_id=name,
                outcome=outcome,
            )

    await announce("pending")  # if this cannot be recorded, nothing is removed
    async with maintenance_engine.begin() as connection:
        await connection.execute(text(f"SET LOCAL ROLE {ROLE_MAINTENANCE}"))
        await connection.execute(
            text("SELECT audit.detach_partition(:month, :hash)"),
            {"month": month, "hash": manifest["content_hash"]},
        )
    await announce("success")
    return "detached"
