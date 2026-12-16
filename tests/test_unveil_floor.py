"""Floor view: the read-only list of one person's agent runs, scheduled tasks and waiting approvals."""

import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src import agent_runs, tool_approvals
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import capabilities_for_action

_REPO = Path(__file__).resolve().parent.parent
_SCRIPTS = _REPO / "static" / "js"
SEALED_INPUT = "echo SEALED-INPUT-WORDS"
PAGE = "https://forum.example/thread"


def _sse(event):
    return f"data: {json.dumps(event)}\n\n"


def _stop(owner, session_id, age=5.0, decision="BLOCK"):
    return {"at": time.time() - age, "tool": "web_fetch", "decision": decision, "owner": owner, "session": session_id[:12]}


def _wait(store, owner, session_id):
    return store.create(owner=owner, session_id=session_id, origin_run_id="run", tool_name="bash",
                        content=SEALED_INPUT, workspace="", external_untrusted_context_seen=True,
                        capabilities=capabilities_for_action("bash", SEALED_INPUT))


@pytest.fixture
def floor(monkeypatch, tmp_path):
    """The real Floor route with its own database and approval store, and a stand-in for login."""
    import core.database as database
    import core.session_manager as manager_module
    import routes.floor_routes as floor_routes

    engine = create_engine(f"sqlite:///{(tmp_path / 'floor.db').as_posix()}", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    for module in (database, manager_module, floor_routes):
        monkeypatch.setattr(module, "SessionLocal", factory)
    store = ToolApprovalStore()
    monkeypatch.setattr(floor_routes, "tool_approval_store", store)
    guard_rows = [_stop("alice", "chat-alice"), _stop("alice", "chat-alice", age=601.0),
                  _stop("alice", "chat-alice", decision="ALLOW"), _stop("bob", "chat-alice")]
    monkeypatch.setattr(floor_routes, "get_guard", lambda: SimpleNamespace(status=lambda: {"recent": guard_rows}))
    manager = manager_module.SessionManager()
    api = FastAPI()
    api.state.auth_manager = SimpleNamespace(is_configured=True, is_admin=lambda user: False,
                                             users={"alice": {}, "bob": {}}, get_privileges=lambda user: {})

    @api.middleware("http")
    async def login(request: Request, call_next):
        request.state.current_user = request.headers.get("x-test-user") or None
        request.state.api_token = False
        return await call_next(request)

    api.include_router(floor_routes.setup_floor_routes(manager))
    approvals = {}
    db = factory()
    for owner in ("alice", "bob"):
        manager.create_session(session_id=f"chat-{owner}", name=f"Chat of {owner}",
                               endpoint_url="http://127.0.0.1:9/v1/chat/completions", model="stub", owner=owner)
        db.add(database.ScheduledTask(id=f"task-{owner}", owner=owner, name=f"Task of {owner}", status="active"))
        db.add(database.ScheduledTask(id=f"old-{owner}", owner=owner, name=f"Old task of {owner}", status="completed"))
        approvals[owner] = _wait(store, owner, f"chat-{owner}")
    db.commit()
    db.close()
    buffers = {
        "chat-alice": [_sse({"type": "tool_start", "tool": "bash", "command": "ls"}),
                       _sse({"type": "tool_output", "tool": "bash", "command": "ls", "exit_code": 0}),
                       _sse({"type": "tool_start", "tool": "web_fetch", "command": PAGE}), _sse({"delta": "text"})],
        "chat-bob": [_sse({"delta": "text"}), "data: [DONE]\n\n"],
    }
    monkeypatch.setattr(agent_runs, "_RUNS", {session_id: SimpleNamespace(status="running", buffer=buffer)
                                              for session_id, buffer in buffers.items()})
    yield SimpleNamespace(client=TestClient(api), store=store, approvals=approvals, buffers=buffers)
    engine.dispose()


@pytest.mark.parametrize("person, other", [("alice", "bob"), ("bob", "alice")])
def test_status_lists_only_the_rows_of_the_person_who_asks(floor, person, other):
    response = floor.client.get("/api/floor/status", headers={"x-test-user": person})
    assert response.status_code == 200
    report = response.json()
    assert [(run["session_id"], run["name"], run["model"], run["status"]) for run in report["runs"]] == [
        (f"chat-{person}", f"Chat of {person}", "stub", "running")]
    assert [task["id"] for task in report["tasks"]] == [f"task-{person}"]
    assert [(item["session_id"], item["session_name"], item["tool"]) for item in report["approvals"]] == [
        (f"chat-{person}", f"Chat of {person}", "bash")]
    assert other not in response.text


def test_status_gives_the_newest_tool_of_a_run_and_the_recent_guard_stops_of_its_owner(floor):
    alice = floor.client.get("/api/floor/status", headers={"x-test-user": "alice"}).json()["runs"][0]
    assert alice["now"] == {"tool": "web_fetch", "command": PAGE, "working": True, "outside": True, "source": "forum.example"}
    assert alice["stops"] == 1
    bob = floor.client.get("/api/floor/status", headers={"x-test-user": "bob"}).json()["runs"][0]
    assert bob["now"] is None
    assert bob["stops"] == 0
    assert bob["history"] == {"calls": 0, "newest": [], "sources_total": 0, "sources": []}


def test_status_gives_a_finished_tool_in_the_workspace_and_cuts_a_long_command(floor):
    floor.buffers["chat-alice"].append(_sse({"type": "tool_output", "tool": "bash", "command": "x" * 900, "exit_code": 0}))
    now = floor.client.get("/api/floor/status", headers={"x-test-user": "alice"}).json()["runs"][0]["now"]
    assert (now["tool"], now["working"], now["outside"], now["source"], len(now["command"])) == ("bash", False, False, "", 300)


def test_status_gives_the_history_of_a_run_with_the_reads_of_each_source(floor):
    for command in (PAGE, "https://docs.example/a", "https://FORUM.example:8443/b?c=1", "words with no address"):
        floor.buffers["chat-alice"].append(_sse({"type": "tool_start", "tool": "web_fetch", "command": command}))
        floor.buffers["chat-alice"].append(_sse({"type": "tool_output", "tool": "web_fetch", "command": command, "exit_code": 0}))
    floor.buffers["chat-alice"].append(_sse({"delta": 'reply text with the words "tool_start" in it'}))
    history = floor.client.get("/api/floor/status", headers={"x-test-user": "alice"}).json()["runs"][0]["history"]
    assert history["calls"] == 6
    assert history["newest"] == [{"tool": "bash", "command": "ls"}] + [
        {"tool": "web_fetch", "command": command}
        for command in (PAGE, PAGE, "https://docs.example/a", "https://FORUM.example:8443/b?c=1", "words with no address")]
    assert history["sources_total"] == 3
    assert history["sources"] == [{"name": "forum.example", "reads": 3}, {"name": "docs.example", "reads": 1},
                                  {"name": "web_fetch", "reads": 1}]


def test_history_lists_the_newest_calls_and_the_most_read_sources_only(floor):
    for number in range(30):
        floor.buffers["chat-alice"].append(_sse({"type": "tool_start", "tool": "web_fetch", "command": f"https://site-{number:02}.example/"}))
    history = floor.client.get("/api/floor/status", headers={"x-test-user": "alice"}).json()["runs"][0]["history"]
    assert (history["calls"], history["sources_total"], len(history["sources"]), len(history["newest"])) == (32, 31, 20, 8)
    assert history["newest"][-1] == {"tool": "web_fetch", "command": "https://site-29.example/"}
    assert history["sources"][0] == {"name": "forum.example", "reads": 1}


def test_a_run_that_ended_keeps_its_history_and_has_no_tool_in_use(floor, monkeypatch):
    monkeypatch.setattr(agent_runs._RUNS["chat-alice"], "status", "done")
    alice = floor.client.get("/api/floor/status", headers={"x-test-user": "alice"}).json()["runs"][0]
    assert (alice["status"], alice["now"], alice["history"]["calls"]) == ("done", None, 2)
    assert alice["history"]["sources"] == [{"name": "forum.example", "reads": 1}]


def test_the_name_of_a_source_is_the_host_alone():
    from routes.floor_routes import _source_name

    assert _source_name("web_fetch", "GET https://reader:word@Host.Example:8443/path?x=1 now") == "host.example"
    assert _source_name("web_search", "words with no address") == "web_search"
    assert _source_name("web_fetch", "https://[not-an-address/") == "web_fetch"


def test_status_holds_no_approval_id_and_no_sealed_input(floor):
    response = floor.client.get("/api/floor/status", headers={"x-test-user": "alice"})
    assert floor.approvals["alice"].approval_id not in response.text
    assert "SEALED-INPUT-WORDS" not in response.text


def test_status_leaves_each_approval_waiting(floor):
    floor.client.get("/api/floor/status", headers={"x-test-user": "alice"})
    for pending in floor.approvals.values():
        assert floor.store.peek(pending.approval_id) is pending


def test_status_is_refused_without_a_login(floor):
    assert floor.client.get("/api/floor/status").status_code == 401


def test_pending_for_owner_gives_the_oldest_first_and_leaves_out_expired_ones(monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(tool_approvals.time, "time", lambda: clock.now)
    store = ToolApprovalStore(ttl_seconds=60)
    first = _wait(store, "Alice", "chat-1")
    clock.now = 1030.0
    second = _wait(store, "alice", "chat-2")
    _wait(store, "bob", "chat-3")
    assert store.pending_for_owner("alice") == [first, second]
    clock.now = 1075.0
    assert store.pending_for_owner("alice") == [second]


def _script(call):
    js = (f"import {{ consoleLine, historyLines, pathLevel, timeLeft }} from '{(_SCRIPTS / 'unveilFloorConsole.js').as_posix()}';"
          f"import {{ streetPath, villageLayout }} from '{(_SCRIPTS / 'unveilFloorVillage.js').as_posix()}';"
          f"console.log(JSON.stringify({call}));")
    proc = subprocess.run(["node", "--input-type=module"], input=js, capture_output=True, text=True,
                          cwd=str(_REPO), timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_console_lines_and_wait_words():
    assert _script("consoleLine({type: 'tool_start', tool: 'bash', command: 'ls'})") == {"kind": "tool", "text": "bash: ls"}
    assert _script("consoleLine({type: 'tool_output', tool: 'bash', command: 'ls', exit_code: 0})") == {"kind": "done", "text": "bash: ls"}
    assert _script("consoleLine({type: 'tool_output', tool: 'bash', command: 'ls', exit_code: 2})") == {"kind": "failed", "text": "bash: ls"}
    assert _script("consoleLine({type: 'agent_step', round: 3})") == {"kind": "round", "text": "Round 3"}
    assert _script("consoleLine({delta: 'reply text'})") is None
    assert len(_script("consoleLine({type: 'tool_start', tool: 'bash', command: 'x'.repeat(900)})")["text"]) < 320
    assert _script("[timeLeft(0), timeLeft(42.2), timeLeft(61), timeLeft(600)]") == [
        "expired", "expires in 43 s", "expires in 2 min", "expires in 10 min"]


def _run(session_id, status="running", now=None, stops=0, reads=None, newest=()):
    sources = [{"name": name, "reads": count} for name, count in (reads or {}).items()]
    return {"session_id": session_id, "name": session_id, "model": "stub", "status": status, "now": now, "stops": stops,
            "history": {"calls": len(newest), "newest": list(newest), "sources_total": len(sources), "sources": sources}}


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_history_lines_and_the_level_of_a_path():
    assert _script("[1, 4, 5, 14, 15, 39, 40, 900].map(pathLevel)") == [
        "trail", "trail", "path", "path", "road", "road", "main road", "main road"]
    run = _run("a", reads={"forum.example": 17, "docs.example": 2}, newest=[{"tool": "bash", "command": "ls"}, {"tool": "todo", "command": ""}])
    run["history"]["sources_total"] = 5
    assert _script(f"historyLines({json.dumps(run)})") == [
        {"kind": "round", "text": "Tool calls in this run: 2 · Outside sources: 5"},
        {"kind": "source", "text": "forum.example · road · reads: 17"},
        {"kind": "source", "text": "docs.example · trail · reads: 2"},
        {"kind": "round", "text": "Sources not in this list: 3"},
        {"kind": "round", "text": "Newest tool calls:"},
        {"kind": "tool", "text": "bash: ls"},
        {"kind": "tool", "text": "todo"},
        {"kind": "round", "text": "The counts are for this run, while UNVEIL holds the run in memory."}]
    assert _script(f"historyLines({json.dumps(_run('b'))})") == [
        {"kind": "round", "text": "Tool calls in this run: 0 · Outside sources: 0"},
        {"kind": "round", "text": "The counts are for this run, while UNVEIL holds the run in memory."}]


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_village_places_each_agent_by_its_work():
    fetch = {"tool": "web_fetch", "command": f"GET {PAGE}", "working": True, "outside": True, "source": "forum.example"}
    report = {"runs": [_run("a", now=fetch), _run("b", now=dict(fetch, working=False)), _run("c", stops=2),
                       _run("d", status="done"), _run("e", now={"tool": "bash", "command": "ls", "working": True, "outside": False, "source": ""})],
              "approvals": [{"session_id": "b"}], "tasks": []}
    layout = _script(f"villageLayout({json.dumps(report)}, null)")
    assert [(agent["id"], agent["x"], agent["y"], agent["state"], agent["carry"]) for agent in layout["agents"]] == [
        ("a", 14, 19, "working", ""), ("b", 39, 127, "waiting", "page"), ("c", 50, 27, "stopped", "stopped"),
        ("d", 82, 80, "idle", ""), ("e", 18, 110, "working", "")]
    assert [(room["name"], room["side"], room["left"], room["top"], room["busy"]) for room in layout["rooms"]] == [
        ("a", "left", 1, 32, False), ("b", "right", 69, 32, False), ("c", "left", 1, 62, False),
        ("d", "right", 69, 62, False), ("e", "left", 1, 92, True), ("", "right", 69, 92, False)]
    assert layout["sources"] == [{"name": "forum.example", "x": 14}]
    assert [agent["tip"] and agent["tip"]["text"] for agent in layout["agents"]] == [
        "Reading an outside source", "Finished a tool", "Stopped at the gate", None, "Using a tool"]
    assert (layout["tipped"], layout["working"], layout["stops"], layout["notShown"]) == ("a", 4, 2, 0)
    assert [_script(f"villageLayout({json.dumps(report)}, '{chosen}').tipped") for chosen in ("e", "d")] == ["e", "a"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_village_has_six_rooms_and_a_walk_keeps_to_the_street():
    report = {"runs": [_run(f"run-{number}") for number in range(11)], "approvals": [], "tasks": []}
    layout = _script(f"villageLayout({json.dumps(report)}, null)")
    assert (len(layout["agents"]), len(layout["rooms"]), layout["notShown"], layout["tipped"]) == (6, 6, 5, None)
    empty = _script("villageLayout({runs: [], approvals: [], tasks: []}, null)")
    assert (empty["agents"], [room["name"] for room in empty["rooms"]]) == ([], [""] * 6)
    desk, source, gate = {"x": 18, "y": 50}, {"x": 14, "y": 19}, {"x": 50, "y": 27}

    def walk(start, end):
        return _script(f"streetPath({json.dumps(start)}, {json.dumps(end)})")

    assert walk(desk, source) == [{"x": 50, "y": 50}, {"x": 50, "y": 19}, source]
    assert walk(gate, desk) == [{"x": 50, "y": 50}, desk]
    assert walk(source, {"x": 38, "y": 19}) == [{"x": 38, "y": 19}]
    assert walk(desk, desk) == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_village_draws_a_path_from_a_house_to_each_source_that_its_run_read():
    fetch = {"tool": "web_fetch", "command": "https://news.example/", "working": True, "outside": True, "source": "news.example"}
    report = {"runs": [_run("a", reads={"forum.example": 17, "docs.example": 2, "wiki.example": 2}),
                       _run("b", now=fetch, reads={"news.example": 1, "forum.example": 40, "blog.example": 1}),
                       _run("c", status="done", reads={"docs.example": 5})],
              "approvals": [], "tasks": []}
    layout = _script(f"villageLayout({json.dumps(report)}, null)")
    # The source that an agent reads now has the first place. The other places go to the most read sources.
    assert layout["sources"] == [{"name": "news.example", "x": 14}, {"name": "forum.example", "x": 38},
                                 {"name": "docs.example", "x": 62}, {"name": "wiki.example", "x": 86}]
    assert [(path["house"], path["slot"], path["source"], path["reads"], path["level"]) for path in layout["paths"]] == [
        ("b", 1, "news.example", 1, "trail"), ("a", 0, "docs.example", 2, "trail"), ("a", 0, "wiki.example", 2, "trail"),
        ("c", 2, "docs.example", 5, "path"), ("a", 0, "forum.example", 17, "road"), ("b", 1, "forum.example", 40, "main road")]
    assert layout["paths"][4]["points"] == [{"x": 18, "y": 50}, {"x": 50, "y": 50}, {"x": 50, "y": 19}, {"x": 38, "y": 19}, {"x": 38, "y": 11}]
    assert layout["paths"][5]["points"][0] == {"x": 82, "y": 50}
    assert [room.get("id") for room in layout["rooms"]] == ["a", "b", "c", None, None, None]
