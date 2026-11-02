"""Inventory, intent, and the per-device state machine."""

from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True)
class Device:
    """One device in the source of truth, and how to reach it."""

    name: str
    platform: str  # "ios" or "junos"
    host: str
    port: int = 22
    site: str = ""
    active: bool = True


@dataclass(frozen=True)
class Policy:
    """Vendor-neutral intent: what the prefix list should contain."""

    id: str
    prefix_list: str
    prefixes: tuple[str, ...]
    description: str = ""


class State(StrEnum):
    """Where one device is in a run."""

    PENDING = "PENDING"
    SKIPPED_COMPLIANT = "SKIPPED_COMPLIANT"  # already in the target state
    UNREACHABLE = "UNREACHABLE"  # could not connect; never changed
    SNAPSHOT_TAKEN = "SNAPSHOT_TAKEN"  # backup saved, nothing changed yet
    APPLYING = "APPLYING"  # commands are being sent: state unknown
    APPLIED = "APPLIED"  # commands accepted, not yet verified
    VERIFIED = "VERIFIED"  # target state confirmed on the device
    FAILED = "FAILED"  # change failed; recovery follows
    ROLLING_BACK = "ROLLING_BACK"
    ROLLED_BACK = "ROLLED_BACK"  # back to the snapshot, confirmed by a read
    ROLLBACK_FAILED = "ROLLBACK_FAILED"  # a person must act
    NOT_STARTED = "NOT_STARTED"  # the circuit breaker stopped the run first


# Every allowed move. Anything else is a bug and raises.
TRANSITIONS: dict[State, set[State]] = {
    State.PENDING: {
        State.SKIPPED_COMPLIANT,
        State.UNREACHABLE,
        State.SNAPSHOT_TAKEN,
        State.NOT_STARTED,
    },
    State.SNAPSHOT_TAKEN: {State.APPLYING, State.PENDING},
    State.APPLYING: {
        State.APPLIED,
        State.FAILED,
        State.VERIFIED,
        State.PENDING,
        State.ROLLING_BACK,
    },  # last 3: resume
    State.APPLIED: {State.VERIFIED, State.FAILED, State.PENDING, State.ROLLING_BACK},
    State.FAILED: {State.ROLLING_BACK, State.VERIFIED, State.PENDING},
    State.ROLLING_BACK: {State.ROLLED_BACK, State.ROLLBACK_FAILED},
    State.VERIFIED: {State.ROLLING_BACK},  # an operator rolls back the whole run
    State.ROLLBACK_FAILED: {State.ROLLING_BACK},  # an operator retries the rollback
    State.NOT_STARTED: {State.PENDING},  # resume
    State.ROLLED_BACK: {State.PENDING},  # resume --retry-failed
    State.UNREACHABLE: {State.PENDING},  # resume --retry-failed
    State.SKIPPED_COMPLIANT: set(),
}

# The device may be half changed. Never guess: read it before doing anything.
UNKNOWN = {State.APPLYING, State.APPLIED, State.FAILED, State.ROLLING_BACK}
# A person must look at these: the device may be half changed, or it could not be restored.
NEEDS_A_PERSON = UNKNOWN | {State.ROLLBACK_FAILED}
CHANGED_NOTHING = {
    State.PENDING,
    State.SKIPPED_COMPLIANT,
    State.UNREACHABLE,
    State.SNAPSHOT_TAKEN,
    State.NOT_STARTED,
}


def check_transition(old: State, new: State) -> None:
    """Raise ValueError if the state machine does not allow this move."""
    if new not in TRANSITIONS[old]:
        raise ValueError(f"{old} cannot go to {new}")


class RunStatus(StrEnum):
    """Where a whole run is."""

    PREFLIGHT = "PREFLIGHT"
    ABORTED = "ABORTED"  # pre-flight failed; no device was touched
    PLANNED = "PLANNED"  # the plan command: pre-flight only, nothing changed
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    HALTED = "HALTED"  # the circuit breaker stopped it
    NEEDS_ATTENTION = "NEEDS_ATTENTION"  # a device is in an unknown state or failed to restore
    ROLLING_BACK = "ROLLING_BACK"
    ROLLED_BACK = "ROLLED_BACK"
