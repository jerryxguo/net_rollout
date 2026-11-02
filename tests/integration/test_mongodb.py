"""MongoStore against a real MongoDB. Skipped unless NET_ROLLOUT_TEST_MONGO_URL is set."""

import asyncio
import os
import uuid

import pytest

from net_rollout.mongodb import MongoStore
from net_rollout.source_of_truth import Device, Policy
from net_rollout.state_machine import State
from tests.lab import POLICY, make_lab, states

URL = os.environ.get("NET_ROLLOUT_TEST_MONGO_URL")
pytestmark = [
    pytest.mark.mongo,
    pytest.mark.skipif(not URL, reason="set NET_ROLLOUT_TEST_MONGO_URL"),
]


def run(coro):
    return asyncio.run(coro)


async def fresh_store() -> MongoStore:
    store = MongoStore(URL, f"net_rollout_test_{uuid.uuid4().hex[:8]}")
    await store.ensure_indexes()
    return store


async def drop(store: MongoStore):
    await store.client.drop_database(store.db.name)
    await store.close()


def test_transition_is_atomic_and_keeps_history():
    async def go():
        store = await fresh_store()
        try:
            await store.create_device_runs("r1", [Device("dev-001", "ios", "h")])
            ok = await store.transition(
                "r1", "dev-001", State.PENDING, State.SNAPSHOT_TAKEN, "saved", snapshot=["a"]
            )
            stale = await store.transition("r1", "dev-001", State.PENDING, State.UNREACHABLE)
            row = await store.device_run("r1", "dev-001")
            assert ok and not stale  # the second writer loses; no double processing
            assert row["state"] == "SNAPSHOT_TAKEN" and row["snapshot"] == ["a"]
            assert [h["to"] for h in row["history"]] == ["PENDING", "SNAPSHOT_TAKEN"]
        finally:
            await drop(store)

    run(go())


def test_lock_allows_one_owner():
    async def go():
        store = await fresh_store()
        try:
            assert await store.acquire_lock("rollout", "run-a")
            assert not await store.acquire_lock("rollout", "run-b")
            await store.release_lock("rollout", "run-a")
            assert await store.acquire_lock("rollout", "run-b")
        finally:
            await drop(store)

    run(go())


def test_source_of_truth_round_trip():
    async def go():
        store = await fresh_store()
        try:
            await store.upsert_device(Device("dev-002", "junos", "lab", 10002, "dc1"))
            await store.upsert_policy(Policy("p", "PL-EDGE", ("10.0.0.0/24",)))
            assert (await store.devices())[0].platform == "junos"
            assert (await store.policy("p")).prefixes == ("10.0.0.0/24",)
        finally:
            await drop(store)

    run(go())


def test_an_empty_device_list_means_no_devices():
    async def go():
        store = await fresh_store()
        try:
            await store.upsert_device(Device("dev-001", "ios", "lab", 10001))
            assert await store.devices([]) == []  # not every device in the inventory
            assert len(await store.devices()) == 1
        finally:
            await drop(store)

    run(go())


def test_events_limit_keeps_the_newest_in_time_order():
    async def go():
        store = await fresh_store()
        try:
            for event_number in range(5):
                await store.add_event(
                    {"ts": event_number, "run_id": "run-1", "event": f"event-{event_number}"}
                )
            newest = await store.events("run-1", limit=2)
            assert [event["event"] for event in newest] == ["event-3", "event-4"]
        finally:
            await drop(store)

    run(go())


def test_full_rollout_recorded_in_mongo():
    """The real rollout, the real lab and the real store together."""

    async def go():
        lab = await make_lab(10, faults={"dev-006": {"drop_after_lines": 1}}, concurrency=3)
        store = await fresh_store()
        try:
            for name, dev in lab.devices.items():
                inv = next(d for d in await lab.store.devices() if d.name == name)
                await store.upsert_device(Device(name, dev.platform, inv.host, inv.port))
            await store.upsert_policy(POLICY)
            lab.rollout.store = store
            run_id = await lab.rollout.apply("edge-v2")
            run_doc = await store.run(run_id)
            s = states(await store.get_device_runs(run_id))
            summary = await store.summary(run_id)
            assert run_doc["status"] == "HALTED" and s["dev-006"] == "ROLLED_BACK"
            assert summary["by_error"] == {"ConnectionDropped": 1}
            assert summary["devices"] == 10 and sum(summary["by_state"].values()) == 10
            assert len(await store.events(run_id, "dev-006")) >= 5
        finally:
            await lab.close()
            await drop(store)

    run(go())
