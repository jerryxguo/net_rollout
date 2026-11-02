"""Exponential back-off with jitter."""

from net_rollout.backoff import backoff_delay


class TestBackoffDelay:
    def test_doubles_each_attempt(self):
        assert backoff_delay(1, 1.0, random_fraction=lambda: 0.0) == 1.0
        assert backoff_delay(3, 1.0, random_fraction=lambda: 0.0) == 4.0

    def test_jitter_adds_at_most_a_quarter(self):
        assert backoff_delay(2, 1.0, random_fraction=lambda: 1.0) == 2.5

    def test_capped(self):
        assert backoff_delay(10, 1.0, random_fraction=lambda: 0.0) == 8.0
