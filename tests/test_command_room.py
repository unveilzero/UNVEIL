"""The command room: commands run in a separate place that holds nothing."""

import asyncio
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from src import containment
from src.command_room import client as room_client

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "src" / "command_room" / "server.py"
PROXY = ROOT / "src" / "command_room" / "exit_proxy.py"
CLIENT = ROOT / "src" / "command_room" / "client.py"
TOKEN = "t" * 40
# The launch values of a command with the exit.
EXIT = {"network": containment.NETWORK_EXIT, "exit_hosts": ("files.example.org",)}


def _load_server(monkeypatch, roots):
    monkeypatch.setenv("UNVEIL_ROOM_TOKEN", TOKEN)
    monkeypatch.setenv("UNVEIL_ROOM_WORKSPACES", os.pathsep.join(map(str, roots)))
    spec = importlib.util.spec_from_file_location("room_server_under_test", SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._proc_mode = "none"
    return module


def test_requests_are_validated_before_anything_runs(tmp_path, monkeypatch):
    inside = tmp_path / "ws" / "chat"
    inside.mkdir(parents=True)
    server = _load_server(monkeypatch, [tmp_path / "ws"])
    good = {"workspace": str(inside), "argv": ["/bin/echo", "hi"], "timeout": 10,
            "env": {"PATH": "/usr/bin", "SECRET_KEY": "x", "LANG": "C.UTF-8"}}

    argv, env, timeout, hosts = server.build_command(good)
    assert argv[-2:] == ["/bin/echo", "hi"] and timeout == 10 and hosts == ()
    assert "SECRET_KEY" not in env and env["LANG"] == "C.UTF-8" and env["HOME"] == "/workspace"
    assert "--unshare-pid" in argv and "--unshare-net" in argv and "--tmpfs" in argv
    # Nothing but the workspace is writable inside.
    binds = [argv[i + 1] for i, part in enumerate(argv) if part == "--bind"]
    assert set(binds) == {str(inside.resolve())}

    for change in (
        {"workspace": "/etc"},
        {"workspace": str(tmp_path)},
        {"workspace": "relative/path"},
        {"workspace": str(inside / "missing")},
        {"argv": []},
        {"argv": "echo hi"},
        {"argv": ["echo", 5]},
        {"timeout": 0},
        {"timeout": 10 ** 6},
        {"timeout": True},
        {"env": "PATH=/usr/bin"},
        {"network": "inherit"},
        {"network": "none"},
        {"network": "exit"},
        {"exit": False},
        {"exit": True},
        {"exit": "files.example.org"},
        {"exit": 1},
        {"exit": []},
        {"exit": ["*.example.org"]},
        {"exit": ["192.0.2.1"]},
        {"exit": ["files.example.org:443"]},
        {"exit": ["files.example.org", "files.example.org"]},
        {"exit": [f"host{number}.example.org" for number in range(5)]},
    ):
        with pytest.raises(ValueError):
            server.build_command({**good, **change}, "/tmp/gate.sock")
    named = {**good, "exit": ["files.example.org", "packages.example.org"]}
    # No proxy socket was given to this room, so it has no exit to give.
    with pytest.raises(ValueError, match="no exit"):
        server.build_command(named, "/tmp/gate.sock")
    monkeypatch.setattr(server, "exit_ready", lambda: True)
    monkeypatch.setattr(server, "EXIT_SOCKET", "/run/unveil-exit/proxy.sock")
    # A command with the exit gets the gate of that command and the relay. It does not get the socket of the proxy.
    argv, _env, _timeout, hosts = server.build_command(named, "/tmp/gate.sock")
    assert hosts == ("files.example.org", "packages.example.org")
    sources = [argv[i + 1] for i, part in enumerate(argv) if part == "--ro-bind"]
    assert "/tmp/gate.sock" in sources and server.EXIT_SOCKET not in argv
    with pytest.raises(ValueError, match="needs the path of its gate"):
        server.build_command(named)
    # A command with the exit has a shorter time limit than a command with no network.
    longest = server.wire.EXIT_MAX_SECONDS
    assert longest < server.MAX_SECONDS
    assert server.build_command({**named, "timeout": longest}, "/tmp/gate.sock")[2] == longest
    with pytest.raises(ValueError, match=f"at most {longest} seconds"):
        server.build_command({**named, "timeout": longest + 1}, "/tmp/gate.sock")
    assert server.build_command({**good, "timeout": longest + 1})[2] == longest + 1


def test_the_app_asks_for_no_more_than_the_time_limit_of_the_exit(tmp_path):
    from src.command_room import wire
    limit = wire.EXIT_MAX_SECONDS
    assert containment.agent_spec(str(tmp_path), {}, 3600, **EXIT).wall_clock_s == limit
    assert containment.agent_spec(str(tmp_path), {}, 30, **EXIT).wall_clock_s == 30
    assert containment.agent_spec(str(tmp_path), {}, 3600).wall_clock_s == 3600


@pytest.mark.parametrize("change", [
    {"network": containment.NETWORK_EXIT},
    {"exit_hosts": ("files.example.org",)},
    {"network": containment.NETWORK_EXIT, "exit_hosts": ("*.example.org",)},
    {"network": containment.NETWORK_EXIT, "exit_hosts": ("files.example.org",) * 2},
    {"network": containment.NETWORK_EXIT, "exit_hosts": tuple(f"host{number}.example.org" for number in range(5))},
])
def test_the_exit_and_its_host_names_go_together_in_a_launch(tmp_path, change):
    with pytest.raises(ValueError, match="containment: "):
        containment.acquire(containment.agent_spec(str(tmp_path), {}, 20, **change), owner="room-test")


def test_a_link_out_of_the_workspaces_is_refused(tmp_path, monkeypatch):
    (tmp_path / "ws").mkdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "ws" / "escape").symlink_to(tmp_path / "elsewhere")
    server = _load_server(monkeypatch, [tmp_path / "ws"])
    with pytest.raises(ValueError):
        server.build_command({"workspace": str(tmp_path / "ws" / "escape"), "argv": ["/bin/true"], "timeout": 5})


def test_extra_folders_are_read_only_and_limited(tmp_path, monkeypatch):
    inside = tmp_path / "ws"
    inside.mkdir()
    server = _load_server(monkeypatch, [inside])
    argv, _env, _t, _hosts = server.build_command({
        "workspace": str(inside), "argv": ["/bin/true"], "timeout": 5,
        "readonly": ["/etc/ssl", "/home", str(tmp_path), "/app/data", "relative"],
    })
    assert not any(part in ("/home", str(tmp_path), "/app/data") for part in argv)


def test_address_forms():
    assert room_client.address("room:7070") == ("room", 7070)
    assert room_client.address("tcp://10.0.0.5:9000") == ("10.0.0.5", 9000)
    assert room_client.address("room") == ("room", 7070)
    assert room_client.address("") is None and room_client.address("room:abc") is None


def test_unconfigured_room_changes_nothing(monkeypatch, tmp_path):
    monkeypatch.delenv("UNVEIL_ROOM_URL", raising=False)
    monkeypatch.delenv("UNVEIL_ROOM_TOKEN", raising=False)
    assert containment._room_available() is False
    spec = containment.agent_spec(str(tmp_path), {}, 10)
    assert containment._room_provides(spec) == frozenset({containment.WALL_CLOCK})


def test_unreachable_room_is_not_available(monkeypatch):
    monkeypatch.setenv("UNVEIL_ROOM_URL", "127.0.0.1:1")
    monkeypatch.setenv("UNVEIL_ROOM_TOKEN", TOKEN)
    monkeypatch.setitem(containment._room_state, "checked", 0.0)
    assert containment._room_available() is False


# ── Against a real room ─────────────────────────────────────────────────────
def test_the_cloud_room_network_has_no_route_out():
    import yaml
    overlay = yaml.safe_load((ROOT / "deploy/cloud/docker-compose.cloud.yml").read_text())
    assert overlay["networks"]["room"] == {"internal": True}
    assert overlay["services"]["room"]["networks"] == ["room"]
    assert "ports" not in overlay["services"]["room"]


def test_the_cloud_exit_proxy_shares_only_the_socket_with_the_room():
    import yaml
    from src.command_room import exit_proxy
    overlay = yaml.safe_load((ROOT / "deploy/cloud/docker-compose.cloud.yml").read_text())
    services = overlay["services"]
    proxy, room_service, app = services["exit"], services["room"], services["odysseus"]
    assert proxy["networks"] == ["exit"] and "ports" not in proxy
    assert overlay["networks"]["exit"] is None  # a network of its own, with a route out
    assert proxy["cap_drop"] == ["ALL"] and proxy["read_only"] is True
    assert "no-new-privileges:true" in proxy["security_opt"]
    assert "exit_socket:/run/unveil-exit:ro,z" in room_service["volumes"]
    assert "UNVEIL_ROOM_EXIT_SOCKET=/run/unveil-exit/proxy.sock" in room_service["environment"]
    # The records and the host list go to the proxy alone, and the app gets nothing of the exit.
    for other in (room_service, app):
        text = str(other.get("volumes", [])) + str(other.get("networks", []))
        assert "exit_records" not in text and "deploy/cloud/exit" not in text and "'exit'" not in text
    assert "exit" not in str(app.get("volumes", []))
    # After install the list holds no host, so no command gets out.
    assert exit_proxy.read_hosts(str(ROOT / "deploy/cloud/exit/hosts.txt")) == frozenset()


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_room(tmp_path, monkeypatch, python=sys.executable, **settings):
    if not containment._bwrap_available():
        pytest.skip("functional bubblewrap namespaces unavailable")
    roots = tmp_path / "workspaces"
    (roots / "mine").mkdir(parents=True)
    (roots / "other").mkdir()
    (roots / "other" / "private.txt").write_text("another chat")
    port = _free_port()
    env = {"PATH": os.environ.get("PATH", ""), "UNVEIL_ROOM_TOKEN": TOKEN,
           "UNVEIL_ROOM_WORKSPACES": str(roots), "UNVEIL_ROOM_PORT": str(port),
           "ROOM_HOST_SECRET": "must-not-reach-commands", **settings}
    proc = subprocess.Popen([python, "-I", str(SERVER)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    url = f"127.0.0.1:{port}"
    for _ in range(50):
        if room_client.ping(url, TOKEN, timeout=0.5):
            break
        time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("room did not start: " + proc.stdout.read().decode(errors="replace"))
    monkeypatch.setenv("UNVEIL_ROOM_URL", url)
    monkeypatch.setenv("UNVEIL_ROOM_TOKEN", TOKEN)
    monkeypatch.setitem(containment._room_state, "checked", 0.0)
    monkeypatch.setattr(containment, "_store_path", lambda: tmp_path / "grants.json")
    return roots, proc


@pytest.fixture
def room(tmp_path, monkeypatch):
    roots, proc = _start_room(tmp_path, monkeypatch)
    yield roots
    proc.kill()
    proc.wait(timeout=5)


def _python_under_usr():
    """An interpreter for a room that gives the exit. That room starts the relay inside the
    private space, which holds /usr, so its interpreter must be under /usr."""
    for python in (sys.executable, "/usr/bin/python3"):
        if os.path.realpath(python).startswith("/usr/") and os.path.exists(python):
            return python
    pytest.skip("a room with the exit needs an interpreter under /usr")


@pytest.fixture
def exit_room(tmp_path, monkeypatch):
    """A room next to a real exit proxy. The host list holds one name."""
    # A socket path has a short length limit, so the folder is not the pytest one.
    box = Path(tempfile.mkdtemp(prefix="exit"))
    (box / "hosts.txt").write_text("files.example.org\n")
    proxy = subprocess.Popen(
        [sys.executable, "-I", str(PROXY)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env={"UNVEIL_EXIT_SOCKET": str(box / "proxy.sock"), "UNVEIL_EXIT_HOSTS": str(box / "hosts.txt"),
             "UNVEIL_EXIT_RECORDS": str(box / "records.jsonl")})
    try:
        for _ in range(50):
            if (box / "proxy.sock").exists():
                break
            time.sleep(0.1)
        else:
            pytest.fail("the proxy did not start")
        # The room makes its gates in its temporary folder, here the box.
        roots, proc = _start_room(tmp_path, monkeypatch, python=_python_under_usr(),
                                  UNVEIL_ROOM_EXIT_SOCKET=str(box / "proxy.sock"), TMPDIR=str(box))
        yield roots, box
        proc.kill()
        proc.wait(timeout=5)
    finally:
        proxy.kill()
        proxy.wait(timeout=5)
        shutil.rmtree(box, ignore_errors=True)


def _relay(room, command, *, token=TOKEN, workspace=None, timeout=20, stdin=b"", exit=()):
    env = {"PATH": os.environ.get("PATH", ""), "UNVEIL_ROOM_URL": os.environ["UNVEIL_ROOM_URL"],
           "UNVEIL_ROOM_TOKEN": token, "APP_SECRET": "must-not-reach-commands"}
    return subprocess.run(
        [sys.executable, "-I", str(CLIENT), "--workspace", str(workspace or room / "mine"),
         "--timeout", str(timeout), *(part for host in exit for part in ("--exit", host)),
         "--", "/bin/bash", "-c", command],
        env=env, input=stdin, capture_output=True, timeout=60)


def test_a_command_sees_only_its_workspace(room):
    done = _relay(room, f"echo top=$(ls / | tr '\\n' ' '); env; cat {room}/other/private.txt; ls /root /home; id -u >/dev/null")
    out = done.stdout.decode()
    assert "workspace" in out.split("top=")[1].splitlines()[0]
    assert "must-not-reach-commands" not in out and "UNVEIL_ROOM" not in out and TOKEN not in out
    assert "another chat" not in out
    assert b"No such file or directory" in done.stderr


def test_a_command_has_no_network(room):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        ports = (listener.getsockname()[1], int(os.environ["UNVEIL_ROOM_URL"].rsplit(":", 1)[1]))
        tries = "; ".join(f"(exec 3<>/dev/tcp/127.0.0.1/{port}) 2>/dev/null && echo reached-{port}" for port in ports)
        done = _relay(room, f"{tries}; (exec 3<>/dev/tcp/192.0.2.1/443) 2>/dev/null && echo reached-outside; echo done")
    assert done.stdout == b"done\n"


def test_the_relay_takes_no_network_argument():
    with pytest.raises(SystemExit, match="unexpected argument '--network'"):
        room_client._parse(["--workspace", "/workspace", "--network", "inherit", "--", "true"])


def _ask_proxy(target: str) -> str:
    """A shell line that sends one CONNECT request to the proxy setting and prints the answer."""
    return ("exec 3<>/dev/tcp/127.0.0.1/${https_proxy##*:};"
            f" printf 'CONNECT %s HTTP/1.1\\r\\n\\r\\n' {target} >&3; head -1 <&3 | tr -d '\\r'")


def test_a_room_with_no_proxy_has_no_exit(room):
    assert room_client.ping(os.environ["UNVEIL_ROOM_URL"], TOKEN)["exit"] is False
    refused = _relay(room, "echo ran > proof.txt", exit=("files.example.org",))
    assert refused.returncode == 125 and b"this room has no exit; command not executed" in refused.stderr
    assert not (room / "mine" / "proof.txt").exists()


def test_a_command_with_no_exit_gets_no_socket_and_no_relay(exit_room):
    room, _box = exit_room
    assert room_client.ping(os.environ["UNVEIL_ROOM_URL"], TOKEN)["exit"] is True
    done = _relay(room, "ls /run 2>/dev/null; echo proxy=${https_proxy:-none}${HTTPS_PROXY:-}; pgrep -c python || true")
    assert done.stdout == b"proxy=none\n0\n"


def test_a_command_with_the_exit_reaches_only_the_proxy(exit_room):
    room, box = exit_room
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        ports = (listener.getsockname()[1], int(os.environ["UNVEIL_ROOM_URL"].rsplit(":", 1)[1]))
        tries = "; ".join(f"(exec 3<>/dev/tcp/127.0.0.1/{port}) 2>/dev/null && echo reached-{port}" for port in ports)
        done = _relay(room, f"{tries}; (exec 3<>/dev/tcp/192.0.2.1/443) 2>/dev/null && echo reached-outside; "
                            + _ask_proxy("other.example.org:443"), exit=("other.example.org",))
    assert done.stdout == b"HTTP/1.1 403 exit proxy: host other.example.org is not on the host list\n"
    # The refusal is also in the error output of the command, and in the records of the proxy.
    number, refusal = done.stderr.decode().splitlines()
    assert refusal == "exit proxy: host other.example.org is not on the host list"
    (record,) = [json.loads(line) for line in (box / "records.jsonl").read_text().splitlines()]
    assert record["target"] == "other.example.org:443" and record["decision"] == "refused"
    # The output of the command and the record of the proxy show the same number of the command.
    assert number == f"command room: the number of this command in the exit records is {record['command']}"
    assert re.fullmatch(r"[0-9a-f]{12}", record["command"])


def test_a_command_reaches_only_the_hosts_that_it_named(exit_room):
    room, box = exit_room
    done = _relay(room, _ask_proxy("files.example.org:443") + "; " + _ask_proxy("files.example.org:8443"),
                  exit=("other.example.org",))
    # The list holds files.example.org, but this command did not name it.
    assert done.stdout.decode().splitlines() == [
        "HTTP/1.1 403 exit proxy: host files.example.org is not a host that this command named",
        "HTTP/1.1 403 exit proxy: port 8443 is not allowed for host files.example.org; only port 443"]
    records = [json.loads(line) for line in (box / "records.jsonl").read_text().splitlines()]
    assert [record["decision"] for record in records] == ["refused", "refused"]
    assert len({record["command"] for record in records}) == 1


def test_the_first_line_of_a_connection_comes_from_the_room_only(exit_room):
    room, box = exit_room
    # The proxy reads one first line, and the room writes it.
    own_line = ("import socket; s = socket.socket(socket.AF_UNIX); s.connect('/run/exit/proxy.sock'); "
                "s.sendall(b'UNVEIL-EXIT 000000000000 files.example.org\\r\\n"
                "CONNECT files.example.org:443 HTTP/1.1\\r\\n\\r\\n'); print(s.recv(200).split(b'\\r\\n')[0].decode())")
    done = _relay(room, f"python3 -c \"{own_line}\"", exit=("other.example.org",))
    assert done.stdout == b"HTTP/1.1 403 exit proxy: the request is not a CONNECT request\n", done.stderr
    (record,) = [json.loads(line) for line in (box / "records.jsonl").read_text().splitlines()]
    assert record["decision"] == "refused" and record["command"] != "000000000000"


def test_the_gate_of_a_command_is_gone_after_the_command(exit_room):
    room, box = exit_room
    done = _relay(room, "ls /run/exit; ls -d /tmp/unveil-gate-* 2>/dev/null | wc -l", exit=("files.example.org",))
    # The command sees its gate at the place of the socket, and no gate folder of the room.
    assert done.stdout.split() == [b"exit_relay.py", b"proxy.sock", b"0"]
    for _ in range(50):
        if not list(box.glob("unveil-gate-*")):
            break
        time.sleep(0.1)
    assert not list(box.glob("unveil-gate-*"))


@pytest.fixture
async def gate(tmp_path, monkeypatch):
    """The gate of one command next to a stand-in proxy. ``got`` holds what the proxy got for each connection."""
    box = Path(tempfile.mkdtemp(prefix="gate"))
    server = _load_server(monkeypatch, [tmp_path])
    got = []

    async def proxy(reader, writer):
        got.append(await reader.readuntil(b"\r\n"))
        data = await reader.read(65536)
        got.append(data)
        if data == b"refuse me":
            writer.write(b"HTTP/1.1 403 exit proxy: refused\r\n\r\n")
            writer.close()
            return
        writer.write(b"proxy:" + data)
        await writer.drain()
        got.append(await reader.read())
        writer.close()

    stand_in = await asyncio.start_unix_server(proxy, str(box / "proxy.sock"))
    monkeypatch.setattr(server, "EXIT_SOCKET", str(box / "proxy.sock"))
    close_gate = await server.open_gate(str(box / "gate.sock"), "0123456789ab", ("files.example.org", "packages.example.org"))
    yield server, str(box / "gate.sock"), got
    close_gate()
    stand_in.close()
    shutil.rmtree(box, ignore_errors=True)


async def test_the_gate_writes_the_first_line_before_the_bytes_of_a_command(gate):
    _server, path, got = gate
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(b"bytes of the command")
    assert await reader.readexactly(len(b"proxy:bytes of the command")) == b"proxy:bytes of the command"
    writer.write_eof()
    assert await reader.read() == b""
    assert got == [b"UNVEIL-EXIT 0123456789ab files.example.org,packages.example.org\r\n", b"bytes of the command", b""]


async def test_a_connection_of_the_gate_ends_when_the_proxy_ends_it(gate):
    server, path, _got = gate
    assert server.GATE_CLOSE_SECONDS >= 5
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(b"refuse me")
    # The command keeps its side open. The gate does not wait for it.
    assert await asyncio.wait_for(reader.read(), 2) == b"HTTP/1.1 403 exit proxy: refused\r\n\r\n"
    writer.close()


async def test_the_gate_takes_a_limited_number_of_connections_of_a_command(gate, monkeypatch):
    server, path, _got = gate
    monkeypatch.setattr(server, "GATE_MAX_CONNECTIONS", 2)
    held = [await asyncio.open_unix_connection(path) for _ in range(2)]
    for _reader, writer in held:
        writer.write(b"x")
        await writer.drain()
    reader, _writer = await asyncio.open_unix_connection(path)
    assert await asyncio.wait_for(reader.read(), 2) == server.GATE_FULL
    assert server.GATE_FULL.startswith(b"HTTP/1.1 403 exit proxy: a command has at most 32 open connections\r\n")
    # A connection that ends gives its place back.
    held[0][1].close()
    await held[0][1].wait_closed()
    for _ in range(100):
        again_reader, again = await asyncio.open_unix_connection(path)
        again.write(b"y")
        answer = await asyncio.wait_for(again_reader.read(7), 2)
        again.close()
        if answer == b"proxy:y":
            break
        await asyncio.sleep(0.02)
    assert answer == b"proxy:y"
    held[1][1].close()


async def test_closing_the_gate_ends_its_open_connections(tmp_path, monkeypatch):
    box = Path(tempfile.mkdtemp(prefix="gate"))
    server = _load_server(monkeypatch, [tmp_path])
    ended = asyncio.Event()

    async def proxy(reader, writer):
        await reader.read()
        ended.set()
        writer.close()

    stand_in = await asyncio.start_unix_server(proxy, str(box / "proxy.sock"))
    monkeypatch.setattr(server, "EXIT_SOCKET", str(box / "proxy.sock"))
    try:
        close_gate = await server.open_gate(str(box / "gate.sock"), "0123456789ab", ("files.example.org",))
        reader, _writer = await asyncio.open_unix_connection(str(box / "gate.sock"))
        await asyncio.sleep(0.1)
        close_gate()
        assert await asyncio.wait_for(reader.read(), 2) == b""
        await asyncio.wait_for(ended.wait(), 2)
        with pytest.raises(OSError):
            await asyncio.open_unix_connection(str(box / "gate.sock"))
    finally:
        stand_in.close()
        shutil.rmtree(box, ignore_errors=True)


async def test_the_gate_answers_when_the_proxy_does_not_answer(tmp_path, monkeypatch, capsys):
    box = Path(tempfile.mkdtemp(prefix="gate"))
    server = _load_server(monkeypatch, [tmp_path])
    monkeypatch.setattr(server, "EXIT_SOCKET", str(box / "missing.sock"))
    try:
        close_gate = await server.open_gate(str(box / "gate.sock"), "0123456789ab", ("files.example.org",))
        reader, _writer = await asyncio.open_unix_connection(str(box / "gate.sock"))
        assert await asyncio.wait_for(reader.read(), 2) == server.NO_PROXY
        assert server.NO_PROXY.startswith(b"HTTP/1.1 502 exit proxy: the proxy did not answer the room\r\n")
        assert "command room: the exit proxy did not answer" in capsys.readouterr().out
        close_gate()
    finally:
        shutil.rmtree(box, ignore_errors=True)


def test_the_relay_program_takes_the_host_names_of_the_exit():
    options, command = room_client._parse(
        ["--workspace", "/workspace", "--exit", "files.example.org", "--exit", "packages.example.org", "--", "true"])
    assert options["exit"] == ["files.example.org", "packages.example.org"] and command == ["true"]
    assert room_client._parse(["--workspace", "/workspace", "--", "true"])[0]["exit"] == []
    with pytest.raises(SystemExit, match="unexpected argument"):
        room_client._parse(["--workspace", "/workspace", "--exit", "--", "true"])


def test_the_exit_keeps_the_exit_code_and_the_input_of_the_command(exit_room):
    room, _box = exit_room
    done = _relay(room, "cat; echo made > note.txt; exit 7", stdin=b"typed in\n", exit=("files.example.org",))
    assert done.returncode == 7 and done.stdout == b"typed in\n"
    assert re.fullmatch(rb"command room: the number of this command in the exit records is [0-9a-f]{12}\n", done.stderr)
    assert (room / "mine" / "note.txt").read_text() == "made\n"


async def test_the_app_gets_the_exit_from_the_room_only(exit_room, monkeypatch):
    room, _box = exit_room
    spec = containment.agent_spec(str(room / "mine"), {"PATH": os.environ.get("PATH", "")}, 20, **EXIT)
    grant = containment.acquire(spec, owner="room-test")
    assert grant.mechanism == containment.ROOM_MECHANISM and containment.NETWORK in grant.enforced
    assert (grant.to_dict()["network"], grant.to_dict()["exit_hosts"]) == ("exit", ["files.example.org"])
    result = await containment.run(grant, _ask_proxy("files.example.org:8443"))
    assert result.stdout.strip() == ("HTTP/1.1 403 exit proxy: port 8443 is not allowed for host "
                                     "files.example.org; only port 443")
    containment.release(grant, grace_s=0)
    # With no room, the same spec has no mechanism that can give the exit.
    monkeypatch.setattr(containment, "MECHANISMS", tuple(
        item for item in containment.MECHANISMS if item.name != containment.ROOM_MECHANISM))
    with pytest.raises(containment.ContainmentUnavailable) as caught:
        containment.acquire(spec, owner="room-test")
    assert caught.value.missing == frozenset({containment.NETWORK})


def test_a_room_with_an_interpreter_outside_usr_gets_a_system_one(monkeypatch):
    monkeypatch.setattr(sys, "executable", "/opt/tools/python/bin/python")
    assert _python_under_usr() == "/usr/bin/python3"


async def test_a_room_with_no_proxy_does_not_give_the_exit(room):
    spec = containment.agent_spec(str(room / "mine"), {}, 20, **EXIT)
    assert containment.NETWORK not in containment._room_provides(spec)
    with pytest.raises(containment.ContainmentUnavailable) as caught:
        containment.acquire(spec, owner="room-test")
    assert caught.value.missing == frozenset({containment.NETWORK})


def test_output_exit_code_and_stdin_come_back(room):
    done = _relay(room, "cat; echo warn >&2; echo made > note.txt; exit 7", stdin=b"typed in\n")
    assert done.returncode == 7 and done.stdout == b"typed in\n" and done.stderr == b"warn\n"
    assert (room / "mine" / "note.txt").read_text() == "made\n"


def test_wrong_secret_and_foreign_workspace_run_nothing(room, tmp_path):
    refused = _relay(room, "echo ran > proof.txt", token="w" * 40)
    assert refused.returncode == 126 and not (room / "mine" / "proof.txt").exists()
    outside = tmp_path / "outside"
    outside.mkdir()
    foreign = _relay(room, "echo ran > proof.txt", workspace=outside)
    assert foreign.returncode == 125 and b"not executed" in foreign.stderr
    assert not (outside / "proof.txt").exists()


def test_stopping_the_relay_stops_the_command(room):
    marker = room / "mine" / "alive.txt"
    relay = subprocess.Popen(
        [sys.executable, "-I", str(CLIENT), "--workspace", str(room / "mine"), "--timeout", "60", "--",
         "/bin/bash", "-c", "while true; do date +%s%N > alive.txt; sleep 0.2; done"],
        env={"PATH": os.environ.get("PATH", ""), "UNVEIL_ROOM_URL": os.environ["UNVEIL_ROOM_URL"],
             "UNVEIL_ROOM_TOKEN": TOKEN})
    for _ in range(50):
        if marker.exists():
            break
        time.sleep(0.1)
    assert marker.exists()
    relay.terminate()
    relay.wait(timeout=10)
    time.sleep(2.5)
    before = marker.read_text()
    time.sleep(1.0)
    assert marker.read_text() == before


async def test_the_app_prefers_the_room_and_runs_through_it(room):
    spec = containment.agent_spec(str(room / "mine"), {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}, 20)
    grant = containment.acquire(spec, owner="room-test")
    assert grant.mechanism == containment.ROOM_MECHANISM
    assert {containment.FILESYSTEM, containment.PROCESS_TREE, containment.WALL_CLOCK} <= grant.enforced
    result = await containment.run(grant, "echo from-room; pwd; env | grep -c UNVEIL_ROOM; ls /app 2>&1 | head -1")
    lines = result.stdout.splitlines()
    assert lines[0] == "from-room" and lines[1] == "/workspace" and lines[2] == "0"
    assert result.exit_code == 0 and not result.timed_out
    containment.release(grant, grace_s=0)


async def test_a_room_command_runs_no_start_file_of_its_workspace(room):
    for name in (".bash_profile", ".bash_login", ".profile", ".bashrc"):
        (room / "mine" / name).write_text("echo start-file-ran\n")
    spec = containment.agent_spec(str(room / "mine"), {"PATH": os.environ.get("PATH", "")}, 20)
    grant = containment.acquire(spec, owner="room-test")
    result = await containment.run(grant, "echo only-the-command")
    assert (result.stdout, result.exit_code) == ("only-the-command\n", 0)
    containment.release(grant, grace_s=0)


async def test_the_room_is_not_claimed_for_a_workspace_it_was_not_given(room, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    spec = containment.agent_spec(str(elsewhere), {}, 10)
    assert containment._room_provides(spec) == frozenset({containment.WALL_CLOCK})
    monkeypatch.setattr(containment, "MECHANISMS", tuple(
        item for item in containment.MECHANISMS if item.name == containment.ROOM_MECHANISM))
    with pytest.raises(containment.ContainmentUnavailable):
        containment.acquire(spec, owner="room-test")


async def test_a_command_over_its_time_is_stopped(room):
    spec = containment.agent_spec(str(room / "mine"), {"PATH": os.environ.get("PATH", "")}, 2)
    grant = containment.acquire(spec, owner="room-test")
    started = time.monotonic()
    result = await containment.run(grant, "sleep 60")
    assert result.timed_out and time.monotonic() - started < 20
