"""Floor view: the read-only list of one person's agent runs, scheduled tasks and waiting approvals."""

import json
import shutil
import subprocess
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
_HELPER = _REPO / "static" / "js" / "unveilFloorConsole.js"
SEALED_INPUT = "echo SEALED-INPUT-WORDS"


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
    monkeypatch.setattr(agent_runs, "_RUNS", {f"chat-{owner}": SimpleNamespace(status="running") for owner in ("alice", "bob")})
    yield SimpleNamespace(client=TestClient(api), store=store, approvals=approvals)
    engine.dispose()


@pytest.mark.parametrize("person, other", [("alice", "bob"), ("bob", "alice")])
def test_status_lists_only_the_rows_of_the_person_who_asks(floor, person, other):
    response = floor.client.get("/api/floor/status", headers={"x-test-user": person})
    assert response.status_code == 200
    report = response.json()
    assert report["runs"] == [{"session_id": f"chat-{person}", "name": f"Chat of {person}", "model": "stub", "status": "running"}]
    assert [task["id"] for task in report["tasks"]] == [f"task-{person}"]
    assert [(item["session_id"], item["session_name"], item["tool"]) for item in report["approvals"]] == [
        (f"chat-{person}", f"Chat of {person}", "bash")]
    assert other not in response.text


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


def _console(call):
    js = f"import {{ consoleLine, timeLeft }} from '{_HELPER.as_posix()}'; console.log(JSON.stringify({call}));"
    proc = subprocess.run(["node", "--input-type=module"], input=js, capture_output=True, text=True,
                          cwd=str(_REPO), timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_console_lines_and_wait_words():
    assert _console("consoleLine({type: 'tool_start', tool: 'bash', command: 'ls'})") == {"kind": "tool", "text": "bash: ls"}
    assert _console("consoleLine({type: 'tool_output', tool: 'bash', command: 'ls', exit_code: 0})") == {"kind": "done", "text": "bash: ls"}
    assert _console("consoleLine({type: 'tool_output', tool: 'bash', command: 'ls', exit_code: 2})") == {"kind": "failed", "text": "bash: ls"}
    assert _console("consoleLine({type: 'agent_step', round: 3})") == {"kind": "round", "text": "Round 3"}
    assert _console("consoleLine({delta: 'reply text'})") is None
    assert len(_console("consoleLine({type: 'tool_start', tool: 'bash', command: 'x'.repeat(900)})")["text"]) < 320
    assert _console("[timeLeft(0), timeLeft(42.2), timeLeft(61), timeLeft(600)]") == [
        "expired", "expires in 43 s", "expires in 2 min", "expires in 10 min"]
