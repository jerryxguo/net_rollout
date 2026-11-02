"""SSH sessions to devices. One class per platform, same interface.

apply()   sends the commands. ios: live at once. junos: "commit confirmed".
confirm() makes the change permanent. ios: nothing to do. junos: "commit".
"""

import asyncio
import re
from types import TracebackType
from typing import Self

import asyncssh

from net_rollout.errors import CommandRejected, CommandTimeout, NetworkError, classify
from net_rollout.source_of_truth import Device


class Session:
    """An interactive CLI session on one device. Subclasses fill in the platform's details."""

    platform = ""
    prompt = re.compile(r"$^")
    paging = ""
    show_config = ""
    reject_markers: tuple[str, ...] = ()

    def __init__(
        self,
        device: Device,
        username: str,
        password: str,
        *,
        connect_timeout: float = 5.0,
        command_timeout: float = 15.0,
    ) -> None:
        self.device = device
        self.username = username
        self.password = password
        self.connect_timeout = connect_timeout
        self.command_timeout = command_timeout
        self.connection: asyncssh.SSHClientConnection | None = None
        self.process: asyncssh.SSHClientProcess | None = None

    async def open(self) -> None:
        """Connect, log in and wait for the first prompt."""
        try:
            self.connection = await asyncio.wait_for(
                asyncssh.connect(
                    self.device.host,
                    self.device.port,
                    username=self.username,
                    password=self.password,
                    known_hosts=None,  # lab only: production pins each device's host key
                ),
                self.connect_timeout,
            )
            self.process = await self.connection.create_process()
            await self._read_prompt(self.connect_timeout)
        except Exception as connect_error:
            await self.close()
            raise classify(connect_error) from connect_error
        if self.paging:
            await self.send(self.paging)

    async def close(self) -> None:
        if self.connection:
            self.connection.close()
            self.connection = None

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def _read_prompt(self, wait_seconds: float) -> str:
        process = self.process
        if process is None:
            raise RuntimeError("session is not open")
        buffer = ""

        async def read_until_prompt() -> str:
            nonlocal buffer
            while not (prompt_match := self.prompt.search(buffer)):
                chunk = await process.stdout.read(65536)
                if not chunk:
                    raise EOFError("session closed by the device")
                buffer += chunk
            return buffer[: prompt_match.start()]

        try:
            return await asyncio.wait_for(read_until_prompt(), wait_seconds)
        except TimeoutError as timeout_error:
            raise CommandTimeout(f"no prompt after {wait_seconds}s") from timeout_error

    async def send(self, command: str) -> str:
        """Send one command and return its output, without the prompt."""
        process = self.process
        if process is None:
            raise RuntimeError("session is not open")
        try:
            process.stdin.write(command + "\n")
            output = await self._read_prompt(self.command_timeout)
        except NetworkError:
            raise
        except Exception as send_error:
            raise classify(send_error) from send_error
        return output.strip("\n")

    def _check(self, command: str, output: str) -> None:
        if any(marker in output for marker in self.reject_markers):
            raise CommandRejected(f"{self.device.name} rejected {command!r}: {output.strip()}")

    async def get_config(self) -> list[str]:
        """The running config, one line per item."""
        return [line for line in (await self.send(self.show_config)).splitlines() if line]

    async def bgp_established(self) -> int:
        """How many BGP neighbours are established right now."""
        output = await self.send("show bgp summary")
        count_match = re.search(r"established: (\d+)", output)
        return int(count_match.group(1)) if count_match else 0

    async def apply(self, commands: list[str], confirm_minutes: int | None = None) -> None:
        """Send config commands. Raises CommandRejected if the device refuses one."""
        raise NotImplementedError

    async def confirm(self) -> None:
        """Make an applied change permanent."""
        raise NotImplementedError


class IOSSession(Session):
    """IOS-style: every line is live the moment it is entered."""

    platform = "ios"
    prompt = re.compile(r"[\w.-]+(\(config\))?#$")
    paging = "terminal length 0"
    show_config = "show running-config"
    reject_markers = ("% Invalid", "% Incomplete", "% Ambiguous")

    async def apply(self, commands: list[str], confirm_minutes: int | None = None) -> None:
        # Each line is live as soon as it is entered. There is no undo on the device.
        await self.send("configure terminal")
        for command in commands:
            output = await self.send(command)
            if any(marker in output for marker in self.reject_markers):
                await self.send("end")
                self._check(command, output)
        await self.send("end")

    async def confirm(self) -> None:
        return None


class JunosSession(Session):
    """Junos-style: a private candidate, then "commit confirmed"."""

    platform = "junos"
    prompt = re.compile(r"[\w.-]+@[\w.-]+[>#] $")
    paging = "set cli screen-length 0"
    show_config = "show configuration | display set"
    reject_markers = ("error:",)

    async def apply(self, commands: list[str], confirm_minutes: int | None = 2) -> None:
        # Changes stay in a private candidate until commit. If we vanish after
        # "commit confirmed", the device puts the old config back by itself.
        await self.send("configure private")
        for command in commands:
            output = await self.send(command)
            if any(marker in output for marker in self.reject_markers):
                await self.send("rollback 0")
                await self.send("exit")
                self._check(command, output)
        commit = f"commit confirmed {confirm_minutes}" if confirm_minutes else "commit"
        output = await self.send(commit)
        if "commit complete" not in output:
            await self.send("rollback 0")
            await self.send("exit")
            raise CommandRejected(f"{self.device.name} commit failed: {output.strip()}")
        await self.send("exit")

    async def confirm(self) -> None:
        await self.send("configure private")
        output = await self.send("commit")
        await self.send("exit")
        if "commit complete" not in output:
            raise CommandRejected(f"{self.device.name} confirm failed: {output.strip()}")


SESSION_CLASSES: dict[str, type[Session]] = {"ios": IOSSession, "junos": JunosSession}


def session_for(
    device: Device,
    username: str,
    password: str,
    *,
    connect_timeout: float = 5.0,
    command_timeout: float = 15.0,
) -> Session:
    """A session of the right class for the device's platform. Not opened yet."""
    return SESSION_CLASSES[device.platform](
        device,
        username,
        password,
        connect_timeout=connect_timeout,
        command_timeout=command_timeout,
    )
