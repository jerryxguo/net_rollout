"""Start a small real-SSH lab and a rollout against it, inside the test's event loop."""

import asyncio
from dataclasses import dataclass

from net_lab.device import Device as LabDevice
from net_lab.server import STATS, build_lab, start_lab
from net_rollout.device_ssh import session_for
from net_rollout.rollout import Options, Rollout
from net_rollout.source_of_truth import Device, Policy
from tests.memory_store import MemoryStore

INITIAL = ["198.51.100.0/24", "192.0.2.0/24"]
TARGET = ["198.51.100.0/24", "203.0.113.0/24", "100.64.10.0/24"]
POLICY = Policy("edge-v2", "PL-EDGE", tuple(TARGET))


async def no_wait(_seconds):
    await asyncio.sleep(0)


@dataclass
class Lab:
    devices: dict[str, LabDevice]
    initial: dict[str, list[str]]
    store: MemoryStore
    rollout: Rollout
    servers: list

    def config(self, name: str) -> set[str]:
        return set(self.devices[name].config)

    def untouched(self, name: str) -> bool:
        return self.config(name) == set(self.initial[name])

    def on_target(self, name: str) -> bool:
        cfg = self.devices[name].config
        return all(p in " ".join(cfg) for p in TARGET) and "192.0.2.0/24" not in " ".join(cfg)

    async def close(self):
        for s in self.servers:
            s.close()
        for d in self.devices.values():
            d.cancel_rollback_timer()


async def make_lab(
    count: int = 12,
    faults: dict | None = None,
    compliant=(),
    junos_every: int = 4,
    minute_seconds: float = 60.0,
    # Generous, so a busy machine does not time out a healthy device. Tests whose devices
    # time out on purpose pass a short one, so they do not wait.
    connect_timeout: float = 2.0,
    **opts,
) -> Lab:
    STATS.update(active=0, peak=0)
    scenario = {
        "devices": count,
        "junos_every": junos_every,
        "initial_prefixes": INITIAL,
        "target_prefixes": TARGET,
        "compliant": list(compliant),
        "faults": faults or {},
        "minute_seconds": minute_seconds,
    }
    lab_devices = build_lab(scenario)
    servers, ports = await start_lab(lab_devices)
    inventory = [Device(d.name, d.platform, "127.0.0.1", ports[d.name]) for d in lab_devices]
    store = MemoryStore(inventory, [POLICY])
    options = Options(**{"canary": 2, "concurrency": 4, "retry_base": 0.01, **opts})
    rollout = Rollout(
        store,
        lambda d: session_for(
            d, "netops", "changeme", connect_timeout=connect_timeout, command_timeout=5
        ),
        options,
        sleep=no_wait,
    )
    return Lab(
        {d.name: d for d in lab_devices},
        {d.name: list(d.config) for d in lab_devices},
        store,
        rollout,
        servers,
    )


def states(rows: list[dict]) -> dict[str, str]:
    return {r["device"]: r["state"] for r in rows}
