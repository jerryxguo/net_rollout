"""Rollout with fake sessions: options, and sessions always closed."""

import asyncio

import pytest

from net_rollout.errors import ConnectionDropped
from net_rollout.models import Device, Policy, State
from net_rollout.rollout import Options, Rollout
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


@pytest.mark.parametrize("field", ["retry_attempts", "confirm_minutes"])
def test_options_that_would_break_a_run_are_rejected(field):
    with pytest.raises(ValueError, match=field):
        Options(**{field: 0})


def test_a_failed_bgp_read_closes_the_session():
    async def go():
        BgpFailsSession.open_sessions = 0
        store = MemoryStore([DEVICE], [POLICY])
        rollout = Rollout(store, lambda device: BgpFailsSession(), Options(probe=False))
        run_id = await rollout.apply("edge-v2")
        [device_run] = await store.get_device_runs(run_id)
        return device_run["state"]

    assert asyncio.run(go()) == State.UNREACHABLE
    assert BgpFailsSession.open_sessions == 0  # nothing left open
