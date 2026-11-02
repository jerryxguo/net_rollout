"""The source of truth: which devices exist, and the vendor-neutral policy to apply to them.

MongoDB holds these (`devices`, `policies`); `seed` loads them from a lab scenario.
"""

from dataclasses import dataclass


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
