"""The login request: one answer and one amount of work, a size limit, no effect on background tasks."""

import json

import pytest

from tests.test_open_requests import _run_app

# Runs the real app once in its own process and data folder.
_PROBE = r'''
import asyncio, json, time
import bcrypt
from fastapi.testclient import TestClient
import app as app_module
from src import interactive_gate

LONGEST = "a-long-password" + "x" * 57
app_module.auth_manager.create_user("owner", LONGEST, is_admin=True)
result = {"new_hash": bcrypt.hashpw(b"x", bcrypt.gensalt()).decode()[:7]}
visitors = iter(range(1, 250))

def client():
    # Each client has its own address, so the login limiter counts it alone.
    return TestClient(app_module.app, follow_redirects=False,
                      raise_server_exceptions=False, client=(f"203.0.113.{next(visitors)}", 50000))

work = []
checkpw = bcrypt.checkpw
def counted(password, hashed):
    work.append([len(password), hashed.decode()[:7]])
    return checkpw(password, hashed)
bcrypt.checkpw = counted

PASSWORDS = {
    "wrong": '"wrong-password"', "empty": '""', "72 bytes": '"' + "x" * 72 + '"',
    "73 bytes": '"' + "x" * 73 + '"', "3000 bytes": '"' + "x" * 3000 + '"',
    "right start": '"' + LONGEST + 'x"',
    "half of a pair": '"\\' + 'ud800"', "zero byte": '"a\\' + 'u0000b"',
}
result["answers"] = {}
for name, password in PASSWORDS.items():
    for user in ("owner", "nobody"):
        work.clear()
        r = client().post(
            "/api/auth/login", headers={"content-type": "application/json"},
            content='{"username": "%s", "password": %s}' % (user, password))
        kept = {k: v for k, v in r.headers.items() if k != "content-security-policy"}
        result["answers"].setdefault(name, {})[user] = [r.status_code, r.text, kept, list(work)]
bcrypt.checkpw = checkpw

def seconds(user):
    c = client()
    start = time.perf_counter()
    c.post("/api/auth/login", json={"username": user, "password": "wrong-password"})
    return time.perf_counter() - start
seconds("owner")
times = [(seconds("owner"), seconds("nobody")) for _ in range(5)]
result["seconds"] = [min(t[0] for t in times), min(t[1] for t in times)]

# How many bytes the app takes from the connection before it answers.
def send(headers, chunks):
    taken, sent = [], []
    async def receive():
        if len(taken) < len(chunks):
            taken.append(len(chunks[len(taken)]))
            return {"type": "http.request", "body": chunks[len(taken) - 1], "more_body": len(taken) < len(chunks)}
        await asyncio.sleep(3600)
    async def send_message(message):
        sent.append(message)
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/api/auth/login", "raw_path": b"/api/auth/login", "query_string": b"", "root_path": "",
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"), *headers],
        "client": (f"203.0.113.{next(visitors)}", 50000), "server": ("testserver", 80), "state": {},
    }
    asyncio.run(asyncio.wait_for(app_module.app(scope, receive, send_message), 30))
    return [sent[0]["status"], sum(taken)]

part = b" " * 65536
good = json.dumps({"username": "owner", "password": LONGEST, "remember": True}).encode()
result["declared"] = send([(b"content-length", b"31457280")], [part] * 480)
result["chunked"] = send([(b"transfer-encoding", b"chunked")], [part] * 480)
result["good"] = send([(b"content-length", str(len(good)).encode())], [good])

stops = []
async def stop(*, reason):
    stops.append(reason)
app_module.task_scheduler.stop_background_tasks_for_foreground = stop

def pauses(c, method, path, **kwargs):
    stops.clear()
    interactive_gate._LAST_ACTIVITY = 0.0
    status = c.request(method, path, **kwargs).status_code
    return [status, len(stops), interactive_gate._LAST_ACTIVITY > 0]

outside = client()
result["pauses"] = {
    "page": pauses(outside, "GET", "/login"),
    "status": pauses(outside, "GET", "/api/auth/status"),
    "wrong login": pauses(outside, "POST", "/api/auth/login", json={"username": "owner", "password": "no"}),
    "good login": pauses(outside, "POST", "/api/auth/login", json={"username": "owner", "password": LONGEST}),
    "old cookie": pauses(client(), "GET", "/api/auth/status", headers={"cookie": "odysseus_session=" + "0" * 64}),
    "closed": pauses(client(), "GET", "/api/sessions"),
    "preflight": pauses(client(), "OPTIONS", "/api/chat", headers={
        "Origin": "http://localhost", "Access-Control-Request-Method": "POST"}),
}
result["pauses_after_login"] = pauses(outside, "GET", "/api/sessions")
app_module.AUTH_ENABLED = False
result["pauses_with_login_off"] = pauses(client(), "GET", "/api/auth/status")
print("RESULT=" + json.dumps(result))
'''


@pytest.fixture(scope="module")
def login(tmp_path_factory):
    done = _run_app(_PROBE, tmp_path_factory.mktemp("login-request"))
    assert done.returncode == 0, done.stderr[-4000:]
    line = next(row for row in done.stdout.splitlines() if row.startswith("RESULT="))
    return json.loads(line.removeprefix("RESULT="))


@pytest.mark.parametrize("password", [
    "wrong", "empty", "72 bytes", "73 bytes", "3000 bytes", "right start", "half of a pair", "zero byte",
])
def test_a_refused_login_is_the_same_with_and_without_an_account(login, password):
    known, unknown = login["answers"][password]["owner"], login["answers"][password]["nobody"]

    assert known == unknown
    status, text, _headers, work = known
    assert (status, json.loads(text)) == (401, {"detail": "Invalid credentials"})
    [[size, cost]] = work
    assert size <= 72
    assert cost == login["new_hash"]


def test_a_refused_login_takes_the_same_time_with_and_without_an_account(login):
    known, unknown = login["seconds"]
    assert 0.5 < known / unknown < 2


def test_a_large_login_request_is_refused_before_the_body_is_read(login):
    assert login["declared"] == [413, 0]
    status, taken = login["chunked"]
    assert status == 413
    assert taken <= 65536
    assert login["good"][0] == 200


def test_a_request_without_a_login_does_not_pause_background_tasks(login):
    statuses = {name: row[0] for name, row in login["pauses"].items()}
    assert statuses == {
        "page": 200, "status": 200, "wrong login": 401, "good login": 200,
        "old cookie": 200, "closed": 401, "preflight": 200,
    }
    assert {name: row[1:] for name, row in login["pauses"].items()} == {name: [0, False] for name in statuses}


def test_a_request_with_a_login_pauses_background_tasks(login):
    assert login["pauses_after_login"] == [200, 1, True]


def test_a_request_pauses_background_tasks_when_the_app_has_no_login(login):
    assert login["pauses_with_login_off"] == [200, 1, True]
