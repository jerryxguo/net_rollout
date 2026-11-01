from net_rollout.circuit_breaker import CircuitBreaker
from net_rollout.errors import CommandRejected, ConnectTimeout


class TestBreaker:
    def test_permanent_error_trips_at_once(self):
        b = CircuitBreaker(failure_threshold=5)
        assert b.record_failure("dev-1", CommandRejected("bad"))
        assert b.tripped and "permanent" in b.reason

    def test_transient_failures_count_to_the_threshold(self):
        b = CircuitBreaker(failure_threshold=2)
        assert not b.record_failure("dev-1", ConnectTimeout("t"))
        assert b.record_failure("dev-2", ConnectTimeout("t"))

    def test_first_reason_is_kept(self):
        b = CircuitBreaker()
        b.record_failure("dev-1", CommandRejected("first"))
        b.record_failure("dev-2", CommandRejected("second"))
        assert b.device == "dev-1" and b.failures == ["dev-1", "dev-2"]
