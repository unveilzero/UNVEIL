"""Shared wire values, signatures and scopes for tool approval continuations."""

from __future__ import annotations

import hmac
import logging
from enum import Enum
from hashlib import sha256

logger = logging.getLogger(__name__)


# Keep the existing wire values so the current route and no-build frontend do
# not need a second protocol migration. ``approve`` no longer means one action;
# it now selects chat-session scope.
TASK_APPROVAL_DECISION = "approve_task"
CHAT_SESSION_APPROVAL_DECISION = "approve"
DENY_APPROVAL_DECISION = "deny"

# The server signature on a card that the server resolved. Only a card with
# this signature counts as a chat-session approval.
CHAT_SESSION_APPROVAL_SIGNATURE_FIELD = "_server_grant"


def _grant_key() -> bytes | None:
    """Key material for grant signatures, or None when it is unavailable.

    Reuses the persistent application key so a grant survives a restart the
    way the transcript holding it does.
    """
    try:
        from src.secret_storage import _load_or_create_key

        return _load_or_create_key()
    except Exception as exc:
        logger.warning("Tool approval grant key unavailable: %s", exc)
        return None


def sign_chat_session_grant(
    session_id: object,
    approval_id: object,
    decision: object,
) -> str | None:
    """Return the server's signature for one resolved chat-session grant."""

    key = _grant_key()
    if key is None:
        return None
    payload = "\x00".join(
        (
            str(session_id or ""),
            str(approval_id or ""),
            str(decision or "").strip().lower(),
        )
    )
    return hmac.new(key, payload.encode("utf-8"), sha256).hexdigest()


# Message-metadata keys that a caller never writes. ``tool_events`` carries the
# approval cards. No code reads the second key; versions before this one did,
# so it stays out of the stored data.
_SERVER_OWNED_METADATA_KEYS = (
    "tool_events",
    "_tool_approval_chat_session_granted",
)


def sanitize_client_message_metadata(metadata):
    """Return the message metadata of a request without the server-owned keys.

    None stays None. Any other value that is not an object raises ValueError.
    """
    if metadata is None:
        return None
    if not isinstance(metadata, dict):
        raise ValueError("message metadata must be an object")
    if not any(key in metadata for key in _SERVER_OWNED_METADATA_KEYS):
        return metadata
    return {
        key: value
        for key, value in metadata.items()
        if key not in _SERVER_OWNED_METADATA_KEYS
    }


def stamp_chat_session_grant(
    ask_user: dict,
    session_id: object,
    decision: object,
) -> None:
    """Record the server's grant on a card it has just resolved.

    Call this only from the server-side resolve path. A decision that does not
    grant chat-session scope leaves no signature behind, so downgrading a
    ``deny`` to an ``approve`` in the transcript does not carry a usable one.
    """
    if not isinstance(ask_user, dict):
        return
    if str(decision or "").strip().lower() != CHAT_SESSION_APPROVAL_DECISION:
        ask_user.pop(CHAT_SESSION_APPROVAL_SIGNATURE_FIELD, None)
        return
    signature = sign_chat_session_grant(
        session_id,
        ask_user.get("approval_id"),
        CHAT_SESSION_APPROVAL_DECISION,
    )
    if signature:
        ask_user[CHAT_SESSION_APPROVAL_SIGNATURE_FIELD] = signature


def verify_chat_session_grant(
    signature: object,
    session_id: object,
    approval_id: object,
    decision: object,
) -> bool:
    """Whether *signature* is this server's grant for that exact approval.

    Fails CLOSED: an absent, malformed, or unverifiable signature is not a
    grant. Binding the session and approval ids into the payload means a
    signature lifted from one chat cannot be replayed into another.
    """
    # compare_digest accepts only ASCII strings. Treat arbitrary persisted
    # metadata as untrusted and require the exact representation we sign.
    if (
        not isinstance(signature, str)
        or len(signature) != sha256().digest_size * 2
        or any(character not in "0123456789abcdef" for character in signature)
    ):
        return False
    expected = sign_chat_session_grant(session_id, approval_id, decision)
    if expected is None:
        return False
    return hmac.compare_digest(signature, expected)


def chat_session_grants_approval(session: object) -> bool:
    """Whether the history of this chat holds a grant that the server signed.

    The tool gate calls this for its decision. The answer is never written
    into message data.
    """
    session_id = str(getattr(session, "id", None) or "")
    if not session_id:
        return False
    for message in reversed(getattr(session, "history", None) or []):
        metadata = getattr(message, "metadata", None)
        tool_events = metadata.get("tool_events") if isinstance(metadata, dict) else None
        if not isinstance(tool_events, list):
            continue
        for event in reversed(tool_events):
            ask_user = event.get("ask_user") if isinstance(event, dict) else None
            if (
                isinstance(ask_user, dict)
                and ask_user.get("kind") == "tool_approval"
                and ask_user.get("resolved") == CHAT_SESSION_APPROVAL_DECISION
                and str(ask_user.get("session_id") or "") == session_id
                and verify_chat_session_grant(
                    ask_user.get(CHAT_SESSION_APPROVAL_SIGNATURE_FIELD),
                    session_id,
                    ask_user.get("approval_id"),
                    CHAT_SESSION_APPROVAL_DECISION,
                )
            ):
                return True
    return False


class ToolApprovalScope(str, Enum):
    # Surfaces without a resumable chat (the skill tester, unattended audits)
    # keep the original one-use meaning: the sealed action runs and the gate
    # re-arms immediately for anything after it.
    SINGLE_ACTION = "single_action"
    TASK = "task"
    CHAT_SESSION = "chat_session"


def scope_for_decision(decision: object) -> ToolApprovalScope | None:
    normalized = str(decision or "").strip().lower()
    if normalized == TASK_APPROVAL_DECISION:
        return ToolApprovalScope.TASK
    if normalized == CHAT_SESSION_APPROVAL_DECISION:
        return ToolApprovalScope.CHAT_SESSION
    return None
