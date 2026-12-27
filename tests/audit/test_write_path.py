"""Write-path tests that need no database: context, argument rules, degrade decisions, spool safety, Merkle tree."""

import asyncio
import hashlib
import json

import pytest

from common.audit import chain
from common.audit.context import (
    AuditContext,
    bind_context,
    child_of,
    correlation_scope,
    current_context,
    event_from_context,
    require_context,
)
from common.audit.emitter import AuditEmitter, WriteStatus
from common.audit.errors import AuditSchemaError, AuditWriteError
from common.audit.models import Action, Authz, Correlation, Principal, Result
from common.audit.seal import merkle_root
from common.audit.spool import Spool
from tests.audit.helpers import (
    TENANT_ID,
    actor,
    booking_event,
    denied_event,
    hex64,
    tool_call_event,
    user_principal,
)


class DownEngine:
    def begin(self):
        raise ConnectionRefusedError("database is down")


class HangingEngine:
    def begin(self):
        class Hang:
            async def __aenter__(self):
                await asyncio.sleep(30)

            async def __aexit__(self, *_exc):
                return False

        return Hang()


class ClosedTx:
    def in_transaction(self):
        return False


def emitter_for(tmp_path, engine=None, **spool_options):
    return AuditEmitter(engine or DownEngine(), spool=Spool(tmp_path, **spool_options))


# ---------------------------------------------------------------------------
# Argument rules
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "event,kwargs",
    [
        pytest.param(booking_event(), {}, id="chained-without-tx"),
        pytest.param(booking_event(), {"tx": ClosedTx()}, id="chained-without-open-transaction"),
        pytest.param(booking_event(), {"tx": ClosedTx(), "fail_closed": False}, id="chained-cannot-degrade"),
        pytest.param(tool_call_event(), {"tx": ClosedTx()}, id="batch-with-tx"),
    ],
)
def test_wrong_use_of_tx_is_refused(tmp_path, event, kwargs):
    emitter = emitter_for(tmp_path)
    with pytest.raises(AuditWriteError):
        asyncio.run(emitter.record(event, **kwargs))
    assert emitter.spool.size() == (0, 0)


def test_record_many_refuses_batch_events(tmp_path):
    with pytest.raises(AuditWriteError):
        asyncio.run(emitter_for(tmp_path).record_many([tool_call_event()], tx=ClosedTx()))


def test_record_many_locks_streams_in_name_order_and_keeps_receipt_order(tmp_path, monkeypatch):
    locked = []

    async def fake_append(_tx, event):
        locked.append(event.stream)
        return {"record_hash": hex64(1), "seq": 1}

    monkeypatch.setattr(chain, "append", fake_append)
    events = [booking_event(), denied_event()]
    receipts = asyncio.run(emitter_for(tmp_path).record_many(events, tx=object()))
    assert locked == ["authority", "booking"]
    assert [receipt.event_id for receipt in receipts] == [event.event_id for event in events]


# ---------------------------------------------------------------------------
# Degrade and fail closed
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "event",
    [
        pytest.param(tool_call_event(event_type="audit.access"), id="access"),
        pytest.param(
            tool_call_event(authz=Authz(decision="allow", tool_class="state_changing")), id="state-changing-tool"
        ),
    ],
)
def test_access_and_state_changing_tool_calls_fail_closed(tmp_path, event):
    emitter = emitter_for(tmp_path)
    with pytest.raises(AuditWriteError):
        asyncio.run(emitter.record(event))
    assert emitter.spool.size() == (0, 0)


def test_a_hanging_database_times_out_and_spools(tmp_path):
    emitter = AuditEmitter(HangingEngine(), spool=Spool(tmp_path), write_timeout_seconds=0.05)
    receipt = asyncio.run(emitter.record(tool_call_event()))
    assert receipt.status is WriteStatus.SPOOLED
    assert emitter.spool.size()[0] == 1


def test_a_full_spool_counts_the_loss(tmp_path):
    emitter = emitter_for(tmp_path, max_files=1)
    assert asyncio.run(emitter.record(tool_call_event())).status is WriteStatus.SPOOLED
    assert asyncio.run(emitter.record(tool_call_event())).status is WriteStatus.LOST
    assert emitter.spool.lost_count == 1


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"outcome": "failed"}, id="edited-content"),
        pytest.param({"stream": "booking", "seq": 1, "prev_hash": "0" * 64}, id="planted-chained-row"),
    ],
)
def test_a_tampered_spool_file_is_quarantined_not_replayed(tmp_path, changes):
    spool = Spool(tmp_path)
    row = chain.build_row(tool_call_event())
    assert spool.put(row)
    (tmp_path / f"{row['id']}.json").write_text(json.dumps({**row, **changes}), encoding="utf-8")
    written = []

    async def write(item):
        written.append(item)

    result = asyncio.run(spool.drain(write))
    assert (result.replayed, result.quarantined, written) == (0, 1, [])
    assert len(list(tmp_path.glob("*.bad"))) == 1


# ---------------------------------------------------------------------------
# Merkle tree
# ---------------------------------------------------------------------------
def test_the_merkle_root_is_domain_separated_and_does_not_duplicate_the_odd_leaf():
    def digest(data):
        return hashlib.sha256(data).digest()

    first, second, third = (digest(b"\x00" + bytes.fromhex(hex64(n))) for n in (1, 2, 3))
    expected = digest(b"\x01" + digest(b"\x01" + first + second) + third)
    assert merkle_root([hex64(1), hex64(2), hex64(3)]) == expected.hex()
    assert merkle_root([hex64(1)]) == first.hex()
    assert merkle_root([hex64(1), hex64(2), hex64(3)]) != merkle_root([hex64(1), hex64(2), hex64(3), hex64(3)])
    with pytest.raises(ValueError):
        merkle_root([])


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------
def make_context(request_id, principal=None):
    return AuditContext(
        actor=actor(), principal=principal or user_principal(), correlation=Correlation(request_id=request_id)
    )


def build_from_context():
    return event_from_context(
        "tool_call",
        "success",
        action=Action(server="flight", tool="search_flights", operation="search"),
        result=Result(status="ok"),
    )


def test_context_is_restored_and_lineage_is_scoped():
    assert current_context() is None
    with pytest.raises(AuditSchemaError):
        require_context()
    parent = denied_event()
    with bind_context(make_context("req-a")):
        with correlation_scope(step_id="s1"), child_of(parent.event_id):
            inner = build_from_context()
        outer = build_from_context()
    assert current_context() is None
    assert inner.correlation.step_id == "s1"
    assert inner.correlation.parent_event_id == str(parent.event_id)
    assert outer.correlation.step_id is None and outer.correlation.parent_event_id is None


def test_an_invalid_correlation_change_does_not_echo_the_value():
    with bind_context(make_context("req-a")):
        with pytest.raises(AuditSchemaError) as error:
            with correlation_scope(step_id="someone@example.com"):
                pass
    assert "someone" not in str(error.value)


def test_concurrent_tasks_do_not_see_each_others_context():
    other = Principal(kind="user", user_id="usr_" + "b" * 32, tenant_id=TENANT_ID)

    async def scenario():
        both_bound = asyncio.Barrier(2)

        async def request(request_id, principal):
            with bind_context(make_context(request_id, principal)):
                await both_bound.wait()
                with correlation_scope(step_id=f"step-{request_id}"):
                    await asyncio.sleep(0)
                    return build_from_context()

        with bind_context(make_context("req-parent")):
            events = await asyncio.gather(request("req-a", user_principal()), request("req-b", other))
            return events, require_context()

    (first, second), parent = asyncio.run(scenario())
    assert (first.correlation.request_id, first.correlation.step_id) == ("req-a", "step-req-a")
    assert (second.correlation.request_id, second.correlation.step_id) == ("req-b", "step-req-b")
    assert first.principal == user_principal() and second.principal == other
    assert parent.correlation.request_id == "req-parent" and parent.correlation.step_id is None
