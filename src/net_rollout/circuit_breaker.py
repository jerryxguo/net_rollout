"""Stop the rollout before one problem becomes 150 problems."""

from dataclasses import dataclass, field


@dataclass
class CircuitBreaker:
    """Trips at the first permanent error, or when failures reach the threshold.

    Once tripped, no new device starts. Devices already in progress finish
    their own change or rollback, so none is left half done.
    """

    failure_threshold: int = 1
    failures: list[str] = field(default_factory=list)
    tripped: bool = False
    reason: str = ""
    device: str = ""

    def record_failure(self, device_name: str, error: Exception) -> bool:
        """Returns True if this failure tripped the breaker."""
        self.failures.append(device_name)
        if self.tripped:
            return False
        if getattr(error, "permanent", False):
            return self.trip(device_name, f"permanent error on {device_name}: {error}")
        if len(self.failures) >= self.failure_threshold:
            return self.trip(
                device_name,
                f"{len(self.failures)} failed device(s), threshold "
                f"{self.failure_threshold}; last {device_name}: {error}",
            )
        return False

    def trip(self, device_name: str, reason: str) -> bool:
        """Stop new devices from starting. The first reason is the one kept."""
        if not self.tripped:
            self.tripped = True
            self.reason = reason
            self.device = device_name
        return True

    def as_dict(self) -> dict:
        """The breaker's state, for the run document and the audit trail."""
        return {
            "tripped": self.tripped,
            "reason": self.reason,
            "device": self.device,
            "failures": self.failures,
            "threshold": self.failure_threshold,
        }
