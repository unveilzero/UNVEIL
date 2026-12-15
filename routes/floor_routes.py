# routes/floor_routes.py
# Read-only Floor view: one person's own agent runs, scheduled tasks and the
# approvals that wait for them. It changes nothing and answers no approval.
# A person answers an approval in the chat that shows its sealed action.
import time

from fastapi import APIRouter, Request

from core.database import ScheduledTask, SessionLocal
from routes.task.task_routes import _display_task_name
from src import agent_runs
from src.auth_helpers import effective_user, owner_filter, require_user
from src.tool_approvals import tool_approval_store


def _utc_text(moment):
    return moment.isoformat() + "Z" if moment else None


def setup_floor_routes(session_manager) -> APIRouter:
    router = APIRouter(prefix="/api/floor", tags=["floor"])

    @router.get("/status")
    def status(request: Request):
        require_user(request)
        owner = effective_user(request)
        sessions = session_manager.get_sessions_for_user(owner)
        runs = [
            {"session_id": session_id, "name": session.name, "model": session.model, "status": state}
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
        return {"now": time.time(), "runs": runs, "tasks": tasks, "approvals": approvals}

    return router
