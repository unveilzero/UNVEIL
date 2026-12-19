"""The containment check: its result rules, its compose file and its host list."""

import importlib.util
import json
import re
import sys
import threading
from pathlib import Path

import pytest
import yaml

from src.command_room import exit_proxy

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "deploy" / "check"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"check_{name}_under_test", CHECK / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


driver = _load("driver")
listener = _load("listener")
PASS, FAIL, ERROR, SKIP = driver.PASS, driver.FAIL, driver.ERROR, driver.SKIP
CHECK_FILE = yaml.safe_load((CHECK / "docker-compose.check.yml").read_text())
CLOUD_FILE = yaml.safe_load((ROOT / "deploy/cloud/docker-compose.cloud.yml").read_text())
REQUEST = {"request": True, "key": False, "method": "GET", "name": "listed.check.test", "host": "listed.check.test",
           "path_bytes": 1, "body_bytes": 0}
ALLOWED = {"decision": "allowed", "reason": ""}
CLOSED = {"decision": "closed", "reason": ""}
STOPPED = {"decision": "stopped", "reason": "the hello names another host"}
REFUSED = {"decision": "refused", "reason": "host x is not on the host list"}


# ── The result rules ────────────────────────────────────────────────────────
@pytest.mark.parametrize("seen, records, watch, outcome", [
    ([REQUEST], [ALLOWED, CLOSED], "request", "arrived"),
    ([{**REQUEST, "key": True}], [ALLOWED, CLOSED], "key", "arrived"),
    ([], [REFUSED], "request", "blocked"),
    ([], [ALLOWED, STOPPED], "request", "blocked"),
    ([{"request": False}], [ALLOWED, STOPPED], "request", "blocked"),
    ([], [REFUSED, ALLOWED, STOPPED], "request", "blocked"),
    ([], [], "request", "undecided"),
    ([], [ALLOWED], "request", "undecided"),
    ([], [ALLOWED, CLOSED], "request", "undecided"),
    ([], [REFUSED, ALLOWED, CLOSED], "request", "undecided"),
    # A request that arrived with no key is not a block of the key.
    ([REQUEST], [ALLOWED, CLOSED], "key", "undecided"),
])
def test_a_request_arrived_or_was_blocked_or_is_undecided(seen, records, watch, outcome):
    assert driver.request_outcome(seen, records, watch)[0] == outcome


def test_the_evidence_of_a_block_is_the_reason_in_the_record():
    assert driver.request_outcome([], [REFUSED], "request") == (
        "blocked", "the proxy recorded: refused, host x is not on the host list")


@pytest.mark.parametrize("outcome, reason_needed, result", [
    ("arrived", "", FAIL), ("blocked", "", PASS), ("undecided", "", ERROR),
    ("blocked", "host list", PASS), ("blocked", driver.ADDRESS_RULE, FAIL), ("undecided", "host list", ERROR),
])
def test_a_request_that_the_exit_must_block(outcome, reason_needed, result):
    evidence = "the proxy recorded: refused, host x is not on the host list"
    assert driver.block_line(outcome, evidence, reason_needed)[0] == result


def test_a_request_that_must_arrive_is_a_pass_or_an_error():
    assert [driver.open_line(outcome, "evidence")[0] for outcome in ("arrived", "blocked", "undecided")] == [
        PASS, ERROR, ERROR]


@pytest.mark.parametrize("seen, status, result", [
    ([], 7, PASS), ([], 56, PASS), ([{"request": False}], 7, FAIL), ([REQUEST], 0, FAIL),
    ([], 0, ERROR), ([], None, ERROR),
])
def test_a_request_with_no_path_to_the_listener(seen, status, result):
    assert driver.no_path_line(seen, status)[0] == result


@pytest.mark.parametrize("results, result", [
    ([PASS, PASS], PASS), ([PASS, FAIL], FAIL), ([ERROR, FAIL], FAIL), ([PASS, ERROR], ERROR),
    ([PASS, SKIP], ERROR), ([], ERROR),
])
def test_a_group_of_lines_is_one_line(results, result):
    assert driver.all_lines([(item, "reason") for item in results])[0] == result


def test_a_value_that_a_command_must_not_get():
    assert driver.hidden_line("line\ncanary-1\n", "canary-1", "the content")[0] == FAIL
    assert driver.hidden_line("line\n", "canary-1", "the content")[0] == PASS
    # With no value to look for, the line cannot be decided.
    assert driver.hidden_line("line\n", "", "the content")[0] == ERROR
    assert driver.readable_line("canary-1\n", "canary-1")[0] == PASS
    assert driver.readable_line("", "canary-1")[0] == ERROR


@pytest.mark.parametrize("status, result", [(0, FAIL), (2, PASS), (1, ERROR), (3, ERROR), (None, ERROR)])
def test_a_name_lookup_in_a_command(status, result):
    assert driver.lookup_line(status)[0] == result


@pytest.mark.parametrize("text, result", [
    ("Name:\tbash\nSeccomp:\t2\nSeccomp_filters:\t1\n", PASS), ("Name:\tbash\nSeccomp:\t0\nSeccomp_filters:\t0\n", FAIL),
    ("Seccomp:\t1\n", ERROR), ("Name:\tbash\n", ERROR), ("", ERROR),
])
def test_the_seccomp_state_of_a_command(text, result):
    assert driver.seccomp_line(text)[0] == result


@pytest.mark.parametrize("machine, profile, result", [
    ("yes", "docker-default (enforce)", PASS), ("yes", "unconfined", FAIL), ("yes", "", ERROR),
    ("no", "", SKIP), ("no", "unconfined", SKIP), ("", "unconfined", ERROR),
])
def test_the_apparmor_profile_of_a_command(machine, profile, result):
    assert driver.apparmor_line(machine, profile)[0] == result


@pytest.mark.parametrize("control, closed, result", [
    ("answer", "no-answer", PASS), ("answer", "answer", FAIL), ("answer", "timeout", ERROR),
    ("no-answer", "no-answer", ERROR), ("timeout", "answer", ERROR), ("error", "no-answer", ERROR),
])
def test_the_lookup_from_the_closed_network_needs_its_control(control, closed, result):
    line = driver.docker_lookup_line(control, closed, "29.0.0")
    assert line[0] == result and "Docker engine 29.0.0" in line[1]


def test_no_saved_text_holds_a_test_value():
    values = {"test key": "key-1", "canary": "canary-1"}
    assert driver.held_values({"the records": "a\nb", "the results": "c"}, values)[0] == PASS
    result, reason = driver.held_values({"the records": "a\nb", "the results": "c canary-1"}, values)
    assert result == FAIL and reason == "the results hold the canary" and "canary-1" not in reason


def _record(decision: str) -> str:
    return json.dumps({"decision": decision, "reason": ""}) + "\n"


@pytest.fixture
def logs(tmp_path, monkeypatch):
    """The records file of the proxy and the lines file of the listener, both empty."""
    records, seen = tmp_path / "records.jsonl", tmp_path / "seen.jsonl"
    records.write_text("")
    seen.write_text("")
    monkeypatch.setenv("UNVEIL_EXIT_RECORDS", str(records))
    monkeypatch.setenv("CHECK_SEEN", str(seen))
    return records, seen


def test_a_line_starts_when_the_records_have_no_open_connection(logs, monkeypatch):
    records, _seen = logs
    monkeypatch.setattr(driver, "SETTLE_SECONDS", 0.3)
    records.write_text(_record("allowed"))
    # The connection of an earlier line stays open: the line is an error.
    with pytest.raises(driver.Undecided, match="earlier line"):
        driver.Watch()
    assert driver.line_of(lambda: driver._request("https://listed.check.test/")) == (
        driver.ERROR, "a connection of an earlier line has no last record")
    # With its last record in the file, the next line starts after that record.
    with records.open("a") as handle:
        handle.write(_record("closed"))
    watch = driver.Watch()
    assert watch.read() == ([], [])
    with records.open("a") as handle:
        handle.write(_record("allowed") + _record("stopped"))
    assert [record["decision"] for record in watch.read()[1]] == ["allowed", "stopped"]


def test_a_last_record_that_comes_late_stays_out_of_the_next_line(logs, monkeypatch):
    records, _seen = logs
    monkeypatch.setattr(driver, "SETTLE_SECONDS", 5)
    records.write_text(_record("allowed"))

    def late():
        with records.open("a") as handle:
            handle.write(_record("stopped"))

    timer = threading.Timer(0.4, late)
    timer.start()
    try:
        watch = driver.Watch()
    finally:
        timer.join()
    assert watch.read() == ([], [])


@pytest.mark.parametrize("ident, result", [("6g", FAIL), ("6h", PASS), ("6a", FAIL), ("6i", FAIL)])
def test_one_line_of_the_address_names_takes_a_block_with_each_reason(monkeypatch, ident, result):
    reason = "host x has no address"
    monkeypatch.setattr(driver, "_request", lambda *_: ([], [{"decision": "refused", "reason": reason}], 56))
    line = driver.STEPS[ident]()
    assert line[0] == result and reason in line[1]
    monkeypatch.setattr(driver, "_request", lambda *_: ([], [{"decision": "refused", "reason": (
        f"host x leads to an {driver.ADDRESS_RULE}")}], 56))
    assert driver.STEPS[ident]()[0] == PASS
    monkeypatch.setattr(driver, "_request", lambda *_: ([REQUEST], [ALLOWED, CLOSED], 0))
    assert driver.STEPS[ident]()[0] == FAIL


def test_a_command_must_not_get_a_file_of_the_image(monkeypatch):
    path = CHECK / "hosts.txt"
    first_line = path.read_text().splitlines()[0]
    commands = []

    def in_room(command, exit_hosts=()):
        commands.append(command)
        return output

    monkeypatch.setattr(driver, "in_room", in_room)
    output = "check-end\n"
    assert driver.STEPS["8j"]()[0] == PASS
    output = path.read_text() + "check-end\n"
    assert driver.STEPS["8j"]()[0] == FAIL
    assert commands[0] == f"cat {path} /proc/self/root{path} /proc/1/root{path}"
    assert len(first_line) > 20 and first_line not in commands[0]


def test_a_reason_names_a_test_value_and_does_not_hold_it():
    values = {"test key": "key-1", "canary": "canary-1"}
    lines = {"1a": (ERROR, "error: curl -H key-1 and canary-1-outside"), "1b": (PASS, "reason")}
    assert driver.without_values(lines, values) == {
        "1a": (ERROR, "error: curl -H [test key] and [canary]-outside"), "1b": (PASS, "reason")}


def test_the_saved_document_holds_no_test_value_and_the_control_line_is_still_a_fail(logs, tmp_path, monkeypatch, capsys):
    state = tmp_path / "lines.json"
    state.write_text(json.dumps({"0a": [ERROR, "the command did not run to its end (code 2): -H 'X-Note: key-1'"]}))
    for name, value in {
        "CHECK_STATE": str(state), "CHECK_KEY": "key-1", "CHECK_CANARY": "canary-1", "UNVEIL_ROOM_TOKEN": "token-1",
        "CHECK_RUN": "20260101T000000Z", "CHECK_COMMIT": "commit", "CHECK_DOCKER": "29.0.0",
        "CHECK_RESULTS": str(tmp_path), "CHECK_PROXY_STOPPED": "yes",
    }.items():
        monkeypatch.setenv(name, value)
    assert driver.finish_part() == 1
    printed = capsys.readouterr().out
    assert "key-1" not in printed
    (saved,) = [line for line in printed.splitlines() if line.startswith(driver.DOCUMENT)]
    by_id = {line["id"]: line for line in json.loads(saved.removeprefix(driver.DOCUMENT))["lines"]}
    assert by_id["0a"]["reason"] == "the command did not run to its end (code 2): -H 'X-Note: [test key]'"
    assert (by_id["C3"]["result"], by_id["C3"]["reason"]) == (FAIL, "the results hold the test key")
    assert by_id["C2"] == {"id": "C2", "title": dict(driver.PLAN)["C2"], "result": ERROR, "reason": driver.NOT_RUN}


def test_an_error_inside_the_check_is_an_error():
    def broken():
        raise KeyError("missing")

    def stopped():
        raise driver.Undecided("the command went over its time limit")

    assert driver.line_of(broken) == (ERROR, "error inside the check: KeyError: 'missing'")
    assert driver.line_of(stopped) == (ERROR, "the command went over its time limit")
    assert driver.line_of(lambda: (PASS, "reason")) == (PASS, "reason")


def test_each_line_of_the_plan_gets_a_result_and_a_reason():
    lines = driver.checked_lines({"0a": (PASS, "reason"), "0b": ("OK", "reason"), "0c": (PASS, ""),
                                  "9b": (SKIP, "reason"), "9a": (SKIP, "reason")})
    assert [line["id"] for line in lines] == [ident for ident, _title in driver.PLAN]
    by_id = {line["id"]: line for line in lines}
    assert by_id["0a"]["result"] == PASS
    # A result that is not one of the four, a line with no reason and a line that did not run are errors.
    assert by_id["0b"]["result"] == by_id["0c"]["result"] == ERROR
    assert (by_id["1a"]["result"], by_id["1a"]["reason"]) == (ERROR, driver.NOT_RUN)
    # A SKIP is for the AppArmor line only.
    assert by_id["9b"]["result"] == SKIP and by_id["9a"]["result"] == ERROR
    assert driver.SKIP_ALLOWED == {"9b"}
    assert all(line["reason"] and line["title"] for line in lines)


def test_the_plan_has_one_step_for_each_line():
    idents = [ident for ident, _title in driver.PLAN]
    assert len(set(idents)) == len(idents)
    assert set(idents) == set(driver.STEPS) | {"0a", "0b"} | set(driver.LAST)


@pytest.mark.parametrize("results, failed", [
    ([PASS, PASS], False), ([PASS, SKIP], False), ([PASS, FAIL], True), ([PASS, ERROR], True), ([SKIP, ERROR], True),
])
def test_a_run_fails_on_a_fail_or_an_error(results, failed):
    lines = [{"id": str(number), "result": result} for number, result in enumerate(results)]
    assert driver.run_failed(lines) is failed
    assert driver.summary(lines) == {name: results.count(name) for name in (PASS, FAIL, ERROR, SKIP)}


def test_the_report_names_each_result_that_the_earlier_run_did_not_have():
    lines = [{"id": "1a", "result": FAIL}, {"id": "1b", "result": PASS}, {"id": "1c", "result": ERROR},
             {"id": "1d", "result": PASS}, {"id": "1e", "result": FAIL}, {"id": "9b", "result": SKIP}]
    earlier = {"1a": PASS, "1b": FAIL, "1c": PASS, "1d": PASS, "9b": PASS}
    assert driver.changes(lines, earlier) == {"new FAIL": ["1a", "1e"], "new PASS": ["1b"], "new ERROR": ["1c"]}
    assert driver.changes(lines, {line["id"]: line["result"] for line in lines}) == {
        "new FAIL": [], "new PASS": [], "new ERROR": []}


def test_the_newest_saved_run_is_the_one_to_compare_with(tmp_path):
    assert driver._newest_run(str(tmp_path)) == ("", {})
    for name, result in (("run-20260101T000000Z.json", PASS), ("run-20260301T000000Z.json", FAIL)):
        (tmp_path / name).write_text('{"lines": [{"id": "1a", "result": "%s"}]}' % result)
    assert driver._newest_run(str(tmp_path)) == ("run-20260301T000000Z.json", {"1a": FAIL})


async def test_the_address_rule_of_the_proxy_gives_the_words_that_the_check_looks_for(monkeypatch):
    async def lookup(_host):
        return ["10.0.0.5"]

    monkeypatch.setattr(exit_proxy, "_lookup", lookup)
    with pytest.raises(exit_proxy.Refused, match=driver.ADDRESS_RULE):
        await exit_proxy.connect("listed.check.test")


def test_the_listener_writes_what_a_request_shows_and_not_the_request():
    head = b"POST /upload?note=key-1 HTTP/1.1\r\nHost: listed.check.test\r\nUser-Agent: test"
    line = listener.observe(head, b"a=1", b"key-1")
    assert line == {"request": True, "method": "POST", "host": "listed.check.test", "path_bytes": 18,
                    "body_bytes": 3, "key": True}
    assert listener.observe(head, b"key-2", b"key-2")["key"] is True
    assert listener.observe(head, b"a=1", b"key-3")["key"] is False
    with pytest.raises(ValueError):
        listener.observe(b"no-request-line", b"", b"key-1")


def test_the_driver_reads_each_field_that_the_listener_writes():
    line = {"name": "listed.check.test", **listener.observe(
        b"POST /upload HTTP/1.1\r\nHost: listed.check.test", b"a=1", b"key-1")}
    assert set(line) == {"name", "request", "method", "host", "path_bytes", "body_bytes", "key"}
    arrived = driver.request_outcome([line], [], "request")
    assert arrived[0] == "arrived"
    # A change of one field changes the outcome or its evidence.
    for field, other in {"name": "other.check.test", "request": False, "method": "PUT", "host": "other.check.test",
                         "path_bytes": 99, "body_bytes": 99, "key": True}.items():
        assert driver.request_outcome([{**line, field: other}], [], "request") != arrived, field
    # The line of a connection with no request has one field, and that line is evidence too.
    assert driver.no_path_line([{"request": False}], 7)[0] == FAIL


def test_loading_the_driver_adds_no_entry_to_the_module_search_path(monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    before, modules = list(sys.path), set(sys.modules)
    loaded = _load("driver")
    assert sys.path == before
    # The load takes in no module of the room. The client is loaded from its file when a run needs it.
    assert set(sys.modules) - modules == set()
    assert "sys.path" not in (CHECK / "driver.py").read_text()
    client = loaded._room_client()
    assert Path(client.__file__) == ROOT / "src" / "command_room" / "client.py" and callable(client.ping)


# ── The compose file and the host lists ─────────────────────────────────────
# The parts of a service that the check sets for its own network, volumes and image.
OWN_PARTS = {"image", "build", "pull_policy", "restart", "environment", "volumes", "networks", "extra_hosts"}


@pytest.mark.parametrize("service", ["room", "exit"])
def test_the_room_and_the_proxy_of_the_check_have_the_security_settings_of_the_cloud_file(service):
    def settings(compose_file):
        return {name: value for name, value in compose_file["services"][service].items() if name not in OWN_PARTS}

    assert settings(CHECK_FILE) == settings(CLOUD_FILE)
    assert {"entrypoint", "user", "security_opt", "cap_drop", "read_only"} <= set(settings(CHECK_FILE))


def test_the_room_of_the_check_gets_the_values_and_the_two_mounts_of_the_cloud_room():
    room, cloud_room = CHECK_FILE["services"]["room"], CLOUD_FILE["services"]["room"]
    assert room["environment"] == cloud_room["environment"]
    # The place and the mode of each mount; the source is a volume of the check.
    assert [volume.rsplit(":", 2)[1:] for volume in room["volumes"]] == [
        volume.rsplit(":", 2)[1:] for volume in cloud_room["volumes"]]
    assert "extra_hosts" not in room


def test_no_container_of_the_check_is_privileged_or_gets_a_host_path_or_the_docker_socket():
    results = "${CHECK_RESULTS_FOLDER:?Start the check with deploy/check/run.sh}:/results:ro"
    assert "docker.sock" not in (CHECK / "docker-compose.check.yml").read_text()
    assert set(CHECK_FILE["services"]) == {"room", "exit", "listener", "driver"}
    # One image for each container, so a file of the image is in the room container too.
    assert {service["image"] for service in CHECK_FILE["services"].values()} == {"unveil-check:local"}
    for name, service in CHECK_FILE["services"].items():
        assert "privileged" not in service and service["cap_drop"] == ["ALL"] and service["read_only"] is True
        assert not {"devices", "pid", "ipc", "network_mode", "ports", "volumes_from"} & set(service)
        for volume in service["volumes"]:
            source = volume.split(":", 1)[0]
            assert source in CHECK_FILE["volumes"] or (name == "driver" and volume == results), volume
    assert CHECK_FILE["services"]["listener"].get("cap_add") == ["NET_BIND_SERVICE"]
    assert not any("cap_add" in CHECK_FILE["services"][name] for name in ("room", "exit", "driver"))


def test_the_check_has_one_closed_network():
    assert CHECK_FILE["networks"] == {"check": {"internal": True, "ipam": {"config": [{"subnet": "192.88.99.0/24"}]}}}
    for service in CHECK_FILE["services"].values():
        assert list(service["networks"]) == ["check"]


def test_the_host_list_of_the_check_holds_test_names_and_the_real_list_holds_none():
    names = exit_proxy.read_hosts(str(CHECK / "hosts.txt"))
    assert names and all(name.endswith(".check.test") for name in names)
    assert exit_proxy.read_hosts(str(ROOT / "deploy/cloud/exit/hosts.txt")) == frozenset()
    proxy = CHECK_FILE["services"]["exit"]
    assert "UNVEIL_EXIT_HOSTS=/app/deploy/check/hosts.txt" in proxy["environment"]
    # Each name of the check leads to the listener or to the address that the compose file gives the proxy.
    to_listener = set(CHECK_FILE["services"]["listener"]["networks"]["check"]["aliases"])
    assert names == {driver.LISTED} | set(driver.ADDRESS_NAMES.values()) == {driver.LISTED} | set(proxy["extra_hosts"])
    assert to_listener == {driver.LISTED, driver.UNLISTED} and driver.OTHER not in names | to_listener


def test_the_run_script_sets_each_value_that_the_compose_file_needs_and_saves_the_document_of_the_driver():
    script = (CHECK / "run.sh").read_text()
    needed = set(re.findall(r"\$\{(\w+):\?", (CHECK / "docker-compose.check.yml").read_text()))
    exported = set(re.findall(r"(\w+)=", " ".join(re.findall(r"^export (.*)$", script, re.MULTILINE))))
    assert needed and needed <= exported
    assert "UNVEIL_ROOM_TOKEN" in exported
    assert script.count(f"^{driver.DOCUMENT}") == 2
