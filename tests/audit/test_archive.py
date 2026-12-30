"""Export, offline verification and retention, including the migration 0002 functions."""

import asyncio

import pytest
from google.api_core.exceptions import PreconditionFailed
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from common.audit.archive import GcsStore, LocalStore, MemoryStore, archive_month
from common.audit.cli import main
from common.audit.errors import AuditIntegrityError, AuditWriteError
from common.audit.verify import month_name, verify_segment
from tests.audit.integrity_support import (
    audit_env,
    clean_trail,
    engine_for,
    execute,
    new_key,
    old_partition,
    partition_of,
    past_month,
    query,
    ring_of,
    seed_past,
    sign,
    verify,
)

__all__ = ["audit_env", "clean_trail", "old_partition"]  # imported fixtures


class FakeBucket:
    name = "fake-bucket"

    def __init__(self):
        self.objects = {}

    def blob(self, name):
        objects = self.objects

        class Blob:
            def upload_from_string(self, data, if_generation_match=None):
                assert if_generation_match == 0, "uploads must be create-only"
                if name in objects:
                    raise PreconditionFailed("exists")
                objects[name] = data

            def download_as_bytes(self):
                return objects[name]

            def exists(self):
                return name in objects

        return Blob()


def fake_gcs():
    """The real adapter over an in-memory bucket, so no client or credentials are needed."""
    store = object.__new__(GcsStore)
    store._bucket, store._prefix = FakeBucket(), "audit/"
    return store


@pytest.mark.parametrize("kind", ["gcs", "memory", "local"])
def test_archive_stores_are_create_only(kind, tmp_path):
    store = {"gcs": fake_gcs, "memory": MemoryStore, "local": lambda: LocalStore(tmp_path)}[kind]()
    store.put("2020-01/a", b"one")
    store.put("2020-01/a", b"one")  # a repeat of the same content is fine
    with pytest.raises(AuditWriteError):
        store.put("2020-01/a", b"two")
    assert store.get("2020-01/a") == b"one"
    assert store.exists("2020-01/a") and not store.exists("2020-01/b")


def test_a_local_store_cannot_be_escaped(tmp_path):
    with pytest.raises(AuditWriteError):
        LocalStore(tmp_path / "root").put("../outside", b"x")


class UploadFails(MemoryStore):
    def put(self, name, data):
        raise OSError("upload failed")


class ReadsBackDamaged(MemoryStore):
    def get(self, name):
        data = super().get(name)
        return data + b"damaged" if name.endswith(".gz") else data


def run_archive(signer_url, owner_url, store, key, month, **options):
    async def run():
        async with engine_for(signer_url) as signer, engine_for(owner_url) as maintenance:
            return await archive_month(signer, maintenance, store, key, ring_of(key), month, **options)

    return asyncio.run(run())


def call_as(owner_url, role, sql, **params):
    async def run():
        async with engine_for(owner_url) as engine:
            async with engine.begin() as connection:
                await connection.execute(text(f"SET LOCAL ROLE {role}"))
                await connection.execute(text(sql), params)

    asyncio.run(run())


def partition_exists(owner_url, month):
    found = query(owner_url, "SELECT to_regclass(:name) IS NOT NULL AS found", name=f"audit.{partition_of(month)}")
    return found[0]["found"]


def segments(owner_url):
    return query(owner_url, "SELECT content_hash, verified_at, detached_at FROM audit.segments")


DETACH = "SELECT audit.detach_partition(:month, :hash)"


@pytest.mark.db
def test_nothing_is_detached_before_the_final_checkpoint(audit_env, old_partition, owner_url, signer_url):
    seed_past(owner_url, old_partition)
    with pytest.raises(AuditWriteError):
        run_archive(signer_url, owner_url, MemoryStore(), new_key(), old_partition)
    assert segments(owner_url) == [] and partition_exists(owner_url, old_partition)


@pytest.mark.db
def test_nothing_is_detached_when_the_upload_fails(audit_env, old_partition, owner_url, signer_url):
    key = new_key()
    seed_past(owner_url, old_partition)
    sign(signer_url, key)
    with pytest.raises(OSError):
        run_archive(signer_url, owner_url, UploadFails(), key, old_partition)
    assert segments(owner_url) == [] and partition_exists(owner_url, old_partition)


@pytest.mark.db
def test_nothing_is_detached_until_the_segment_is_verified(audit_env, old_partition, owner_url, signer_url):
    key = new_key()
    seed_past(owner_url, old_partition)
    sign(signer_url, key)
    with pytest.raises(AuditIntegrityError):
        run_archive(signer_url, owner_url, ReadsBackDamaged(), key, old_partition)
    (segment,) = segments(owner_url)
    assert segment["verified_at"] is None
    with pytest.raises(DBAPIError, match="no verified"):
        call_as(owner_url, "audit_maintenance", DETACH, month=old_partition, hash=segment["content_hash"])
    assert partition_exists(owner_url, old_partition)


@pytest.mark.db
def test_the_functions_enforce_roles_closed_months_and_row_counts(audit_env, old_partition, owner_url, signer_url):
    key = new_key()
    seed_past(owner_url, old_partition)
    sign(signer_url, key)
    status = run_archive(signer_url, owner_url, MemoryStore(), key, old_partition, detach=False)
    assert status == "verified"
    content_hash = segments(owner_url)[0]["content_hash"]

    with pytest.raises(DBAPIError, match="permission denied"):
        call_as(owner_url, "audit_signer", DETACH, month=old_partition, hash=content_hash)
    with pytest.raises(DBAPIError, match="permission denied"):
        call_as(
            owner_url,
            "audit_maintenance",
            "SELECT audit.mark_segment_verified(:month, :hash)",
            month=old_partition,
            hash=content_hash,
        )
    with pytest.raises(DBAPIError, match="closed month"):
        call_as(owner_url, "audit_maintenance", DETACH, month=past_month(0), hash=content_hash)
    with pytest.raises(DBAPIError, match="no verified"):
        call_as(owner_url, "audit_maintenance", DETACH, month=old_partition, hash="0" * 64)

    # One row more than was archived.
    execute(
        owner_url,
        "SET LOCAL session_replication_role = replica",
        f"INSERT INTO audit.{partition_of(old_partition)} SELECT (jsonb_populate_record(e, "
        "jsonb_build_object('seq', e.seq + 1000000))).* "
        f"FROM audit.{partition_of(old_partition)} e WHERE e.stream = 'toolcall' LIMIT 1",
    )
    with pytest.raises(DBAPIError, match="row count differs"):
        call_as(owner_url, "audit_maintenance", DETACH, month=old_partition, hash=content_hash)
    assert partition_exists(owner_url, old_partition)


@pytest.mark.db
def test_a_month_is_exported_verified_detached_and_still_provable(audit_env, old_partition, owner_url, signer_url):
    key, store, month = new_key(), fake_gcs(), old_partition
    name = month_name(month)
    seed_past(owner_url, month)
    sign(signer_url, key)

    assert run_archive(signer_url, owner_url, store, key, month, hot_days=3650) == "verified"
    assert partition_exists(owner_url, month)
    assert run_archive(signer_url, owner_url, store, key, month) == "detached"
    assert not partition_exists(owner_url, month)
    assert segments(owner_url)[0]["detached_at"] is not None
    assert run_archive(signer_url, owner_url, store, key, month) == "already_detached"

    document, rows, report = verify_segment(store, name, ring_of(key))
    assert report.problems == []
    assert document["row_count"] == len(rows) == 6
    assert verify(signer_url, ring_of(key), store=store).problems == []
    without_archive = verify(signer_url, ring_of(key))
    assert "archived_segment_unavailable" in {p.code for p in without_archive.problems}


@pytest.mark.db
def test_the_cli_verifies_an_export_offline(audit_env, old_partition, owner_url, signer_url, monkeypatch):
    seed_past(owner_url, old_partition)
    name = month_name(old_partition)
    assert main(["sign"]) == 0
    assert main(["export", "--month", name]) == 0
    directory = audit_env / "archive" / name

    monkeypatch.delenv("AUDIT_SIGNER_DATABASE_URL")  # offline: no database
    assert main(["verify", "--archive", str(directory)]) == 0
    data = directory / "events.ndjson.gz"
    data.write_bytes(data.read_bytes()[:-1])
    assert main(["verify", "--archive", str(directory)]) == 1
