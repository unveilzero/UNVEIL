"""The exit proxy: the one path to the internet for a command with an approved exit.

Run as ``python -I exit_proxy.py``. Settings come from the environment:

``UNVEIL_EXIT_SOCKET``   socket file the room connects to (required)
``UNVEIL_EXIT_HOSTS``    host list file, one exact host name per line (required)
``UNVEIL_EXIT_RECORDS``  file that gets one line per connection (required)

The proxy serves ``CONNECT host:443`` and nothing else. Each connection comes
from the room and starts with one line that the room writes: the number of
the command and the host names that the command named. The proxy opens a
connection only when the command named the host, the host name is on the list
and each address of that name is a public IPv4 address, and it connects to
the address it checked. Each decision
is recorded before a byte of the command goes out; a decision that cannot be
recorded is a refusal. The list is read for each connection, so a change to
the file needs no restart. A line that is not an exact host name makes the
list unusable, and each connection is then refused until the line is fixed.

A connection must start with a TLS hello that names the listed host in the
clear; the proxy stops each other connection before a byte reaches the host.
In one window of ``WINDOW_SECONDS``, all commands together can send
``SEND_LIMIT`` bytes and can make ``CONNECTION_LIMIT`` connections. When a
connection ends, a second record gives the bytes that it sent and received.
"""

import asyncio
import ipaddress
import json
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wire  # noqa: E402

PORT = 443
MAX_REQUEST = 8192
MAX_TUNNELS = 32
REQUEST_SECONDS = 10
CONNECT_SECONDS = 10
CLOSE_SECONDS = 5
MAX_HELLO = 16384
WINDOW_SECONDS = 3600
SEND_LIMIT = 8 * 1024 * 1024
SEND_LIMIT_REASON = "the send limit of the exit is used up for now"
CONNECTION_LIMIT = 2000
CONNECTION_LIMIT_REASON = "the connection limit of the exit is used up for now"
NO_HELLO_REASON = "the connection does not start with a TLS hello that names its host"
# TLS numbers: the handshake record, the client hello, and two of its extensions.
_HANDSHAKE, _CLIENT_HELLO, _SERVER_NAME, _HIDDEN_HELLO = 22, 1, 0, 0xFE0D
_tunnels = 0
_window = {"start": None, "sent": 0, "connections": 0}


class Refused(Exception):
    """A connection the proxy does not open. The text goes to the command and to the records."""


def read_hosts(path: str) -> frozenset:
    """The host names on the list. Blank lines and lines that start with # are skipped."""
    names = set()
    try:
        with open(path, encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                entry = line.strip().lower()
                if not entry or entry.startswith("#"):
                    continue
                if not wire.HOST_NAME.fullmatch(entry):
                    raise Refused(f"line {number} of the host list is not an exact host name")
                names.add(entry)
    except (OSError, UnicodeDecodeError):
        raise Refused("the host list cannot be read") from None
    return frozenset(names)


def parse_target(head: bytes) -> tuple:
    """('host', port) from the first line of a CONNECT request."""
    try:
        parts = head.split(b"\r\n", 1)[0].decode("ascii").split(" ")
    except UnicodeDecodeError:
        raise Refused("the request is not a CONNECT request") from None
    if len(parts) != 3 or parts[0] != "CONNECT" or not parts[2].startswith("HTTP/1."):
        raise Refused("the request is not a CONNECT request")
    host, separator, port = parts[1].rpartition(":")
    if not separator or not port.isdigit() or len(port) > 5:
        raise Refused("the target is not host:port")
    return host.lower(), int(port)


def check_target(host: str, port: int, named: tuple, hosts: frozenset) -> None:
    """Refuse a target that is not a host name that the command named and the list holds, on the one port."""
    if not wire.HOST_NAME.fullmatch(host):
        raise Refused("the target is not an exact host name")
    if port != PORT:
        raise Refused(f"port {port} is not allowed for host {host}; only port {PORT}")
    if host not in named:
        raise Refused(f"host {host} is not a host that this command named")
    if host not in hosts:
        raise Refused(f"host {host} is not on the host list")


def _current() -> dict:
    """The counts of the current window. A new window starts with no counts."""
    now = time.monotonic()
    if _window["start"] is None or now - _window["start"] >= WINDOW_SECONDS:
        _window.update(start=now, sent=0, connections=0)
    return _window


def _send_room() -> int:
    """The bytes that the commands can still send in the current window."""
    return SEND_LIMIT - _current()["sent"]


def _spend(count: int) -> bool:
    """Take ``count`` bytes from the send limit. A count that does not fit ends the window's room."""
    if count > _send_room():
        _window["sent"] = SEND_LIMIT
        return False
    _window["sent"] += count
    return True


def _number(data: bytes, start: int, size: int) -> int:
    if start + size > len(data):
        raise ValueError("short")
    return int.from_bytes(data[start:start + size], "big")


def hello_name(record: bytes) -> str:
    """The host name that a TLS client hello asks for. ``record`` is one whole TLS record."""
    try:
        if _number(record, 0, 1) != _HANDSHAKE or _number(record, 5, 1) != _CLIENT_HELLO:
            raise ValueError("not a client hello")
        if _number(record, 6, 3) != len(record) - 9:
            raise ValueError("the hello does not fill one record")
        at = 9 + 2 + 32                                # version and random
        at += 1 + _number(record, at, 1)               # session id
        at += 2 + _number(record, at, 2)               # cipher suites
        at += 1 + _number(record, at, 1)               # compression methods
        end = at + 2 + _number(record, at, 2)
        at += 2
        if end != len(record):
            raise ValueError("data after the extensions")
        names = []
        while at < end:
            kind, size = _number(record, at, 2), _number(record, at + 2, 2)
            body = record[at + 4:at + 4 + size]
            at += 4 + size
            if at > end:
                raise ValueError("short extension")
            if kind == _HIDDEN_HELLO:
                raise Refused("the connection hides the name of its host")
            if kind == _SERVER_NAME:
                # One list with one entry of the type host name.
                if _number(body, 0, 2) != size - 2 or _number(body, 2, 1) != 0 or _number(body, 3, 2) != size - 5:
                    raise ValueError("not one host name")
                names.append(body[5:].decode("ascii").lower())
        if len(names) != 1:
            raise ValueError("no host name")
        return names[0]
    except (ValueError, UnicodeDecodeError):
        raise Refused(NO_HELLO_REASON) from None


async def _read_hello(reader) -> bytes:
    """The first TLS record of a connection, whole."""
    try:
        head = await reader.readexactly(5)
        size = int.from_bytes(head[3:], "big")
        if head[0] != _HANDSHAKE or not 0 < size <= MAX_HELLO:
            raise Refused(NO_HELLO_REASON)
        return head + await reader.readexactly(size)
    except asyncio.IncompleteReadError:
        raise Refused(NO_HELLO_REASON) from None


async def _checked_hello(reader, host: str) -> bytes:
    """The hello of a connection to ``host``, taken from the send limit."""
    try:
        hello = await asyncio.wait_for(_read_hello(reader), REQUEST_SECONDS)
    except asyncio.TimeoutError:
        raise Refused(NO_HELLO_REASON) from None
    name = hello_name(hello)
    if name != host:
        raise Refused(f"the connection is for {name}, not for the listed host {host}"
                      if wire.HOST_NAME.fullmatch(name) else NO_HELLO_REASON)
    if not _spend(len(hello)):
        raise Refused(SEND_LIMIT_REASON)
    return hello


async def _lookup(host: str) -> list:
    found = await asyncio.get_running_loop().getaddrinfo(
        host, PORT, family=socket.AF_INET, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(item[4][0] for item in found))


async def _open(address: str):
    return await asyncio.open_connection(address, PORT)


async def connect(host: str):
    """Open a connection to a checked public address of ``host``."""
    try:
        addresses = await asyncio.wait_for(_lookup(host), CONNECT_SECONDS)
    except (OSError, asyncio.TimeoutError):
        raise Refused(f"host {host} has no address") from None
    if not addresses or not all(ipaddress.ip_address(address).is_global for address in addresses):
        raise Refused(f"host {host} leads to an address that is not public")
    for address in addresses:
        try:
            return await asyncio.wait_for(_open(address), CONNECT_SECONDS)
        except (OSError, asyncio.TimeoutError):
            continue
    raise Refused(f"host {host} did not accept the connection")


def write_record(path: str, command: str, target: str, decision: str, reason: str = "", **counts: int) -> None:
    line = json.dumps({
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "command": command, "target": target[:300], "decision": decision, "reason": reason, **counts,
    }, separators=(",", ":")) + "\n"
    handle = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(handle, line.encode("utf-8"))
    finally:
        os.close(handle)


async def _pump(reader, writer, tunnel: dict, count: str) -> None:
    """Copy until the source ends. Bytes that go out are taken from the send limit."""
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                return
            if count == "sent" and not _spend(len(chunk)):
                tunnel["stopped"] = SEND_LIMIT_REASON
                return
            tunnel[count] += len(chunk)
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, OSError):
        return


async def _answer(writer, status: str) -> None:
    writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii"))
    await writer.drain()


async def handle(reader, writer, hosts_path: str, records_path: str) -> None:
    global _tunnels
    upstream = None
    command = target = ""
    _tunnels += 1
    try:
        try:
            window = _current()
            window["connections"] += 1
            try:
                command, named = wire.parse_scope_line(
                    await asyncio.wait_for(reader.readuntil(b"\r\n"), REQUEST_SECONDS))
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ValueError):
                raise Refused("the connection has no command scope") from None
            if window["connections"] > CONNECTION_LIMIT:
                raise Refused(CONNECTION_LIMIT_REASON)
            if _tunnels > MAX_TUNNELS:
                raise Refused("the exit is busy")
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), REQUEST_SECONDS)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                raise Refused("the request is not a CONNECT request") from None
            host, port = parse_target(head)
            target = f"{host}:{port}"
            check_target(host, port, named, read_hosts(hosts_path))
            if _send_room() <= 0:
                raise Refused(SEND_LIMIT_REASON)
            upstream_reader, upstream = await connect(host)
            try:
                write_record(records_path, command, target, "allowed")
            except OSError:
                raise Refused("the connection cannot be recorded") from None
        except Refused as refusal:
            # Only the first refusal over the connection limit gets a record,
            # so the records stay small.
            if _window["connections"] <= CONNECTION_LIMIT + 1:
                try:
                    write_record(records_path, command, target, "refused", str(refusal))
                except OSError:
                    print("exit proxy: a refusal could not be recorded", flush=True)
            await _answer(writer, f"403 exit proxy: {refusal}")
            return
        tunnel = {"sent": 0, "received": 0, "stopped": ""}
        try:
            await _answer(writer, "200 Connection established")
            hello = await _checked_hello(reader, host)
            tunnel["sent"] = len(hello)
            upstream.write(hello)
            await upstream.drain()
            pumps = [asyncio.create_task(_pump(reader, upstream, tunnel, "sent")),
                     asyncio.create_task(_pump(upstream_reader, writer, tunnel, "received"))]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            _done, late = await asyncio.wait(pumps, timeout=CLOSE_SECONDS)
            for task in late:
                task.cancel()
        except Refused as stop:
            tunnel["stopped"] = str(stop)
        finally:
            try:
                write_record(records_path, command, target, "stopped" if tunnel["stopped"] else "closed",
                             tunnel["stopped"], sent=tunnel["sent"], received=tunnel["received"])
            except OSError:
                print("exit proxy: the end of a connection could not be recorded", flush=True)
    except (ConnectionError, OSError):
        pass
    finally:
        _tunnels -= 1
        if upstream is not None:
            await wire.close_stream(upstream)
        await wire.close_stream(writer)


async def serve(socket_path: str, hosts_path: str, records_path: str) -> None:
    if os.path.exists(socket_path):
        os.unlink(socket_path)

    async def accept(reader, writer):
        await handle(reader, writer, hosts_path, records_path)

    server = await asyncio.start_unix_server(accept, socket_path, limit=MAX_REQUEST)
    # The room runs as a different user and must be able to connect.
    os.chmod(socket_path, 0o666)
    print(f"exit proxy: listening on {socket_path}; host list {hosts_path}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    settings = [os.environ.get(name, "") for name in
                ("UNVEIL_EXIT_SOCKET", "UNVEIL_EXIT_HOSTS", "UNVEIL_EXIT_RECORDS")]
    if not all(settings):
        print("exit proxy: UNVEIL_EXIT_SOCKET, UNVEIL_EXIT_HOSTS and UNVEIL_EXIT_RECORDS "
              "are required; not starting.", flush=True)
        time.sleep(30)
        sys.exit(1)
    try:
        asyncio.run(serve(*settings))
    except KeyboardInterrupt:
        pass
