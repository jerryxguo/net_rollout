"""Pre-flight: check the whole run before any device changes.

`Rollout.apply` runs this first. It checks the policy and each platform's rendered lines,
then reads every device once, read-only. A report that fails the gate stops the run with
nothing touched. The report only decides go or no-go: the rollout reads and diffs each
device again just before changing it, because its config may have moved since.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import TypedDict

from net_rollout.audit import Audit
from net_rollout.config_diff import plan_change
from net_rollout.device_ssh import SESSION_CLASSES, Session
from net_rollout.errors import NetworkError
from net_rollout.intent import lint, render, scope, validate_policy
from net_rollout.models import Device, Policy

# Connect to a device and read its config, retrying transient errors. `Rollout.read_config`
# provides it, so pre-flight and the rollout read devices the same way.
ReadConfig = Callable[[Device, Audit, dict[str, int]], Awaitable[tuple[Session, list[str]]]]


class PreflightCounts(TypedDict):
    """The report's sizes. Fixed keys, so mypy can check them as `Audit.emit` keywords."""

    problems: int
    needs_change: int
    compliant: int
    unreachable: int
    auth_failed: int


@dataclass
class PreflightReport:
    """What pre-flight found. Stored on the run document as `preflight`."""

    problems: list[str] = field(default_factory=list)
    needs_change: list[str] = field(default_factory=list)
    compliant: list[str] = field(default_factory=list)
    unreachable: dict[str, str] = field(default_factory=dict)  # device name -> error
    auth_failed: dict[str, str] = field(default_factory=dict)  # device name -> error

    def as_dict(self) -> dict:
        """The report as a document for the store."""
        return asdict(self)

    def counts(self) -> PreflightCounts:
        """How many entries each group has, for the audit trail."""
        return {
            "problems": len(self.problems),
            "needs_change": len(self.needs_change),
            "compliant": len(self.compliant),
            "unreachable": len(self.unreachable),
            "auth_failed": len(self.auth_failed),
        }

    def abort_reasons(self, max_unreachable: int) -> list[str]:
        """Why the run must not start. Empty means it may."""
        reasons = list(self.problems)
        if self.auth_failed:
            reasons.append(f"authentication fails on {sorted(self.auth_failed)}")
        if len(self.unreachable) > max_unreachable:
            reasons.append(
                f"{len(self.unreachable)} device(s) unreachable "
                f"(allowed {max_unreachable}): "
                f"{sorted(self.unreachable)[:10]}"
            )
        return reasons


async def run_preflight(
    policy: Policy,
    devices: list[Device],
    audit: Audit,
    read_config: ReadConfig,
    *,
    concurrency: int,
    probe: bool,
) -> PreflightReport:
    """Check the policy, then read every device: which need the change, and which fail."""
    # 1. The policy and each platform's rendered lines. No device is contacted yet.
    report = PreflightReport(problems=validate_policy(policy))
    for platform in sorted({device.platform for device in devices}):
        if platform not in SESSION_CLASSES:
            report.problems.append(f"no driver for platform {platform}")
        else:
            report.problems += lint(render(policy, platform), platform)
    if report.problems or not probe:
        return report

    # 2. Read every device, at most `concurrency` at a time.
    semaphore = asyncio.Semaphore(concurrency)

    async def probe_device(device: Device) -> None:
        async with semaphore:
            try:
                session, live = await read_config(device, audit, {})
                await session.close()
            except NetworkError as network_error:
                if network_error.permanent:
                    report.auth_failed[device.name] = str(network_error)
                else:
                    report.unreachable[device.name] = str(network_error)
                return
            plan = plan_change(
                live, render(policy, device.platform), scope(policy, device.platform)
            )
            if plan.empty:
                report.compliant.append(device.name)
            else:
                report.needs_change.append(device.name)

    await asyncio.gather(*(probe_device(device) for device in devices))
    report.needs_change.sort()
    report.compliant.sort()
    return report
