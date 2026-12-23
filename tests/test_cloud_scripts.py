"""setup.sh and update.sh of the cloud setup, run for real with a stand-in for Docker."""
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

import bcrypt
import pytest
import yaml

from tests.helpers.terminal import run_in_terminal

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "it's $HOME #1 \\ \"long\""
pytestmark = pytest.mark.skipif(os.name == "nt", reason="needs bash and a POSIX terminal")

AUDIT_LINE = "UNVEIL_AUDIT_KEY=" + "a" * 64

# Records each call. `run` starts the program of the call with Python on this
# machine, and `exec` asks the test server in place of the app.
DOCKER = r'''#!/bin/bash
echo "$*" >> "$FAKE/calls"
env >> "$FAKE/environment"
args="$*"
case "$args" in
  "compose version") ;;
  *" build") exit "${FAKE_BUILD:-0}" ;;
  *" run "*" --entrypoint python odysseus docker/backup_database.py")
    while [ "$1" != "-v" ]; do shift; done
    sed "s#\"/backups#\"${2%%:/backups*}#" "$FAKE_SOURCE/docker/backup_database.py" > "$FAKE/program.py"
    cd "$FAKE/app" && exec "$FAKE_PYTHON" "$FAKE/program.py" ;;
  *" run --rm --no-deps odysseus true") cd "$FAKE/app" && exec "$FAKE_PYTHON" setup.py ;;
  *" up -d"*) ;;
  *" ps -q odysseus") [ "${FAKE_STATE:-}" = none ] || echo app1 ;;
  "inspect -f {{.State.Status}} {{.RestartCount}} app1")
    [ "${FAKE_STATE:-}" != grows ] || FAKE_STATE="running $(grep -c '^inspect' "$FAKE/calls")"
    echo "${FAKE_STATE:-running 0}" ;;
  *" exec -T odysseus python docker/app_answers.py")
    [ -n "${FAKE_PORT:-}" ] || exit 1
    exec "$FAKE_PYTHON" -c "$(sed "s/7000/$FAKE_PORT/" "$FAKE_SOURCE/docker/app_answers.py")" ;;
  *" logs "*) echo "app log: the reason for the stop" ;;
  *) echo "stand-in docker: unknown call: $args" >&2; exit 99 ;;
esac
'''


@pytest.fixture
def server(tmp_path):
    """A copy of the files that the scripts use, with stand-ins for docker and sleep."""
    tree, fake, programs = tmp_path / "UNVEIL", tmp_path / "fake", tmp_path / "bin"
    (tree / "deploy").mkdir(parents=True)
    shutil.copytree(ROOT / "deploy" / "cloud", tree / "deploy" / "cloud", ignore=shutil.ignore_patterns(".env"))
    shutil.copy2(ROOT / "update.sh", tree / "update.sh")
    (fake / "app" / "data").mkdir(parents=True)
    programs.mkdir()
    for name, text in {"docker": DOCKER, "sleep": "#!/bin/sh\n"}.items():
        (programs / name).write_text(text, encoding="utf-8")
        (programs / name).chmod(0o755)
    return Server(tree, fake, programs)


class Server:
    def __init__(self, tree, fake, programs):
        self.tree, self.fake = tree, fake
        self.env_file = tree / "deploy" / "cloud" / ".env"
        self.database = fake / "app" / "data" / "app.db"
        self.backups = tree / "backups"
        self.variables = {
            "PATH": f"{programs}:{os.environ['PATH']}", "HOME": str(fake), "FAKE": str(fake),
            "FAKE_PYTHON": sys.executable, "FAKE_SOURCE": str(ROOT), "DATABASE_URL": "sqlite:///./data/app.db",
        }

    def run(self, *command, answers=None, **variables):
        options = {"cwd": self.tree, "env": {**self.variables, **variables}}
        if answers is not None:
            return run_in_terminal(["bash", *command], answers, **options)
        return subprocess.run(
            ["bash", *command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, timeout=120, **options)

    def update(self, **variables):
        self.env_file.write_text(
            f"UNVEIL_DOMAIN=app.example.com\n{AUDIT_LINE}\nUNVEIL_ROOM_TOKEN={'b' * 64}\n", encoding="utf-8")
        return self.run("update.sh", "--pulled", **variables)

    def steps(self):
        """The calls that change or ask something, in order, without repeats."""
        words = {" build": "build", "--entrypoint python": "backup", "odysseus true": "account",
                 " up -d": "start", " exec -T odysseus python": "ask", " logs ": "log"}
        calls = (self.fake / "calls").read_text(encoding="utf-8")
        steps = [step for line in calls.splitlines() for word, step in words.items() if word in line]
        return [step for index, step in enumerate(steps) if steps[index - 1:index] != [step]]


@pytest.fixture
def app_answers():
    """A web server in place of the app. `wait` answers get a 503 before the first `status`."""
    class Handler(http.server.BaseHTTPRequestHandler):
        wait = 0
        status = 200
        asked = []

        def do_GET(self):
            self.asked.append(self.path)
            self.send_response(Handler.status if len(self.asked) > Handler.wait else 503)
            self.end_headers()

        def log_message(self, *_args):
            pass

    Handler.asked = []
    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    Handler.port = str(web.server_address[1])
    yield Handler
    web.shutdown()
    web.server_close()


@pytest.fixture
def database(server):
    """The database of a running app: one row is still in the write-ahead log."""
    connection = sqlite3.connect(server.database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE api_tokens (id TEXT, owner TEXT)")
    connection.execute("INSERT INTO api_tokens VALUES ('one', 'owner')")
    connection.commit()
    yield connection
    connection.close()


def _install_app(server):
    """What setup.py imports, so the account step runs the real program."""
    app = server.fake / "app"
    shutil.copy2(ROOT / "setup.py", app / "setup.py")
    for name in ("core", "src"):
        shutil.copytree(ROOT / name, app / name, ignore=shutil.ignore_patterns("__pycache__"))
    return app / "data" / "auth.json"


def test_setup_asks_for_the_password_twice_and_keeps_it_out_of_every_file(server, app_answers):
    accounts = _install_app(server)

    done = server.run(
        "deploy/cloud/setup.sh", UNVEIL_DOMAIN="app.example.com", FAKE_PORT=app_answers.port,
        answers=[
            ("Username [admin]: ", "\n"), ("Password: ", PASSWORD + "\n"), ("Confirm password: ", "other\n"),
            ("Username [admin]: ", "\n"), ("Password: ", PASSWORD + "\n"), ("Confirm password: ", PASSWORD + "\n"),
        ])

    assert done.returncode == 0, done.stdout
    assert "The two passwords are not the same." in done.stdout
    stored = json.loads(accounts.read_text(encoding="utf-8"))["users"]["admin"]
    assert stored["is_admin"] and bcrypt.checkpw(PASSWORD.encode(), stored["password_hash"].encode())
    assert "it's" not in done.stdout
    files = [path for path in (*server.tree.rglob("*"), *server.fake.rglob("*")) if path.is_file()]
    assert server.env_file in files and server.fake / "environment" in files
    assert [path for path in files if PASSWORD.encode() in path.read_bytes()] == []
    settings = dict(line.split("=", 1) for line in server.env_file.read_text(encoding="utf-8").splitlines())
    assert set(settings) == {"UNVEIL_DOMAIN", "UNVEIL_AUDIT_KEY", "UNVEIL_ROOM_TOKEN"}
    assert settings["UNVEIL_AUDIT_KEY"] in done.stdout
    assert server.env_file.stat().st_mode & 0o777 == 0o600
    assert server.steps() == ["build", "account", "start", "ask"]
    assert "UNVEIL answers" in done.stdout


def test_setup_without_an_account_starts_nothing_and_can_run_again(server):
    _install_app(server)

    done = server.run("deploy/cloud/setup.sh", UNVEIL_DOMAIN="app.example.com")

    assert done.returncode == 1
    assert server.steps() == ["build", "account"]
    assert "There is no admin account. Nothing was started." in done.stdout
    assert not server.env_file.exists()


def test_a_failed_build_leaves_no_settings_file(server):
    done = server.run("deploy/cloud/setup.sh", UNVEIL_DOMAIN="app.example.com", FAKE_BUILD="7")

    assert done.returncode == 7
    assert server.steps() == ["build"]
    assert not server.env_file.exists()


def test_setup_shows_the_error_of_an_app_that_stops(server):
    _install_app(server)

    done = server.run(
        "deploy/cloud/setup.sh", UNVEIL_DOMAIN="app.example.com", FAKE_STATE="restarting 3",
        answers=[("Username [admin]: ", "\n"), ("Password: ", PASSWORD + "\n"), ("Confirm password: ", PASSWORD + "\n")])

    assert done.returncode == 1
    assert "app log: the reason for the stop" in done.stdout
    assert "The app stopped at start." in done.stdout
    assert "UNVEIL answers" not in done.stdout
    assert server.env_file.exists()


def test_setup_keeps_settings_that_exist(server):
    server.env_file.write_text(AUDIT_LINE + "\n", encoding="utf-8")

    done = server.run("deploy/cloud/setup.sh", UNVEIL_DOMAIN="app.example.com")

    assert done.returncode == 1
    assert server.env_file.read_text(encoding="utf-8") == AUDIT_LINE + "\n"
    assert not (server.fake / "calls").exists()


def test_update_reports_success_after_the_app_answers(server, database, app_answers):
    app_answers.wait = 2

    done = server.update(FAKE_PORT=app_answers.port)

    assert done.returncode == 0, done.stdout
    assert app_answers.asked == ["/login"] * 3
    assert server.steps() == ["build", "backup", "start", "ask"]
    assert done.stdout.rstrip().endswith("UNVEIL is updated and the app answers.")


@pytest.mark.parametrize(("state", "problem"), [
    ("restarting 1", "The app stopped at start."),
    ("none", "The app stopped at start."),
    ("grows", "The app stopped at start."),
    ("running 0", "The app did not answer."),
], ids=["restarting", "no-container", "count-grows", "no-answer"])
def test_update_fails_with_the_log_when_the_app_does_not_answer(server, database, state, problem):
    done = server.update(FAKE_STATE=state)

    assert done.returncode == 1
    assert "app log: the reason for the stop" in done.stdout
    assert problem in done.stdout
    assert "UNVEIL is updated" not in done.stdout


def test_update_copies_the_database_before_the_new_version_starts(server, database, app_answers):
    done = server.update(FAKE_PORT=app_answers.port)

    assert done.returncode == 0, done.stdout
    [backup] = server.backups.iterdir()
    assert f"Database backup: backups/{backup.name}" in done.stdout
    assert (server.backups.stat().st_mode & 0o777, backup.stat().st_mode & 0o777) == (0o700, 0o600)
    copy = sqlite3.connect(backup)
    assert copy.execute("SELECT * FROM api_tokens").fetchall() == [("one", "owner")]
    copy.close()
    assert database.execute("SELECT * FROM api_tokens").fetchall() == [("one", "owner")]


@pytest.mark.parametrize(("content", "url"), [
    (b"SQLite format 3\0" + b"\xff" * 8192, "sqlite:///./data/app.db"),
    (b"not a database" * 999, "sqlite:///./data/app.db"),
    ("last page", "sqlite:///./data/app.db"),
    (None, "postgresql://db.example.com/unveil"),
    (None, "sqlite:///file:data/app.db?uri=true"),
    (None, "sqlite://"),
], ids=["damaged", "other-file", "one-page", "postgresql", "file-uri", "memory"])
def test_the_update_stops_when_the_backup_fails(server, content, url):
    if content == "last page":
        with closing(sqlite3.connect(server.database)) as connection, connection:
            connection.execute("CREATE TABLE notes (text TEXT)")
            connection.executemany("INSERT INTO notes VALUES (?)", [("x" * 100,)] * 2000)
        content = server.database.read_bytes()[:-4096] + b"\xff" * 4096
    if content is not None:
        server.database.write_bytes(content)

    done = server.update(DATABASE_URL=url)

    assert done.returncode == 1
    assert "The database backup failed. The update stops here." in done.stdout
    assert server.steps() == ["build", "backup"]
    assert list(server.backups.iterdir()) == []


def test_update_says_when_there_is_no_database_yet(server, app_answers):
    done = server.update(FAKE_PORT=app_answers.port)

    assert done.returncode == 0, done.stdout
    assert "There is no database yet, so there is nothing to back up." in done.stdout
    assert not server.database.exists()


@pytest.mark.parametrize("folder", [None, "other-data"])
def test_the_update_stops_when_only_the_account_file_exists(server, folder):
    data = server.database.parent if folder is None else server.fake / folder
    data.mkdir(exist_ok=True)
    (data / "auth.json").write_text("{}", encoding="utf-8")

    done = server.update(**({} if folder is None else {"ODYSSEUS_DATA_DIR": str(data)}))

    assert done.returncode == 1
    assert "exists, but the database ./data/app.db is missing." in done.stdout
    assert "The database backup failed. The update stops here." in done.stdout
    assert server.steps() == ["build", "backup"]
    assert not server.database.exists()


@pytest.mark.parametrize(("status", "code"), [(200, 0), (302, 0), (500, 1)])
def test_the_app_answers_with_login_on_and_off(server, app_answers, status, code):
    app_answers.status = status
    done = server.run(
        "-c", "docker compose exec -T odysseus python docker/app_answers.py", FAKE_PORT=app_answers.port)
    assert done.returncode == code
    assert app_answers.asked == ["/login"]


def test_the_windows_update_makes_the_same_backup(server, database):
    """Its Docker command, with the folder that cmd would put in, on the stand-in."""
    script = (ROOT / "update_windows.bat").read_text(encoding="utf-8")
    [line] = [line for line in script.splitlines() if "backup_database.py" in line]
    command = line.split(" || ")[0].replace("%CD%\\", f"{server.tree}/")
    server.backups.mkdir()

    done = server.run("-c", command)

    assert done.returncode == 0, done.stdout
    [backup] = server.backups.iterdir()
    with closing(sqlite3.connect(backup)) as copy:
        assert copy.execute("SELECT * FROM api_tokens").fetchall() == [("one", "owner")]


def test_update_runs_the_version_that_it_pulled(server, database, app_answers):
    def git(*command, cwd):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *command],
                       cwd=cwd, check=True, capture_output=True)

    source = server.tree.with_name("source")
    server.tree.rename(source)
    (source / ".gitignore").write_text(".env\n/backups/\n", encoding="utf-8")
    pulled = (source / "update.sh").read_text(encoding="utf-8")
    (source / "update.sh").write_text("git pull --ff-only\nexec bash \"$0\" --pulled\n", encoding="utf-8")
    git("init", "-q", cwd=source)
    git("add", "-A", cwd=source)
    git("commit", "-qm", "old", cwd=source)
    git("clone", "-q", str(source), str(server.tree), cwd=source)
    (source / "update.sh").write_text(pulled, encoding="utf-8")
    git("commit", "-qam", "new", cwd=source)
    server.env_file.write_text(AUDIT_LINE + "\n", encoding="utf-8")

    done = server.run("update.sh", FAKE_PORT=app_answers.port)

    assert done.returncode == 0, done.stdout
    assert server.steps() == ["build", "backup", "start", "ask"]
    assert len(list(server.backups.iterdir())) == 1
    assert "UNVEIL_ROOM_TOKEN=" in server.env_file.read_text(encoding="utf-8")


def test_the_cloud_settings_name_no_password():
    overlay = yaml.safe_load((ROOT / "deploy/cloud/docker-compose.cloud.yml").read_text(encoding="utf-8"))
    names = {entry.split("=", 1)[0] for entry in overlay["services"]["odysseus"]["environment"]}
    assert "ODYSSEUS_ADMIN_PASSWORD" not in names
    assert "ODYSSEUS_ADMIN_PASSWORD" not in (ROOT / "deploy/cloud/.env.example").read_text(encoding="utf-8")


def test_the_image_holds_no_database_backup():
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "/backups/" in ignored
