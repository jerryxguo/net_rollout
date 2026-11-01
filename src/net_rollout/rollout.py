"""The rollout: one policy, many devices, never more damage than one device.

One device goes through these steps:

  read-only phase   connect, snapshot, BGP baseline        retry with back-off is safe here
  idempotency       diff live against desired              no diff: skip the device
  write the backup  save snapshot to the store             before any change
  change            send only the diff                     no blind retry from here on
  verify            read back, diff again, BGP check       "accepted" is not "correct"
  confirm           junos: commit; ios: nothing
  on any failure    reconnect, read, restore the snapshot  the compensating transaction

Across devices: a canary wave first, then a pool of workers with a fixed limit.
The circuit breaker stops new devices from starting. In-flight devices finish.
"""

import asyncio
import logging
import socket
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any, TypedDict

from net_rollout.audit import Audit
from net_rollout.circuit_breaker import CircuitBreaker
from net_rollout.config_diff import commands, plan_change, plan_restore, recovery_action, verify
from net_rollout.device_ssh import SESSION_CLASSES, Session
from net_rollout.errors import NetworkError, VerificationFailed, classify
from net_rollout.intent import lint, render, scope, validate_policy
from net_rollout.models import NEEDS_A_PERSON, UNKNOWN, Device, Policy, RunStatus, State
from net_rollout.mongodb import RolloutStore, now
from net_rollout.retry import backoff_delay

log = logging.getLogger(__name__)
LOCK = "rollout"


class PreflightCounts(TypedDict):
    problems: int
    needs_change: int
    compliant: int
    unreachable: int
    auth_failed: int


@dataclass
class Options:
    """How a rollout runs. The defaults are the safe ones."""

    concurrency: int = 20  # devices changed at the same time
    canary: int = 5  # devices changed one by one before the rest
    failure_threshold: int = 1  # failed devices before the breaker trips
    confirm_minutes: int = 2  # junos "commit confirmed" window
    retry_attempts: int = 3
    retry_base: float = 0.5  # seconds; doubles each attempt, plus jitter
    probe: bool = True  # pre-flight: connect to every device read-only first
    max_unreachable: int = 0  # pre-flight gate
    dry_run: bool = False

    def __post_init__(self) -> None:
        # Fewer than one attempt would mean no device is ever read.
        if self.retry_attempts < 1:
            raise ValueError(f"retry_attempts must be at least 1, got {self.retry_attempts}")
        # 0 would mean a plain "commit": no automatic rollback if we lose the device.
        if self.confirm_minutes < 1:
            raise ValueError(f"confirm_minutes must be at least 1, got {self.confirm_minutes}")


def _error_fields(network_error: NetworkError) -> dict:
    return {
        "kind": network_error.kind,
        "permanent": network_error.permanent,
        "message": str(network_error),
    }


def _final_status(summary: dict, otherwise: RunStatus) -> RunStatus:
    """NEEDS_ATTENTION if any device may be half changed or could not be restored."""
    if any(summary["by_state"].get(state, 0) for state in NEEDS_A_PERSON):
        return RunStatus.NEEDS_ATTENTION
    return otherwise


class Rollout:
    """Applies a policy to devices, records every step, and restores what fails."""

    def __init__(
        self,
        store: RolloutStore,
        connect: Callable[[Device], Session],
        options: Options | None = None,
        sleep: Callable[[float], Awaitable] = asyncio.sleep,
    ) -> None:
        self.store = store
        self.connect = connect
        self.options = options or Options()
        self.sleep = sleep
        # Unique to this process. With the run id as the owner, a second process resuming
        # the same run would get the lock and change devices the first one is changing.
        self.lock_owner = f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"

    # ---- helpers ------------------------------------------------------------

    async def _acquire_lock(self, audit: Audit, force: bool) -> None:
        if not await self.store.acquire_lock(LOCK, self.lock_owner, force=force):
            raise RuntimeError(
                "another rollout holds the lock. If that process has crashed, "
                "run again with --force"
            )
        if force:
            await audit.emit("lock_forced", owner=self.lock_owner)

    async def _connect_and_read(self, device: Device) -> tuple[Session, list[str]]:
        session = self.connect(device)
        await session.open()
        try:
            return session, await session.get_config()
        except BaseException:
            await session.close()
            raise

    async def _read(
        self, device: Device, audit: Audit, retry_count: dict[str, int]
    ) -> tuple[Session, list[str]]:
        """Connect and read the config. Read-only, so transient errors are retried."""
        attempts = self.options.retry_attempts
        for attempt in range(1, attempts + 1):
            try:
                return await self._connect_and_read(device)
            except Exception as read_error:
                network_error = classify(read_error)  # our own bugs are raised as they are
                if network_error.permanent or attempt == attempts:
                    raise network_error from read_error
                delay = backoff_delay(attempt, self.options.retry_base)
                retry_count["retries"] = retry_count.get("retries", 0) + 1
                await audit.emit(
                    "retry",
                    device.name,
                    attempt=attempt,
                    wait_s=round(delay, 2),
                    error=_error_fields(network_error),
                )
                await self.sleep(delay)
        raise AssertionError("unreachable")

    async def _move(
        self,
        audit: Audit,
        run_id: str,
        device_name: str,
        old: State,
        new: State,
        detail: str = "",
        **fields: Any,
    ) -> None:
        if not await self.store.transition(run_id, device_name, old, new, detail, **fields):
            raise RuntimeError(f"{device_name}: expected state {old}, someone else moved it")
        error_field = {"error": fields["error"]} if "error" in fields else {}
        await audit.emit(
            "device_state",
            device_name,
            **{"from": old.value, "to": new.value},
            detail=detail,
            **error_field,
        )

    # ---- pre-flight -----------------------------------------------------------

    async def preflight(
        self, policy: Policy, devices: list[Device], audit: Audit
    ) -> dict[str, Any]:
        """Check the policy, then read every device: which need the change, and which fail."""
        report: dict[str, Any] = {
            "problems": validate_policy(policy),
            "needs_change": [],
            "compliant": [],
            "unreachable": {},
            "auth_failed": {},
        }
        for platform in sorted({device.platform for device in devices}):
            if platform not in SESSION_CLASSES:
                report["problems"].append(f"no driver for platform {platform}")
            else:
                report["problems"] += lint(render(policy, platform), platform)
        if report["problems"] or not self.options.probe:
            return report

        semaphore = asyncio.Semaphore(self.options.concurrency)

        async def probe(device: Device) -> None:
            async with semaphore:
                try:
                    session, live = await self._read(device, audit, {})
                    await session.close()
                except NetworkError as network_error:
                    bucket = "auth_failed" if network_error.permanent else "unreachable"
                    report[bucket][device.name] = str(network_error)
                    return
                plan = plan_change(
                    live, render(policy, device.platform), scope(policy, device.platform)
                )
                report["compliant" if plan.empty else "needs_change"].append(device.name)

        await asyncio.gather(*(probe(device) for device in devices))
        report["needs_change"].sort()
        report["compliant"].sort()
        return report

    def _gate(self, report: dict) -> list[str]:
        reasons = list(report["problems"])
        if report["auth_failed"]:
            reasons.append(f"authentication fails on {sorted(report['auth_failed'])}")
        if len(report["unreachable"]) > self.options.max_unreachable:
            reasons.append(
                f"{len(report['unreachable'])} device(s) unreachable "
                f"(allowed {self.options.max_unreachable}): "
                f"{sorted(report['unreachable'])[:10]}"
            )
        return reasons

    # ---- entry points ---------------------------------------------------------

    async def apply(self, policy_id: str, device_names: list[str] | None = None) -> str:
        """Pre-flight, then roll the policy out. Returns the run id."""
        policy = await self.store.policy(policy_id)
        if policy is None:
            raise ValueError(f"no policy {policy_id!r} in the source of truth")
        devices = [device for device in await self.store.devices(device_names) if device.active]
        if device_names and (missing := set(device_names) - {device.name for device in devices}):
            raise ValueError(f"not in inventory or not active: {sorted(missing)}")

        run_id = f"run-{now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        audit = Audit(self.store, run_id)
        await self._acquire_lock(audit, force=False)
        try:
            await self.store.create_run(
                {
                    "_id": run_id,
                    "policy_id": policy_id,
                    "status": RunStatus.PREFLIGHT.value,
                    "created_at": now(),
                    "devices": len(devices),
                    "options": asdict(self.options),
                }
            )
            await audit.emit(
                "run_started",
                policy=policy_id,
                devices=len(devices),
                options=asdict(self.options),
            )

            report = await self.preflight(policy, devices, audit)
            counts: PreflightCounts = {
                "problems": len(report["problems"]),
                "needs_change": len(report["needs_change"]),
                "compliant": len(report["compliant"]),
                "unreachable": len(report["unreachable"]),
                "auth_failed": len(report["auth_failed"]),
            }
            await self.store.update_run(run_id, preflight=report)
            await audit.emit("preflight", **counts)
            if reasons := self._gate(report):
                await self.store.update_run(
                    run_id, status=RunStatus.ABORTED.value, finished_at=now(), abort_reasons=reasons
                )
                await audit.emit("run_aborted", reasons=reasons)
                return run_id
            if self.options.dry_run:
                await self.store.update_run(
                    run_id, status=RunStatus.PLANNED.value, finished_at=now()
                )
                await audit.emit("run_planned", **counts)
                return run_id

            await self.store.create_device_runs(run_id, devices)
            await self.store.update_run(run_id, status=RunStatus.RUNNING.value)
            await self._execute(run_id, policy, devices, audit)
        finally:
            await self.store.release_lock(LOCK, self.lock_owner)
        return run_id

    async def resume(self, run_id: str, retry_failed: bool = False, force: bool = False) -> None:
        """Pick up after a crash or a halt. Devices in an unknown state are read first.

        force=True takes the lock from a rollout that crashed while holding it.
        """
        run = await self.store.run(run_id)
        if run is None:
            raise ValueError(f"no run {run_id}")
        policy = await self.store.policy(run["policy_id"])
        if policy is None:
            raise ValueError(f"no policy {run['policy_id']!r} in the source of truth")
        audit = Audit(self.store, run_id)
        await self._acquire_lock(audit, force)
        try:
            device_runs = await self.store.get_device_runs(run_id)
            devices_by_name = {
                device.name: device
                for device in await self.store.devices(
                    [device_run["device"] for device_run in device_runs]
                )
            }
            await self.store.update_run(run_id, status=RunStatus.RUNNING.value, resumed_at=now())
            await audit.emit("run_resumed", retry_failed=retry_failed)

            for device_run in device_runs:  # settle every unknown device before anything new
                if State(device_run["state"]) in UNKNOWN:
                    await self._settle(
                        run_id, policy, devices_by_name[device_run["device"]], device_run, audit
                    )

            states_to_run = {State.PENDING, State.NOT_STARTED, State.SNAPSHOT_TAKEN}
            if retry_failed:
                states_to_run |= {State.ROLLED_BACK, State.UNREACHABLE}
            devices_to_run = []
            for device_run in await self.store.get_device_runs(run_id):
                state = State(device_run["state"])
                if state in states_to_run:
                    if state != State.PENDING:
                        await self._move(
                            audit,
                            run_id,
                            device_run["device"],
                            state,
                            State.PENDING,
                            "queued again by resume",
                        )
                    devices_to_run.append(devices_by_name[device_run["device"]])
            await self._execute(run_id, policy, devices_to_run, audit)
        finally:
            await self.store.release_lock(LOCK, self.lock_owner)

    async def rollback_run(self, run_id: str, force: bool = False) -> None:
        """Operator decision: put every changed device in this run back to its snapshot."""
        audit = Audit(self.store, run_id)
        await self._acquire_lock(audit, force)
        try:
            changed_device_runs = [
                device_run
                for device_run in await self.store.get_device_runs(run_id)
                if State(device_run["state"]) in (State.VERIFIED, State.ROLLBACK_FAILED)
            ]
            devices_by_name = {
                device.name: device
                for device in await self.store.devices(
                    [device_run["device"] for device_run in changed_device_runs]
                )
            }
            await self.store.update_run(run_id, status=RunStatus.ROLLING_BACK.value)
            await audit.emit("rollback_started", devices=len(changed_device_runs))
            semaphore = asyncio.Semaphore(self.options.concurrency)

            async def restore_one(device_run: dict) -> None:
                async with semaphore:  # no circuit breaker: getting back to good always continues
                    await self._restore(
                        run_id,
                        devices_by_name[device_run["device"]],
                        device_run["snapshot"],
                        audit,
                        State(device_run["state"]),
                    )

            await asyncio.gather(*(restore_one(device_run) for device_run in changed_device_runs))
            summary = await self.store.summary(run_id)
            status = _final_status(summary, RunStatus.ROLLED_BACK)
            await self.store.update_run(
                run_id, status=status.value, finished_at=now(), summary=summary
            )
            await audit.emit("rollback_finished", status=status.value, summary=summary)
        finally:
            await self.store.release_lock(LOCK, self.lock_owner)

    # ---- execution ------------------------------------------------------------

    async def _execute(
        self, run_id: str, policy: Policy, devices: list[Device], audit: Audit
    ) -> None:
        breaker = CircuitBreaker(self.options.failure_threshold)
        devices = sorted(devices, key=lambda device: device.name)
        canary_devices = devices[: self.options.canary]
        other_devices = devices[self.options.canary :]
        waves = (("canary", canary_devices, 1), ("main", other_devices, self.options.concurrency))
        for wave_name, wave_devices, concurrency in waves:
            if wave_devices and not breaker.tripped:
                await audit.emit(
                    "wave_started",
                    wave=wave_name,
                    devices=len(wave_devices),
                    concurrency=concurrency,
                )
                await self._wave(run_id, policy, wave_devices, concurrency, audit, breaker)

        if breaker.tripped:
            for device_run in await self.store.get_device_runs(run_id):
                if device_run["state"] == State.PENDING:
                    await self._move(
                        audit,
                        run_id,
                        device_run["device"],
                        State.PENDING,
                        State.NOT_STARTED,
                        "halted by the circuit breaker",
                    )
        summary = await self.store.summary(run_id)
        # A device the run could not settle or restore outranks a clean halt or finish.
        status = _final_status(
            summary, RunStatus.HALTED if breaker.tripped else RunStatus.COMPLETED
        )
        await self.store.update_run(
            run_id,
            status=status.value,
            finished_at=now(),
            breaker=breaker.as_dict(),
            summary=summary,
        )
        await audit.emit(
            "run_finished", status=status.value, summary=summary, breaker=breaker.as_dict()
        )

    async def _wave(
        self,
        run_id: str,
        policy: Policy,
        devices: list[Device],
        concurrency: int,
        audit: Audit,
        breaker: CircuitBreaker,
    ) -> None:
        queue = deque(devices)

        async def worker() -> None:
            while queue and not breaker.tripped:  # check before taking each new device
                device = queue.popleft()
                try:
                    await self._device(run_id, policy, device, audit, breaker)
                except Exception as internal_error:
                    # Not a device error: our own bug, or the state store is down.
                    # If we cannot record state, we must not change more devices.
                    log.exception("%s: internal error", device.name)
                    breaker.trip(
                        device.name, f"internal error on {device.name}: {internal_error!r}"
                    )

        await asyncio.gather(*(worker() for _ in range(min(concurrency, len(devices)))))

    async def _device(
        self, run_id: str, policy: Policy, device: Device, audit: Audit, breaker: CircuitBreaker
    ) -> None:
        started_at = time.monotonic()
        retry_count = {"retries": 0}
        desired = render(policy, device.platform)
        change_scope = scope(policy, device.platform)

        def elapsed_ms() -> int:
            return int((time.monotonic() - started_at) * 1000)

        # 1. Read-only phase. Retrying here cannot hurt anything.
        try:
            session, snapshot = await self._read(device, audit, retry_count)
        except NetworkError as network_error:
            await self._unreachable(
                audit, run_id, device, network_error, retry_count, elapsed_ms(), breaker
            )
            return
        try:
            bgp_before = await session.bgp_established()
        except NetworkError as network_error:
            await session.close()
            await self._unreachable(
                audit, run_id, device, network_error, retry_count, elapsed_ms(), breaker
            )
            return

        # 2. Idempotency: only the difference is sent; no difference, no change.
        plan = plan_change(snapshot, desired, change_scope)
        if plan.empty:
            await session.close()
            await self._move(
                audit,
                run_id,
                device.name,
                State.PENDING,
                State.SKIPPED_COMPLIANT,
                "already in the target state",
                retries=retry_count["retries"],
                duration_ms=elapsed_ms(),
            )
            return

        # 3. Save the backup before touching the device.
        try:
            await self._move(
                audit,
                run_id,
                device.name,
                State.PENDING,
                State.SNAPSHOT_TAKEN,
                f"+{len(plan.add)} -{len(plan.remove)} lines",
                snapshot=snapshot,
                plan=plan.as_dict(),
                bgp_before=bgp_before,
                retries=retry_count["retries"],
            )
            await self._move(audit, run_id, device.name, State.SNAPSHOT_TAKEN, State.APPLYING)
        except BaseException:
            await session.close()
            raise

        # 4. Change, verify, confirm. No blind retries: on failure, read and restore.
        state = State.APPLYING
        try:
            await session.apply(commands(plan, device.platform), self.options.confirm_minutes)
            await self._move(audit, run_id, device.name, State.APPLYING, State.APPLIED)
            state = State.APPLIED
            live = await session.get_config()
            bgp_after = await session.bgp_established()
            problems = verify(live, snapshot, desired, change_scope)
            if bgp_after < bgp_before:
                problems.append(f"BGP neighbours dropped from {bgp_before} to {bgp_after}")
            if problems:
                raise VerificationFailed("; ".join(problems))
            await session.confirm()
        except NetworkError as network_error:
            await session.close()
            await self._move(
                audit,
                run_id,
                device.name,
                state,
                State.FAILED,
                str(network_error),
                error=_error_fields(network_error),
                duration_ms=elapsed_ms(),
            )
            await self._restore(run_id, device, snapshot, audit, State.FAILED)
            await self._record_failure(breaker, device.name, network_error, audit)
            return
        finally:
            await session.close()
        await self._move(
            audit,
            run_id,
            device.name,
            State.APPLIED,
            State.VERIFIED,
            "verified",
            bgp_after=bgp_after,
            duration_ms=elapsed_ms(),
        )

    async def _unreachable(
        self,
        audit: Audit,
        run_id: str,
        device: Device,
        network_error: NetworkError,
        retry_count: dict[str, int],
        duration_ms: int,
        breaker: CircuitBreaker,
    ) -> None:
        await self._move(
            audit,
            run_id,
            device.name,
            State.PENDING,
            State.UNREACHABLE,
            str(network_error),
            error=_error_fields(network_error),
            retries=retry_count["retries"],
            duration_ms=duration_ms,
        )
        await self._record_failure(breaker, device.name, network_error, audit)

    async def _record_failure(
        self, breaker: CircuitBreaker, device_name: str, network_error: NetworkError, audit: Audit
    ) -> None:
        if breaker.record_failure(device_name, network_error):
            await audit.emit("breaker_tripped", device_name, reason=breaker.reason)

    async def _restore(
        self, run_id: str, device: Device, snapshot: list[str], audit: Audit, from_state: State
    ) -> bool:
        """The compensating transaction. Never assume: read the device, then fix it."""
        if from_state != State.ROLLING_BACK:
            await self._move(
                audit,
                run_id,
                device.name,
                from_state,
                State.ROLLING_BACK,
                "restoring the snapshot",
            )
        try:
            # A fresh session: the old one may be dead.
            session, live = await self._read(device, audit, {})
            try:
                if set(live) == set(snapshot):
                    detail = (
                        "already matches the snapshot (nothing applied, or the device "
                        "restored itself)"
                    )
                else:
                    restore_plan = plan_restore(live, snapshot)
                    await session.apply(
                        commands(restore_plan, device.platform), confirm_minutes=None
                    )
                    if set(await session.get_config()) != set(snapshot):
                        raise VerificationFailed("config does not match the snapshot after restore")
                    detail = (
                        f"restored: put back {len(restore_plan.add)}, "
                        f"removed {len(restore_plan.remove)} lines"
                    )
            finally:
                await session.close()
        except NetworkError as network_error:
            await self._move(
                audit,
                run_id,
                device.name,
                State.ROLLING_BACK,
                State.ROLLBACK_FAILED,
                str(network_error),
                rollback_error=_error_fields(network_error),
            )
            await audit.emit(
                "alert",
                device.name,
                severity="critical",
                message=f"rollback failed, a person must check this device: {network_error}",
            )
            return False
        await self._move(audit, run_id, device.name, State.ROLLING_BACK, State.ROLLED_BACK, detail)
        return True

    async def _settle(
        self, run_id: str, policy: Policy, device: Device, device_run: dict, audit: Audit
    ) -> None:
        """A device left in an unknown state by a crash. Read it and decide."""
        state = State(device_run["state"])
        snapshot = device_run["snapshot"]
        try:
            session, live = await self._read(device, audit, {})
        except NetworkError as network_error:
            await audit.emit(
                "alert",
                device.name,
                severity="critical",
                message=f"state unknown and the device is unreachable: {network_error}",
            )
            return
        try:
            desired = render(policy, device.platform)
            change_scope = scope(policy, device.platform)
            action = (
                "restore"
                if state == State.ROLLING_BACK
                else recovery_action(live, snapshot, desired, change_scope)
            )
            if action == "verified" and await session.bgp_established() >= device_run.get(
                "bgp_before", 0
            ):
                await session.confirm()  # junos: make a pending "commit confirmed" permanent
                await self._move(
                    audit,
                    run_id,
                    device.name,
                    state,
                    State.VERIFIED,
                    "found fully applied after restart",
                )
                return
            if action == "untouched":
                await self._move(
                    audit,
                    run_id,
                    device.name,
                    state,
                    State.PENDING,
                    "found unchanged after restart; will apply again",
                )
                return
        finally:
            await session.close()
        if state not in (State.FAILED, State.ROLLING_BACK):
            await self._move(
                audit,
                run_id,
                device.name,
                state,
                State.FAILED,
                "found half applied after restart",
            )
            state = State.FAILED
        await self._restore(run_id, device, snapshot, audit, state)
