"""Pre-flight with fake device reads: which group each device lands in, and the gate."""

import asyncio

from net_rollout.audit import Audit
from net_rollout.errors import AuthFailed, ConnectTimeout
from net_rollout.intent import render
from net_rollout.models import Device, Policy
from net_rollout.preflight import PreflightReport, run_preflight
from tests.memory_store import MemoryStore

POLICY = Policy("edge-v2", "PL-EDGE", ("198.51.100.0/24",))
COMPLIANT = Device("dev-compliant", "ios", "127.0.0.1")
NEEDS_CHANGE = Device("dev-needs-change", "ios", "127.0.0.1")
BAD_LOGIN = Device("dev-bad-login", "ios", "127.0.0.1")
NO_ANSWER = Device("dev-no-answer", "ios", "127.0.0.1")


class FakeSession:
    """Counts open sessions, so a test can check that pre-flight closes each one."""

    open_sessions = 0

    def __init__(self) -> None:
        FakeSession.open_sessions += 1

    async def close(self) -> None:
        FakeSession.open_sessions -= 1


async def read_config(device: Device, audit: Audit, retry_count: dict[str, int]):
    """Stands in for Rollout.read_config: one fixed outcome per device."""
    if device is BAD_LOGIN:
        raise AuthFailed("authentication failed")
    if device is NO_ANSWER:
        raise ConnectTimeout("timed out")
    if device is COMPLIANT:
        return FakeSession(), ["hostname dev-compliant", *render(POLICY, "ios")]
    return FakeSession(), ["hostname dev-needs-change"]


async def read_config_never(device: Device, audit: Audit, retry_count: dict[str, int]):
    raise AssertionError(f"pre-flight should not contact {device.name}")


def preflight(devices: list[Device], read=read_config, probe: bool = True) -> PreflightReport:
    audit = Audit(MemoryStore(), "run-1")
    return asyncio.run(run_preflight(POLICY, devices, audit, read, concurrency=2, probe=probe))


class TestRunPreflight:
    def test_each_device_lands_in_one_group(self):
        FakeSession.open_sessions = 0
        report = preflight([NO_ANSWER, NEEDS_CHANGE, BAD_LOGIN, COMPLIANT])
        assert report.problems == []
        assert report.compliant == ["dev-compliant"]
        assert report.needs_change == ["dev-needs-change"]
        assert list(report.auth_failed) == ["dev-bad-login"]
        assert list(report.unreachable) == ["dev-no-answer"]
        assert FakeSession.open_sessions == 0  # every session closed

    def test_unknown_platform_stops_before_any_device_is_read(self):
        router = Device("dev-001", "eos", "127.0.0.1")
        report = preflight([router], read=read_config_never)
        assert report.problems == ["no driver for platform eos"]

    def test_without_probe_no_device_is_read(self):
        report = preflight([COMPLIANT], read=read_config_never, probe=False)
        assert report == PreflightReport()


class TestAbortReasons:
    def test_a_clean_report_may_start(self):
        assert PreflightReport(needs_change=["dev-1"]).abort_reasons(max_unreachable=0) == []

    def test_policy_problems_stop_the_run(self):
        report = PreflightReport(problems=["default route not allowed"])
        assert report.abort_reasons(max_unreachable=0) == ["default route not allowed"]

    def test_any_auth_failure_stops_the_run(self):
        report = PreflightReport(auth_failed={"dev-1": "authentication failed"})
        [reason] = report.abort_reasons(max_unreachable=5)
        assert "authentication fails on ['dev-1']" in reason

    def test_unreachable_devices_up_to_the_limit_are_allowed(self):
        report = PreflightReport(unreachable={"dev-1": "timed out", "dev-2": "timed out"})
        assert report.abort_reasons(max_unreachable=2) == []
        [reason] = report.abort_reasons(max_unreachable=1)
        assert "2 device(s) unreachable (allowed 1)" in reason


def test_counts_match_the_groups():
    report = PreflightReport(
        needs_change=["dev-1", "dev-2"], compliant=["dev-3"], unreachable={"dev-4": "timed out"}
    )
    assert report.counts() == {
        "problems": 0,
        "needs_change": 2,
        "compliant": 1,
        "unreachable": 1,
        "auth_failed": 0,
    }
