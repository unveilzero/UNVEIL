"""The exit proxy: listed host names on port 443 only, and a record of each connection."""

import asyncio
import json
import shutil
import tempfile
from pathlib import Path

import pytest

from src.command_room import exit_proxy

PUBLIC = "93.184.216.34"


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

    async def ask(self, request: bytes):
        reader, writer = await asyncio.open_unix_connection(self.socket)
        writer.write(request)
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        return head.split(b"\r\n", 1)[0].decode(), reader, writer

    def lines(self):
        return [json.loads(line) for line in Path(self.records).read_text().splitlines()]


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


async def _echo_server():
    async def echo(reader, writer):
        writer.write(b"upstream:" + await reader.read(5))
        await writer.drain()
        writer.close()
    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_a_listed_host_gets_a_tunnel_to_the_checked_address_and_one_record(box, monkeypatch):
    server, port = await _echo_server()
    opened = []

    async def open_local(address):
        opened.append(address)
        return await asyncio.open_connection("127.0.0.1", port)

    _addresses(monkeypatch, [PUBLIC])
    monkeypatch.setattr(exit_proxy, "_open", open_local)
    async with server, _Proxy(box) as proxy:
        status, reader, writer = await proxy.ask(_connect("Files.Example.org:443"))
        assert status == "HTTP/1.1 200 Connection established"
        writer.write(b"hello")
        await writer.drain()
        assert await reader.read() == b"upstream:hello"
        assert opened == [PUBLIC]
        (record,) = proxy.lines()
        assert record["target"] == "files.example.org:443" and record["decision"] == "allowed"


async def test_a_connection_that_cannot_be_recorded_is_refused(box, monkeypatch):
    server, port = await _echo_server()

    async def open_local(_address):
        return await asyncio.open_connection("127.0.0.1", port)

    _addresses(monkeypatch, [PUBLIC])
    monkeypatch.setattr(exit_proxy, "_open", open_local)
    async with server, _Proxy(box, records=box / "missing" / "records.jsonl") as proxy:
        status, reader, _writer = await proxy.ask(_connect("files.example.org:443"))
        assert "403" in status and "cannot be recorded" in status
        assert await reader.read() == b""


async def test_a_request_that_is_too_long_is_refused(box, monkeypatch):
    _no_lookup(monkeypatch)
    async with _Proxy(box) as proxy:
        status, _reader, _writer = await proxy.ask(
            b"CONNECT files.example.org:443 HTTP/1.1\r\nX: " + b"a" * 20000 + b"\r\n\r\n")
        assert "403" in status and "not a CONNECT request" in status
