"""Command line: ``python -m common.audit <command>``.

Connections, each a different role:

- ``AUDIT_SIGNER_DATABASE_URL``: sign, verify, export, archive.
- ``AUDIT_MAINTENANCE_DATABASE_URL`` (else ``MIGRATION_DATABASE_URL``): detaching, after ``SET ROLE``.
- ``AUDIT_READER_DATABASE_URL``: queries, after ``SET ROLE audit_reader``.
- ``DATABASE_URL`` (the runtime role): the access events of queries, and the reference action.

Surrounding whitespace in a database URL is ignored: a secret piped in from a shell usually ends with a newline.

Exit codes: 0 success, 1 the audit trail does not verify, 2 anything else.
"""

import argparse
import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import text

from common.audit.archive import DEFAULT_HOT_DAYS, LocalStore, archive_month, open_store
from common.audit.emitter import AuditEmitter
from common.audit.errors import AuditConfigError, AuditError, AuditIntegrityError
from common.audit.export import export_month
from common.audit.keys import load_keyring, load_signing_key
from common.audit.models import Principal
from common.audit.queries import DEFAULT_LIMIT, AuditQueries, Filters
from common.audit.reference_action import run_reference_action
from common.audit.sign import append_system_event, run_signer
from common.audit.verify import DEFAULT_RETENTION_MONTHS, verify_database, verify_segment
from common.db import build_engine, get_migration_database_url

SIGNER_URL_ENV = "AUDIT_SIGNER_DATABASE_URL"
READER_URL_ENV = "AUDIT_READER_DATABASE_URL"
MAINTENANCE_URL_ENV = "AUDIT_MAINTENANCE_DATABASE_URL"
RUNTIME_URL_ENV = "DATABASE_URL"


def _url(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise AuditConfigError(f"{name} is not set")
    return value


@asynccontextmanager
async def _engine(url: str):
    engine = build_engine(url)
    try:
        yield engine
    finally:
        await engine.dispose()


def _print(value: object) -> None:
    print(json.dumps(value, indent=2, default=str))


def _month(value: str) -> date:
    return datetime.strptime(value, "%Y-%m").date()


def _moment(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError("give a time zone, for example 2026-12-01T00:00:00+00:00")
    return moment


async def _sign(args: argparse.Namespace) -> int:
    key = load_signing_key()
    async with _engine(_url(SIGNER_URL_ENV)) as engine:
        result = await run_signer(engine, key, store=open_store(args.archive_uri))
    if result.idle:
        print("no new rows")
    else:
        print(f"{result.seals} seal(s), {len(result.checkpoints)} signed checkpoint(s), key {key.key_id}")
    print(f"audit events: {result.size_bytes} bytes, {result.default_partition_rows} row(s) in default partition")
    for problem in result.problems:
        print(f"NOT SIGNED {problem.stream} seq {problem.seq}: {problem.code}")
    if result.problems:
        return 1
    return 2 if result.upload_failures or result.over_threshold else 0


async def _verify(args: argparse.Namespace) -> int:
    keyring = load_keyring(args.public_key)
    if args.archive:
        directory = Path(args.archive)
        _document, _rows, report = verify_segment(LocalStore(directory.resolve().parent), directory.name, keyring)
    else:
        async with _engine(_url(SIGNER_URL_ENV)) as engine:
            report = await verify_database(
                engine,
                keyring,
                store=open_store(args.archive_uri),
                streams=args.stream,
                checkpoints_only=args.checkpoints,
                retention_months=args.retention_months,
            )
            if not args.no_record:
                async with engine.begin() as connection:
                    await append_system_event(
                        connection,
                        agent_id="service:audit_verify",
                        event_type="audit.verified",
                        operation="read",
                        resource_type="audit.events",
                        resource_id="all" if not args.stream else args.stream[0],
                        outcome="success" if report.ok else "failed",
                    )
    for problem in report.problems:
        print(f"FAIL {problem.stream} seq {problem.seq}: {problem.code} {problem.detail}".rstrip())
    print(
        f"{'OK' if report.ok else 'FAILED'}: {report.rows_checked} rows, {report.seals_checked} seals, "
        f"{report.checkpoints_checked} checkpoints"
    )
    return 0 if report.ok else 1


async def _export(args: argparse.Namespace) -> int:
    async with _engine(_url(SIGNER_URL_ENV)) as engine:
        manifest = await export_month(engine, open_store(args.archive_uri), load_signing_key(), args.month)
    print(f"exported {manifest['month']}: {manifest['row_count']} rows")
    return 0


async def _archive(args: argparse.Namespace) -> int:
    key = load_signing_key()
    keyring = load_keyring(args.public_key)
    store = open_store(args.archive_uri)
    maintenance_url = os.getenv(MAINTENANCE_URL_ENV, "").strip() or get_migration_database_url()
    async with _engine(_url(SIGNER_URL_ENV)) as signer, _engine(maintenance_url) as maintenance:
        if args.month:
            months = [args.month]
        else:
            # Only months that ended before the hot window.
            cutoff = datetime.now(timezone.utc) - timedelta(days=args.hot_days)
            first_hot = cutoff.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            async with signer.connect() as connection:
                result = await connection.execute(
                    text(
                        "SELECT DISTINCT CAST(date_trunc('month', timezone('UTC', occurred_at)) AS date) "
                        "FROM audit.events WHERE occurred_at < :before ORDER BY 1"
                    ),
                    {"before": first_hot},
                )
                months = [month for (month,) in result]
        for month in months:
            status = await archive_month(
                signer, maintenance, store, key, keyring, month, hot_days=args.hot_days, detach=not args.no_detach
            )
            print(f"{month:%Y-%m}: {status}")
    if not months:
        print("no month to archive")
    return 0


async def _queries(args: argparse.Namespace) -> int:
    principal: Optional[Principal] = None
    if args.user_id_investigator or args.tenant_id_investigator:
        principal = Principal(kind="user", user_id=args.user_id_investigator, tenant_id=args.tenant_id_investigator)
    async with _engine(_url(READER_URL_ENV)) as reader, _engine(_url(RUNTIME_URL_ENV)) as writer:
        queries = AuditQueries(reader, AuditEmitter(writer), principal=principal)
        if args.action == "lineage":
            if not args.message_hash:
                raise AuditConfigError("lineage needs --message-hash")
            rows = await queries.lineage(args.message_hash, limit=args.limit)
        else:
            filters = Filters(
                request_id=args.request_id,
                trace_id=args.trace_id,
                run_id=args.run_id,
                thread_id=args.thread_id,
                agent_id=args.agent_id,
                user_id=args.user_id,
                message_hash=args.message_hash,
                since=args.since,
                until=args.until,
            )
            if not filters.described():
                raise AuditConfigError("give at least one filter")
            rows = await queries.search(filters, limit=args.limit)
    _print(rows)
    return 0


async def _reference_action(args: argparse.Namespace) -> int:
    async with _engine(_url(RUNTIME_URL_ENV)) as engine:
        result = await run_reference_action(engine, journeys=args.journeys, fail_audit=args.fail_audit)
    _print(result)
    return 1 if result.get("business_change_committed") else 0


async def _public_key(_args: argparse.Namespace) -> int:
    key = load_signing_key()
    print(f"key id: {key.key_id}")
    print(key.public_key_pem(), end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m common.audit", description="Audit trail tools")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, handler) -> argparse.ArgumentParser:
        sub = commands.add_parser(name)
        sub.set_defaults(handler=handler)
        return sub

    sign = command("sign", _sign)
    sign.add_argument("--once", action="store_true", help="accepted for clarity; every run is a single pass")
    sign.add_argument("--archive-uri")

    verify = command("verify", _verify)
    verify.add_argument("--stream", action="append")
    verify.add_argument("--checkpoints", action="store_true", help="check checkpoint signatures and links only")
    verify.add_argument("--public-key", action="append")
    verify.add_argument("--archive", help="verify one exported month directory, without a database")
    verify.add_argument("--archive-uri")
    verify.add_argument("--retention-months", type=int, default=DEFAULT_RETENTION_MONTHS)
    verify.add_argument("--no-record", action="store_true", help="do not write an audit.verified event")

    export = command("export", _export)
    export.add_argument("--month", type=_month, required=True)
    export.add_argument("--archive-uri")

    archive = command("archive", _archive)
    archive.add_argument("--month", type=_month)
    archive.add_argument("--hot-days", type=int, default=DEFAULT_HOT_DAYS)
    archive.add_argument("--no-detach", action="store_true")
    archive.add_argument("--archive-uri")
    archive.add_argument("--public-key", action="append")

    queries = command("queries", _queries)
    queries.add_argument("action", choices=["search", "lineage"])
    for flag in ("request-id", "trace-id", "run-id", "thread-id", "agent-id", "user-id", "message-hash"):
        queries.add_argument(f"--{flag}")
    queries.add_argument("--since", type=_moment)
    queries.add_argument("--until", type=_moment)
    queries.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    queries.add_argument("--user-id-investigator")
    queries.add_argument("--tenant-id-investigator")

    reference = command("reference_action", _reference_action)
    reference.add_argument("--journeys", type=int, default=20)
    reference.add_argument("--fail-audit", action="store_true")

    command("public-key", _public_key)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(args.handler(args))
    except AuditIntegrityError as error:
        print(f"FAILED: {error}", file=sys.stderr)
        return 1
    except AuditError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except Exception as error:
        # Type only: database error text includes the parameters.
        print(f"error: {type(error).__name__}", file=sys.stderr)
        return 2


def run_module(command: str) -> None:
    """Support ``python -m common.audit.<command>``."""
    sys.exit(main([command, *sys.argv[1:]]))
