"""Turn vendor-neutral intent into device lines, and check it before any device is touched."""

import re
from ipaddress import ip_network

from net_rollout.source_of_truth import Policy

SCOPES = {
    "ios": "ip prefix-list {name} ",
    "junos": "set policy-options prefix-list {name} ",
}
LINT = {
    "ios": re.compile(r"^ip prefix-list [\w-]+ seq \d+ permit \d+\.\d+\.\d+\.\d+/\d+$"),
    "junos": re.compile(r"^set policy-options prefix-list [\w-]+ \d+\.\d+\.\d+\.\d+/\d+$"),
}


def scope(policy: Policy, platform: str) -> str:
    """The part of the config this change owns. Lines outside it must not change."""
    return SCOPES[platform].format(name=policy.prefix_list)


def render(policy: Policy, platform: str) -> list[str]:
    """The config lines a device on this platform needs for the policy."""
    if platform == "ios":
        return [
            f"ip prefix-list {policy.prefix_list} seq {10 * (position + 1)} permit {prefix}"
            for position, prefix in enumerate(policy.prefixes)
        ]
    if platform == "junos":
        return [
            f"set policy-options prefix-list {policy.prefix_list} {prefix}"
            for prefix in policy.prefixes
        ]
    raise ValueError(f"unsupported platform {platform}")


def validate_policy(policy: Policy) -> list[str]:
    """Problems with the intent itself. Every problem is returned, not just the first."""
    problems = []
    if not re.fullmatch(r"[A-Z][A-Z0-9-]{1,40}", policy.prefix_list):
        problems.append(f"bad prefix list name {policy.prefix_list!r}")
    if not policy.prefixes:
        problems.append("the prefix list would be empty")
    seen_networks = set()
    for prefix in policy.prefixes:
        try:
            network = ip_network(prefix)  # strict: host bits must be zero
        except ValueError as prefix_error:
            problems.append(f"bad prefix {prefix!r}: {prefix_error}")
            continue
        if network.prefixlen == 0:
            problems.append("a default route (0.0.0.0/0) is not allowed")
        if network in seen_networks:
            problems.append(f"duplicate prefix {prefix}")
        seen_networks.add(network)
    return problems


def lint(lines: list[str], platform: str) -> list[str]:
    """Catch a template bug before a device does."""
    return [
        f"{platform}: would be rejected: {line!r}"
        for line in lines
        if not LINT[platform].match(line)
    ]
