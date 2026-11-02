import pytest

from net_rollout.config_diff import commands, plan_change, plan_restore, recovery_action, verify
from net_rollout.intent import render, scope
from net_rollout.source_of_truth import Policy

POLICY = Policy("p", "PL-EDGE", ("198.51.100.0/24", "203.0.113.0/24", "100.64.10.0/24"))
SCOPE = scope(POLICY, "ios")
OLD = [
    "hostname r1",
    "ntp server 10.0.0.1",
    "ip prefix-list PL-EDGE seq 10 permit 198.51.100.0/24",
    "ip prefix-list PL-EDGE seq 20 permit 192.0.2.0/24",
]
NEW = render(POLICY, "ios")


class TestDiff:
    def test_only_the_difference_is_planned(self):
        plan = plan_change(OLD, NEW, SCOPE)
        assert plan.add == [NEW[1], NEW[2]]
        assert plan.remove == ["ip prefix-list PL-EDGE seq 20 permit 192.0.2.0/24"]

    def test_idempotent_when_already_in_target_state(self):
        assert plan_change(["hostname r1", *NEW], NEW, SCOPE).empty

    def test_lines_outside_the_scope_are_ignored(self):
        assert plan_change(["ip prefix-list OTHER seq 5 permit 10.0.0.0/8", *NEW], NEW, SCOPE).empty

    def test_add_before_remove(self):
        cmds = commands(plan_change(OLD, NEW, SCOPE), "ios")
        assert cmds[-1].startswith("no ") and not cmds[0].startswith("no ")

    def test_junos_delete_syntax(self):
        plan = plan_change(
            ["set policy-options prefix-list PL-EDGE 192.0.2.0/24"], [], scope(POLICY, "junos")
        )
        assert commands(plan, "junos") == ["delete policy-options prefix-list PL-EDGE 192.0.2.0/24"]

    def test_verify_catches_collateral_change(self):
        live = [line for line in OLD if not line.startswith(SCOPE)] + NEW
        assert verify(live, OLD, NEW, SCOPE) == []
        live_bad = [line for line in live if line != "ntp server 10.0.0.1"]
        assert "outside the change" in verify(live_bad, OLD, NEW, SCOPE)[0]

    def test_restore_plan_returns_to_snapshot(self):
        half = OLD + [NEW[1]]
        fix = plan_restore(half, OLD)
        assert fix.add == [] and fix.remove == [NEW[1]]

    @pytest.mark.parametrize(
        "live,expected",
        [
            (["hostname r1", "ntp server 10.0.0.1", *NEW], "verified"),
            (OLD, "untouched"),
            (OLD + [NEW[1]], "restore"),  # the half-applied device
        ],
    )
    def test_recovery_action(self, live, expected):
        assert recovery_action(live, OLD, NEW, SCOPE) == expected
