# tests/test_launcher.py
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock
import pytest

import launcher
from launcher import NullWriter, create_tray_image, on_open_browser, on_exit, open_browser

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "a-long-password"

# A stand-in for tkinter. FAKE_ENTRIES holds one list of field values for each
# press of the button. After the last press the person closes the window.
FAKE_TKINTER = '''
import json, os

class TclError(Exception):
    pass

class _Widget:
    def __init__(self, *args, **options):
        self.options = options
        if type(self) in made:
            made[type(self)].append(self)
    def __getattr__(self, name):
        return lambda *args, **options: None
    def config(self, **options):
        if options.get("text"):
            print("SHOWN", options["text"])

class Entry(_Widget):
    def get(self):
        return self.value

class Label(_Widget): pass
class Button(_Widget): pass

made = {Entry: [], Button: []}

class Tk(_Widget):
    def __init__(self):
        if os.environ.get("FAKE_NO_DISPLAY"):
            raise TclError("no display")
        self.open = True
        print("WINDOW")
    def destroy(self):
        self.open = False
    def mainloop(self):
        for values in json.loads(os.environ["FAKE_ENTRIES"]):
            assert self.open
            for entry, value in zip(made[Entry], values):
                entry.value = value
            made[Button][0].options["command"]()
'''


@pytest.fixture
def run_launcher(tmp_path):
    """Run launcher.py as a program with stand-ins for tkinter, app and uvicorn."""
    shutil.copy2(ROOT / "launcher.py", tmp_path / "launcher.py")
    (tmp_path / "tkinter.py").write_text(FAKE_TKINTER, encoding="utf-8")
    (tmp_path / "app.py").write_text("print('APP')\napp = None\n", encoding="utf-8")
    (tmp_path / "uvicorn.py").write_text("def run(*args, **options):\n    print('SERVER')\n", encoding="utf-8")

    def run(*entries, **variables):
        return subprocess.run(
            [sys.executable, "launcher.py"], cwd=tmp_path, capture_output=True, text=True, timeout=120,
            env={
                **os.environ, "PYTHONPATH": str(ROOT), "ODYSSEUS_DATA_DIR": str(tmp_path / "data"),
                "DATABASE_URL": "sqlite:///:memory:", "FAKE_ENTRIES": json.dumps(entries), **variables,
            },
        )

    run.auth_file = tmp_path / "data" / "auth.json"
    return run


def test_the_account_window_is_before_the_app_import(run_launcher):
    result = run_launcher(["Boss", PASSWORD, PASSWORD])

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["WINDOW", "APP", "SERVER"]
    assert PASSWORD not in result.stderr
    assert list(json.loads(run_launcher.auth_file.read_text(encoding="utf-8"))["users"]) == ["boss"]

    # The account exists now, so the next start opens no window.
    assert run_launcher().stdout.split() == ["APP", "SERVER"]


def test_an_error_is_shown_and_the_window_stays_open(run_launcher):
    result = run_launcher(["boss", PASSWORD, "other"], ["boss", "short", "short"], ["boss", PASSWORD, PASSWORD])

    assert result.returncode == 0, result.stderr
    assert "SHOWN The two passwords are not the same." in result.stdout
    assert "SHOWN The password must have at least 8 characters." in result.stdout
    assert result.stdout.split()[-2:] == ["APP", "SERVER"]


def test_a_closed_window_stops_the_start(run_launcher):
    result = run_launcher()

    assert result.returncode == 1
    assert result.stdout.split() == ["WINDOW"]
    assert not run_launcher.auth_file.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows shows a message box")
def test_a_window_that_cannot_open_stops_the_start(run_launcher):
    result = run_launcher(FAKE_NO_DISPLAY="1")

    assert result.returncode == 1
    assert result.stdout == ""
    assert "no display" in result.stderr
    assert not run_launcher.auth_file.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows shows a message box")
def test_a_damaged_account_file_stops_the_start(run_launcher):
    run_launcher.auth_file.parent.mkdir()
    run_launcher.auth_file.write_text("{", encoding="utf-8")

    result = run_launcher()

    assert result.returncode == 1
    assert result.stdout == ""
    assert str(run_launcher.auth_file) in result.stderr
    assert run_launcher.auth_file.read_text(encoding="utf-8") == "{"


def test_a_start_error_is_a_message_box_on_windows(monkeypatch):
    windll = mock.Mock()
    monkeypatch.setattr("ctypes.windll", windll, raising=False)
    with mock.patch.object(launcher.os, "name", "nt"):
        launcher.show_start_error("reason")
    windll.user32.MessageBoxW.assert_called_once_with(None, "reason", "UNVEIL", 0x10)


def test_frozen_multiprocessing_bootstrap_precedes_gui_and_app_imports():
    source = (ROOT / "launcher.py").read_text(encoding="utf-8")

    freeze = source.index("multiprocessing.freeze_support()")
    account = source.index("\n    ensure_first_admin()\n")
    splash = source.index("if getattr(sys, 'frozen', False):")
    app_import = source.index("from app import app")
    assert freeze < account < splash < app_import


def test_null_writer():
    writer = NullWriter()
    # writing and flushing should not raise any exceptions
    writer.write("hello")
    writer.flush()
    assert writer.isatty() is False


def test_create_tray_image():
    try:
        from PIL import Image
        img = create_tray_image()
        assert isinstance(img, Image.Image)
        assert img.size == (64, 64)
    except ImportError:
        pytest.skip("Pillow/PIL not installed in test environment")


def test_on_open_browser():
    with mock.patch("webbrowser.open") as mock_open:
        icon_mock = mock.Mock()
        item_mock = mock.Mock()
        url = "http://127.0.0.1:7000"
        on_open_browser(icon_mock, item_mock, url)
        mock_open.assert_called_once_with(url)


def test_on_exit():
    with mock.patch("os._exit") as mock_exit:
        icon_mock = mock.Mock()
        item_mock = mock.Mock()
        on_exit(icon_mock, item_mock)
        icon_mock.stop.assert_called_once()
        mock_exit.assert_called_once_with(0)


def test_open_browser():
    with mock.patch("webbrowser.open") as mock_open, \
         mock.patch("time.sleep") as mock_sleep:

        # Test when splash_root is None
        with mock.patch("launcher.splash_root", None):
            open_browser("http://127.0.0.1:7000")
            mock_open.assert_called_once_with("http://127.0.0.1:7000")
            mock_sleep.assert_called_once_with(3.5)

    with mock.patch("webbrowser.open") as mock_open, \
         mock.patch("time.sleep") as mock_sleep:
        # Test when splash_root is present and gets destroyed
        mock_splash = mock.Mock()
        with mock.patch("launcher.splash_root", mock_splash):
            open_browser("http://127.0.0.1:7000")
            mock_splash.after.assert_called_once()
