"""setup.py as a program: its exit code, its output and the account it creates."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import bcrypt
import pytest

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "a-long-password"


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    """A copy of what setup.py imports, so a run cannot write to the checkout."""
    target = tmp_path_factory.mktemp("tree")
    shutil.copy2(ROOT / "setup.py", target / "setup.py")
    for name in ("core", "src"):
        shutil.copytree(ROOT / name, target / name, ignore=shutil.ignore_patterns("__pycache__"))
    return target


def _run_in_terminal(command, answers, **options):
    """Run `command` in a pseudo terminal. Answer each prompt when it appears."""
    import pty

    keyboard, terminal = pty.openpty()
    with subprocess.Popen(
        command, stdin=terminal, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True, **options,
    ) as process:
        os.close(terminal)
        output = b""
        for prompt, answer in answers:
            shown = b""
            while prompt.encode() not in shown:
                byte = process.stdout.read(1)
                assert byte, (output + shown).decode()
                shown += byte
            output += shown
            os.write(keyboard, answer.encode())
        output += process.stdout.read()
    os.close(keyboard)
    return subprocess.CompletedProcess(command, process.returncode, output.decode())


@pytest.fixture
def run_setup(tree, tmp_path):
    data = tmp_path / "data"
    (tree / ".env").unlink(missing_ok=True)

    def run(env_file=None, answers=None, **variables):
        if env_file is not None:
            (tree / ".env").write_text(env_file, encoding="utf-8-sig")
        else:
            variables.setdefault("ODYSSEUS_DATA_DIR", str(data))
        env = {
            key: value for key, value in os.environ.items()
            if key not in ("ODYSSEUS_ADMIN_USER", "ODYSSEUS_ADMIN_PASSWORD", "ODYSSEUS_DATA_DIR", "DATABASE_URL", "PYTHONPATH")
        }
        command, options = [sys.executable, "setup.py"], {"cwd": tree, "env": {**env, **variables}}
        if answers is not None:
            return _run_in_terminal(command, answers, **options)
        return subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=120, **options,
        )

    run.auth_file = data / "auth.json"
    run.data = data
    return run


def _users(path):
    return json.loads(path.read_text(encoding="utf-8"))["users"]


def _assert_stopped(result):
    assert result.returncode == 1, result.stdout
    assert "Setup stopped" in result.stdout
    assert "Setup complete" not in result.stdout


def test_creates_the_admin_from_the_environment(run_setup):
    result = run_setup(ODYSSEUS_ADMIN_USER=" AdminUser ", ODYSSEUS_ADMIN_PASSWORD=PASSWORD)

    assert result.returncode == 0, result.stdout
    assert "Setup complete" in result.stdout
    assert PASSWORD not in result.stdout
    users = _users(run_setup.auth_file)
    assert list(users) == ["adminuser"]
    assert users["adminuser"]["is_admin"] is True
    assert bcrypt.checkpw(PASSWORD.encode(), users["adminuser"]["password_hash"].encode())


def test_the_default_name_is_admin(run_setup):
    assert run_setup(ODYSSEUS_ADMIN_PASSWORD=PASSWORD).returncode == 0
    assert list(_users(run_setup.auth_file)) == ["admin"]


def test_the_env_file_sets_the_account_and_the_data_folder(run_setup):
    result = run_setup(env_file=(
        f"ODYSSEUS_DATA_DIR={run_setup.data.as_posix()}\n"
        f"ODYSSEUS_ADMIN_USER=presetuser\nODYSSEUS_ADMIN_PASSWORD={PASSWORD}\n"
    ))

    assert result.returncode == 0, result.stdout
    assert list(_users(run_setup.auth_file)) == ["presetuser"]


def test_only_the_env_file_of_this_folder_is_read(run_setup, tree):
    outside = tree.parent / ".env"
    outside.write_text(f"ODYSSEUS_ADMIN_PASSWORD={PASSWORD}\n", encoding="utf-8")
    try:
        _assert_stopped(run_setup())
    finally:
        outside.unlink()
    assert not run_setup.auth_file.exists()


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_the_macos_script_leaves_the_account_values_to_setup(tmp_path):
    script = (ROOT / "start-macos.sh").read_text(encoding="utf-8")
    reader = script[script.index("if [ -f .env ]; then"):script.index("# Shell overrides")]
    (tmp_path / ".env").write_text(
        "APP_PORT=7999\nODYSSEUS_ADMIN_USER=boss\nODYSSEUS_ADMIN_PASSWORD='with # sign'\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items()
           if key != "APP_PORT" and not key.startswith("ODYSSEUS_")}

    shown = subprocess.run(
        ["bash", "-ec", reader + "env"], cwd=tmp_path, env=env,
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()

    assert "APP_PORT=7999" in shown
    assert not [line for line in shown if line.startswith("ODYSSEUS_ADMIN_")]


def test_without_a_password_and_without_a_terminal_it_stops(run_setup):
    result = run_setup()

    _assert_stopped(result)
    assert "ODYSSEUS_ADMIN_PASSWORD" in result.stdout
    assert not run_setup.auth_file.exists()


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX terminal")
def test_a_terminal_asks_again_until_the_account_is_accepted(run_setup):
    result = run_setup(answers=[
        ("Username [admin]: ", "\n"), ("Password: ", "short\n"), ("Confirm password: ", "short\n"),
        ("Username [admin]: ", "Boss\n"), ("Password: ", PASSWORD + "\n"), ("Confirm password: ", "other\n"),
        ("Username [admin]: ", "Boss\n"), ("Password: ", PASSWORD + "\n"), ("Confirm password: ", PASSWORD + "\n"),
    ])

    assert result.returncode == 0, result.stdout
    assert "at least 8 characters" in result.stdout
    assert "not the same" in result.stdout
    assert PASSWORD not in result.stdout
    assert list(_users(run_setup.auth_file)) == ["boss"]


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX terminal")
def test_the_end_of_the_input_stops_setup(run_setup):
    result = run_setup(answers=[("Username [admin]: ", "\x04")])

    _assert_stopped(result)
    assert not run_setup.auth_file.exists()


@pytest.mark.parametrize("variables", [
    {"ODYSSEUS_ADMIN_PASSWORD": "short"},
    {"ODYSSEUS_ADMIN_PASSWORD": "x" * 73},
    {"ODYSSEUS_ADMIN_USER": "system", "ODYSSEUS_ADMIN_PASSWORD": PASSWORD},
], ids=["short", "long", "reserved-name"])
def test_a_refused_account_stops_setup(run_setup, variables):
    result = run_setup(**variables)

    _assert_stopped(result)
    assert variables["ODYSSEUS_ADMIN_PASSWORD"] not in result.stdout
    assert not run_setup.auth_file.exists()


def test_a_second_run_keeps_the_account(run_setup):
    run_setup(ODYSSEUS_ADMIN_PASSWORD=PASSWORD)
    before = run_setup.auth_file.read_bytes()

    result = run_setup(ODYSSEUS_ADMIN_USER="other", ODYSSEUS_ADMIN_PASSWORD="another-password")

    assert result.returncode == 0, result.stdout
    assert run_setup.auth_file.read_bytes() == before


@pytest.mark.parametrize("content", ['{"users": {"boss"', '{"users": {}}'], ids=["damaged", "no-admin"])
def test_an_account_file_that_cannot_be_used_stops_setup(run_setup, content):
    run_setup.data.mkdir()
    run_setup.auth_file.write_text(content, encoding="utf-8")

    result = run_setup(ODYSSEUS_ADMIN_PASSWORD=PASSWORD)

    _assert_stopped(result)
    assert str(run_setup.auth_file) in result.stdout
    assert run_setup.auth_file.read_text(encoding="utf-8") == content
