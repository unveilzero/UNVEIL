"""What a person may do does not grow when the account file cannot be read."""
import json
import types

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from core.auth import AuthManager
from tests.helpers.app_process import run_app

# Runs the real app with an admin and a normal user who is logged in. Then it
# changes the account file under the running app and asks again.
_PROBE = r'''
import asyncio, json
from datetime import datetime, timedelta
from pathlib import Path
from fastapi.testclient import TestClient
import app as app_module
import core.auth
from core.database import CalendarCal, CalendarEvent, Note, SessionLocal
from src.builtin_actions import action_daily_brief
from src.constants import AUTH_FILE
from src.task_action_policy import owner_has_admin_task_privileges

app_module.auth_manager.create_user("boss", "a-long-password", is_admin=True)
app_module.auth_manager.create_user("bob", "a-long-password")
noon = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
with SessionLocal() as db:
    db.add(Note(id="shared", title="shared-note", content="x", sort_order=99, note_type="checklist",
                items=json.dumps([{"text": "shared-todo", "done": False}])))
    db.add(CalendarCal(id="cal", name="shared"))
    db.flush()
    db.add(CalendarEvent(uid="event", calendar_id="cal", summary="shared-event", dtstart=noon,
                         dtend=noon + timedelta(hours=1), is_utc=False, all_day=False))
    db.commit()
bob = TestClient(app_module.app, client=("203.0.113.7", 50000))
assert bob.post("/api/auth/login", json={"username": "bob", "password": "a-long-password"}).status_code == 200

accounts = Path(AUTH_FILE)
good = accounts.read_bytes()

def no_access(path, *args, **kwargs):
    if str(path) == str(accounts):
        raise PermissionError(13, "Permission denied", str(path))
    return open(path, *args, **kwargs)

def damaged(): accounts.write_bytes(good[:len(good) // 2])
def unreadable(): core.auth.open = no_access
def folder(): accounts.unlink(); accounts.mkdir()
def missing(): accounts.rmdir()

def ask():
    brief, _ok = asyncio.run(action_daily_brief("bob"))
    done = {
        "task": bob.post("/api/tasks", json={
            "task_type": "action", "action": "run_local", "prompt": "id", "schedule": "daily"}).status_code,
        "listed": [row["name"] for row in bob.get("/api/tasks/meta/actions").json()["actions"]],
        "policy": {str(name): owner_has_admin_task_privileges(name) for name in ("boss", "bob", None)},
        "reorder": bob.post("/api/notes/reorder", json={"ids": ["shared"]}).status_code,
        "brief": brief,
    }
    with SessionLocal() as db:
        done["order"] = db.get(Note, "shared").sort_order
    return done

result = {"good": ask()}
for change in (damaged, unreadable, folder, missing):
    change()
    result[change.__name__] = ask()
    if change is unreadable:
        del core.auth.open
print("RESULT=" + json.dumps(result))
'''


@pytest.fixture(scope="module")
def answers(tmp_path_factory):
    done = run_app(_PROBE, tmp_path_factory.mktemp("account-file"))
    assert done.returncode == 0, done.stderr[-4000:]
    line = next(row for row in done.stdout.splitlines() if row.startswith("RESULT="))
    return json.loads(line.removeprefix("RESULT="))


STATES = ["good", "damaged", "unreadable", "folder", "missing"]


@pytest.mark.parametrize("state", STATES)
def test_a_normal_user_gets_no_admin_task_action(answers, state):
    assert answers[state]["task"] == 403
    assert "daily_brief" in answers[state]["listed"]
    assert not {"run_local", "run_script", "ssh_command", "cookbook_serve"} & set(answers[state]["listed"])
    assert answers[state]["policy"] == {"boss": state == "good", "bob": False, "None": False}


@pytest.mark.parametrize("state", STATES)
def test_a_normal_user_cannot_order_a_note_without_an_owner(answers, state):
    assert (answers[state]["reorder"], answers[state]["order"]) == (200, 99)


@pytest.mark.parametrize("state", STATES)
def test_the_daily_brief_holds_only_rows_of_its_owner(answers, state):
    assert answers[state]["brief"]
    assert "shared-" not in answers[state]["brief"]


def _request(accounts):
    return types.SimpleNamespace(
        state=types.SimpleNamespace(current_user=None), client=types.SimpleNamespace(host="127.0.0.1"),
        app=types.SimpleNamespace(state=types.SimpleNamespace(auth_manager=accounts)), headers={})


@pytest.fixture
def login_on(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("LOCALHOST_BYPASS", "false")


@pytest.fixture(params=["empty", "none"])
def accounts(request, tmp_path):
    return AuthManager(str(tmp_path / "auth.json")) if request.param == "empty" else None


@pytest.mark.parametrize(("module", "name"), [
    ("src.auth_helpers", "require_user"),
    ("routes.email.email_helpers", "require_user"),
    ("routes.email.email_helpers", "require_owner"),
    ("routes.editor_agent_routes", "_user"),
])
def test_a_local_request_without_a_login_is_refused_without_accounts(login_on, accounts, module, name):
    check = getattr(__import__(module, fromlist=[name]), name)
    with pytest.raises(HTTPException) as refused:
        check(_request(accounts), None) if name == "require_owner" else check(_request(accounts))
    assert refused.value.status_code == 401


def _client(router, accounts, user):
    app = FastAPI()
    app.state.auth_manager = accounts

    @app.middleware("http")
    async def identify(request: Request, call_next):
        request.state.current_user = user
        return await call_next(request)

    app.include_router(router)
    return TestClient(app, client=("127.0.0.1", 50000))


def test_the_model_list_needs_a_login_without_accounts(login_on, accounts):
    from routes.model_routes import setup_model_routes

    client = _client(setup_model_routes(None), accounts, None)
    assert client.get("/api/models").status_code == 401


def test_a_test_reminder_needs_an_admin_without_accounts(login_on, accounts):
    from routes.note.note_routes import setup_note_routes

    client = _client(setup_note_routes(), accounts, "bob")
    assert client.post("/api/notes/fire-reminder", json={"note_id": "test-1"}).status_code == 403


def test_research_for_an_owner_needs_readable_privileges(login_on):
    from routes.research.research_routes import setup_research_routes

    class Accounts:
        is_configured = True

        def get_privileges(self, username):
            if username == "bob":
                raise TypeError("not a mapping")
            return {}

    client = _client(setup_research_routes(None), Accounts(), "internal-tool")
    answer = client.post("/api/research/start", json={"query": "x"}, headers={"X-Odysseus-Owner": "bob"})
    assert answer.status_code == 403
