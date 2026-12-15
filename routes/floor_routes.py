# routes/floor_routes.py
# Read-only Floor view: one person's own agent runs, scheduled tasks and the
# approvals that wait for them. It changes nothing and answers no approval.
# A person answers an approval in the chat that shows its sealed action.
import time

from fastapi import APIRouter, Request

from core.database import ScheduledTask, SessionLocal
from routes.task.task_routes import _display_task_name
from src import agent_runs
from src.agent_trace import _native_sse_payload
from src.auth_helpers import effective_user, owner_filter, require_user
from src.tool_approvals import tool_approval_store
from src.tool_capabilities import ResultIntegrity, capabilities_for_tool
from src.unveil_guard import get_guard
from src.unveil_guard.guard import RECENT_BLOCK_SECONDS

# The newest events of a run that are read to find the tool it uses now.
_NEWEST_EVENTS = 400
_MAX_COMMAND_CHARS = 300


def _utc_text(moment):
    return moment.isoformat() + "Z" if moment else None


def _tool_now(session_id):
    """The newest tool event of a running agent, for display, or None."""
    run = agent_runs.get_active_run(session_id)
    if run is None:
        return None
    for raw in reversed(run.buffer[-_NEWEST_EVENTS:]):
        event = _native_sse_payload(raw)
        if isinstance(event, dict) and event.get("type") in ("tool_start", "tool_output"):
            tool = str(event.get("tool") or "")
            return {"tool": tool, "command": str(event.get("command") or "")[:_MAX_COMMAND_CHARS],
                    "working": event["type"] == "tool_start",
                    "outside": capabilities_for_tool(tool).result_integrity is ResultIntegrity.EXTERNAL_UNTRUSTED}
    return None


def _recent_stops(owner, now):
    """How many times the guard stopped something for each session of this owner in the recent window."""
    stops = {}
    for row in get_guard().status()["recent"]:
        if row["decision"] == "BLOCK" and row["owner"] == (owner or "") and now - row["at"] < RECENT_BLOCK_SECONDS:
            stops[row["session"]] = stops.get(row["session"], 0) + 1
    return stops


def setup_floor_routes(session_manager) -> APIRouter:
    router = APIRouter(prefix="/api/floor", tags=["floor"])

    @router.get("/status")
    def status(request: Request):
        require_user(request)
        owner = effective_user(request)
        now = time.time()
        sessions = session_manager.get_sessions_for_user(owner)
        stops = _recent_stops(owner, now)
        # The guard keeps the first 12 characters of a session id in each record.
        runs = [
            {"session_id": session_id, "name": session.name, "model": session.model, "status": state,
             "now": _tool_now(session_id), "stops": stops.get(session_id[:12], 0)}
            for session_id, session in sessions.items()
            if (state := agent_runs.get_status(session_id)) is not None
        ]
        db = SessionLocal()
        try:
            query = db.query(ScheduledTask).filter(ScheduledTask.status.in_(("active", "paused")))
            query = owner_filter(query, ScheduledTask, owner, include_shared=False)
            tasks = [
                {"id": task.id, "name": _display_task_name(task), "status": task.status,
                 "next_run": _utc_text(task.next_run), "last_run": _utc_text(task.last_run)}
                for task in query.order_by(ScheduledTask.next_run).all()
            ]
        finally:
            db.close()
        # The approval id and the sealed input stay out of this list. The chat card holds both.
        approvals = [
            {"session_id": pending.session_id,
             "session_name": sessions[pending.session_id].name if pending.session_id in sessions else "",
             "tool": pending.tool_name, "effects": list(pending.effects),
             "created_at": pending.created_at, "expires_at": pending.expires_at}
            for pending in tool_approval_store.pending_for_owner(owner)
        ]
        return {"now": now, "runs": runs, "tasks": tasks, "approvals": approvals}

    return router
