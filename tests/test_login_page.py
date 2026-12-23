"""The login page: a wrong password, the second factor and the way into the app."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_login_page_in_a_browser():
    result = subprocess.run(
        ["node", str(ROOT / "tests/login_page_browser.cjs")],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
