"""Serve many virtual devices over SSH, one port per device.

    net_lab --scenario lab/scenario.yml

Lab only: one generated host key and one shared password. Real devices use
per-device host keys (pinned by the client) and AAA credentials from a vault.
"""

import argparse
import asyncio
import functools
import logging
import os
import re
from pathlib import Path

import asyncssh
import yaml

from net_lab.device import Device, Faults

log = logging.getLogger("net_lab")

# Lab-wide session counter, so tests can prove the client respects its concurrency limit.
STATS = {"active": 0, "peak": 0}


def render_ios_prefixes(prefix_list: str, prefixes: list[str]) -> list[str]:
    """IOS prefix-list lines, numbered in steps of 10."""
    return [
        f"ip prefix-list {prefix_list} seq {10 * (position + 1)} permit {prefix}"
        for position, prefix in enumerate(prefixes)
    ]


def render_junos_prefixes(prefix_list: str, prefixes: list[str]) -> list[str]:
    """Junos prefix-list lines, in "display set" form."""
    return [f"set policy-options prefix-list {prefix_list} {prefix}" for prefix in prefixes]


def build_lab(scenario: dict) -> list[Device]:
    """Create the devices described by a scenario file."""
    device_count = scenario["devices"]
    name_format = scenario.get("name_format", "dev-{:03d}")
    junos_every = scenario.get("junos_every", 4)
    prefix_list = scenario.get("prefix_list", "PL-EDGE")
    compliant = set(scenario.get("compliant", []))
    faults = scenario.get("faults", {}) or {}
    minute_seconds = float(
        os.environ.get("NET_LAB_MINUTE_SECONDS", scenario.get("minute_seconds", 60))
    )
    devices = []
    for device_number in range(1, device_count + 1):
        name = name_format.format(device_number)
        platform = "junos" if device_number % junos_every == 0 else "ios"
        prefixes = (
            scenario["target_prefixes"] if name in compliant else scenario["initial_prefixes"]
        )
        if platform == "ios":
            config = [
                f"hostname {name}",
                f"ntp server {scenario.get('ntp', '10.0.0.1')}",
                *render_ios_prefixes(prefix_list, prefixes),
            ]
        else:
            config = [
                f"set system host-name {name}",
                f"set system ntp server {scenario.get('ntp', '10.0.0.1')}",
                *render_junos_prefixes(prefix_list, prefixes),
            ]
        devices.append(
            Device(
                name=name,
                platform=platform,
                config=config,
                faults=Faults(**faults.get(name, {})),
                minute_seconds=minute_seconds,
            )
        )
    return devices


class _DeviceAuth(asyncssh.SSHServer):
    def __init__(self, device: Device, username: str, password: str) -> None:
        self.device = device
        self.username = username
        self.password = password

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return True

    async def validate_password(self, username: str, password: str) -> bool:
        self.device.logins += 1
        if self.device.logins <= self.device.faults.timeout_connects:
            await asyncio.sleep(3600)  # never answers; the client gives up
        if self.device.faults.refuse_auth:
            return False
        return username == self.username and password == self.password


class _CliSession:
    """One interactive CLI session on one device."""

    def __init__(self, device: Device, process: asyncssh.SSHServerProcess, username: str) -> None:
        self.device = device
        self.process = process
        self.connection = process.channel.get_connection()
        self.username = username
        self.mode = "exec"
        self.candidate: list[str] = []
        self.lines_applied = 0

    def prompt(self) -> str:
        if self.device.platform == "ios":
            if self.mode == "config":
                return f"{self.device.name}(config)#"
            return f"{self.device.name}#"
        sign = "#" if self.mode == "config" else ">"
        return f"{self.username}@{self.device.name}{sign} "

    def reply(self, text: str = "") -> None:
        self.process.stdout.write((text + "\n" if text else "") + self.prompt())

    def drop(self) -> None:
        log.info("%s: dropping the session (fault)", self.device.name)
        self.connection.abort()

    async def run(self) -> None:
        STATS["active"] += 1
        STATS["peak"] = max(STATS["peak"], STATS["active"])
        try:
            await self._loop()
        finally:
            STATS["active"] -= 1

    async def _loop(self) -> None:
        self.process.stdout.write(self.prompt())
        while True:
            try:
                line = await self.process.stdin.readline()
            except (asyncssh.BreakReceived, asyncssh.TerminalSizeChanged):
                continue
            if not line:
                break
            if self.device.faults.latency:
                await asyncio.sleep(self.device.faults.latency)
            command = line.strip()
            handler = self.ios if self.device.platform == "ios" else self.junos
            if handler(command) == "closed":
                return
        self.process.exit(0)

    # ---- ios --------------------------------------------------------------

    def ios(self, command: str) -> str | None:
        device = self.device
        if self.mode == "exec":
            if command in ("", "terminal length 0"):
                self.reply()
            elif command == "show running-config":
                self.reply("\n".join(device.config))
            elif command == "show bgp summary":
                self.reply(f"BGP neighbors established: {device.bgp_established()}")
            elif command == "configure terminal":
                self.mode = "config"
                self.reply()
            elif command == "exit":
                self.process.exit(0)
                return "closed"
            else:
                self.reply("% Invalid input detected at '^' marker.")
            return None
        if command == "end":
            self.mode = "exec"
            self.reply()
            return None
        error = device.ios_apply(command)
        if error:
            self.reply(error)
            return None
        self.lines_applied += 1
        drop_after = device.faults.drop_after_lines
        if drop_after is not None and self.lines_applied >= drop_after:
            device.faults.drop_after_lines = None  # fault fires once
            self.drop()
            return "closed"
        self.reply()
        return None

    # ---- junos ------------------------------------------------------------

    def junos(self, command: str) -> str | None:
        device = self.device
        if self.mode == "exec":
            if command in ("", "set cli screen-length 0"):
                self.reply()
            elif command == "show configuration | display set":
                self.reply("\n".join(device.config))
            elif command == "show bgp summary":
                self.reply(f"BGP neighbors established: {device.bgp_established()}")
            elif command == "configure private":
                self.mode = "config"
                self.candidate = list(device.config)
                self.reply("entering configuration mode")
            elif command == "exit":
                self.process.exit(0)
                return "closed"
            else:
                self.reply("error: unknown command")
            return None

        if command.startswith(("set ", "delete ")):
            error = device.junos_edit(self.candidate, command)
            self.lines_applied += 0 if error else 1
            drop_after = device.faults.drop_after_lines
            if not error and drop_after is not None and self.lines_applied >= drop_after:
                device.faults.drop_after_lines = None
                self.drop()  # the private candidate is lost; the device is unchanged
                return "closed"
            self.reply(error or "")
        elif command == "show | compare":
            self.reply("\n".join(device.junos_compare(self.candidate)))
        elif commit_match := re.fullmatch(r"commit confirmed (\d+)", command):
            device.junos_commit(self.candidate, int(commit_match.group(1)))
            if device.faults.drop_after_commit:
                device.faults.drop_after_commit = False
                self.drop()
                return "closed"
            self.reply(
                f"commit confirmed will be automatically rolled back in {commit_match.group(1)} "
                "minutes unless confirmed\ncommit complete"
            )
        elif command == "commit":
            device.junos_commit(self.candidate, None)
            self.reply("commit complete")
        elif command == "rollback 0":
            self.candidate = list(device.config)
            self.reply("load complete")
        elif command in ("exit", "exit configuration-mode"):
            self.mode = "exec"
            self.reply("exiting configuration mode")
        else:
            self.reply("error: syntax error")
        return None


async def _serve_session(device: Device, process: asyncssh.SSHServerProcess) -> None:
    await _CliSession(device, process, process.get_extra_info("username")).run()


async def start_lab(
    devices: list[Device],
    host: str = "127.0.0.1",
    start_port: int = 0,
    username: str = "netops",
    password: str = "changeme",
) -> tuple[list[asyncssh.SSHAcceptor], dict[str, int]]:
    """Start one SSH server per device. start_port=0 picks free ports (tests)."""
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    servers = []
    ports = {}
    for position, device in enumerate(devices):
        port = start_port + position if start_port else 0
        server = await asyncssh.create_server(
            functools.partial(_DeviceAuth, device, username, password),
            host,
            port,
            server_host_keys=[host_key],
            process_factory=functools.partial(_serve_session, device),
            login_timeout=3600,
        )
        servers.append(server)
        ports[device.name] = server.sockets[0].getsockname()[1]
    return servers, ports


def main() -> None:
    """Run the lab until Ctrl+C."""
    parser = argparse.ArgumentParser(prog="net_lab")
    parser.add_argument("--scenario", default="lab/scenario.yml")
    # The lab runs in a container, so it must listen on all interfaces, not just localhost.
    parser.add_argument("--host", default="0.0.0.0")  # noqa: S104
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    scenario = yaml.safe_load(Path(args.scenario).read_text())
    ssh_settings = scenario.get("ssh", {})
    start_port = scenario.get("start_port", 10001)

    async def serve() -> None:
        devices = build_lab(scenario)
        await start_lab(
            devices,
            args.host,
            start_port,
            ssh_settings.get("username", "netops"),
            os.environ.get("NET_LAB_PASSWORD", ssh_settings.get("password", "changeme")),
        )
        faulty_devices = sorted(device.name for device in devices if device.faults != Faults())
        log.info(
            "lab ready: %d devices on ports %d-%d, faults on %s",
            len(devices),
            start_port,
            start_port + len(devices) - 1,
            faulty_devices,
        )
        await asyncio.Event().wait()

    asyncio.run(serve())


if __name__ == "__main__":
    main()
