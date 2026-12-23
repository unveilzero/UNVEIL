"""Shared auth helpers used by all route files."""

import logging
import os
from typing import Optional
from fastapi import Request, HTTPException

from src.owner_identity import auth_disabled, effective_storage_owner

logger = logging.getLogger(__name__)


def is_direct_loopback_request(request: Request) -> bool:
    """Local operator transport, excluding reverse proxies and cross-site calls.

    Locality supplies no model/tool authority. Native administration uses this
    only in the operator's explicit auth-disabled single-user mode.
    """
    client = getattr(request, "client", None)
    if not client or client.host not in {"127.0.0.1", "::1"}:
        return False
    forwarding = ("cf-connecting-ip", "cf-ray", "cf-visitor", "x-forwarded-for",
                  "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "forwarded")
    if any(request.headers.get(name) for name in forwarding):
        return False
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        return False
    origin = request.headers.get("origin")
    if origin and origin != str(request.base_url).rstrip("/"):
        return False
    return True


def get_current_user(request: Request) -> Optional[str]:
    """Get current username from request state (set by auth middleware)."""
    return getattr(request.state, 'current_user', None)


def _auth_disabled() -> bool:
    """True when the operator has explicitly turned off auth via .env.
    Mirrors the AUTH_ENABLED parse in app.py / core/middleware.py so the
    three call sites agree on what "off" means."""
    return auth_disabled()


def storage_owner_for_request(request: Request) -> Optional[str]:
    """Resolve the storage owner for code paths that need an owner bucket.

    This does not replace route authentication. It only gives auth-disabled
    no-login mode a stable storage identity instead of writing new data as
    legacy NULL/ownerless state.
    """
    return effective_storage_owner(get_current_user(request))


def require_user(request: Request) -> str:
    """FastAPI dependency: reject unauthenticated callers when the upstream
    auth middleware was bypassed unexpectedly (e.g. SSRF from a sibling
    service). Returns the resolved username, or "" in single-user / anonymous
    modes where no username is available.

    The two "" cases are:
      1. AUTH_ENABLED=false — the operator explicitly turned auth off.
         The full /login flow is skipped (issue #622), so route-level
         require_user must let the request through too instead of 401-ing
         and forcing the browser to /login.
      2. LOCALHOST_BYPASS=true + loopback caller — documented dev bypass.

    Use this on routes that touch user data so middleware misconfig can't
    open them up.
    """
    u = get_current_user(request)
    if u:
        return u
    # Operator-disabled auth: honor it at the route layer too. Without this,
    # routes that depend on require_user 401, the front-end fetch wrapper
    # redirects to /login, and the user sees a login page despite
    # AUTH_ENABLED=false (issue #622). Docker / reverse-proxy deployments
    # hit this because requests arrive from a non-loopback client.host, so
    # the loopback bypass below never applies.
    if _auth_disabled():
        return ""
    client = getattr(request, "client", None)
    host = (client.host if client else "") or ""
    is_loopback = host in ("127.0.0.1", "::1", "localhost")
    # LOCALHOST_BYPASS=true is the dev-only "I'm on loopback, skip auth"
    # switch. Mirror the middleware so routes don't 401 the same caller
    # the middleware just let through.
    if is_loopback and os.getenv("LOCALHOST_BYPASS", "false").lower() == "true":
        return ""
    raise HTTPException(401, "Not authenticated")


def require_privilege(request: Request, key: str) -> str:
    """Reject callers whose `auth.json` privilege flag for `key` is False.
    Returns the username so the route handler can keep using it.

    Admins always have every privilege via `auth_manager.get_privileges`
    (which returns ADMIN_PRIVILEGES wholesale), so this is a no-op for
    them. In unauthenticated single-user mode (`require_user` returns ""),
    privileges aren't enforced.
    """
    user = require_user(request)
    if user:
        check_privilege(request, user, key)
    return user


def check_privilege(request: Request, user: str, key: str) -> None:
    """Raise 403 if `user` may not do `key`, or if the privileges cannot be read."""
    try:
        privs = request.app.state.auth_manager.get_privileges(user)
        # A missing key is a privilege that the account manager does not know.
        # It is permitted (the UI gates display-side).
        allowed = privs.get(key, True)
    except Exception as error:
        logger.error("The privileges of an account cannot be read: %r", error)
        raise HTTPException(403, "The privileges of your account cannot be read. Ask an admin.") from error
    if not allowed:
        raise HTTPException(403, f"Your account is not allowed to {key.replace('_', ' ')}.")


def owner_filter(query, model_cls, user: str, *, include_shared: bool = True):
    """Filter `query` so only rows owned by `user` (and optionally null-owner
    'shared' rows) come through. No-op when `user` is empty (single-user
    mode). Returns the modified query."""
    if not user:
        return query
    if include_shared and getattr(model_cls, "__tablename__", "") == "model_endpoints":
        include_shared = shared_models_visible(user)
    if include_shared:
        return query.filter((model_cls.owner == user) | (model_cls.owner == None))  # noqa: E711
    return query.filter(model_cls.owner == user)


def shared_models_visible(user: Optional[str]) -> bool:
    """Whether `user` may use model connections that have no owner.

    Ownerless connections are the ones an administrator added for everyone.
    With UNVEIL_SHARE_ADMIN_MODELS=false they are kept to administrators, and
    every other account uses only the connections it added itself.
    """
    if not user:
        return True
    if os.getenv("UNVEIL_SHARE_ADMIN_MODELS", "true").strip().lower() not in {"false", "0", "no"}:
        return True
    try:
        from src.tool_security import owner_is_admin_or_single_user
        return owner_is_admin_or_single_user(user)
    except Exception:
        return False
