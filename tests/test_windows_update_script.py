from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "update_windows.bat").read_text(encoding="utf-8")


def test_windows_update_script_uses_safe_docker_update_flow():
    lowered = SCRIPT.lower()

    assert 'pushd "%~dp0"' in lowered
    assert "where git" in lowered
    assert "where docker" in lowered
    assert "docker compose version" in lowered
    assert "docker image prune -f" in lowered
    assert "pause" in lowered


def test_windows_update_steps_are_in_order_and_each_failure_has_a_target():
    lines = SCRIPT.splitlines()
    steps = [
        ('git pull --ff-only', ' && .\\update_windows.bat --pulled'),
        ("docker compose build", " || goto :fail"),
        ("if not exist backups mkdir backups", " || goto :fail"),
        ("docker compose run ", "docker/backup_database.py || goto :no_backup"),
        ("docker compose up -d", " || goto :fail"),
        ("docker compose exec -T odysseus python docker/app_answers.py", " && goto :answers"),
        ("echo The update is complete and the app answers.", ""),
    ]
    places = []
    for start, end in steps:
        [place] = [n for n, line in enumerate(lines) if line.startswith(start) and line.endswith(end)]
        places.append(place)
    assert places == sorted(places)
    assert lines[places[0] + 1] == "goto :fail"
    assert lines[-1] == "exit /b 1"


def test_windows_update_labels_exist_once():
    lines = SCRIPT.splitlines()
    labels = [line[1:] for line in lines if line.startswith(":")]
    used = {word for line in lines for word in line.split("goto :")[1:]}
    assert sorted(labels) == sorted(used | {"fail"})


def test_windows_update_continues_after_the_pull_of_the_previous_version():
    """cmd reads on at the byte after its last line: 798 in the version before this one."""
    assert SCRIPT.replace("\n", "\r\n").encode()[798:].startswith(b"echo [+] Pulling latest code...")
