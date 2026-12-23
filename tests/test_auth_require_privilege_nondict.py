import types

import pytest
from fastapi import HTTPException

from src import auth_helpers
from src.auth_helpers import require_privilege


class _Mgr:
    def __init__(self, privs):
        self._privs = privs

    def get_privileges(self, user):
        if isinstance(self._privs, Exception):
            raise self._privs
        return self._privs


def _request(mgr):
    state = types.SimpleNamespace(auth_manager=mgr)
    return types.SimpleNamespace(app=types.SimpleNamespace(state=state))


@pytest.mark.parametrize("manager", [
    _Mgr(["do_x"]), _Mgr(None), _Mgr(TypeError("not a mapping")), None,
], ids=["list", "none", "error", "no-manager"])
def test_require_privilege_refuses_privileges_that_cannot_be_read(monkeypatch, manager):
    monkeypatch.setattr(auth_helpers, "require_user", lambda request: "bob")
    with pytest.raises(HTTPException) as refused:
        require_privilege(_request(manager), "do_x")
    assert refused.value.status_code == 403


def test_require_privilege_returns_the_user_with_the_privilege(monkeypatch):
    monkeypatch.setattr(auth_helpers, "require_user", lambda request: "bob")
    assert require_privilege(_request(_Mgr({"do_x": True})), "do_x") == "bob"


def test_require_privilege_still_blocks_disallowed(monkeypatch):
    monkeypatch.setattr(auth_helpers, "require_user", lambda request: "bob")
    req = _request(_Mgr({"do_x": False}))
    with pytest.raises(HTTPException) as refused:
        require_privilege(req, "do_x")
    assert refused.value.status_code == 403
