"""Rollout with fake sessions: options, the read-only retry loop, and sessions always closed."""

import asyncio

import pytest

from net_rollout.audit import Audit
from net_rollout.errors import CommandRejected, ConnectionDropped, ConnectTimeout
from net_rollout.rollout import Options, Rollout
from net_rollout.source_of_truth import Device, Policy
from net_rollout.state_machine import State
from tests.memory_store import MemoryStore

DEVICE = Device("dev-001", "ios", "127.0.0.1")
POLICY = Policy("edge-v2", "PL-EDGE", ("198.51.100.0/24",))


class BgpFailsSession:
    """Opens and reads the config, then the session drops when BGP is read."""

    open_sessions = 0

    async def open(self) -> None:
        BgpFailsSession.open_sessions += 1

    async def get_config(self) -> list[str]:
        return ["hostname dev-001"]

    async def bgp_established(self) -> int:
        raise ConnectionDropped("session dropped: reading BGP")

    async def close(self) -> None:
        BgpFailsSession.open_sessions -= 1


class FakeSession:
    """Fails to open with the next error in a shared list, then reads a fixed config."""

    def __init__(self, open_errors: list[BaseException]) -> None:
        self.open_errors = open_errors

    async def open(self) -> None:
        if self.open_errors:
            raise self.open_errors.pop(0)

    async def get_config(self) -> list[str]:
        return ["hostname dev-001"]

    async def close(self) -> None:
        pass


def read_with(open_errors: list[BaseException], **options):
    """Run Rollout.read_config once. Returns (result or error, waits, connects, store)."""
    waits = []
    connects = []
    store = MemoryStore()

    async def record_wait(seconds: float) -> None:
        waits.append(seconds)

    def connect(device: Device) -> FakeSession:
        connects.append(device.name)
        return FakeSession(open_errors)

    rollout = Rollout(store, connect, Options(**options), sleep=record_wait)
    retry_count = {"retries": 0}

    async def read():
        return await rollout.read_config(DEVICE, Audit(store, "run-1"), retry_count)

    return asyncio.run(read()), waits, connects, store, retry_count


@pytest.mark.parametrize("field", ["retry_attempts", "confirm_minutes"])
def test_options_that_would_break_a_run_are_rejected(field):
    with pytest.raises(ValueError, match=field):
        Options(**{field: 0})


def test_a_failed_bgp_read_closes_the_session():
    async def go():
        BgpFailsSession.open_sessions = 0
        store = MemoryStore([DEVICE], [POLICY])
        rollout = Rollout(store, lambda device: BgpFailsSession(), Options())
        run_id = await rollout.apply("edge-v2")
        [device_run] = await store.get_device_runs(run_id)
        return device_run["state"]

    assert asyncio.run(go()) == State.UNREACHABLE
    assert BgpFailsSession.open_sessions == 0  # nothing left open


class TestReadRetries:
    def test_transient_then_success_with_growing_waits(self):
        result, waits, connects, store, retry_count = read_with(
            [TimeoutError(), TimeoutError()], retry_attempts=3, retry_base=1.0
        )
        _session, config = result
        assert config == ["hostname dev-001"] and len(connects) == 3
        assert 1.0 <= waits[0] <= 1.25 and 2.0 <= waits[1] <= 2.5
        assert retry_count["retries"] == 2
        retry_events = [event for event in store.events_log if event["event"] == "retry"]
        assert [event["error"]["kind"] for event in retry_events] == ["ConnectTimeout"] * 2

    def test_permanent_is_not_retried(self):
        open_errors = [CommandRejected("syntax"), TimeoutError()]
        with pytest.raises(CommandRejected):
            read_with(open_errors)
        assert len(open_errors) == 1  # only the first attempt ran

    def test_gives_up_after_the_last_attempt(self):
        open_errors = [TimeoutError() for _ in range(5)]
        with pytest.raises(ConnectTimeout):
            read_with(open_errors, retry_attempts=2)
        assert len(open_errors) == 3  # two attempts used two errors
