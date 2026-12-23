"""The app answers three requests without a login. Every other one is empty."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

OPEN_REQUESTS = {
    ("GET", "/login"),
    ("POST", "/api/auth/login"),
    ("GET", "/api/auth/status"),
}

# Runs the real app once in its own process and data folder, and prints what
# each registered route and each static file answers.
_PROBE = r'''
import json, re
from pathlib import Path
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
import app as app_module

ROUTES = sorted({
    (method, re.sub(r"\{[^}]+\}", "x", route.path))
    for route in iter_route_contexts(app_module.app.routes)
    for method in (getattr(route, "methods", None) or {"GET"})
})
STATIC = sorted(
    "/static/" + path.relative_to("static").as_posix()
    for path in Path("static").rglob("*") if path.is_file()
)

def client(host="203.0.113.7"):
    return TestClient(app_module.app, follow_redirects=False, client=(host, 50000))

def ask(c, method, path, **kwargs):
    r = c.request(method, path, **kwargs)
    return {"method": method, "path": path, "status": r.status_code,
            "body": r.text, "location": r.headers.get("location")}

def sweep(c):
    wanted = ROUTES + [("GET", path) for path in STATIC]
    return [ask(c, method, path) for method, path in wanted]

result = {"open": sorted(app_module.OPEN_REQUESTS), "routes": ROUTES}
result["no_account"] = sweep(client())
app_module.auth_manager.create_user("owner", "a-long-password", is_admin=True)
outside = client()
result["no_login"] = sweep(outside)
result["same_machine"] = [
    ask(client("127.0.0.1"), "GET", path) for path in ("/api/sessions", "/static/app.js", "/")
]
result["bearer"] = ask(
    outside, "GET", "/api/sessions", headers={"Authorization": "Bearer ody_" + "a" * 43})
result["preflight"] = ask(
    outside, "OPTIONS", "/api/chat",
    headers={"Origin": "http://localhost", "Access-Control-Request-Method": "POST"})
result["options_without_origin"] = [
    ask(outside, "OPTIONS", path, headers={"Access-Control-Request-Method": "GET"})
    for path in ("/api/sessions", "/api/no-such-route", "/static/app.js", "/static/no-such-file")
]
result["wrong_password"] = ask(
    outside, "POST", "/api/auth/login", json={"username": "owner", "password": "wrong-password"})
result["login"] = ask(
    outside, "POST", "/api/auth/login", json={"username": "owner", "password": "a-long-password"})
result["after_login"] = {
    path: ask(outside, "GET", path)
    for path in ("/api/auth/status", "/static/manifest.json", "/static/icons/icon-192.png", "/api/version")
}
result["static_cache"] = outside.get("/static/icons/icon-192.png").headers["cache-control"]
print("RESULT=" + json.dumps(result))
'''


def _run_app(code, data):
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "ODYSSEUS_DATA_DIR": str(data),
        "DATABASE_URL": f"sqlite:///{data / 'app.db'}",
        "AUTH_ENABLED": "true",
        "LOCALHOST_BYPASS": "false",
        "CHROMADB_PORT": "59999",
    }
    return subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=180,
    )


@pytest.fixture(scope="module")
def answers(tmp_path_factory):
    done = _run_app(_PROBE, tmp_path_factory.mktemp("open-requests"))
    assert done.returncode == 0, done.stderr[-4000:]
    line = next(row for row in done.stdout.splitlines() if row.startswith("RESULT="))
    return json.loads(line.removeprefix("RESULT="))


def test_the_open_list_is_exactly_three_requests(answers):
    assert {tuple(item) for item in answers["open"]} == OPEN_REQUESTS


@pytest.mark.parametrize("state", ["no_account", "no_login"])
def test_every_other_request_is_empty_without_a_login(answers, state):
    rows = answers[state]
    assert len(rows) > 500
    closed = [row for row in rows if (row["method"], row["path"]) not in OPEN_REQUESTS]
    assert len(rows) - len(closed) == len(OPEN_REQUESTS)
    wrong = [
        row for row in closed
        if row["body"] or (row["status"], row["location"]) not in {(401, None), (302, "/login")}
    ]
    assert wrong == []


def test_only_a_page_request_goes_to_the_login_page(answers):
    for row in answers["no_login"]:
        if row["status"] == 302:
            assert row["method"] == "GET"
            assert not re.match(r"/(api|static)(/|$)", row["path"])


def test_the_status_answer_has_one_field_without_a_login(answers):
    for state in ("no_account", "no_login"):
        row = next(row for row in answers[state] if row["path"] == "/api/auth/status")
        assert (row["status"], json.loads(row["body"])) == (200, {"authenticated": False})


def test_a_request_from_the_same_machine_needs_a_login(answers):
    assert [(row["status"], row["body"]) for row in answers["same_machine"]] == [
        (401, ""), (401, ""), (302, ""),
    ]


def test_a_bearer_header_is_not_a_login(answers):
    assert (answers["bearer"]["status"], answers["bearer"]["body"]) == (401, "")


def test_a_preflight_answer_has_no_body(answers):
    assert (answers["preflight"]["status"], answers["preflight"]["body"]) == (200, "")


def test_options_without_an_origin_is_the_same_for_every_path(answers):
    rows = answers["options_without_origin"]
    assert [(row["status"], row["body"]) for row in rows] == [(401, "")] * 4


def test_the_login_answer_tells_the_person_what_went_wrong(answers):
    assert answers["wrong_password"]["status"] == 401
    assert json.loads(answers["wrong_password"]["body"])["detail"]


def test_the_app_and_its_files_are_served_after_a_login(answers):
    assert answers["login"]["status"] == 200
    assert {row["status"] for row in answers["after_login"].values()} == {200}
    status = json.loads(answers["after_login"]["/api/auth/status"]["body"])
    assert set(status) == {"authenticated", "username", "is_admin", "privileges"}
    assert (status["authenticated"], status["username"], status["is_admin"]) == (True, "owner", True)


def test_static_files_stay_out_of_shared_caches(answers):
    assert answers["static_cache"] == "private, no-cache"


def test_the_removed_requests_have_no_route(answers):
    paths = {path for _method, path in answers["routes"]}
    assert not paths & {
        "/api/auth/setup", "/api/auth/signup", "/api/auth/signup-toggle", "/api/auth/open-signup",
        "/api/v1/chat", "/api/tasks/x/webhook/x", "/api/tasks/x/webhook-regenerate",
    }
    assert not [path for path in paths
                if re.match(r"/api/(tokens|companion|codex|claude)(/|$)", path)]


def test_the_login_page_names_no_other_file(answers):
    page = next(row["body"] for row in answers["no_login"] if row["path"] == "/login")
    assert "<form" in page
    assert not re.search(r"/?static/|import\s*\(|rel=\"manifest\"|@font-face|\ssrc=", page)
    assert set(re.findall(r"/api/auth/\w+", page)) <= {
        "/api/auth/login", "/api/auth/status", "/api/auth/features", "/api/auth/settings",
    }


@pytest.mark.parametrize(("account_file", "reason"), [
    (None, "There is no admin account. Run python setup.py"),
    ("{", "cannot be used"),
])
def test_the_app_does_not_start_without_an_admin_account(tmp_path, account_file, reason):
    if account_file is not None:
        (tmp_path / "auth.json").write_text(account_file, encoding="utf-8")

    done = _run_app(
        "from fastapi.testclient import TestClient\n"
        "from app import app\n"
        "with TestClient(app):\n"
        "    print('STARTED')\n",
        tmp_path,
    )

    assert done.returncode != 0
    assert "STARTED" not in done.stdout
    assert reason in done.stderr
