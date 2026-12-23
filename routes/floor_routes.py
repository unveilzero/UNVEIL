# routes/floor_routes.py
# Read-only Floor view: one person's own agent runs, scheduled tasks and the
# approvals that wait for them. It changes nothing and answers no approval.
# A person answers an approval in the chat that shows its sealed action.
import re
import time
from collections import Counter, deque
from urllib.parse import urlsplit

from fastapi import APIRouter, Request

from core.database import ScheduledTask, SessionLocal
from routes.task.task_routes import _display_task_name
from src import agent_runs
from src.agent_trace import _native_sse_payload
from src.auth_helpers import get_current_user, owner_filter, require_user
from src.tool_approvals import tool_approval_store
from src.tool_capabilities import ResultIntegrity, capabilities_for_tool
from src.unveil_guard import get_guard
from src.unveil_guard.guard import RECENT_BLOCK_SECONDS

_MAX_COMMAND_CHARS = 300
# The newest tool calls and the most read sources of a run that the history lists.
_NEWEST_CALLS = 8
_MOST_READ_SOURCES = 20
_TOOL_EVENT_TYPES = ("tool_start", "tool_output")
# Most events of a run are reply text. Only an event with one of these marks can be a tool event.
_TOOL_EVENT_MARKS = tuple(f'"{kind}"' for kind in _TOOL_EVENT_TYPES)
_WEB_ADDRESS = re.compile(r"https?://[^\s\"'<>]+")


def _utc_text(moment):
    return moment.isoformat() + "Z" if moment else None


def _source_name(tool, command):
    """The name of an outside source: the host of the first web address in the command, or the tool for a command with no host."""
    found = _WEB_ADDRESS.search(command)
    if found is None:
        return tool
    try:
        host = urlsplit(found.group()).hostname
    except ValueError:
        host = None
    return host or tool


def _tool_story(session_id):
    """The newest tool event of one run and the history of its tool calls, read from the events that are in memory."""
    now = None
    calls = 0
    newest = deque(maxlen=_NEWEST_CALLS)
    reads = Counter()
    for raw in agent_runs.get_events(session_id):
        raw = str(raw)
        if not any(mark in raw for mark in _TOOL_EVENT_MARKS):
            continue
        event = _native_sse_payload(raw)
        if not isinstance(event, dict) or event.get("type") not in _TOOL_EVENT_TYPES:
            continue
        tool = str(event.get("tool") or "")
        command = str(event.get("command") or "")
        outside = capabilities_for_tool(tool).result_integrity is ResultIntegrity.EXTERNAL_UNTRUSTED
        source = _source_name(tool, command) if outside else ""
        started = event["type"] == "tool_start"
        now = {"tool": tool, "command": command[:_MAX_COMMAND_CHARS], "working": started,
               "outside": outside, "source": source}
        if started:
            calls += 1
            newest.append({"tool": tool, "command": command[:_MAX_COMMAND_CHARS]})
            if outside:
                reads[source] += 1
    most_read = sorted(reads.items(), key=lambda item: (-item[1], item[0]))[:_MOST_READ_SOURCES]
    history = {"calls": calls, "newest": list(newest), "sources_total": len(reads),
               "sources": [{"name": name, "reads": count} for name, count in most_read]}
    return now, history


def _run_row(session_id, session, state, stops):
    now, history = _tool_story(session_id)
    return {"session_id": session_id, "name": session.name, "model": session.model, "status": state,
            "now": now if state == "running" else None, "history": history,
            "stops": stops.get(session_id[:12], 0)}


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
        owner = get_current_user(request)
        now = time.time()
        sessions = session_manager.get_sessions_for_user(owner)
        stops = _recent_stops(owner, now)
        # The guard keeps the first 12 characters of a session id in each record.
        runs = [
            _run_row(session_id, session, state, stops)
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
