"""A bounded on-disk spool for batch events that could not be written to the database.

One JSON file per event, written atomically. Spooled rows keep their original observation time. Anything that cannot
be kept (spool full, too old, disk error) is counted as lost and logged as an error.

Delivery is at least once: if the database committed a row but the reply was lost, a replay writes it again with the
same event ID and a new sequence number.

Only batch-stream rows are ever replayed, so a file planted in the directory cannot add a link to a chained stream.
"""

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.exc import DataError, IntegrityError

from common.audit.canonical import compute_record_hash
from common.audit.chain import record_from_row
from common.audit.constants import BATCH_STREAMS

logger = logging.getLogger(__name__)

SPOOL_DIR_ENV = "AUDIT_SPOOL_DIR"
DEFAULT_MAX_FILES = 5_000
DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_AGE_SECONDS = 3 * 24 * 3600
STALE_CLAIM_SECONDS = 300


@dataclass
class DrainResult:
    replayed: int = 0
    expired: int = 0
    quarantined: int = 0
    stopped_early: bool = False


class Spool:
    def __init__(
        self,
        directory: Optional[Path] = None,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    ) -> None:
        configured = directory or os.getenv(SPOOL_DIR_ENV) or Path(tempfile.gettempdir()) / "audit-spool"
        self.directory = Path(configured)
        self.max_files = max_files
        self.max_bytes = max_bytes
        self.max_age_seconds = max_age_seconds
        # Counters for this process.
        self.spooled_count = 0
        self.lost_count = 0
        self.replayed_count = 0
        self.quarantined_count = 0
        self._lock = threading.Lock()

    def _pending(self) -> list[Path]:
        # Names start with the version 7 event ID, so name order is creation order.
        return sorted(self.directory.glob("*.json")) if self.directory.is_dir() else []

    def size(self) -> tuple[int, int]:
        """(files, bytes) currently held, including claimed and quarantined files, so the bound covers all."""
        files = total = 0
        if self.directory.is_dir():
            for pattern in ("*.json", "*.inflight", "*.bad"):
                for path in self.directory.glob(pattern):
                    try:
                        total += path.stat().st_size
                        files += 1
                    except FileNotFoundError:
                        continue
        return files, total

    def _lose(self, reason: str) -> None:
        self.lost_count += 1
        logger.error("audit event lost: %s (lost in this process: %d)", reason, self.lost_count)

    def put(self, row: dict[str, Any]) -> bool:
        """Keep a row for later. Returns False, and counts a loss, if it cannot be kept."""
        data = json.dumps(row, separators=(",", ":")).encode("utf-8")
        with self._lock:
            temporary = self.directory / f"{row['id']}.tmp"
            try:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                files, total = self.size()
                if files >= self.max_files or total + len(data) > self.max_bytes:
                    self._lose("spool is full")
                    return False
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.directory / f"{row['id']}.json")
            except OSError as error:
                self._lose(f"spool write failed ({type(error).__name__})")
                return False
            self.spooled_count += 1
        return True

    def _reclaim_stale(self) -> None:
        """Return files claimed by a drain that died. The claim time is part of the file name."""
        for path in self.directory.glob("*.inflight"):
            name, claimed_at, _suffix = path.name.rsplit(".", 2)
            if claimed_at.isdigit() and time.time() - int(claimed_at) > STALE_CLAIM_SECONDS:
                try:
                    os.replace(path, self.directory / name)
                except FileNotFoundError:
                    continue

    def _quarantine(self, path: Path, name: str, result: DrainResult) -> None:
        os.replace(path, self.directory / f"{name}.bad")
        self.quarantined_count += 1
        result.quarantined += 1
        logger.error("audit spool file %s quarantined", name)

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        row = json.loads(path.read_text(encoding="utf-8"))
        if row["stream"] not in BATCH_STREAMS or row["seq"] is not None or row["prev_hash"] is not None:
            raise ValueError("not a batch row")
        if compute_record_hash(record_from_row(row), seq=None, prev_hash=None) != row["record_hash"]:
            raise ValueError("record hash mismatch")
        return row

    async def drain(self, write: Callable[[dict[str, Any]], Awaitable[None]], *, limit: int = 500) -> DrainResult:
        """Replay up to ``limit`` rows through ``write``, oldest first.

        Stops at the first failure that could be temporary (the database is still unavailable). A row the database
        rejects for its content, or a damaged file, is set aside so it cannot block the rows behind it.
        """
        result = DrainResult()
        if not self.directory.is_dir():
            return result
        self._reclaim_stale()
        for path in self._pending()[:limit]:
            claimed = self.directory / f"{path.name}.{int(time.time())}.inflight"
            try:
                os.replace(path, claimed)  # only one drainer can win this
            except FileNotFoundError:
                continue
            try:
                if time.time() - claimed.stat().st_mtime > self.max_age_seconds:
                    claimed.unlink()
                    result.expired += 1
                    self._lose("spooled event expired")
                    continue
                try:
                    row = self._load(claimed)
                except (ValueError, KeyError, TypeError):
                    self._quarantine(claimed, path.name, result)
                    continue
                try:
                    await write(row)
                except (IntegrityError, DataError):
                    self._quarantine(claimed, path.name, result)
                    continue
                except Exception as error:
                    # Log the type only: database error text includes the parameters.
                    logger.warning("audit spool drain stopped (%s)", type(error).__name__)
                    result.stopped_early = True
                    break
                claimed.unlink()
                result.replayed += 1
                self.replayed_count += 1
            finally:
                # Still claimed means it was not dealt with (failure or cancellation): put it back.
                if claimed.exists():
                    os.replace(claimed, path)
        return result
