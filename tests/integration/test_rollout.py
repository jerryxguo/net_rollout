"""End to end over real SSH: the rollout against virtual IOS and Junos devices.

Devices are dev-001 .. dev-NNN. Every 4th one (dev-004, dev-008 ...) is Junos.
"""

import asyncio
import json

import pytest

from net_lab.server import STATS
from net_rollout.rollout import Rollout
from net_rollout.state_machine import State
from tests.lab import make_lab, states


def run(coro):
    return asyncio.run(coro)


async def _apply(lab, devices=None):
    run_id = await lab.rollout.apply("edge-v2", devices)
    return run_id, await lab.store.run(run_id), states(await lab.store.get_device_runs(run_id))


# ---- 1. pre-flight and idempotency ----------------------------------------------


def test_happy_path_then_rerun_changes_nothing():
    async def go():
        lab = await make_lab(12, compliant=["dev-005"])
        try:
            _, run1, s1 = await _apply(lab)
            assert run1["status"] == "COMPLETED"
            assert run1["preflight"]["compliant"] == ["dev-005"]
            assert s1["dev-005"] == State.SKIPPED_COMPLIANT
            assert sum(v == State.VERIFIED for v in s1.values()) == 11
            assert all(lab.on_target(n) for n in lab.devices)

            _, run2, s2 = await _apply(lab)  # run it again
            assert run2["status"] == "COMPLETED"
            assert set(s2.values()) == {State.SKIPPED_COMPLIANT}
        finally:
            await lab.close()

    run(go())


def test_plan_changes_nothing():
    async def go():
        lab = await make_lab(6)
        try:
            run_id = await lab.rollout.plan("edge-v2")
            run_document = await lab.store.run(run_id)
            device_states = states(await lab.store.get_device_runs(run_id))
            assert run_document["status"] == "PLANNED" and device_states == {}
            assert len(run_document["preflight"]["needs_change"]) == 6
            assert all(lab.untouched(device_name) for device_name in lab.devices)
        finally:
            await lab.close()

    run(go())


def test_plan_aborts_on_auth_failure_like_apply():
    async def go():
        lab = await make_lab(4, faults={"dev-002": {"refuse_auth": True}})
        try:
            run_id = await lab.rollout.plan("edge-v2")
            run_document = await lab.store.run(run_id)
            assert run_document["status"] == "ABORTED"
            assert "authentication fails" in run_document["abort_reasons"][0]
        finally:
            await lab.close()

    run(go())


def test_preflight_aborts_before_any_change_on_auth_failure():
    async def go():
        lab = await make_lab(8, faults={"dev-006": {"refuse_auth": True}})
        try:
            _, run_doc, s = await _apply(lab)
            assert run_doc["status"] == "ABORTED" and s == {}
            assert "authentication fails" in run_doc["abort_reasons"][0]
            assert all(lab.untouched(n) for n in lab.devices)
        finally:
            await lab.close()

    run(go())


def test_preflight_gate_on_unreachable_devices():
    async def go():
        lab = await make_lab(6, faults={"dev-003": {"timeout_connects": 99}}, connect_timeout=0.5)
        try:
            _, run_doc, _ = await _apply(lab)
            assert run_doc["status"] == "ABORTED"
        finally:
            await lab.close()

        # Allowed one unreachable device: the rest go ahead, that one is recorded.
        lab = await make_lab(
            6,
            faults={"dev-003": {"timeout_connects": 99}},
            max_unreachable=1,
            failure_threshold=2,
            connect_timeout=0.5,
        )
        try:
            _, run_doc, s = await _apply(lab)
            assert run_doc["status"] == "COMPLETED"
            assert s["dev-003"] == State.UNREACHABLE and lab.untouched("dev-003")
            assert sum(v == State.VERIFIED for v in s.values()) == 5
        finally:
            await lab.close()

    run(go())


# ---- 2. concurrency with a limit ---------------------------------------------------


def test_concurrency_limit_is_respected():
    async def go():
        lab = await make_lab(
            30, faults={f"dev-{i:03d}": {"latency": 0.01} for i in range(1, 31)}, concurrency=4
        )
        try:
            _, run_doc, _ = await _apply(lab)
            assert run_doc["status"] == "COMPLETED"
            assert 2 <= STATS["peak"] <= 4
        finally:
            await lab.close()

    run(go())


# ---- 3. transient vs permanent errors, circuit breaker ---------------------------


def test_transient_timeout_is_retried_with_backoff():
    async def go():
        # Five logins time out. Pre-flight's three attempts use up three, and one unreachable
        # device is allowed, so the rollout reaches dev-003 with two timeouts left to retry.
        lab = await make_lab(
            4,
            faults={"dev-003": {"timeout_connects": 5}},
            max_unreachable=1,
            connect_timeout=0.5,
        )
        try:
            run_id, run_document, device_states = await _apply(lab)
            assert run_document["preflight"]["unreachable"] == {"dev-003": "timed out"}
            assert run_document["status"] == "COMPLETED"
            assert device_states["dev-003"] == State.VERIFIED
            device_run = await lab.store.device_run(run_id, "dev-003")
            assert device_run["retries"] == 2
            retry_events = [
                event
                for event in await lab.store.events(run_id, "dev-003")
                if event["event"] == "retry"
            ]
            # Two retries in pre-flight, then two in the rollout.
            error_kinds = [retry_event["error"]["kind"] for retry_event in retry_events]
            assert error_kinds == ["ConnectTimeout"] * 4
        finally:
            await lab.close()

    run(go())


def test_syntax_rejection_trips_the_breaker_even_with_a_high_threshold():
    async def go():
        # dev-006 accepts the first new line, then rejects the second: half changed.
        lab = await make_lab(
            12,
            faults={"dev-006": {"reject_pattern": "100.64.10.0"}},
            failure_threshold=5,
            concurrency=1,
        )
        try:
            _, run_doc, s = await _apply(lab)
            assert run_doc["status"] == "HALTED"
            assert "permanent error on dev-006" in run_doc["breaker"]["reason"]
            assert s["dev-006"] == State.ROLLED_BACK and lab.untouched("dev-006")
            for i in range(7, 13):
                assert s[f"dev-{i:03d}"] == State.NOT_STARTED
                assert lab.untouched(f"dev-{i:03d}")
        finally:
            await lab.close()

    run(go())


# ---- 4. a device drops its session halfway through the change ---------------------


def test_device_drops_mid_change_is_restored_and_the_rollout_halts():
    async def go():
        lab = await make_lab(20, faults={"dev-011": {"drop_after_lines": 1}}, concurrency=3)
        try:
            run_id, run_doc, s = await _apply(lab)
            assert run_doc["status"] == "HALTED"
            assert s["dev-011"] == State.ROLLED_BACK
            assert lab.untouched("dev-011")  # exactly the snapshot again, nothing half done

            row = await lab.store.device_run(run_id, "dev-011")
            path = [h["to"] for h in row["history"]]
            assert path == [
                "PENDING",
                "SNAPSHOT_TAKEN",
                "APPLYING",
                "FAILED",
                "ROLLING_BACK",
                "ROLLED_BACK",
            ]
            assert row["error"]["kind"] == "ConnectionDropped"
            assert "restored" in row["history"][-1]["detail"]

            # Nothing is left in an unknown state, and nothing new started after the trip.
            assert not {State.APPLYING, State.APPLIED, State.FAILED} & set(s.values())
            not_started = [n for n, v in s.items() if v == State.NOT_STARTED]
            assert not_started and all(lab.untouched(n) for n in not_started)
            for n, v in s.items():
                if v == State.VERIFIED:
                    assert lab.on_target(n)
        finally:
            await lab.close()

    run(go())


def test_resume_after_the_halt_finishes_the_rollout():
    async def go():
        lab = await make_lab(20, faults={"dev-011": {"drop_after_lines": 1}}, concurrency=3)
        try:
            run_id, _, _ = await _apply(lab)
            await lab.rollout.resume(run_id, retry_failed=True)  # the fault fired once, it is gone
            run_doc = await lab.store.run(run_id)
            s = states(await lab.store.get_device_runs(run_id))
            assert run_doc["status"] == "COMPLETED"
            assert set(s.values()) == {State.VERIFIED}
            assert all(lab.on_target(n) for n in lab.devices)
        finally:
            await lab.close()

    run(go())


def test_bgp_drop_after_change_fails_verification_and_rolls_back():
    async def go():
        lab = await make_lab(
            6, faults={"dev-003": {"bgp_drop_pattern": "203.0.113.0"}}, concurrency=1
        )
        try:
            run_id, run_doc, s = await _apply(lab)
            assert s["dev-003"] == State.ROLLED_BACK and lab.untouched("dev-003")
            assert lab.devices["dev-003"].bgp_established() == 4
            row = await lab.store.device_run(run_id, "dev-003")
            assert row["error"]["kind"] == "VerificationFailed"
            assert "BGP neighbours dropped from 4 to 0" in row["error"]["message"]
        finally:
            await lab.close()

    run(go())


def test_junos_drop_mid_change_leaves_the_device_unchanged():
    async def go():
        lab = await make_lab(4, faults={"dev-004": {"drop_after_lines": 1}})
        try:
            run_id, _, s = await _apply(lab)
            assert s["dev-004"] == State.ROLLED_BACK and lab.untouched("dev-004")
            row = await lab.store.device_run(run_id, "dev-004")
            assert "already matches the snapshot" in row["history"][-1]["detail"]
        finally:
            await lab.close()

    run(go())


def test_junos_drop_after_commit_confirmed_is_restored():
    async def go():
        lab = await make_lab(4, faults={"dev-004": {"drop_after_commit": True}}, minute_seconds=0.5)
        try:
            _, _, s = await _apply(lab)
            assert s["dev-004"] == State.ROLLED_BACK
            await asyncio.sleep(0.8)  # past the confirm window: still the old config
            assert lab.untouched("dev-004")
        finally:
            await lab.close()

    run(go())


def test_state_store_failure_stops_changes():
    async def go():
        lab = await make_lab(6, concurrency=2)
        try:
            lab.store.fail_writes = True
            with pytest.raises(ConnectionError):
                await lab.rollout.apply("edge-v2")
            assert all(lab.untouched(n) for n in lab.devices)
        finally:
            await lab.close()

    run(go())


# ---- crash recovery: the orchestrator itself dies mid-change -----------------------


@pytest.mark.parametrize(
    "device_has,expected",
    [
        ("half", State.ROLLED_BACK),  # restored to the snapshot
        ("full", State.VERIFIED),  # the change had finished; just record it
        ("none", State.VERIFIED),  # nothing happened; apply it now
    ],
)
def test_resume_settles_a_device_left_in_applying(device_has, expected):
    async def go():
        lab = await make_lab(3)
        try:
            dev = lab.devices["dev-001"]
            snapshot = list(dev.config)
            store = lab.store
            await store.create_run({"_id": "crashed", "policy_id": "edge-v2", "status": "RUNNING"})
            await store.create_device_runs("crashed", await store.devices())
            await store.transition(
                "crashed",
                "dev-001",
                State.PENDING,
                State.SNAPSHOT_TAKEN,
                snapshot=snapshot,
                bgp_before=4,
            )
            await store.transition("crashed", "dev-001", State.SNAPSHOT_TAKEN, State.APPLYING)
            if device_has == "half":
                dev.config.append("ip prefix-list PL-EDGE seq 20 permit 203.0.113.0/24")
            elif device_has == "full":
                dev.config = [c for c in dev.config if "PL-EDGE" not in c] + [
                    "ip prefix-list PL-EDGE seq 10 permit 198.51.100.0/24",
                    "ip prefix-list PL-EDGE seq 20 permit 203.0.113.0/24",
                    "ip prefix-list PL-EDGE seq 30 permit 100.64.10.0/24",
                ]

            await lab.rollout.resume("crashed")
            s = states(await store.get_device_runs("crashed"))
            assert s["dev-001"] == expected
            if expected == State.ROLLED_BACK:
                assert set(dev.config) == set(snapshot)
            else:
                assert lab.on_target("dev-001")
        finally:
            await lab.close()

    run(go())


def test_operator_rolls_back_the_whole_run():
    async def go():
        lab = await make_lab(8)
        try:
            run_id, _, _ = await _apply(lab)
            await lab.rollout.rollback_run(run_id)
            run_doc = await lab.store.run(run_id)
            s = states(await lab.store.get_device_runs(run_id))
            assert run_doc["status"] == "ROLLED_BACK"
            assert set(s.values()) == {State.ROLLED_BACK}
            assert all(lab.untouched(n) for n in lab.devices)
        finally:
            await lab.close()

    run(go())


# ---- 5. audit trail --------------------------------------------------------------


def test_audit_events_are_structured_and_complete():
    async def go():
        lab = await make_lab(10, faults={"dev-007": {"drop_after_lines": 1}}, concurrency=2)
        try:
            run_id, _, _ = await _apply(lab)
            events = await lab.store.events(run_id)
            kinds = {e["event"] for e in events}
            assert {
                "run_started",
                "preflight",
                "wave_started",
                "device_state",
                "breaker_tripped",
                "run_finished",
            } <= kinds
            for e in events:
                json.dumps(e, default=str)  # every event is valid JSON
                assert e["run_id"] == run_id and "ts" in e
            trip = next(e for e in events if e["event"] == "breaker_tripped")
            assert trip["device"] == "dev-007"
            failed = [e for e in events if e.get("device") == "dev-007" and e.get("error")]
            assert failed[0]["error"]["kind"] == "ConnectionDropped"
        finally:
            await lab.close()

    run(go())


def test_resume_refuses_a_run_whose_policy_is_gone():
    async def go():
        lab = await make_lab(2)
        try:
            await lab.store.create_run(
                {"_id": "orphan", "policy_id": "deleted", "status": "HALTED"}
            )
            with pytest.raises(ValueError, match="no policy 'deleted'"):
                await lab.rollout.resume("orphan")
        finally:
            await lab.close()

    run(go())


async def _crashed_run_with_dev_001_half_applied(lab) -> list[str]:
    """A run whose process died while dev-001 was APPLYING. Returns dev-001's snapshot."""
    device = lab.devices["dev-001"]
    snapshot = list(device.config)
    store = lab.store
    await store.create_run({"_id": "crashed", "policy_id": "edge-v2", "status": "RUNNING"})
    await store.create_device_runs("crashed", await store.devices())
    await store.transition(
        "crashed",
        "dev-001",
        State.PENDING,
        State.SNAPSHOT_TAKEN,
        snapshot=snapshot,
        bgp_before=4,
    )
    await store.transition("crashed", "dev-001", State.SNAPSHOT_TAKEN, State.APPLYING)
    device.config.append("ip prefix-list PL-EDGE seq 20 permit 203.0.113.0/24")
    return snapshot


def test_resume_cannot_settle_an_unreachable_device_so_the_run_needs_attention():
    async def go():
        lab = await make_lab(3)
        try:
            await _crashed_run_with_dev_001_half_applied(lab)
            lab.devices["dev-001"].faults.refuse_auth = True  # and now nobody can log in
            await lab.rollout.resume("crashed")
            run_document = await lab.store.run("crashed")
            device_states = states(await lab.store.get_device_runs("crashed"))
            assert device_states["dev-001"] == State.APPLYING  # still unknown
            assert run_document["status"] == "NEEDS_ATTENTION"  # not COMPLETED
        finally:
            await lab.close()

    run(go())


def test_a_rollback_that_fails_on_one_device_needs_attention():
    async def go():
        lab = await make_lab(4)
        try:
            run_id, _, _ = await _apply(lab)
            lab.devices["dev-003"].faults.refuse_auth = True
            await lab.rollout.rollback_run(run_id)
            run_document = await lab.store.run(run_id)
            device_states = states(await lab.store.get_device_runs(run_id))
            assert device_states["dev-003"] == State.ROLLBACK_FAILED
            assert run_document["status"] == "NEEDS_ATTENTION"  # not ROLLED_BACK
        finally:
            await lab.close()

    run(go())


def _second_process(lab) -> Rollout:
    return Rollout(lab.store, lab.rollout.connect, lab.rollout.options, sleep=lab.rollout.sleep)


def test_a_second_process_cannot_resume_a_run_another_process_is_driving():
    async def go():
        lab = await make_lab(4, concurrency=1, canary=0)
        try:
            for device in lab.devices.values():
                device.faults.latency = 0.05  # slow enough to still be running below
            live_apply = asyncio.create_task(lab.rollout.apply("edge-v2"))
            while not lab.store.runs:
                await asyncio.sleep(0.01)
            [run_id] = lab.store.runs
            with pytest.raises(RuntimeError, match="--force"):
                await _second_process(lab).resume(run_id)
            await live_apply
            assert (await lab.store.run(run_id))["status"] == "COMPLETED"
            assert not [e for e in await lab.store.events(run_id) if e["event"] == "run_resumed"]
        finally:
            await lab.close()

    run(go())


def test_force_takes_the_lock_from_a_crashed_process_and_says_so():
    async def go():
        lab = await make_lab(3)
        try:
            snapshot = await _crashed_run_with_dev_001_half_applied(lab)
            assert await lab.store.acquire_lock("rollout", lab.rollout.lock_owner)  # then died
            second = _second_process(lab)
            await second.resume("crashed", force=True)
            device_states = states(await lab.store.get_device_runs("crashed"))
            assert device_states["dev-001"] == State.ROLLED_BACK
            assert set(lab.devices["dev-001"].config) == set(snapshot)
            forced = [e for e in await lab.store.events("crashed") if e["event"] == "lock_forced"]
            assert [e["owner"] for e in forced] == [second.lock_owner]
            assert "rollout" not in lab.store.locks  # released when the resume finished
        finally:
            await lab.close()

    run(go())
