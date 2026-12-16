"""The exit proxy: the one path to the internet for a command with an approved exit.

Run as ``python -I exit_proxy.py``. Settings come from the environment:

``UNVEIL_EXIT_SOCKET``   socket file the room connects to (required)
``UNVEIL_EXIT_HOSTS``    host list file, one exact host name per line (required)
``UNVEIL_EXIT_RECORDS``  file that gets one line per connection (required)

The proxy serves ``CONNECT host:443`` and nothing else. It opens a connection
only when the host name is on the list and each address of that name is a
public IPv4 address, and it connects to the address it checked. Each decision
is recorded before a byte of the command goes out; a decision that cannot be
recorded is a refusal. The list is read for each connection, so a change to
the file needs no restart. A line that is not an exact host name makes the
list unusable, and each connection is then refused until the line is fixed.
"""

import asyncio
import ipaddress
import json
import os
import re
import socket
import sys
import time

PORT = 443
MAX_REQUEST = 8192
MAX_TUNNELS = 32
REQUEST_SECONDS = 10
CONNECT_SECONDS = 10
CLOSE_SECONDS = 5
# Lower-case labels joined by dots, ending in a label that starts with a
# letter. No wildcard and no address in numbers can match.
_NAME = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)
_tunnels = 0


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
                if not _NAME.match(entry):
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


def check_target(host: str, port: int, hosts: frozenset) -> None:
    if not _NAME.match(host):
        raise Refused("the target is not an exact host name")
    if port != PORT:
        raise Refused(f"port {port} is not allowed for host {host}; only port {PORT}")
    if host not in hosts:
        raise Refused(f"host {host} is not on the host list")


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


def write_record(path: str, target: str, decision: str, reason: str = "") -> None:
    line = json.dumps({
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target": target[:300], "decision": decision, "reason": reason,
    }, separators=(",", ":")) + "\n"
    handle = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(handle, line.encode("utf-8"))
    finally:
        os.close(handle)


async def _pump(reader, writer) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                return
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, OSError):
        return


async def _close(writer) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except (ConnectionError, OSError):
        pass


async def _answer(writer, status: str) -> None:
    writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii"))
    await writer.drain()


async def handle(reader, writer, hosts_path: str, records_path: str) -> None:
    global _tunnels
    upstream = None
    target = ""
    _tunnels += 1
    try:
        try:
            if _tunnels > MAX_TUNNELS:
                raise Refused("the exit is busy")
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), REQUEST_SECONDS)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                raise Refused("the request is not a CONNECT request") from None
            host, port = parse_target(head)
            target = f"{host}:{port}"
            check_target(host, port, read_hosts(hosts_path))
            upstream_reader, upstream = await connect(host)
            try:
                write_record(records_path, target, "allowed")
            except OSError:
                raise Refused("the connection cannot be recorded") from None
        except Refused as refusal:
            try:
                write_record(records_path, target, "refused", str(refusal))
            except OSError:
                print("exit proxy: a refusal could not be recorded", flush=True)
            await _answer(writer, f"403 exit proxy: {refusal}")
            return
        await _answer(writer, "200 Connection established")
        pumps = [asyncio.create_task(_pump(reader, upstream)),
                 asyncio.create_task(_pump(upstream_reader, writer))]
        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        _done, late = await asyncio.wait(pumps, timeout=CLOSE_SECONDS)
        for task in late:
            task.cancel()
    except (ConnectionError, OSError):
        pass
    finally:
        _tunnels -= 1
        if upstream is not None:
            await _close(upstream)
        await _close(writer)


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
