"""A command that asks for the network: its own exact approval, and the exit only with it."""

import json
import os
from dataclasses import replace

import pytest

from src import bg_jobs, containment, tool_capabilities, tool_execution
from src.agent_runtime import process_resources as resources
from src.agent_runtime.authority import OperationGrant, RequestAuthority, bind_request_authority
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import (
    BACKGROUND_NETWORK_REASON,
    NETWORK_ASK_REASON,
    NETWORK_HOSTS_REASON,
    ResultIntegrity,
    ToolEffect,
    ToolRunSecurityContext,
    capabilities_for_action,
    is_network_ask,
    network_ask_hosts,
    network_ask_refusal,
    split_command_markers,
)
from src.tool_execution import NO_TOOL_SECURITY_CONTEXT
from src.tool_types import ToolBlock
from src.unveil_guard import guard
from tests.test_command_room import _ask_proxy, exit_room, room  # noqa: F401  (fixtures)

NET = "#!net files.example.org"
ASK = NET + "\nprintf asked"


@pytest.mark.parametrize("content, expected", [
    ("make test", (False, False, "make test")),
    ("#!bg\nmake test", (True, False, "make test")),
    ("#!net\nmake test", (False, True, "#!net\nmake test")),
    ("#!net files.example.org\nmake test", (False, True, "#!net files.example.org\nmake test")),
    ("#!bg\n#!net files.example.org\nmake test", (True, True, "#!net files.example.org\nmake test")),
    ("#!net files.example.org\n#!bg\nmake test", (True, True, "#!net files.example.org\nmake test")),
    ("\n\n  #!NET  Files.Example.org \nmake test", (False, True, "\n\n  #!NET  Files.Example.org \nmake test")),
    ("make test\n#!net files.example.org", (False, False, "make test\n#!net files.example.org")),
    ("#!net now\nmake test", (False, True, "#!net now\nmake test")),
    ("#!network\nmake test", (False, False, "#!network\nmake test")),
    ("#!net a.example.org\n#!net b.example.org\nmake test", (False, True, "#!net a.example.org\n#!net b.example.org\nmake test")),
])
def test_the_markers_are_the_first_lines_of_a_command(content, expected):
    assert split_command_markers(content) == expected


@pytest.mark.parametrize("line, names", [
    ("#!net files.example.org", ("files.example.org",)),
    ("  #!NET  Files.Example.org\tpackages.example.org ", ("files.example.org", "packages.example.org")),
    ("#!net a.example.org b.example.org c.example.org d.example.org",
     ("a.example.org", "b.example.org", "c.example.org", "d.example.org")),
    ("#!net a.example.org\n#!net b.example.org", ("a.example.org",)),
])
def test_a_network_ask_names_its_hosts_on_the_marker_line(line, names):
    for tool in ("bash", "python"):
        assert network_ask_hosts(tool, line + "\nprint(1)") == names
        assert network_ask_refusal(tool, line + "\nprint(1)") is None
    assert network_ask_hosts("write_file", line + "\nprint(1)") == ()


@pytest.mark.parametrize("line", [
    "#!net", "#!net now", "#!net *.example.org", "#!net 93.184.216.34", "#!net files.example.org:443",
    "#!net https://files.example.org", "#!net files.example.org files.example.org", "#!net localhost",
    "#!net a.example.org b.example.org c.example.org d.example.org e.example.org", "#!net files.example.org,other.example.org",
])
def test_a_network_ask_with_no_valid_host_names_is_refused_before_its_card(line):
    for tool in ("bash", "python"):
        content = line + "\nprint(1)"
        assert is_network_ask(tool, content) and network_ask_hosts(tool, content) == ()
        desc, result = network_ask_refusal(tool, content)
        assert desc == f"{tool}: BLOCKED"
        assert (result["blocked"], result["error"], result["policy"]) == (True, NETWORK_HOSTS_REASON, "network_ask")
    assert network_ask_refusal("bash", "printf plain") is None and network_ask_refusal("write_file", line) is None


def test_only_a_command_tool_can_ask_for_the_network():
    assert is_network_ask("bash", ASK) and is_network_ask("python", NET + "\nprint(1)")
    assert not is_network_ask("bash", "printf plain") and not is_network_ask("bash", None)
    assert not is_network_ask("host_shell", ASK) and not is_network_ask("write_file", ASK)


def test_the_ask_makes_the_command_outbound_whatever_its_wording():
    plain, asked = capabilities_for_action("bash", "make test"), capabilities_for_action("bash", NET + "\nmake test")
    assert ToolEffect.NETWORK_EGRESS not in plain.effects
    assert asked.effects == plain.effects | {ToolEffect.NETWORK_EGRESS}
    assert asked.result_integrity is ResultIntegrity.EXTERNAL_UNTRUSTED
    assert guard.OUTBOUND not in guard.classify("bash", "make test")
    assert guard.OUTBOUND in guard.classify("bash", NET + "\nmake test")


@pytest.mark.parametrize("context", [
    {},
    {"approval_gate_bypassed": True},
    {"unattended_tools": frozenset({"bash", "python"})},
    {"external_untrusted_context_seen": True, "approval_gate_bypassed": True},
])
def test_a_network_ask_waits_for_its_own_approval_in_each_mode(context, monkeypatch):
    security = ToolRunSecurityContext(**context)
    for gate_on in (True, False):
        monkeypatch.setattr(tool_capabilities, "TOOL_APPROVAL_GATE_ENABLED", gate_on)
        for tool, content in (("bash", ASK), ("python", NET + "\nprint(1)")):
            decision = security.decision_for(tool, content)
            assert not decision.allowed and decision.reason == NETWORK_ASK_REASON
        assert security.decision_for("bash", "printf plain").allowed


# ── The approval and the command start ──────────────────────────────────────
@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(resources, "_LAUNCH_DIR", tmp_path / "private" / "launches")
    monkeypatch.setattr(bg_jobs, "_STORE", tmp_path / "private" / "jobs.json")
    monkeypatch.setattr(bg_jobs, "_JOBS_DIR", tmp_path / "private" / "jobs")
    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: True)
    work = tmp_path / "work"
    work.mkdir()
    return work


def _authority(workspace, *tools):
    return RequestAuthority("ask-request", "alice", "thread", str(workspace),
                            tuple(OperationGrant(tool) for tool in tools))


def _pending(authority, tool, content, *, armed=False):
    store = ToolApprovalStore()
    return store, store.create(owner=authority.owner, session_id=authority.session_id, origin_run_id="run",
        tool_name=tool, content=content, workspace=authority.workspace, request_authority=authority,
        external_untrusted_context_seen=armed, capabilities=capabilities_for_action(tool, content))


def _approve(authority, tool, content, *, armed=False):
    store, pending = _pending(authority, tool, content, armed=armed)
    return pending, store.consume(pending.approval_id, decision="approve_task",
                                  owner=authority.owner, session_id=authority.session_id)


async def _dispatch(authority, tool, content, exact=None, security=None):
    return await tool_execution.execute_tool_block(ToolBlock(tool, content), owner=authority.owner,
        session_id=authority.session_id, workspace=authority.workspace, request_authority=authority,
        exact_approval=exact, security_context=security or ToolRunSecurityContext())


def test_the_card_of_a_network_command_offers_that_one_command_only(tmp_path, stores):
    authority = _authority(tmp_path, "bash")
    _store, asked = _pending(authority, "bash", ASK)
    card = asked.public_payload(reason=NETWORK_ASK_REASON)
    assert card["question"] == "Allow this one command to use the network, to reach files.example.org?"
    _store, two = _pending(authority, "python", "#!net PyPI.org files.pythonhosted.org\nprint(1)")
    assert two.public_payload()["question"] == (
        "Allow this one command to use the network, to reach pypi.org and files.pythonhosted.org?")
    assert [option["value"] for option in card["options"]] == ["approve_task", "deny"]
    _store, plain = _pending(authority, "bash", "printf plain")
    assert [option["value"] for option in plain.public_payload()["options"]] == ["approve_task", "approve", "deny"]


def test_the_approval_of_a_network_command_covers_no_later_action(tmp_path, stores):
    authority = _authority(tmp_path, "bash")
    ids = {"owner": authority.owner, "session_id": authority.session_id}
    store, asked = _pending(authority, "bash", ASK)
    approved = store.consume(asked.approval_id, decision="approve_task", **ids)
    assert approved.scope.value == "single_action" and not approved.allow_remaining_actions
    # A chat has no chat-session approval for a network command. The approval stays for a choice of the card.
    store, asked = _pending(authority, "bash", ASK)
    assert store.consume(asked.approval_id, decision="approve", **ids) is None
    assert store.consume(asked.approval_id, decision="approve_task", **ids).scope.value == "single_action"
    # A caller with no chat keeps its one-use approval.
    store, asked = _pending(authority, "bash", ASK)
    once = store.consume(asked.approval_id, decision="approve", allow_continuation=False, **ids)
    assert once.scope.value == "single_action" and not once.allow_remaining_actions
    store, plain = _pending(authority, "bash", "printf plain")
    assert store.consume(plain.approval_id, decision="approve_task", **ids).allow_remaining_actions


@pytest.mark.parametrize("tools", [("bash",), ("get_workspace",)])
def test_the_approval_seals_the_exit_for_the_command_that_asks(tmp_path, stores, tools):
    authority = _authority(tmp_path, *tools)
    asked, _ = _approve(authority, "bash", ASK)
    assert asked.process_operation.launch.scope.network == "exit"
    assert "network_egress" in asked.effects
    plain, _ = _approve(authority, "bash", "printf plain", armed=True)
    assert plain.process_operation.launch.scope.network == "none"
    # The request itself keeps scopes with no network.
    assert all(scope.network == "none" for scope in authority.launch_scopes)
    # A command that names no valid host gets no exit.
    for line in ("#!net", "#!net *.example.org", "#!net files.example.org files.example.org"):
        unnamed, _ = _approve(authority, "bash", line + "\nprintf asked")
        assert unnamed.process_operation.launch.scope.network == "none"


async def test_an_approved_network_command_runs_with_the_exit(exit_room, stores):
    room_roots, _box = exit_room
    authority = _authority(room_roots / "mine", "bash")
    command = "#!net other.example.org\n" + _ask_proxy("other.example.org:443")
    _, exact = _approve(authority, "bash", command)

    _, result = await _dispatch(authority, "bash", command, exact)

    assert result.get("exit_code") == 0, result
    assert result["containment"]["network"] == "exit"
    assert result["containment"]["mechanism"] == containment.ROOM_MECHANISM
    assert "network" in result["containment"]["enforced"]
    assert "403 exit proxy: host other.example.org is not on the host list" in result["output"]
    # One approval is one run of that command.
    _, replay = await _dispatch(authority, "bash", command, exact)
    assert replay.get("blocked") is True


async def test_an_approved_network_command_reaches_only_the_hosts_in_its_sealed_command(exit_room, stores):
    room_roots, box = exit_room
    authority = _authority(room_roots / "mine", "bash")
    # The list of this proxy holds files.example.org. The command names another host.
    command = "#!net other.example.org\n" + _ask_proxy("files.example.org:443")
    _, exact = _approve(authority, "bash", command)
    _, result = await _dispatch(authority, "bash", command, exact)
    assert result.get("exit_code") == 0, result
    assert (result["containment"]["network"], result["containment"]["exit_hosts"]) == ("exit", ["other.example.org"])
    assert "403 exit proxy: host files.example.org is not a host that this command named" in result["output"]
    (record,) = [json.loads(line) for line in (box / "records.jsonl").read_text().splitlines()]
    assert record["decision"] == "refused" and record["command"] in result["output"]


@pytest.mark.parametrize("tool", ["bash", "python"])
@pytest.mark.parametrize("line", ["#!net", "#!net *.example.org", "#!net files.example.org:443"])
async def test_a_network_command_with_no_valid_host_name_does_not_run(exit_room, stores, tool, line):
    room_roots, _box = exit_room
    authority = _authority(room_roots / "mine", tool)
    command = line + "\nopen('proof.txt', 'w')" if tool == "python" else line + "\necho ran > proof.txt"
    _, result = await _dispatch(authority, tool, command)
    assert (result.get("blocked"), result["error"]) == (True, NETWORK_HOSTS_REASON)
    # An approval of that command changes nothing.
    _, exact = _approve(authority, tool, command)
    _, result = await _dispatch(authority, tool, command, exact)
    assert (result.get("blocked"), result["error"]) == (True, NETWORK_HOSTS_REASON)
    assert not (room_roots / "mine" / "proof.txt").exists()


async def test_an_approval_does_not_open_the_exit_for_a_different_command(exit_room, stores):
    room_roots, _box = exit_room
    authority = _authority(room_roots / "mine", "bash")
    _, exact = _approve(authority, "bash", ASK)
    _, result = await _dispatch(authority, "bash", NET + "\nprintf other", exact)
    assert result.get("blocked") is True and result.get("containment") is None
    assert not (room_roots / "mine" / "proof.txt").exists()


@pytest.mark.parametrize("security", [
    ToolRunSecurityContext(),
    ToolRunSecurityContext(approval_gate_bypassed=True),
    ToolRunSecurityContext(external_untrusted_context_seen=True, approval_gate_bypassed=True),
])
async def test_a_network_command_with_no_approval_does_not_run(exit_room, stores, security):
    room_roots, _box = exit_room
    authority = _authority(room_roots / "mine", "bash")
    _, result = await _dispatch(authority, "bash", NET + "\necho ran > proof.txt", security=security)
    assert result.get("blocked") is True and result["error"] == NETWORK_ASK_REASON
    assert not (room_roots / "mine" / "proof.txt").exists()


async def test_a_caller_with_no_gate_cannot_start_a_network_command(exit_room, stores):
    room_roots, _box = exit_room
    authority = _authority(room_roots / "mine", "bash")
    _, result = await _dispatch(authority, "bash", NET + "\necho ran > proof.txt", security=NO_TOOL_SECURITY_CONTEXT)
    assert result.get("blocked") is True and "no approved exit" in result["error"]
    assert not (room_roots / "mine" / "proof.txt").exists()


async def test_a_command_with_no_ask_gets_no_exit(exit_room, stores):
    room_roots, _box = exit_room
    authority = _authority(room_roots / "mine", "bash")
    _, result = await _dispatch(authority, "bash", "ls /run 2>/dev/null; echo proxy=${https_proxy:-none}")
    assert result.get("exit_code") == 0, result
    assert result["containment"]["network"] == "none" and result["output"] == "proxy=none"


async def test_an_approved_network_command_runs_with_the_exit_inside_a_bound_run(exit_room, stores):
    # The app runs each tool inside the bound authority of its run, as here.
    room_roots, _box = exit_room
    authority = _authority(room_roots / "mine", "bash")
    command = "#!net other.example.org\n" + _ask_proxy("other.example.org:443")
    _, exact = _approve(authority, "bash", command)
    with bind_request_authority(authority):
        _, result = await _dispatch(authority, "bash", command, exact)
        assert result.get("exit_code") == 0, result
        assert result["containment"]["network"] == "exit"
        assert "403 exit proxy: host other.example.org is not on the host list" in result["output"]
        _, replay = await _dispatch(authority, "bash", command, exact)
    assert replay.get("blocked") is True


async def test_an_approved_network_command_needs_no_command_grant_inside_a_bound_run(exit_room, stores):
    room_roots, _box = exit_room
    authority = _authority(room_roots / "mine", "get_workspace")
    _, exact = _approve(authority, "bash", NET + "\necho ran > proof.txt")
    with bind_request_authority(authority):
        _, result = await _dispatch(authority, "bash", NET + "\necho ran > proof.txt", exact)
    assert result.get("exit_code") == 0, result
    assert result["containment"]["network"] == "exit" and (room_roots / "mine" / "proof.txt").exists()


async def test_a_child_agent_cannot_use_the_exit(exit_room, stores):
    room_roots, _box = exit_room
    child = replace(_authority(room_roots / "mine", "bash"), inherited=True)
    command = NET + "\necho ran > proof.txt"
    for bound in (False, True):
        pending, exact = _approve(child, "bash", command)
        assert pending.process_operation.launch.scope.network == "none"
        if bound:
            with bind_request_authority(child):
                _, result = await _dispatch(child, "bash", command, exact)
        else:
            _, result = await _dispatch(child, "bash", command, exact)
        assert result.get("blocked") is True
        assert "no approved exit" in result["error"]
        assert not (room_roots / "mine" / "proof.txt").exists()


async def test_a_host_with_no_exit_refuses_an_approved_network_command(tmp_path, stores, monkeypatch):
    if not containment._bwrap_available():
        pytest.skip("functional bubblewrap namespaces unavailable")
    monkeypatch.delenv("UNVEIL_ROOM_URL", raising=False)
    monkeypatch.setattr(containment, "_store_path", lambda: tmp_path / "private" / "receipts.json")
    authority = _authority(stores, "bash")
    command = NET + "\necho ran > proof.txt"
    _, exact = _approve(authority, "bash", command)
    _, result = await _dispatch(authority, "bash", command, exact)
    assert "containment unavailable (network); command not executed" in result["error"]
    assert result["containment"]["executed"] is False and not (stores / "proof.txt").exists()


async def test_an_approval_of_a_plain_command_still_needs_an_armed_run(tmp_path, stores):
    authority = _authority(tmp_path, "bash")
    _, exact = _approve(authority, "bash", "printf plain")
    _, result = await _dispatch(authority, "bash", "printf plain", exact)
    assert result.get("blocked") is True and "armed run" in result["error"]


def test_the_exit_scope_needs_the_claimed_approval_of_that_command(tmp_path, stores):
    authority = _authority(tmp_path, "bash")
    pending, exact = _approve(authority, "bash", ASK)
    bound = replace(pending.process_operation, exact_approval=exact)
    with bind_request_authority(authority):
        # The approval was not claimed for a run.
        with pytest.raises(resources.ResourceIdentityError, match="exact approval"):
            resources.require_exit_approval(bound)
        assert exact.claim(owner="alice", session_id="thread", tool_name="bash", content=ASK,
                           workspace=authority.workspace)
        resources.require_exit_approval(bound)
        # A scope with the exit and no approval at all.
        with pytest.raises(resources.ResourceIdentityError, match="exact approval"):
            resources.require_exit_approval(replace(bound, exact_approval=None))
        assert resources.sealed_exit_hosts(bound) == ("files.example.org",)


def test_the_exit_scope_needs_host_names_in_the_sealed_command(tmp_path, stores, monkeypatch):
    authority = _authority(tmp_path, "bash")
    pending, _exact = _approve(authority, "bash", "#!net\nprintf asked")
    plain = pending.process_operation
    assert plain.launch.scope.network == "none" and resources.sealed_exit_hosts(plain) == ()
    with_exit = replace(plain, launch=replace(plain.launch, scope=replace(plain.launch.scope, network="exit")))
    # Also with a claimed approval, an exit scope is refused when its command names no valid host.
    monkeypatch.setattr(resources, "_claimed_for", lambda bound: True)
    assert resources.sealed_exit_hosts(with_exit) == ()
    with pytest.raises(resources.ResourceIdentityError, match="exact approval"):
        resources.require_exit_approval(with_exit)


async def test_a_network_command_does_not_run_in_the_background(stores, monkeypatch):
    def launched(*_args, **_kwargs):
        raise AssertionError("no background launch for a network command")

    monkeypatch.setattr(bg_jobs, "launch", launched)
    command = "#!bg\n" + NET + "\nprintf asked"
    for both in (command, NET + "\n#!bg\nprintf asked", "#!bg\n#!net\nprintf asked"):
        assert network_ask_refusal("bash", both)[1]["error"] == BACKGROUND_NETWORK_REASON
    assert network_ask_refusal("bash", ASK) is None and network_ask_refusal("bash", "#!bg\nprintf plain") is None
    authority = _authority(stores, "bash")
    _pending, exact = _approve(authority, "bash", command)
    _, result = await _dispatch(authority, "bash", command, exact)
    assert (result["blocked"], result["error"], result["policy"]) == (True, BACKGROUND_NETWORK_REASON, "network_ask")


@pytest.mark.parametrize("tool, command", [
    ("bash", "curl -sS https://files.example.org/file"),
    ("python", "import requests\nrequests.get('https://files.example.org/file')"),
])
async def test_the_download_rule_of_a_command_tool_leaves_a_network_command_to_the_exit_check(stores, tool, command):
    from src.agent_tools.subprocess_tools import BashTool, PythonTool
    run = {"bash": BashTool, "python": PythonTool}[tool]().execute
    plain = await run(command, {})
    assert "ad-hoc HTTP" in plain["error"]
    # With no bound and approved launch, the exit check refuses the command.
    asked = await run(NET + "\n" + command, {})
    assert asked["exit_code"] == 1 and "ad-hoc HTTP" not in asked["error"]
    assert "no bound launch" in asked["error"]


def test_a_background_launch_takes_no_scope_with_the_exit(tmp_path, stores, monkeypatch):
    monkeypatch.setattr(containment, "_store_path", lambda: tmp_path / "private" / "receipts.json")
    authority = _authority(stores, "bash")
    command = "#!bg\n" + NET + "\nprintf asked"
    pending, exact = _approve(authority, "bash", command)
    assert exact.claim(owner="alice", session_id="thread", tool_name="bash", content=command,
                       workspace=authority.workspace)
    bound = replace(pending.process_operation, exact_approval=exact)
    with bind_request_authority(authority), resources.bind_process_operation(bound):
        with pytest.raises(ValueError, match="A background launch has no network"):
            bg_jobs.launch(NET + "\nprintf asked", session_id="thread", cwd=str(stores), env={})


def test_the_agent_is_told_the_rules_of_a_network_command():
    from src.agent_loop import TOOL_SECTIONS
    text = TOOL_SECTIONS["bash"]
    assert "never use `#!bg` together with `#!net`" in text and "#!bg\n#!net" not in text
    assert "`#!net pypi.org files.pythonhosted.org`" in text and "1 to 4 exact host names" in text