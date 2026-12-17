"""Framing and exit rules shared by the app, the room and the exit proxy."""

import json
import re
import struct

OUT, ERR, EXIT, STDIN, STDIN_END, PONG = b"o", b"e", b"x", b"i", b"c", b"p"
MAX_HEADER = 256 * 1024
MAX_FRAME = 1024 * 1024
DEFAULT_PORT = 7070
# The longest run of a command that has the exit.
EXIT_MAX_SECONDS = 600
# The most host names that one command with the exit can name.
MAX_EXIT_HOSTS = 4
# An exact host name: lower-case labels joined by dots, ending in a label that
# starts with a letter. No wildcard and no address in numbers can match.
HOST_NAME = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
# The first line of each connection from the room to the exit proxy: the
# number of the command and the host names that the command named.
EXIT_SCOPE = "UNVEIL-EXIT"
_COMMAND_NUMBER = re.compile(r"[0-9a-f]{12}")


def frame(kind: bytes, payload: bytes = b"") -> bytes:
    return kind + struct.pack(">I", len(payload)) + payload


def header(fields: dict) -> bytes:
    data = json.dumps(fields, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_HEADER:
        raise ValueError("command room: request too large")
    return struct.pack(">I", len(data)) + data


def parse_length(prefix: bytes, limit: int) -> int:
    (length,) = struct.unpack(">I", prefix)
    if length > limit:
        raise ValueError("command room: frame too large")
    return length


def checked_hosts(names) -> tuple:
    """The names as a tuple when they are 1 to MAX_EXIT_HOSTS different exact host names. Raises ValueError."""
    if (not isinstance(names, (list, tuple)) or not 1 <= len(names) <= MAX_EXIT_HOSTS
            or not all(isinstance(name, str) and HOST_NAME.fullmatch(name) for name in names)
            or len(set(names)) != len(names)):
        raise ValueError(f"the exit needs 1 to {MAX_EXIT_HOSTS} different exact host names")
    return tuple(names)


def scope_line(number: str, hosts) -> bytes:
    """The first line of a connection of the command with this number."""
    if not _COMMAND_NUMBER.fullmatch(number):
        raise ValueError("the number of the command is not 12 hex digits")
    return f"{EXIT_SCOPE} {number} {','.join(checked_hosts(hosts))}\r\n".encode("ascii")


def parse_scope_line(line: bytes) -> tuple:
    """(number, host names) from the first line of a connection. Raises ValueError."""
    try:
        word, number, names = line.decode("ascii").removesuffix("\r\n").split(" ")
    except ValueError:
        raise ValueError("the connection has no command scope") from None
    if word != EXIT_SCOPE or not _COMMAND_NUMBER.fullmatch(number):
        raise ValueError("the connection has no command scope")
    return number, checked_hosts(names.split(","))


async def close_stream(writer) -> None:
    """Close one asyncio stream. A stream that the other side closed first is closed already."""
    try:
        writer.close()
        await writer.wait_closed()
    except (ConnectionError, OSError):
        pass
