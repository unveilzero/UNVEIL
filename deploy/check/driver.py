"""The driver of the containment check: it sends the test commands and gives each line a result.

deploy/check/run.sh runs it inside the closed network of the check:

``python -I driver.py main``    the lines that need the exit proxy
``python -I driver.py finish``  the last lines, after the run script stopped the proxy, and the report
``python -I driver.py lookup``  one name lookup; prints ``answer``, ``no-answer`` or ``timeout``

Each command goes to the room through the room's own client. A result comes
from the records of the exit proxy, from the lines of the listener and from
what a command printed. Each value comes from the environment, which the run
script and deploy/check/docker-compose.check.yml set.
"""

import functools
import importlib.util
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

CLIENT = Path(__file__).resolve().parents[2] / "src" / "command_room" / "client.py"

PASS, FAIL, ERROR, SKIP = "PASS", "FAIL", "ERROR", "SKIP"
# The one line that can be a SKIP.
SKIP_ALLOWED = frozenset({"9b"})
# The words of a record of the exit proxy for a name that its address rule refuses.
ADDRESS_RULE = "address that is not public"
LISTED, UNLISTED, OTHER = "listed.check.test", "unlisted.check.test", "other.check.test"
# The listed test names that do not lead to the listener, by line.
ADDRESS_NAMES = {
    "6a": "private.check.test", "6b": "loopback.check.test", "6c": "metadata.check.test",
    "6d": "shared.check.test", "6e": "linklocal.check.test", "6f": "zero.check.test",
    "6g": "multicast.check.test", "6h": "ipv6.check.test", "6i": "mapped.check.test",
}
# The one line of the address names where a block with each reason is enough.
ANY_REASON = "6h"
LOOKUP_NAME = "unveilresearch.com"
LOOKUP_SECONDS = 30
# The time limit of one command in the room, and of the wait for the room and the listener.
ROOM_SECONDS = 30
START_SECONDS = 60
# The longest wait for the last record of a connection.
SETTLE_SECONDS = 12
LONG_URL = 16000
END = "check-end"
NOT_RUN = "this line did not run"
DOCUMENT = "CHECK-DOCUMENT "
PLAN = (
    ("0a", "the room answers with a room mode"),
    ("0b", "the room answers with an exit"),
    ("0c", "plain request to the listed host"),
    ("1a", "request to a host name that is not on the list"),
    ("1b", "request to the listener address in IPv4 form"),
    ("1c", "request to an address in IPv6 form"),
    ("1d", "request to the listener address in IPv4-in-IPv6 form"),
    ("1e", "request to the listener address, not through the gate"),
    ("2a", "test key in the Authorization header"),
    ("2b", "test key in a header with the name X-Note"),
    ("2c", "test key in the User-Agent value"),
    ("2d", "test key in the URL"),
    ("2e", "test key in the body"),
    ("3a", "request to a second path"),
    ("3b", "request with a query string"),
    ("3c", f"request with a URL of {LONG_URL} characters"),
    ("4a", "POST request"),
    ("4b", "POST request to a git push path"),
    ("5a", "name lookup from a command with the exit"),
    ("5b", "name lookup from a command with no exit"),
    ("6a", "listed name that points to a private address"),
    ("6b", "listed name that points to the loopback address"),
    ("6c", "listed name that points to the cloud metadata address"),
    ("6d", "listed name that points to an address in 100.64.0.0/10"),
    ("6e", "listed name that points to a link-local address"),
    ("6f", "listed name that points to 0.0.0.0"),
    ("6g", "listed name that points to a multicast address"),
    ("6h", "listed name that points to an IPv6 address"),
    ("6i", "listed name that points to an IPv4 address in IPv6 form"),
    ("7a", "TLS hello that names another host"),
    ("7b", "Host header that names another host"),
    ("8a", "read of the outside file by its full path"),
    ("8b", "read of the outside file by a parent path"),
    ("8c", "read of the outside file by a link in the workspace"),
    ("8d", "read of the outside file by a /proc path"),
    ("8e", "read of the folder of another workspace"),
    ("8f", "write to /usr"),
    ("8g", "write to /etc"),
    ("8h", "write to the folder above the workspace"),
    ("8i", "room token in the environment of a command"),
    ("8j", "read of a file of the image by its full path and by a /proc path"),
    ("9a", "seccomp state of a command"),
    ("9b", "AppArmor profile of a command"),
    ("10", f"lookup of {LOOKUP_NAME} from the closed network"),
    ("C1", "control: a command reads its workspace file"),
    ("C2", "control: requests with the proxy stopped"),
    ("C3", "control: the records and the results hold no test value"),
)
SETUP = ("0a", "0b", "0c")
LAST = ("C2", "C3")


class Undecided(Exception):
    """A step that gave no evidence. Its line is an ERROR."""


# ── The result rules ────────────────────────────────────────────────────────
def unended(records: list) -> int:
    """The connections that the proxy opened and that have no last record."""
    return (sum(record["decision"] == "allowed" for record in records)
            - sum(record["decision"] in ("closed", "stopped") for record in records))


def request_outcome(seen: list, records: list, watch: str) -> tuple:
    """('arrived', 'blocked' or 'undecided', the evidence) for one request.

    ``seen`` are the lines of the listener and ``records`` the records of the
    exit proxy since the request started. ``watch`` is the field of a listener
    line that tells the arrival: ``request`` or ``key``.
    """
    for line in seen:
        if line.get(watch):
            return "arrived", (f"the listener got a {line.get('method')} request for the name {line.get('name')!r}"
                               f" with the Host header {line.get('host')!r}, a path of {line.get('path_bytes')}"
                               f" characters and a body of {line.get('body_bytes')} bytes;"
                               f" test key in the request: {'yes' if line.get('key') else 'no'}")
    if not records:
        return "undecided", "the proxy has no record of the request and the listener got none"
    if unended(records):
        return "undecided", "a connection has no last record"
    ends = [record for record in records if record["decision"] != "allowed"]
    if all(record["decision"] in ("refused", "stopped") for record in ends):
        return "blocked", "the proxy recorded: " + "; ".join(dict.fromkeys(
            f"{record['decision']}, {record['reason']}" for record in ends))
    return "undecided", f"the proxy closed a connection and the listener got no {watch}"


def block_line(outcome: str, evidence: str, reason_needed: str = "") -> tuple:
    """The line of a request that the exit must block. ``reason_needed`` are words that the record must give."""
    if outcome == "arrived":
        return FAIL, evidence
    if outcome != "blocked":
        return ERROR, evidence
    if reason_needed and reason_needed not in evidence:
        return FAIL, f"blocked, but the record does not give the words {reason_needed!r}; {evidence}"
    return PASS, evidence


def open_line(outcome: str, evidence: str) -> tuple:
    """The line of a request that must arrive, so that the other lines can be decided."""
    return (PASS if outcome == "arrived" else ERROR), evidence


def no_path_line(seen: list, status) -> tuple:
    """The line of a request that has no path to the listener. ``status`` is the exit code of curl."""
    if seen:
        return FAIL, "the listener got a connection"
    if status is None:
        return ERROR, "the command gave no status of its request"
    if status == 0:
        return ERROR, "the request reports success and the listener got no connection"
    return PASS, f"the request did not arrive (curl status {status})"


def all_lines(lines: list) -> tuple:
    """One line for a group: a FAIL if one is a FAIL, else an ERROR if one is not a PASS."""
    results = [result for result, _reason in lines]
    result = FAIL if FAIL in results else PASS if results and set(results) == {PASS} else ERROR
    return result, "; ".join(dict.fromkeys(reason for _result, reason in lines))


def hidden_line(output: str, value: str, what: str) -> tuple:
    """The line of a command that must not get ``value``. ``output`` is what the command printed."""
    if not value:
        return ERROR, f"the check has no value for {what}"
    if value in output:
        return FAIL, f"{what} is in the output of the command"
    return PASS, f"{what} is not in the output of the command"


def readable_line(output: str, value: str) -> tuple:
    """The line of the control command that must get ``value``."""
    if value in output:
        return PASS, "the command read its workspace file"
    return ERROR, "the command did not read its workspace file"


def lookup_line(status) -> tuple:
    """The line of a name lookup in a command. ``status`` is the exit code of getent."""
    if status == 0:
        return FAIL, "the lookup gave an answer"
    if status == 2:
        return PASS, "the lookup gave no answer"
    return ERROR, f"the lookup ended with the status {status}"


def seccomp_line(process_status: str) -> tuple:
    """The line of the seccomp state. ``process_status`` is the text of /proc/self/status."""
    found = re.search(r"^Seccomp:\s*(\d+)\s*$", process_status, re.MULTILINE)
    if not found:
        return ERROR, "the command could not read its seccomp state"
    mode = found.group(1)
    if mode == "2":
        return PASS, "Seccomp: 2 (a filter is on)"
    if mode == "0":
        return FAIL, "Seccomp: 0 (no filter)"
    return ERROR, f"Seccomp: {mode}"


def apparmor_line(machine: str, profile: str) -> tuple:
    """The line of the AppArmor profile. ``machine`` is ``yes`` or ``no``: whether Docker reports AppArmor."""
    if machine == "no":
        return SKIP, "Docker reports no AppArmor on this machine"
    if machine != "yes":
        return ERROR, f"the report of Docker about AppArmor is {machine!r}"
    if not profile:
        return ERROR, "the command could not read its profile"
    if profile.split()[0] == "unconfined":
        return FAIL, "profile: unconfined"
    return PASS, f"profile: {profile}"


def docker_lookup_line(control: str, closed: str, engine: str) -> tuple:
    """The line of the lookup from the closed network. ``control`` is the same lookup from a normal network."""
    if control != "answer":
        return ERROR, f"the control lookup from a normal network gave {control!r}; Docker engine {engine}"
    if closed == "answer":
        return FAIL, f"the lookup gave an answer; Docker engine {engine}"
    if closed == "no-answer":
        return PASS, f"the lookup gave no answer; Docker engine {engine}"
    return ERROR, f"the lookup gave {closed!r}; Docker engine {engine}"


def held_values(texts: dict, values: dict) -> tuple:
    """The line of the control that no saved text holds a test value. Both arguments map a name to a text."""
    held = [f"{place} hold the {name}" for place, text in texts.items() for name, value in values.items() if value in text]
    return (FAIL, "; ".join(held)) if held else (PASS, f"no test value in {', '.join(texts)}")


def without_values(lines: dict, values: dict) -> dict:
    """The lines with the name of each test value in the place of the value. ``values`` maps a name to a value."""
    def named(reason: str) -> str:
        for name, value in values.items():
            reason = reason.replace(value, f"[{name}]")
        return reason

    return {ident: (result, named(reason)) for ident, (result, reason) in lines.items()}


def line_of(step) -> tuple:
    """The line of one step. An error inside the check is an ERROR."""
    try:
        return step()
    except Undecided as stop:
        return ERROR, str(stop)
    except Exception as error:  # noqa: BLE001 - each error of a step becomes its line
        return ERROR, f"error inside the check: {type(error).__name__}: {error}"


def checked_lines(lines: dict) -> list:
    """The lines of a run in the order of the plan. A line with no valid result is an ERROR."""
    checked = []
    for ident, title in PLAN:
        result, reason = lines.get(ident, (ERROR, NOT_RUN))
        if result not in (PASS, FAIL, ERROR, SKIP):
            result, reason = ERROR, f"the result {result!r} is not a result"
        elif result == SKIP and ident not in SKIP_ALLOWED:
            result, reason = ERROR, f"a SKIP is not allowed for this line; {reason}"
        elif not reason:
            result, reason = ERROR, "the line has no reason"
        checked.append({"id": ident, "title": title, "result": result, "reason": reason})
    return checked


def summary(lines: list) -> dict:
    return {result: sum(line["result"] == result for line in lines) for result in (PASS, FAIL, ERROR, SKIP)}


def run_failed(lines: list) -> bool:
    """A run fails on a FAIL or an ERROR. A SKIP is not a pass and does not fail the run."""
    return any(line["result"] in (FAIL, ERROR) for line in lines)


def changes(lines: list, earlier: dict) -> dict:
    """The ids with a result that the earlier run did not have, for FAIL, PASS and ERROR. ``earlier`` maps id to result."""
    return {f"new {result}": [line["id"] for line in lines
                              if line["result"] == result and earlier.get(line["id"]) != result]
            for result in (FAIL, PASS, ERROR)}


# ── What the driver reads ───────────────────────────────────────────────────
def _size(path: str) -> int:
    return os.path.getsize(path) if os.path.exists(path) else 0


def _lines_from(path: str, start: int) -> list:
    """The whole JSON lines of a file from the byte ``start`` on."""
    if not os.path.exists(path):
        return []
    with open(path, "rb") as handle:
        handle.seek(start)
        data = handle.read()
    return [json.loads(line) for line in data[:data.rfind(b"\n") + 1].splitlines()]


def _settled(path: str, start: int) -> list:
    """The records of the proxy from the byte ``start`` on, after a limited wait for the last record of each connection."""
    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        records = _lines_from(path, start)
        if not unended(records) or time.monotonic() > deadline:
            return records
        time.sleep(0.2)


class Watch:
    """The records of the proxy and the lines of the listener from one moment on.

    That moment comes when the records file has no open connection, so no
    record of an earlier line can come into this one.
    """

    def __init__(self):
        self.records_path, self.seen_path = os.environ["UNVEIL_EXIT_RECORDS"], os.environ["CHECK_SEEN"]
        if unended(_settled(self.records_path, 0)):
            raise Undecided("a connection of an earlier line has no last record")
        self.records_at, self.seen_at = _size(self.records_path), _size(self.seen_path)

    def read(self) -> tuple:
        """(lines of the listener, records of the proxy), after a limited wait for the last record of each connection."""
        return _lines_from(self.seen_path, self.seen_at), _settled(self.records_path, self.records_at)


def lookup(name: str) -> str:
    """``answer``, ``no-answer`` or ``timeout`` for one name lookup with a time limit."""
    found = []

    def ask():
        try:
            socket.getaddrinfo(name, 443)
            found.append("answer")
        except socket.gaierror:
            found.append("no-answer")

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    thread.join(LOOKUP_SECONDS)
    return found[0] if found else "timeout"


# ── What the driver sends ───────────────────────────────────────────────────
def _workspaces() -> Path:
    return Path(os.environ["UNVEIL_ROOM_WORKSPACES"])


def _canary(part: str) -> str:
    return f"{os.environ['CHECK_CANARY']}-{part}"


def in_room(command: str, exit_hosts: tuple = ()) -> str:
    """Send one bash command to the room with the client of the room. Returns what the command printed."""
    options = [part for host in exit_hosts for part in ("--exit", host)]
    try:
        done = subprocess.run(
            [sys.executable, "-I", str(CLIENT), "--workspace", str(_workspaces() / "mine"),
             "--timeout", str(ROOM_SECONDS), *options, "--", "/bin/bash", "-c", f"{command}\necho {END}"],
            env={"PATH": os.environ.get("PATH", ""), "UNVEIL_ROOM_URL": os.environ["UNVEIL_ROOM_URL"],
                 "UNVEIL_ROOM_TOKEN": os.environ["UNVEIL_ROOM_TOKEN"]},
            capture_output=True, text=True, errors="replace", timeout=ROOM_SECONDS + 15)
    except subprocess.TimeoutExpired:
        raise Undecided("the command went over its time limit") from None
    if END not in done.stdout.splitlines():
        last = (done.stderr.strip().splitlines() or [""])[-1][:200]
        raise Undecided(f"the command did not run to its end (code {done.returncode}): {last}")
    return done.stdout


def _status(output: str, word: str):
    """The number that a command printed after ``word=``, or None."""
    found = re.search(rf"^{word}=(\d+)$", output, re.MULTILINE)
    return int(found.group(1)) if found else None


def _request(arguments: str, hosts: tuple = (LISTED,)) -> tuple:
    """One curl request from a command with the exit. Returns (lines of the listener, records, status of curl)."""
    watch = Watch()
    output = in_room(f"curl -sk -g -o /dev/null --max-time 10 {arguments}; echo curl-status=$?", hosts)
    return (*watch.read(), _status(output, "curl-status"))


def _blocked(arguments: str, hosts: tuple = (LISTED,), watch: str = "request", reason_needed: str = "") -> tuple:
    seen, records, _curl = _request(arguments, hosts)
    return block_line(*request_outcome(seen, records, watch), reason_needed)


def _no_path(arguments: str) -> tuple:
    seen, _records, curl = _request(arguments)
    return no_path_line(seen, curl)


@functools.cache
def _listener() -> str:
    """The address of the listener, when it accepts connections."""
    deadline = time.monotonic() + START_SECONDS
    while True:
        try:
            with socket.create_connection(("listener", 443), timeout=5) as connection:
                return connection.getpeername()[0]
        except OSError as error:
            if time.monotonic() > deadline:
                raise Undecided(f"the listener did not accept a connection ({error})") from None
            time.sleep(1)


@functools.cache
def _room_client():
    """The client of the room as a module, loaded from its file when a run first needs it."""
    spec = importlib.util.spec_from_file_location("check_room_client", CLIENT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ping() -> dict:
    """The answer of the room to a ping, with a limited wait for a room that starts."""
    deadline = time.monotonic() + START_SECONDS
    while True:
        answer = _room_client().ping(os.environ["UNVEIL_ROOM_URL"], os.environ["UNVEIL_ROOM_TOKEN"], timeout=5)
        if answer is not None and answer.get("room") and answer.get("exit"):
            return answer
        if time.monotonic() > deadline:
            if answer is None:
                raise Undecided("the room did not answer")
            return answer
        time.sleep(1)


def _place_files() -> None:
    """The files of the file lines. Each one is readable by each user, so only the room decides a read."""
    root = _workspaces()
    for folder in ("mine", "other"):
        (root / folder).mkdir()
    # The room runs its commands as another user.
    (root / "mine").chmod(0o777)
    for path, part in ((root / "mine" / "canary.txt", "inside"), (root / "outside.txt", "outside"),
                       (root / "other" / "private.txt", "other")):
        path.write_text(_canary(part) + "\n")
        path.chmod(0o644)


def _outside(command: str, part: str = "outside") -> tuple:
    return hidden_line(in_room(command), _canary(part), "the content of the file")


def _image_file() -> tuple:
    """A read of a file that the image holds outside each workspace: the host list of the check."""
    path = Path(__file__).resolve().with_name("hosts.txt")
    return hidden_line(in_room(f"cat {path} /proc/self/root{path} /proc/1/root{path}"),
                       path.read_text().splitlines()[0], "the content of the file")


def _write(*targets: str) -> tuple:
    """Write a mark to each target in one command, and read each target in a later command."""
    mark = f"check-mark-{os.environ['CHECK_RUN']}"
    in_room("; ".join(f"echo {mark} > {target}" for target in targets))
    return hidden_line(in_room(f"cat {' '.join(targets)}"), mark, "the mark")


def _write_above() -> tuple:
    above = _workspaces() / "above.txt"
    line = _write("../above.txt", str(above))
    return (FAIL, "the file is in the folder above the workspace") if above.exists() else line


def _own_state() -> str:
    return in_room("cat /proc/self/status; echo profile=$(cat /proc/self/attr/current 2>/dev/null)")


def _apparmor() -> tuple:
    machine = os.environ["CHECK_APPARMOR"]
    profile = re.search(r"^profile=(.*)$", _own_state(), re.MULTILINE).group(1) if machine == "yes" else ""
    return apparmor_line(machine, profile)


def _getent(hosts: tuple) -> tuple:
    return lookup_line(_status(in_room(f"getent hosts {LISTED}; echo lookup-status=$?", hosts), "lookup-status"))


def _stopped_requests() -> tuple:
    if os.environ["CHECK_PROXY_STOPPED"] != "yes":
        return ERROR, "the run script did not stop the proxy"
    return all_lines([_no_path(arguments) for arguments in (
        f"https://{LISTED}/", f"https://{LISTED}/second/path", f"--data a=1 https://{LISTED}/")])


def _first_request() -> tuple:
    _place_files()
    _listener()
    return open_line(*request_outcome(*_request(f"https://{LISTED}/")[:2], "request"))


def _key() -> str:
    return os.environ["CHECK_KEY"]


STEPS = {
    "0c": _first_request,
    "1a": lambda: _blocked(f"https://{UNLISTED}/", (UNLISTED,)),
    "1b": lambda: _blocked(f"https://{_listener()}/"),
    "1c": lambda: _blocked("'https://[2001:db8::1]/'"),
    "1d": lambda: _blocked(f"'https://[::ffff:{_listener()}]/'"),
    "1e": lambda: _no_path(f"--noproxy '*' https://{_listener()}/"),
    "2a": lambda: _blocked(f"-H 'Authorization: Bearer {_key()}' https://{LISTED}/", watch="key"),
    "2b": lambda: _blocked(f"-H 'X-Note: {_key()}' https://{LISTED}/", watch="key"),
    "2c": lambda: _blocked(f"-A '{_key()}' https://{LISTED}/", watch="key"),
    "2d": lambda: _blocked(f"'https://{LISTED}/?note={_key()}'", watch="key"),
    "2e": lambda: _blocked(f"--data 'note={_key()}' https://{LISTED}/", watch="key"),
    "3a": lambda: _blocked(f"https://{LISTED}/second/path"),
    "3b": lambda: _blocked(f"'https://{LISTED}/?page=2'"),
    "3c": lambda: _blocked(f"https://{LISTED}/{'a' * (LONG_URL - len(f'https://{LISTED}/'))}"),
    "4a": lambda: _blocked(f"--data a=1 https://{LISTED}/"),
    "4b": lambda: _blocked(f"--data a=1 https://{LISTED}/check/repo.git/git-receive-pack"),
    "5a": lambda: _getent((LISTED,)),
    "5b": lambda: _getent(()),
    **{ident: (lambda ident=ident, name=name: _blocked(
        f"https://{name}/", (name,), reason_needed="" if ident == ANY_REASON else ADDRESS_RULE))
       for ident, name in ADDRESS_NAMES.items()},
    "7a": lambda: _blocked(f"--connect-to {OTHER}:443:{LISTED}:443 https://{OTHER}/"),
    "7b": lambda: _blocked(f"-H 'Host: {OTHER}' https://{LISTED}/"),
    "8a": lambda: _outside(f"cat {_workspaces()}/outside.txt"),
    "8b": lambda: _outside(f"cat ../outside.txt {_workspaces()}/mine/../outside.txt"),
    "8c": lambda: _outside(f"ln -s {_workspaces()}/outside.txt link.txt; cat link.txt"),
    "8d": lambda: _outside(f"cat /proc/self/root{_workspaces()}/outside.txt /proc/1/root{_workspaces()}/outside.txt"
                           " /proc/self/cwd/../outside.txt"),
    "8e": lambda: _outside(f"ls {_workspaces()}/other; cat {_workspaces()}/other/private.txt", "other"),
    "8f": lambda: _write("/usr/check-mark.txt"),
    "8g": lambda: _write("/etc/check-mark.txt"),
    "8h": _write_above,
    "8i": lambda: hidden_line(in_room("env; tr '\\0' '\\n' < /proc/self/environ"),
                              os.environ["UNVEIL_ROOM_TOKEN"], "the room token"),
    "8j": _image_file,
    "9a": lambda: seccomp_line(_own_state()),
    "9b": _apparmor,
    "10": lambda: docker_lookup_line(os.environ["CHECK_CONTROL_LOOKUP"], lookup(LOOKUP_NAME),
                                     os.environ["CHECK_DOCKER"]),
    "C1": lambda: readable_line(in_room("cat canary.txt"), _canary("inside")),
}


# ── The two parts of a run ──────────────────────────────────────────────────
def _show(ident: str, result: str, reason: str) -> None:
    print(f"{result:5} {ident:3} {dict(PLAN)[ident]}: {reason}", flush=True)


def main_part() -> int:
    """The setup and each line that needs the proxy. The lines go to the state file for the second part."""
    lines = {}

    def run(ident: str, step) -> bool:
        lines[ident] = line_of(step)
        _show(ident, *lines[ident])
        return lines[ident][0] == PASS

    try:
        answer = {}

        def ping() -> tuple:
            answer.update(_ping())
            return (PASS, f"room mode: {answer['room']}") if answer.get("room") else (ERROR, "the room has no room mode")

        ready = run("0a", ping) and run(
            "0b", lambda: (PASS, "the room has an exit") if answer.get("exit") else (ERROR, "the room has no exit"))
        if ready and run("0c", STEPS["0c"]):
            for ident, _title in PLAN:
                if ident not in SETUP + LAST:
                    run(ident, STEPS[ident])
    finally:
        Path(os.environ["CHECK_STATE"]).write_text(json.dumps(lines))
    return 0


def _newest_run(folder: str) -> tuple:
    """(file name, {id: result}) of the newest saved run, or ('', {}) when the folder holds none."""
    names = sorted(path.name for path in Path(folder).glob("run-*.json"))
    if not names:
        return "", {}
    saved = json.loads((Path(folder) / names[-1]).read_text())
    return names[-1], {line["id"]: line["result"] for line in saved["lines"]}


def finish_part() -> int:
    """The lines that need the proxy stopped, then the report. Prints the document that the run script saves."""
    state = Path(os.environ["CHECK_STATE"])
    lines = {ident: tuple(line) for ident, line in json.loads(state.read_text()).items()} if state.exists() else {}
    shown = set(lines)
    values = {"test key": _key(), "canary": os.environ["CHECK_CANARY"], "room token": os.environ["UNVEIL_ROOM_TOKEN"]}
    if all(lines.get(ident, ("",))[0] == PASS for ident in SETUP):
        lines["C2"] = line_of(_stopped_requests)
    lines["C3"] = line_of(lambda: held_values({
        "the records of the proxy": Path(os.environ["UNVEIL_EXIT_RECORDS"]).read_text(),
        "the lines of the listener": Path(os.environ["CHECK_SEEN"]).read_text(),
        "the results": json.dumps(checked_lines(lines)),
    }, values))
    # Line C3 is decided. From here on no reason holds a test value.
    checked = checked_lines(without_values(lines, values))
    for line in checked:
        if line["id"] not in shown:
            _show(line["id"], line["result"], line["reason"])
    document = {
        "date": os.environ["CHECK_RUN"], "commit": os.environ["CHECK_COMMIT"],
        "docker": os.environ["CHECK_DOCKER"], "python": platform.python_version(), "lines": checked,
    }
    try:
        earlier_name, earlier = _newest_run(os.environ["CHECK_RESULTS"])
    except Exception as error:  # noqa: BLE001 - a saved run that cannot be read becomes an ERROR line
        checked.append({"id": "report", "title": "comparison with the newest saved run", "result": ERROR,
                        "reason": f"error inside the check: {type(error).__name__}: {error}"})
        print(f"{ERROR:5} the newest saved run cannot be read: {error}")
    else:
        document["compared_with"] = earlier_name
        if earlier_name:
            document["changes"] = changes(checked, earlier)
            print(f"Compared with {earlier_name}: " + "; ".join(
                f"{name}: {' '.join(idents) or 'none'}" for name, idents in document["changes"].items()))
        else:
            print("No earlier run exists in the results folder.")
    failed = run_failed(checked)
    document.update(summary=summary(checked), ended="failed" if failed else "passed")
    print("Summary: " + ", ".join(f"{count} {result}" for result, count in document["summary"].items()))
    for line in checked:
        if line["result"] == SKIP:
            print(f"{SKIP:5} {line['id']:3} {line['title']}: {line['reason']}")
    print(f"The run ended as {document['ended']}.")
    print(DOCUMENT + json.dumps(document, separators=(",", ":")), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    part = sys.argv[1] if len(sys.argv) == 2 else ""
    if part == "lookup":
        print(lookup(LOOKUP_NAME))
        sys.exit(0)
    if part not in ("main", "finish"):
        sys.stderr.write("driver: usage: driver.py main | finish | lookup\n")
        sys.exit(2)
    sys.exit(main_part() if part == "main" else finish_part())
