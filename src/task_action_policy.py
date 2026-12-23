"""Shared privilege policy for scheduled task actions."""

from __future__ import annotations

from typing import Literal

from src.owner_identity import INTERNAL_TOOL_USER
from src.tool_security import owner_is_admin_or_single_user

# What can start a stored task.
TaskTriggerType = Literal["schedule", "event"]

ADMIN_ONLY_TASK_ACTIONS = frozenset({
    "run_local",
    "run_script",
    "ssh_command",
    "cookbook_serve",
})


def is_admin_only_task_action(task_type: str | None, action: str | None) -> bool:
    return (task_type or "llm") == "action" and (action or "") in ADMIN_ONLY_TASK_ACTIONS


def owner_has_admin_task_privileges(owner: str | None) -> bool:
    return owner == INTERNAL_TOOL_USER or owner_is_admin_or_single_user(owner)
