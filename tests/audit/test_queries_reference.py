"""Forensic queries, the audit-of-audit record, and the reference action."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from common.audit.cli import main
from common.audit.emitter import AuditEmitter
from common.audit.errors import AuditWriteError
from common.audit.models import Actor, Correlation, PromptRef
from common.audit.queries import AuditQueries, Filters
from common.audit.redact import hash_text
from common.audit.spool import Spool
from tests.audit.helpers import tool_call_event
from tests.audit.integrity_support import (
    audit_env,
    clean_trail,
    engine_for,
    new_key,
    query,
    ring_of,
    sign,
    verify,
)

__all__ = ["audit_env", "clean_trail"]  # imported fixtures


class DownEngine:
    def begin(self):
        raise ConnectionRefusedError("database is down")


class UntouchableEngine:
    def begin(self):
        raise AssertionError("read before the access was recorded")


def run_queries(owner_url, runtime_url, spool_dir, work):
    async def run():
        async with engine_for(owner_url) as reader, engine_for(runtime_url) as writer:
            emitter = AuditEmitter(writer, spool=Spool(spool_dir))
            return await work(AuditQueries(reader, emitter), emitter)

    return asyncio.run(run())


def access_events(owner_url):
    return query(
        owner_url,
        "SELECT actor, action, CAST(action AS text) AS raw FROM audit.events "
        "WHERE event_type = 'audit.access' ORDER BY seq",
    )


def test_nothing_is_read_when_the_access_cannot_be_recorded(audit_env_unit):
    queries = AuditQueries(UntouchableEngine(), AuditEmitter(DownEngine(), spool=Spool(audit_env_unit)))
    with pytest.raises(AuditWriteError):
        asyncio.run(queries.search(Filters(request_id="req-1")))
    with pytest.raises(AuditWriteError):
        asyncio.run(queries.lineage("0" * 64))


@pytest.fixture
def audit_env_unit(monkeypatch, tmp_path):
    monkeypatch.setenv("AUDIT_ALLOW_DEV_KEYS", "true")
    return tmp_path


def test_a_query_needs_a_filter(audit_env_unit):
    queries = AuditQueries(UntouchableEngine(), AuditEmitter(DownEngine(), spool=Spool(audit_env_unit)))
    with pytest.raises(ValueError):
        asyncio.run(queries.search(Filters()))


@pytest.mark.db
def test_filters_select_events_and_each_read_is_recorded(audit_env, clean_trail, owner_url, runtime_url):
    trace_id = "a" * 32
    first = Correlation(request_id="req-q1", trace_id=trace_id, run_id="run-q1", thread_id="thread-q1")
    second = Correlation(request_id="req-q2", trace_id="b" * 32)
    started = datetime.now(timezone.utc) - timedelta(minutes=5)

    async def work(queries, emitter):
        await emitter.record(tool_call_event(correlation=first))
        await emitter.record(tool_call_event(correlation=second, actor=Actor(agent_id="service:query_probe")))
        found = []
        for filters in (
            Filters(request_id="req-q1"),
            Filters(trace_id=trace_id),
            Filters(run_id="run-q1"),
            Filters(thread_id="thread-q1"),
            Filters(agent_id="service:query_probe"),
            Filters(request_id="req-q1", agent_id="service:query_probe"),
            Filters(request_id="req-q2", since=started, until=started + timedelta(hours=1)),
            Filters(request_id="req-q2", until=started),
        ):
            rows = await queries.search(filters)
            found.append([row["correlation"]["request_id"] for row in rows])
        return found

    found = run_queries(owner_url, runtime_url, audit_env / "spool", work)
    assert found == [["req-q1"], ["req-q1"], ["req-q1"], ["req-q1"], ["req-q2"], [], ["req-q2"], []]

    recorded = access_events(owner_url)
    assert len(recorded) == 8
    for event in recorded:
        assert event["actor"]["agent_id"] == "service:audit_query"
        assert event["action"]["arguments"]["hmac"]
        assert "req-q" not in event["raw"]  # only a keyed hash of the filters is stored


@pytest.mark.db
def test_lineage_follows_the_run_of_a_user_message(audit_env, clean_trail, owner_url, runtime_url):
    async def work(queries, emitter):
        digest = hash_text("book me a flight", purpose="user_prompt")
        prompted = Correlation(run_id="run-l1", user_prompt_ref=PromptRef(message_id="msg-1", content_hash=digest))
        events = [
            tool_call_event(correlation=prompted),
            tool_call_event(correlation=Correlation(run_id="run-l1")),
            tool_call_event(correlation=Correlation(run_id="run-other")),
        ]
        for event in events:
            await emitter.record(event)
        return await queries.lineage(digest)

    rows = run_queries(owner_url, runtime_url, audit_env / "spool", work)
    assert [row["correlation"]["run_id"] for row in rows] == ["run-l1", "run-l1"]
    assert len(access_events(owner_url)) == 1


# ---------------------------------------------------------------------------
# Reference action
# ---------------------------------------------------------------------------
def _event_count(owner_url):
    return query(owner_url, "SELECT count(*) AS n FROM audit.events")[0]["n"]


@pytest.mark.db
@pytest.mark.parametrize("value", [None, "false", "1"], ids=["unset", "false", "not-exactly-true"])
def test_the_reference_action_is_blocked_by_default(audit_env, clean_trail, owner_url, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("AUDIT_ALLOW_REFERENCE_ACTION", value)
    assert main(["reference_action"]) == 2
    assert _event_count(owner_url) == 0


@pytest.mark.db
def test_the_reference_action_runs_and_the_trail_verifies(
    audit_env, clean_trail, owner_url, signer_url, monkeypatch, capsys
):
    monkeypatch.setenv("AUDIT_ALLOW_REFERENCE_ACTION", "true")
    assert main(["reference_action", "--fail-audit"]) == 0
    assert '"business_change_committed": false' in capsys.readouterr().out
    assert _event_count(owner_url) == 0

    assert main(["reference_action", "--journeys", "2"]) == 0
    assert '"journeys": 2' in capsys.readouterr().out
    counts = query(owner_url, "SELECT stream, count(*) AS n FROM audit.events GROUP BY stream")
    assert {row["stream"]: row["n"] for row in counts} == {
        "orchestration": 4,
        "toolcall": 2,
        "approval": 4,
        "booking": 2,
    }

    key = new_key()
    assert sign(signer_url, key).problems == []
    report = verify(signer_url, ring_of(key))
    assert report.problems == []
    assert report.rows_checked >= 12
