"""Virtual devices with two real-world config models.

ios   : every config line takes effect the moment it is entered. A session that
        drops halfway leaves the device half changed. This is the hard case.
junos : changes go into a private candidate and only take effect on commit.
        "commit confirmed N" rolls itself back unless confirmed within N minutes.
        A dropped session discards the candidate.

Faults make devices misbehave on purpose, so failure handling can be tested.
"""

import asyncio
import re
from dataclasses import dataclass, field

IOS_GRAMMAR = [
    re.compile(r"^hostname [\w.-]+$"),
    re.compile(r"^ntp server \d+\.\d+\.\d+\.\d+$"),
    re.compile(r"^logging host \d+\.\d+\.\d+\.\d+$"),
    re.compile(r"^ip prefix-list [\w-]+ seq \d+ (permit|deny) \d+\.\d+\.\d+\.\d+/\d+$"),
]
JUNOS_GRAMMAR = [
    re.compile(r"^set system host-name [\w.-]+$"),
    re.compile(r"^set system ntp server \d+\.\d+\.\d+\.\d+$"),
    re.compile(r"^set policy-options prefix-list [\w-]+ \d+\.\d+\.\d+\.\d+/\d+$"),
]


@dataclass
class Faults:
    """The ways one device misbehaves on purpose."""

    timeout_connects: int = 0  # first N logins hang, so the client times out
    refuse_auth: bool = False  # every login is rejected
    reject_pattern: str | None = None  # config lines containing this text are rejected
    drop_after_lines: int | None = None  # drop the session after N config lines (once)
    drop_after_commit: bool = False  # junos: drop right after "commit confirmed" (once)
    bgp_drop_pattern: str | None = None  # BGP goes down while a matching line is configured
    latency: float = 0.0  # seconds added to every command


@dataclass
class Device:
    """One virtual device: its config, its faults, and its pending auto-rollback."""

    name: str
    platform: str  # "ios" or "junos"
    config: list[str]
    faults: Faults = field(default_factory=Faults)
    bgp_neighbors: int = 4
    logins: int = 0
    rollback_timer: asyncio.Task | None = None
    minute_seconds: float = 60.0  # lab time scale for "commit confirmed N" (minutes)

    def bgp_established(self) -> int:
        """BGP neighbours up right now. A faulty line in the config takes them all down."""
        drop_pattern = self.faults.bgp_drop_pattern
        if drop_pattern and any(drop_pattern in line for line in self.config):
            return 0
        return self.bgp_neighbors

    def rejects(self, line: str) -> bool:
        """True if this device would refuse the config line."""
        grammar = IOS_GRAMMAR if self.platform == "ios" else JUNOS_GRAMMAR
        if not any(grammar_rule.match(line) for grammar_rule in grammar):
            return True
        reject_pattern = self.faults.reject_pattern
        return bool(reject_pattern and reject_pattern in line)

    # ---- ios: each line is live immediately -------------------------------

    def ios_apply(self, line: str) -> str | None:
        """Returns an error message, or None when the line was accepted."""
        if line.startswith("no "):
            target = line[3:]
            if target in self.config:
                self.config.remove(target)
            return None
        if self.rejects(line):
            return "% Invalid input detected at '^' marker."
        if line not in self.config:
            self.config.append(line)
        return None

    # ---- junos: candidate + commit ----------------------------------------

    def junos_edit(self, candidate: list[str], line: str) -> str | None:
        """Apply one set or delete to the candidate. Returns an error message, or None."""
        if line.startswith("delete "):
            target = "set " + line[len("delete ") :]
            remaining = [
                candidate_line
                for candidate_line in candidate
                if not (candidate_line == target or candidate_line.startswith(target + " "))
            ]
            if len(remaining) == len(candidate):
                return "warning: statement not found"
            candidate[:] = remaining
            return None
        if self.rejects(line):
            return "error: syntax error, expecting <statement>"
        if line not in candidate:
            candidate.append(line)
        return None

    def junos_commit(self, candidate: list[str], confirm_minutes: int | None) -> None:
        """Make the candidate live. With confirm_minutes, roll back unless confirmed in time."""
        previous = list(self.config)
        self.config = list(candidate)
        self.cancel_rollback_timer()
        if confirm_minutes:
            delay = confirm_minutes * self.minute_seconds
            self.rollback_timer = asyncio.get_running_loop().create_task(
                self._auto_rollback(previous, delay)
            )

    def cancel_rollback_timer(self) -> None:
        """Stop a pending "commit confirmed" rollback."""
        if self.rollback_timer and not self.rollback_timer.done():
            self.rollback_timer.cancel()
        self.rollback_timer = None

    async def _auto_rollback(self, previous: list[str], delay: float) -> None:
        await asyncio.sleep(delay)
        self.config = previous  # not confirmed in time: the device restores itself
        self.rollback_timer = None

    def junos_compare(self, candidate: list[str]) -> list[str]:
        """What "show | compare" prints: removed lines, then added lines."""
        live_lines = set(self.config)
        candidate_lines = set(candidate)
        return [f"- {line}" for line in sorted(live_lines - candidate_lines)] + [
            f"+ {line}" for line in sorted(candidate_lines - live_lines)
        ]
