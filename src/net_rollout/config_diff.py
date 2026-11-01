"""Desired state versus live state. This is where idempotency comes from.

We never send a fixed list of commands. We read the device, compare it with
the target, and send only the difference. Run it twice: the second run sends
nothing.
"""

from dataclasses import dataclass, field


@dataclass
class Plan:
    """Config lines to add and to remove."""

    add: list[str] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        """True when there is nothing to change."""
        return not self.add and not self.remove

    def as_dict(self) -> dict:
        """The plan, for the device run document."""
        return {"add": self.add, "remove": self.remove}


def plan_change(live: list[str], desired: list[str], scope: str) -> Plan:
    """Only lines inside the scope are compared. The rest of the config is not ours."""
    current = [line for line in live if line.startswith(scope)]
    return Plan(
        add=[line for line in desired if line not in current],
        remove=[line for line in current if line not in desired],
    )


def plan_restore(live: list[str], snapshot: list[str]) -> Plan:
    """The compensating change: whatever brings the whole config back to the snapshot."""
    return Plan(
        add=[line for line in snapshot if line not in live],
        remove=[line for line in live if line not in snapshot],
    )


def commands(plan: Plan, platform: str) -> list[str]:
    """Add before remove. If we stop halfway, the device has old and new, never neither."""
    if platform == "ios":
        return plan.add + [f"no {line}" for line in plan.remove]
    if platform == "junos":
        return plan.add + [f"delete {line.removeprefix('set ')}" for line in plan.remove]
    raise ValueError(f"unsupported platform {platform}")


def outside(lines: list[str], scope: str) -> set[str]:
    """The lines this change does not own."""
    return {line for line in lines if not line.startswith(scope)}


def verify(live: list[str], snapshot: list[str], desired: list[str], scope: str) -> list[str]:
    """Problems with a change, read back from the device. Empty means verified."""
    problems = []
    remaining = plan_change(live, desired, scope)
    if remaining.add:
        problems.append(f"missing after change: {remaining.add}")
    if remaining.remove:
        problems.append(f"still present after change: {remaining.remove}")
    outside_before = outside(snapshot, scope)
    outside_after = outside(live, scope)
    if outside_before != outside_after:
        problems.append(
            f"lines outside the change were touched: "
            f"removed {sorted(outside_before - outside_after)}, "
            f"added {sorted(outside_after - outside_before)}"
        )
    return problems


def recovery_action(live: list[str], snapshot: list[str], desired: list[str], scope: str) -> str:
    """After a crash or a drop, decide from what the device really has.

    verified  : the full change is there and nothing else moved
    untouched : the device still matches the snapshot
    restore   : anything else, a half-applied change, so put the snapshot back
    """
    if not verify(live, snapshot, desired, scope):
        return "verified"
    if set(live) == set(snapshot):
        return "untouched"
    return "restore"
