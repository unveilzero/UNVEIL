"""The exit proxy: host names that the command named and the list holds, on port 443 only,
and a record of each connection.
The relay: the loopback end of the proxy inside the private space of a command."""

import asyncio
import json
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from src.command_room import exit_proxy, wire

PUBLIC = "93.184.216.34"
RELAY = Path(exit_proxy.__file__).with_name("exit_relay.py")
# The first line that the room writes for the test command, and the names in it.
NUMBER = "0123456789ab"
NAMED = ("files.example.org", "other.example.org", "sub.files.example.org")
SCOPE = wire.scope_line(NUMBER, NAMED)


@pytest.fixture
def box():
    # A socket path has a short length limit, so the folder is not the pytest one.
    folder = Path(tempfile.mkdtemp(prefix="exit"))
    (folder / "hosts.txt").write_text("# hosts\nfiles.example.org\n\nPackages.Example.org\n")
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


class _Proxy:
    def __init__(self, box, records=None):
        self.socket = str(box / "exit.sock")
        self.hosts = str(box / "hosts.txt")
        self.records = str(records or box / "records.jsonl")

    async def __aenter__(self):
        self.task = asyncio.create_task(exit_proxy.serve(self.socket, self.hosts, self.records))
        for _ in range(200):
            if Path(self.socket).exists():
                return self
            await asyncio.sleep(0.01)
        raise AssertionError("the proxy did not start")

    async def __aexit__(self, *_):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def ask(self, request: bytes, scope: bytes = SCOPE):
        reader, writer = await asyncio.open_unix_connection(self.socket)
        writer.write(scope + request)
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        return head.split(b"\r\n", 1)[0].decode(), reader, writer

    def lines(self):
        return [json.loads(line) for line in Path(self.records).read_text().splitlines()]


def _hello(name: str, *extensions: bytes) -> bytes:
    """A TLS client hello in one record that asks for ``name``."""
    host = name.encode()
    server_name = (len(host) + 3).to_bytes(2, "big") + b"\x00" + len(host).to_bytes(2, "big") + host
    listed = b"\x00\x00" + len(server_name).to_bytes(2, "big") + server_name + b"".join(extensions)
    body = b"\x03\x03" + bytes(32) + b"\x00" + b"\x00\x02\x13\x01" + b"\x01\x00" + len(listed).to_bytes(2, "big") + listed
    message = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + len(message).to_bytes(2, "big") + message


def _connect(target: str) -> bytes:
    return f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode()


def _no_lookup(monkeypatch):
    async def forbidden(*_):
        raise AssertionError("no lookup and no connection for a refused target")
    monkeypatch.setattr(exit_proxy, "_lookup", forbidden)
    monkeypatch.setattr(exit_proxy, "_open", forbidden)


def _addresses(monkeypatch, addresses):
    async def lookup(_host):
        return addresses
    monkeypatch.setattr(exit_proxy, "_lookup", lookup)


def test_the_list_holds_exact_host_names(box):
    assert exit_proxy.read_hosts(str(box / "hosts.txt")) == {"files.example.org", "packages.example.org"}


@pytest.mark.parametrize("line", [
    "*.example.org", "example.*", "93.184.216.34", "0x5d.0xb8.0xd8.0x22", "1558763554",
    "[2001:db8::1]", "files.example.org:443", "https://files.example.org", "localhost",
    "files.example.org extra", "files..example.org", "-files.example.org",
])
def test_a_line_that_is_not_an_exact_host_name_makes_the_list_unusable(box, line):
    (box / "hosts.txt").write_text(f"files.example.org\n{line}\n")
    with pytest.raises(exit_proxy.Refused, match="line 2"):
        exit_proxy.read_hosts(str(box / "hosts.txt"))


def test_a_list_that_cannot_be_read_is_a_refusal(box):
    with pytest.raises(exit_proxy.Refused, match="cannot be read"):
        exit_proxy.read_hosts(str(box / "missing.txt"))


@pytest.mark.parametrize("request_bytes, reason", [
    (_connect("other.example.org:443"), "host other.example.org is not on the host list"),
    (_connect("sub.files.example.org:443"), "host sub.files.example.org is not on the host list"),
    (_connect("files.example.org:80"), "port 80 is not allowed for host files.example.org; only port 443"),
    (_connect("files.example.org:8443"), "port 8443 is not allowed"),
    (_connect("93.184.216.34:443"), "the target is not an exact host name"),
    (_connect("127.0.0.1:443"), "the target is not an exact host name"),
    (_connect("[::1]:443"), "the target is not an exact host name"),
    (_connect("*.example.org:443"), "the target is not an exact host name"),
    (_connect("files.example.org.:443"), "the target is not an exact host name"),
    (_connect("files.example.org"), "the target is not host:port"),
    (b"GET http://files.example.org/ HTTP/1.1\r\nHost: files.example.org\r\n\r\n", "the request is not a CONNECT request"),
    (b"CONNECT files.example.org:443\r\n\r\n", "the request is not a CONNECT request"),
])
async def test_a_target_outside_the_rules_is_refused_and_recorded(box, monkeypatch, request_bytes, reason):
    _no_lookup(monkeypatch)
    async with _Proxy(box) as proxy:
        status, reader, _writer = await proxy.ask(request_bytes)
        assert status.startswith("HTTP/1.1 403 exit proxy: ") and reason in status
        assert await reader.read() == b""
        (record,) = proxy.lines()
        assert record["decision"] == "refused" and reason in record["reason"]
        assert record["command"] == NUMBER


@pytest.mark.parametrize("names", [
    ["files.example.org"], ("files.example.org", "packages.example.org"), ["a.example.org", "b.example.org", "c.example.org", "d.example.org"],
])
def test_the_first_line_carries_the_number_and_the_host_names_of_a_command(names):
    assert wire.parse_scope_line(wire.scope_line(NUMBER, names)) == (NUMBER, tuple(names))


@pytest.mark.parametrize("names", [
    [], ["a.example.org", "b.example.org", "c.example.org", "d.example.org", "e.example.org"],
    ["files.example.org", "files.example.org"], ["*.example.org"], ["93.184.216.34"], ["files.example.org:443"],
    ["Files.Example.org"], ["files.example.org,other.example.org"], ["files.example.org "], [5], "files.example.org", None, True,
    [["files.example.org"]], [{}],
])
def test_the_exit_takes_one_to_four_different_exact_host_names(names):
    with pytest.raises(ValueError, match="1 to 4 different exact host names"):
        wire.checked_hosts(names)
    with pytest.raises(ValueError):
        wire.scope_line(NUMBER, names)


@pytest.mark.parametrize("scope", [
    b"",
    b"UNVEIL-EXIT 0123456789ab\r\n",
    b"UNVEIL-EXIT 0123456789AB files.example.org\r\n",
    b"UNVEIL-EXIT 123 files.example.org\r\n",
    b"UNVEIL-EXIT 0123456789ab *.example.org\r\n",
    b"UNVEIL-EXIT 0123456789ab files.example.org,files.example.org\r\n",
    b"UNVEIL-EXIT 0123456789ab a.example.org,b.example.org,c.example.org,d.example.org,e.example.org\r\n",
    b"UNVEIL-EXIT 0123456789ab files.example.org extra\r\n",
    b"OTHER 0123456789ab files.example.org\r\n",
    b"\xff\xfe\r\n",
])
async def test_a_connection_with_no_first_line_of_the_room_is_refused_and_recorded(box, monkeypatch, scope):
    _no_lookup(monkeypatch)
    async with _Proxy(box) as proxy:
        status, reader, _writer = await proxy.ask(_connect("files.example.org:443"), scope)
        assert status == "HTTP/1.1 403 exit proxy: the connection has no command scope"
        assert await reader.read() == b""
        (record,) = proxy.lines()
        assert (record["decision"], record["command"], record["target"]) == ("refused", "", "")


async def test_a_listed_host_that_the_command_did_not_name_is_refused_and_recorded(box, monkeypatch):
    _no_lookup(monkeypatch)
    async with _Proxy(box) as proxy:
        scope = wire.scope_line(NUMBER, ("packages.example.org",))
        status, reader, _writer = await proxy.ask(_connect("files.example.org:443"), scope)
        assert status == "HTTP/1.1 403 exit proxy: host files.example.org is not a host that this command named"
        assert await reader.read() == b""
        (record,) = proxy.lines()
        assert (record["decision"], record["command"], record["target"]) == ("refused", NUMBER, "files.example.org:443")


async def test_an_empty_list_refuses_each_connection(box, monkeypatch):
    _no_lookup(monkeypatch)
    (box / "hosts.txt").write_text("# no host yet\n")
    async with _Proxy(box) as proxy:
        status, _reader, _writer = await proxy.ask(_connect("files.example.org:443"))
        assert "403" in status and "is not on the host list" in status


async def test_an_unusable_list_refuses_a_listed_host_too(box, monkeypatch):
    _no_lookup(monkeypatch)
    (box / "hosts.txt").write_text("files.example.org\n*.example.org\n")
    async with _Proxy(box) as proxy:
        status, _reader, _writer = await proxy.ask(_connect("files.example.org:443"))
        assert "403" in status and "line 2 of the host list" in status


@pytest.mark.parametrize("addresses", [
    ["10.0.0.5"], ["127.0.0.1"], ["172.17.0.2"], ["192.168.1.9"], ["169.254.169.254"],
    ["100.64.0.1"], ["0.0.0.0"], [PUBLIC, "10.0.0.5"], [],
])
async def test_a_name_that_leads_to_an_address_that_is_not_public_is_refused(box, monkeypatch, addresses):
    _no_lookup(monkeypatch)
    _addresses(monkeypatch, addresses)
    async with _Proxy(box) as proxy:
        status, _reader, _writer = await proxy.ask(_connect("files.example.org:443"))
        assert "403" in status and "files.example.org" in status
        assert proxy.lines()[0]["decision"] == "refused"


HELLO = _hello("files.example.org")


def test_the_name_is_read_from_the_hello_of_a_real_client():
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = ssl.create_default_context().wrap_bio(incoming, outgoing, server_hostname="Files.Example.org")
    with pytest.raises(ssl.SSLWantReadError):
        client.do_handshake()
    assert exit_proxy.hello_name(outgoing.read()) == "files.example.org"
    assert exit_proxy.hello_name(HELLO) == "files.example.org"


@pytest.fixture
def upstream(monkeypatch):
    """A stand-in for the listed host: it answers with what it got. ``got`` holds that data."""
    monkeypatch.setitem(exit_proxy._window, "start", None)
    got = []

    async def echo(reader, writer):
        got.append(await reader.read(65536))
        writer.write(b"upstream:" + got[-1])
        await writer.drain()
        got.append(await reader.read())
        writer.close()

    async def open_local(address):
        got.append(address)
        return await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])

    async def start():
        nonlocal server
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        return server

    server = None
    _addresses(monkeypatch, [PUBLIC])
    monkeypatch.setattr(exit_proxy, "_open", open_local)
    return start, got


async def _records(proxy, count):
    for _ in range(200):
        if len(proxy.lines()) >= count:
            break
        await asyncio.sleep(0.01)
    return proxy.lines()


async def test_a_listed_host_gets_a_tunnel_to_the_checked_address_and_two_records(box, upstream):
    start, got = upstream
    async with await start(), _Proxy(box) as proxy:
        status, reader, writer = await proxy.ask(_connect("Files.Example.org:443"))
        assert status == "HTTP/1.1 200 Connection established"
        writer.write(HELLO)
        await writer.drain()
        assert await reader.readexactly(len(b"upstream:" + HELLO)) == b"upstream:" + HELLO
        writer.write(b"more")
        writer.write_eof()
        assert await reader.read() == b""
        assert got == [PUBLIC, HELLO, b"more"]
        allowed, closed = await _records(proxy, 2)
        assert allowed["target"] == "files.example.org:443" and allowed["decision"] == "allowed"
        assert allowed["command"] == closed["command"] == NUMBER
        assert (closed["decision"], closed["sent"], closed["received"]) == (
            "closed", len(HELLO) + 4, len(b"upstream:" + HELLO))


@pytest.mark.parametrize("first, reason", [
    (_hello("other.example.org"), "the connection is for other.example.org, not for the listed host files.example.org"),
    (_hello("files.example.org", b"\xfe\x0d\x00\x00"), "the connection hides the name of its host"),
    (_hello("files.example.org", b"\x00\x00\x00\x00"), exit_proxy.NO_HELLO_REASON),
    (_hello("files.example.org")[:-1], exit_proxy.NO_HELLO_REASON),
    (_hello("files.example.org") + b"\x00", None),
    (b"GET / HTTP/1.1\r\nHost: files.example.org\r\n\r\n", exit_proxy.NO_HELLO_REASON),
    (b"\x16\x03\x01\xff\xff" + bytes(64), exit_proxy.NO_HELLO_REASON),
    (b"", exit_proxy.NO_HELLO_REASON),
])
async def test_a_connection_that_does_not_name_the_listed_host_in_its_hello_sends_no_byte_to_a_host(box, upstream, first, reason):
    start, got = upstream
    async with await start(), _Proxy(box) as proxy:
        status, reader, writer = await proxy.ask(_connect("files.example.org:443"))
        assert status == "HTTP/1.1 200 Connection established"
        writer.write(first)
        writer.write_eof()
        if reason is None:
            # Data after a good hello is data of the tunnel.
            assert (await reader.read()).startswith(b"upstream:")
            return
        assert await reader.read() == b""
        _allowed, stopped = await _records(proxy, 2)
        assert (stopped["decision"], stopped["reason"], stopped["received"]) == ("stopped", reason, 0)
        assert got == [PUBLIC, b"", b""]


async def test_the_send_limit_stops_a_tunnel_and_refuses_the_next_connection(box, upstream, monkeypatch):
    start, got = upstream
    monkeypatch.setattr(exit_proxy, "SEND_LIMIT", len(HELLO) + 10)
    async with await start(), _Proxy(box) as proxy:
        _status, reader, writer = await proxy.ask(_connect("files.example.org:443"))
        writer.write(HELLO)
        await writer.drain()
        await reader.readexactly(len(b"upstream:" + HELLO))
        writer.write(b"x" * 11)
        await writer.drain()
        assert await reader.read() == b""
        assert got == [PUBLIC, HELLO, b""]
        _allowed, stopped = await _records(proxy, 2)
        assert (stopped["decision"], stopped["reason"], stopped["sent"]) == (
            "stopped", exit_proxy.SEND_LIMIT_REASON, len(HELLO))
        status, _reader, _writer = await proxy.ask(_connect("files.example.org:443"))
        assert status == "HTTP/1.1 403 exit proxy: " + exit_proxy.SEND_LIMIT_REASON
        # A new window gives the room back.
        monkeypatch.setitem(exit_proxy._window, "start", None)
        status, _reader, _writer = await proxy.ask(_connect("files.example.org:443"))
        assert status == "HTTP/1.1 200 Connection established"


async def test_the_connection_limit_refuses_each_next_connection_with_one_record(box, monkeypatch):
    _no_lookup(monkeypatch)
    monkeypatch.setitem(exit_proxy._window, "start", None)
    monkeypatch.setattr(exit_proxy, "CONNECTION_LIMIT", 2)
    async with _Proxy(box) as proxy:
        for _ in range(2):
            status, _reader, _writer = await proxy.ask(_connect("other.example.org:443"))
            assert "is not on the host list" in status
        for _ in range(3):
            status, _reader, _writer = await proxy.ask(_connect("files.example.org:443"))
            assert status == "HTTP/1.1 403 exit proxy: " + exit_proxy.CONNECTION_LIMIT_REASON
        (over,) = proxy.lines()[2:]
        assert (over["reason"], over["command"]) == (exit_proxy.CONNECTION_LIMIT_REASON, NUMBER)


@pytest.mark.parametrize("name", ["files.example.org\n", "files.example.org\r"])
def test_a_host_name_with_a_line_end_is_not_an_exact_host_name(name):
    with pytest.raises(exit_proxy.Refused, match="not an exact host name"):
        exit_proxy.check_target(name, 443, ("files.example.org",), frozenset({"files.example.org"}))


async def test_a_connection_that_cannot_be_recorded_is_refused(box, upstream):
    start, _got = upstream
    async with await start(), _Proxy(box, records=box / "missing" / "records.jsonl") as proxy:
        status, reader, _writer = await proxy.ask(_connect("files.example.org:443"))
        assert "403" in status and "cannot be recorded" in status
        assert await reader.read() == b""


async def test_a_request_that_is_too_long_is_refused(box, monkeypatch):
    _no_lookup(monkeypatch)
    async with _Proxy(box) as proxy:
        status, _reader, _writer = await proxy.ask(
            b"CONNECT files.example.org:443 HTTP/1.1\r\nX: " + b"a" * 20000 + b"\r\n\r\n")
        assert "403" in status and "not a CONNECT request" in status


# ── The relay ───────────────────────────────────────────────────────────────
def _run_relay(box, answer, command):
    """Run one command behind the relay. A stand-in proxy sends ``answer`` and then echoes."""
    def serve():
        connection, _ = listener.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(answer)
            while data := connection.recv(65536):
                connection.sendall(b"echo:" + data)

    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(box / "proxy.sock"))
        listener.listen()
        threading.Thread(target=serve, daemon=True).start()
        return subprocess.run([sys.executable, "-I", str(RELAY), str(box / "proxy.sock"), "--", "/bin/bash", "-c", command],
                              capture_output=True, timeout=30)


_TALK = ("exec 3<>/dev/tcp/127.0.0.1/${https_proxy##*:}; printf 'CONNECT files.example.org:443 HTTP/1.1\\r\\n\\r\\n' >&3;"
         " read -r status <&3; read -r blank <&3; echo \"${status%$'\\r'}\"; ")


def test_the_relay_carries_a_tunnel_both_ways_and_keeps_the_exit_code(box):
    done = _run_relay(box, b"HTTP/1.1 200 Connection established\r\n\r\n",
                      _TALK + "printf 'ping\\n' >&3; read -r back <&3; echo \"$back\"; [ \"$HTTPS_PROXY\" = \"$https_proxy\" ]; exit 9")
    assert done.stdout == b"HTTP/1.1 200 Connection established\necho:ping\n"
    assert done.returncode == 9 and done.stderr == b""


def test_the_relay_copies_a_refusal_to_the_error_output(box):
    done = _run_relay(box, b"HTTP/1.1 403 exit proxy: host files.example.org is not on the host list\r\n\r\n", _TALK)
    assert done.stdout == b"HTTP/1.1 403 exit proxy: host files.example.org is not on the host list\n"
    assert done.stderr == b"exit proxy: host files.example.org is not on the host list\n"


def test_the_relay_copies_each_answer_that_is_not_a_tunnel_to_the_error_output(box):
    done = _run_relay(box, b"HTTP/1.1 502 exit proxy: the proxy did not answer the room\r\n\r\n", _TALK)
    assert done.stdout == b"HTTP/1.1 502 exit proxy: the proxy did not answer the room\n"
    assert done.stderr == b"exit proxy: the proxy did not answer the room\n"


def test_the_server_check_script_looks_for_the_refusal_texts_of_the_proxy():
    script = (Path(exit_proxy.__file__).parents[2] / "deploy" / "cloud" / "check-box.sh").read_text()
    for host, word in (("named.example.org", "{named}"), ("other.example.org", "{other}")):
        with pytest.raises(exit_proxy.Refused) as refusal:
            exit_proxy.check_target(host, 443, ("named.example.org",), frozenset())
        assert f"403 exit proxy: {refusal.value}".replace(host, word) in script


def test_the_relay_says_when_the_proxy_does_not_answer(box):
    done = subprocess.run([sys.executable, "-I", str(RELAY), str(box / "missing.sock"), "--", "/bin/bash", "-c", _TALK],
                          capture_output=True, timeout=30)
    assert done.stdout == b"HTTP/1.1 502 exit proxy: the proxy did not answer\n"
    assert done.stderr == b"exit proxy: the proxy did not answer\n"


def test_the_relay_needs_a_socket_and_a_command(box):
    done = subprocess.run([sys.executable, "-I", str(RELAY), str(box / "proxy.sock")], capture_output=True, timeout=30)
    assert done.returncode == 125 and b"usage" in done.stderr
    missing = subprocess.run([sys.executable, "-I", str(RELAY), str(box / "proxy.sock"), "--", "/no/such/program"],
                             capture_output=True, timeout=30)
    assert missing.returncode == 127 and b"did not start" in missing.stderr
