"""One rule for each new password, and the actions that stay with the admin."""

import json
import re
from pathlib import Path

import pytest

from core.auth import password_problem
from tests.test_open_requests import _run_app

SHORT = "The password must have at least 8 characters."
LONG = (
    "The password must have at most 72 bytes. "
    "Letters with accents and symbols can use more than one byte."
)
NOT_STORABLE = "The password has a character that cannot be stored."

# Runs the real app in its own process and data folder, with one admin and one
# person who is not an admin.
_PROBE = r'''
import asyncio, json
from pathlib import Path
from fastapi.testclient import TestClient
import app as app_module
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.constants import DATA_DIR
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_execution import execute_tool_block
from src.tool_types import ToolBlock

FIRST = {"boss": "the-first-password", "member": "a-member-password"}
app_module.auth_manager.create_user("boss", FIRST["boss"], is_admin=True)
app_module.auth_manager.create_user("member", FIRST["member"])
app_module.auth_manager.create_user("other", "another-password")

def login(name, password):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000), raise_server_exceptions=False)
    return c, c.post("/api/auth/login", json={"username": name, "password": password}).status_code

boss, _ = login("boss", FIRST["boss"])
member, _ = login("member", FIRST["member"])

PASSWORDS = {
    "short": '"1234567"', "73 bytes": '"' + "x" * 73 + '"', "accents": '"' + "\u00e9" * 37 + '"',
    "half of a pair": '"long-enough-\\' + 'ud800"',
}
ROUTES = {
    "create": (boss, "POST", "/api/auth/users", '{"username": "new", "password": %s}'),
    "reset": (boss, "PUT", "/api/auth/users/other/password", '{"new_password": %s}'),
    "change": (member, "POST", "/api/auth/change-password",
               '{"current_password": "a-member-password", "new_password": %s}'),
}
result = {"refused": {}, "cookbook": {}, "tools": {}}
for name, password in PASSWORDS.items():
    for route, (c, method, path, body) in ROUTES.items():
        r = c.request(method, path, headers={"content-type": "application/json"}, content=(body % password).encode())
        result["refused"][f"{route}, {name}"] = [r.status_code, r.text]
result["accounts"] = sorted(app_module.auth_manager.users)
result["old passwords"] = [login("member", FIRST["member"])[1], login("other", "another-password")[1]]

longest = "x" * 72
result["longest"] = [
    boss.post("/api/auth/users", json={"username": "new", "password": longest}).status_code,
    boss.put("/api/auth/users/other/password", json={"new_password": longest}).status_code,
    login("new", longest)[1], login("other", longest)[1],
]

COOKBOOK = [
    ("GET", "/api/cookbook/state", None),
    ("GET", "/api/cookbook/gpus", None),
    ("GET", "/api/cookbook/tasks/status", None),
    ("GET", "/api/cookbook/packages", None),
    ("GET", "/api/cookbook/ssh-key", None),
    ("GET", "/api/model/cached", None),
    ("GET", "/api/hwfit/system", None),
    ("POST", "/api/cookbook/state", {}),
    ("POST", "/api/cookbook/ssh-key", None),
    ("POST", "/api/cookbook/test-ssh", {"host": "server"}),
    ("POST", "/api/cookbook/setup", {"host": "server"}),
    ("POST", "/api/cookbook/kill-pid", {"pid": 1}),
    ("POST", "/api/cookbook/packages/install", {}),
    ("POST", "/api/model/download", {"repo_id": "org/model"}),
    ("POST", "/api/model/serve", {"repo_id": "org/model", "cmd": "vllm serve org/model"}),
]
member, _ = login("member", FIRST["member"])
for method, path, body in COOKBOOK:
    result["cookbook"][f"{method} {path}"] = member.request(method, path, json=body).status_code
result["cookbook, admin"] = boss.get("/api/cookbook/state").status_code

folder = Path(DATA_DIR + "-work")
folder.mkdir()
ACTIONS = {
    "bash": "printf x > made-by-bash",
    "python": "open('made-by-python', 'w').write('x')",
    "write_file": "made-by-write_file\nx",
}
async def run(owner, tool):
    authority = RequestAuthority(f"{owner}-{tool}", owner, f"chat-{owner}", str(folder), (OperationGrant(tool),))
    _, answer = await execute_tool_block(
        ToolBlock(tool, ACTIONS[tool]), owner=owner, session_id=f"chat-{owner}", workspace=str(folder),
        request_authority=authority, security_context=ToolRunSecurityContext(approval_gate_bypassed=True))
    return answer
for owner in ("member", "nobody"):
    for tool in ACTIONS:
        result["tools"][f"{owner}, {tool}"] = asyncio.run(run(owner, tool)).get("error")
result["files"] = sorted(path.name for path in folder.iterdir())
result["admin error"] = asyncio.run(run("boss", "write_file")).get("error")
result["admin files"] = sorted(path.name for path in folder.iterdir())
print("RESULT=" + json.dumps(result))
'''


@pytest.fixture(scope="module")
def accounts(tmp_path_factory):
    done = _run_app(_PROBE, tmp_path_factory.mktemp("account-rules"))
    assert done.returncode == 0, done.stderr[-4000:]
    line = next(row for row in done.stdout.splitlines() if row.startswith("RESULT="))
    return json.loads(line.removeprefix("RESULT="))


@pytest.mark.parametrize("password, problem", [
    ("1234567", SHORT), ("12345678", None), ("x" * 72, None), ("x" * 73, LONG),
    ("\u00e9" * 36, None), ("\u00e9" * 37, LONG), ("long-enough-\ud800", NOT_STORABLE),
])
def test_the_password_rule(password, problem):
    assert password_problem(password) == problem


@pytest.mark.parametrize("route", ["create", "reset", "change"])
@pytest.mark.parametrize("password, problem", [
    ("short", SHORT), ("73 bytes", LONG), ("accents", LONG), ("half of a pair", NOT_STORABLE),
])
def test_each_password_route_gives_the_reason_for_a_refusal(accounts, route, password, problem):
    status, text = accounts["refused"][f"{route}, {password}"]
    assert (status, json.loads(text)) == (400, {"detail": problem})


def test_a_refused_password_changes_no_account(accounts):
    assert accounts["accounts"] == ["boss", "member", "other"]
    assert accounts["old passwords"] == [200, 200]


def test_a_password_of_72_bytes_works(accounts):
    assert accounts["longest"] == [200, 200, 200, 200]


def test_cookbook_reads_and_actions_are_for_the_admin(accounts):
    assert len(accounts["cookbook"]) == 15
    assert {route: status for route, status in accounts["cookbook"].items() if status != 403} == {}
    assert accounts["cookbook, admin"] == 200


@pytest.mark.parametrize("owner", ["member", "nobody"])
@pytest.mark.parametrize("tool", ["bash", "python", "write_file"])
def test_shell_code_and_file_tools_are_for_the_admin(accounts, owner, tool):
    assert "restricted to admin users" in accounts["tools"][f"{owner}, {tool}"]
    assert accounts["files"] == []


def test_the_admin_can_write_a_file(accounts):
    assert accounts["admin error"] is None
    assert accounts["admin files"] == ["made-by-write_file"]


def test_the_admin_dialog_sends_a_long_password_to_the_server_complete():
    source = (Path(__file__).resolve().parents[1] / "static/js/admin.js").read_text(encoding="utf-8")
    [limit] = re.findall(r"title: 'Change password', inputType: 'password', maxLength: (\d+)", source)
    assert int(limit) == 1024
