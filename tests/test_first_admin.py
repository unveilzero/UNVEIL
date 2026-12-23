"""The first admin account: when it is needed, and how it is created."""
import json
import os

import bcrypt
import pytest

from core import first_admin
from core.auth import RESERVED_USERNAMES, AuthManager
from core.first_admin import FirstAdminError, create_first_admin, first_admin_needed

PASSWORD = "a-long-password"
HASH = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(4)).decode()


@pytest.fixture
def auth_path(tmp_path):
    return str(tmp_path / "auth.json")


def _write(path, content):
    text = content if isinstance(content, str) else json.dumps(content)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return text.encode("utf-8")


def _bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def test_create_writes_the_account_that_the_app_reads(auth_path):
    assert first_admin_needed(auth_path) is True

    assert create_first_admin(" Boss ", PASSWORD, auth_path) == "boss"

    manager = AuthManager(auth_path)
    assert list(manager.users) == ["boss"]
    assert manager.is_admin("boss") is True
    assert manager.verify_password("boss", PASSWORD) is True
    assert manager.verify_password("boss", PASSWORD + "x") is False
    assert first_admin_needed(auth_path) is False


def test_create_stores_the_same_format_as_create_user(tmp_path, auth_path):
    create_first_admin("boss", PASSWORD, auth_path)
    other = str(tmp_path / "other" / "auth.json")
    AuthManager(other).create_user("boss", PASSWORD, is_admin=True)

    def stored(path):
        user = json.loads(_bytes(path))["users"]["boss"]
        return {key: value for key, value in user.items() if key not in ("password_hash", "created")}

    assert stored(auth_path) == stored(other)


def test_create_refuses_an_existing_file(auth_path):
    create_first_admin("boss", PASSWORD, auth_path)
    before = _bytes(auth_path)

    with pytest.raises(FirstAdminError, match="already exists"):
        create_first_admin("other", PASSWORD, auth_path)

    assert _bytes(auth_path) == before


@pytest.mark.parametrize("name", ["", "   ", *(f" {name.upper()} " for name in sorted(RESERVED_USERNAMES))])
def test_create_refuses_an_empty_or_reserved_name(auth_path, name):
    with pytest.raises(FirstAdminError, match="user name"):
        create_first_admin(name, PASSWORD, auth_path)
    assert not os.path.exists(auth_path)


@pytest.mark.parametrize("password", ["", "1234567", "a" * 73, "\u00e9" * 37, "12345678\udcff"])
def test_create_refuses_a_password_outside_the_limits(auth_path, password):
    with pytest.raises(FirstAdminError, match="password"):
        create_first_admin("boss", password, auth_path)
    assert not os.path.exists(auth_path)


@pytest.mark.parametrize("password", ["12345678", "a" * 72, "\u00e9" * 36])
def test_create_accepts_a_password_at_the_limits(auth_path, password):
    create_first_admin("boss", password, auth_path)
    assert AuthManager(auth_path).verify_password("boss", password) is True


def test_a_failed_write_leaves_no_file(tmp_path, auth_path, monkeypatch):
    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(FirstAdminError, match="disk full"):
        create_first_admin("boss", PASSWORD, auth_path)
    assert os.listdir(tmp_path) == []


def test_the_password_is_in_no_output(auth_path, capfd, caplog):
    caplog.set_level("DEBUG")
    long_password = "secret-word-" * 7
    with pytest.raises(FirstAdminError) as refused:
        create_first_admin("boss", long_password, auth_path)
    create_first_admin("boss", PASSWORD, auth_path)

    output = capfd.readouterr()
    text = output.out + output.err + caplog.text + str(refused.value)
    assert PASSWORD not in text
    assert "secret-word" not in text


@pytest.mark.parametrize("content", [
    {"users": {"boss": {"password_hash": HASH, "is_admin": True}}},
    {"users": {"bob": {"password_hash": HASH}, "Boss": {"password_hash": HASH, "is_admin": True}}},
    {"users": {"boss": {"password_hash": HASH, "role": "admin"}}},
    {"username": "boss", "password_hash": HASH},
], ids=["admin", "admin-and-user", "older-role", "older-single-user"])
def test_a_usable_admin_needs_no_new_account(auth_path, content):
    before = _write(auth_path, content)
    assert first_admin_needed(auth_path) is False
    assert _bytes(auth_path) == before
    assert any(AuthManager(auth_path).is_admin(name) for name in AuthManager(auth_path).users)


@pytest.mark.parametrize("content", [
    "",
    '{"users": {"boss": {"password_hash": "',
    [],
    {},
    {"users": {}},
    {"users": []},
    {"users": {"boss": "admin"}},
    {"users": {"bob": {"password_hash": HASH, "is_admin": False}}},
    {"users": {"bob": {"password_hash": HASH, "is_admin": False, "role": "admin"}}},
    {"users": {"system": {"password_hash": HASH, "is_admin": True}}},
    {"users": {"boss": {"password_hash": "not-a-hash", "is_admin": True}}},
    {"users": {"boss": {"password_hash": HASH[:-1], "is_admin": True}}},
    {"users": {"boss": {"is_admin": True}}},
], ids=[
    "empty", "truncated", "list", "no-users-key", "no-users", "users-list", "user-text",
    "no-admin", "no-admin-older-role", "reserved-name", "no-hash", "short-hash", "hash-missing",
])
def test_any_other_file_is_an_error_and_stays_as_it_is(auth_path, content):
    before = _write(auth_path, content)
    with pytest.raises(FirstAdminError) as refused:
        first_admin_needed(auth_path)
    assert auth_path in str(refused.value)
    assert _bytes(auth_path) == before


def test_a_directory_at_the_path_is_an_error(auth_path):
    os.mkdir(auth_path)
    with pytest.raises(FirstAdminError):
        first_admin_needed(auth_path)


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX links")
def test_a_link_without_a_target_is_an_error(tmp_path, auth_path):
    os.symlink(tmp_path / "missing.json", auth_path)
    with pytest.raises(FirstAdminError):
        first_admin_needed(auth_path)
    with pytest.raises(FirstAdminError):
        create_first_admin("boss", PASSWORD, auth_path)
    assert not (tmp_path / "missing.json").exists()


def test_a_file_that_cannot_be_opened_is_an_error(auth_path, monkeypatch):
    before = _write(auth_path, {"users": {"boss": {"password_hash": HASH, "is_admin": True}}})

    def fail(*_args, **_kwargs):
        raise PermissionError("no access")

    monkeypatch.setattr(first_admin, "open", fail, raising=False)
    with pytest.raises(FirstAdminError, match="PermissionError"):
        first_admin_needed(auth_path)
    assert _bytes(auth_path) == before
