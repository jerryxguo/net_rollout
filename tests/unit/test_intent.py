from net_rollout.intent import lint, render, validate_policy
from net_rollout.source_of_truth import Policy

POLICY = Policy("p", "PL-EDGE", ("198.51.100.0/24", "203.0.113.0/24", "100.64.10.0/24"))
NEW = render(POLICY, "ios")


class TestIntent:
    def test_render_both_platforms(self):
        assert NEW[1] == "ip prefix-list PL-EDGE seq 20 permit 203.0.113.0/24"
        junos = render(POLICY, "junos")
        assert junos[0] == "set policy-options prefix-list PL-EDGE 198.51.100.0/24"

    def test_validate_collects_every_problem(self):
        bad = Policy("p", "pl edge", ("10.0.0.5/24", "0.0.0.0/0", "10.1.0.0/16", "10.1.0.0/16"))
        problems = validate_policy(bad)
        assert len(problems) == 4
        assert any("host bits" in p for p in problems)

    def test_lint_catches_a_template_bug(self):
        assert lint(["ip prefix-list PL-EDGE permit 10.0.0.0/8"], "ios")
        assert lint(NEW, "ios") == []
