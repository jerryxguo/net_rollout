"""MongoStore's interface in plain Python, so tests run fast and without Docker."""

from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from net_rollout.mongodb import duration_percentiles, new_device_run, now
from net_rollout.source_of_truth import Device, Policy
from net_rollout.state_machine import State, check_transition


def summarize_device_runs(device_runs: list[dict]) -> dict:
    """The same summary MongoStore computes with an aggregation."""
    by_state: dict[str, int] = {}
    by_error: dict[str, int] = {}
    durations = []
    for device_run in device_runs:
        by_state[device_run["state"]] = by_state.get(device_run["state"], 0) + 1
        if error := device_run.get("error"):
            by_error[error["kind"]] = by_error.get(error["kind"], 0) + 1
        if device_run.get("duration_ms") is not None:
            durations.append(device_run["duration_ms"])
    return {
        "devices": len(device_runs),
        "by_state": dict(sorted(by_state.items())),
        "by_error": dict(sorted(by_error.items())),
        "retries": sum(device_run.get("retries", 0) for device_run in device_runs),
        "duration_ms": duration_percentiles(durations),
    }


class MemoryStore:
    """Same interface as MongoStore, in plain Python, for fast tests."""

    def __init__(self, devices: Iterable[Device] = (), policies: Iterable[Policy] = ()) -> None:
        self._devices = {device.name: device for device in devices}
        self._policies = {policy.id: policy for policy in policies}
        self.runs: dict[str, dict] = {}
        self.device_runs: dict[tuple[str, str], dict] = {}
        self.events_log: list[dict] = []
        self.locks: dict[str, dict] = {}
        self.fail_writes = False  # simulate the database going away

    async def devices(self, names: list[str] | None = None) -> list[Device]:
        devices = [
            device for device in self._devices.values() if names is None or device.name in names
        ]
        return sorted(devices, key=lambda device: device.name)

    async def policy(self, policy_id: str) -> Policy | None:
        return self._policies.get(policy_id)

    async def create_run(self, run_document: dict) -> None:
        self.runs[run_document["_id"]] = dict(run_document)

    async def update_run(self, run_id: str, **fields: Any) -> None:
        self.runs[run_id].update(fields)

    async def run(self, run_id: str) -> dict | None:
        return self.runs.get(run_id)

    async def create_device_runs(self, run_id: str, devices: list[Device]) -> None:
        for device in devices:
            self.device_runs[(run_id, device.name)] = new_device_run(run_id, device)

    async def get_device_runs(self, run_id: str) -> list[dict]:
        return sorted(
            (
                device_run
                for (device_run_id, _), device_run in self.device_runs.items()
                if device_run_id == run_id
            ),
            key=lambda device_run: device_run["device"],
        )

    async def device_run(self, run_id: str, device_name: str) -> dict | None:
        return self.device_runs.get((run_id, device_name))

    async def transition(
        self,
        run_id: str,
        device_name: str,
        old: State,
        new: State,
        detail: str = "",
        **fields: Any,
    ) -> bool:
        check_transition(old, new)
        if self.fail_writes:
            raise ConnectionError("state store unavailable")
        device_run = self.device_runs[(run_id, device_name)]
        if device_run["state"] != old:
            return False
        moved_at = now()
        device_run.update(fields, state=new.value, updated_at=moved_at)
        device_run["history"].append(
            {"at": moved_at, "from": old.value, "to": new.value, "detail": detail}
        )
        return True

    async def add_event(self, event_document: dict) -> None:
        self.events_log.append(dict(event_document))

    async def events(
        self, run_id: str, device_name: str | None = None, limit: int = 1000
    ) -> list[dict]:
        matching_events = [
            event_document
            for event_document in self.events_log
            if event_document["run_id"] == run_id
            and (device_name is None or event_document.get("device") == device_name)
        ]
        return matching_events[-limit:]

    async def acquire_lock(
        self, name: str, owner: str, ttl_seconds: int = 7200, force: bool = False
    ) -> bool:
        lock = self.locks.get(name)
        if not force and lock and lock["expires_at"] > now() and lock["owner"] != owner:
            return False
        self.locks[name] = {"owner": owner, "expires_at": now() + timedelta(seconds=ttl_seconds)}
        return True

    async def release_lock(self, name: str, owner: str) -> None:
        if self.locks.get(name, {}).get("owner") == owner:
            del self.locks[name]

    async def summary(self, run_id: str) -> dict:
        return summarize_device_runs(await self.get_device_runs(run_id))
