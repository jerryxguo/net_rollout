"""Two kinds of failure, handled differently.

Transient: the network blinked. Safe to retry with back-off, but only while
nothing has been changed (connecting, reading).

Permanent: retrying gives the same answer. A rejected command, bad credentials,
or a change that did not verify. These trip the circuit breaker at once.
"""

import asyncio

import asyncssh


class NetworkError(Exception):
    """Base for every error that fails one device. `kind` is what gets recorded."""

    permanent = False

    @property
    def kind(self) -> str:
        """The error's class name, for the audit trail and summaries."""
        return type(self).__name__


class TransientError(NetworkError):
    """Worth another try after a wait, while nothing has been changed."""


class ConnectTimeout(TransientError):
    """The device did not answer in time."""


class ConnectRefused(TransientError):
    """The device, or something in front of it, refused the connection."""


class ConnectionDropped(TransientError):
    """The session closed halfway through."""


class CommandTimeout(TransientError):
    """A command got no prompt back in time."""


class PermanentError(NetworkError):
    """Retrying gives the same answer."""

    permanent = True


class AuthFailed(PermanentError):
    """The device rejected our credentials."""


class CommandRejected(PermanentError):
    """The device rejected a command or a commit."""


class VerificationFailed(PermanentError):
    """The device accepted the change, but reading it back shows it is not right."""


def classify(error: BaseException) -> NetworkError:
    """Turn library and OS errors into our two families."""
    if isinstance(error, NetworkError):
        return error
    if isinstance(error, asyncssh.PermissionDenied):
        return AuthFailed(f"authentication failed: {error}")
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return ConnectTimeout("timed out")
    if isinstance(error, ConnectionRefusedError):
        return ConnectRefused(str(error) or "connection refused")
    if isinstance(
        error,
        (
            asyncssh.ConnectionLost,
            asyncssh.DisconnectError,
            BrokenPipeError,
            ConnectionResetError,
            EOFError,
        ),
    ):
        return ConnectionDropped(f"session dropped: {error}")
    if isinstance(error, OSError):
        return ConnectRefused(f"network error: {error}")
    raise error  # a bug in our code: let it surface, do not hide it as a network error
