"""The first admin account, created on this computer and not through a request.

setup.py and launcher.py create it. app.py does not start without it.
AuthManager writes the account, so the file format and the hashing have one
source.
"""

import json
import os
import re

from core.auth import RESERVED_USERNAMES, AuthManager, password_problem
from src.constants import AUTH_FILE

_BCRYPT_HASH = re.compile(r"\$2[abxy]\$\d\d\$[./A-Za-z0-9]{53}")


class FirstAdminError(Exception):
    """A reason to show to the person at this computer. It never holds the password."""


def _usable_admin(name, user) -> bool:
    # role="admin" without is_admin is the older format that AuthManager converts.
    is_admin = user.get("is_admin", user.get("role") == "admin")
    return (
        bool(is_admin)
        and name.strip().lower() not in RESERVED_USERNAMES | {""}
        and _BCRYPT_HASH.fullmatch(str(user.get("password_hash"))) is not None
    )


def first_admin_needed(auth_path: str = AUTH_FILE) -> bool:
    """True without an account file, False with a usable admin in it.

    Any other file is an error. The file is only read, never changed.
    """
    if not os.path.lexists(auth_path):
        return True
    try:
        with open(auth_path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
        if "users" not in config and "password_hash" in config:
            # The single-user format that AuthManager converts to an admin.
            users = {"admin": {**config, "is_admin": True}}
        else:
            users = config["users"]
        usable = any(_usable_admin(name, user) for name, user in users.items())
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise FirstAdminError(
            f"The account file {auth_path} cannot be used ({type(error).__name__}). "
            "It was not changed. Restore it from a backup, then start again."
        ) from error
    if not usable:
        raise FirstAdminError(
            f"The account file {auth_path} has no usable admin account. "
            "It was not changed. Restore it from a backup, then start again."
        )
    return False


def create_first_admin(username: str, password: str, auth_path: str = AUTH_FILE) -> str:
    """Create the account file with one admin. Return the stored user name."""
    if os.path.lexists(auth_path):
        raise FirstAdminError(f"The account file {auth_path} already exists.")
    problem = password_problem(password)
    if problem:
        raise FirstAdminError(problem)
    try:
        created = AuthManager(auth_path).create_user(username, password, is_admin=True)
    except OSError as error:
        raise FirstAdminError(f"The account file {auth_path} cannot be written: {error}") from error
    if not created:
        raise FirstAdminError("The user name is empty or reserved. Choose another one.")
    return username.strip().lower()
