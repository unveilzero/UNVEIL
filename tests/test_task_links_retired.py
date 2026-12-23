"""Stored link tasks are paused with a reason, and a task starts only on a schedule or an event."""

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
import routes.task.task_routes as task_routes
import src.tools.system as system_tools
from core.database import CrewMember, ScheduledTask, TaskRun
from tests.helpers.cli_loader import load_script


@pytest.fixture()
def store(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'tasks.db'}", poolclass=NullPool)
    cdb.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(cdb, "engine", engine)
    monkeypatch.setattr(cdb, "SessionLocal", sessions)
    monkeypatch.setattr(task_routes, "SessionLocal", sessions)
    monkeypatch.setattr(task_routes, "get_current_user", lambda _request: "ana")
    return SimpleNamespace(engine=engine, sessions=sessions)


def _add_task(store, task_id, **values):
    with store.sessions() as db:
        db.add(ScheduledTask(id=task_id, owner="ana", name=task_id, prompt="Say hello",
                             **{"status": "active", **values}))
        db.commit()


def _task(store, task_id):
    with store.sessions() as db:
        return db.get(ScheduledTask, task_id)


def _runs(store):
    with store.sessions() as db:
        return db.query(TaskRun).all()


def _route(path, method):
    router = task_routes.setup_task_routes(SimpleNamespace())
    return next(route.endpoint for route in router.routes
                if route.path == path and method in route.methods)


def _add_token_column(store):
    with store.engine.begin() as conn:
        conn.execute(text("ALTER TABLE scheduled_tasks ADD COLUMN webhook_token VARCHAR"))
        conn.execute(text("UPDATE scheduled_tasks SET webhook_token = 'stored-' || id"))


def test_stored_link_tasks_are_paused_once_with_the_reason(store):
    _add_task(store, "linked", trigger_type="webhook")
    _add_task(store, "daily", trigger_type="schedule", schedule="daily", scheduled_time="09:00")
    _add_token_column(store)

    cdb._migrate_retire_task_links()
    cdb._migrate_retire_task_links()

    linked, daily = _task(store, "linked"), _task(store, "daily")
    assert (linked.status, linked.trigger_type, linked.next_run) == ("paused", "schedule", None)
    assert (daily.status, daily.trigger_type) == ("active", "schedule")
    [run] = _runs(store)
    assert (run.task_id, run.status, run.error) == ("linked", "error", cdb.TASK_LINK_REMOVED_REASON)
    assert run.result == cdb.TASK_LINK_REMOVED_REASON
    with store.engine.connect() as conn:
        tokens = conn.execute(text("SELECT webhook_token FROM scheduled_tasks")).scalars().all()
    assert tokens == [None, None]


def test_a_link_task_with_another_stored_trigger_is_paused_too(store):
    _add_task(store, "manual", trigger_type="manual")
    _add_task(store, "event", trigger_type="event", trigger_event="session_created")
    _add_token_column(store)
    _add_task(store, "no-link", trigger_type="manual")

    cdb._migrate_retire_task_links()

    assert _task(store, "manual").status == "paused"
    assert _task(store, "event").status == "active"
    assert _task(store, "no-link").status == "active"
    assert [run.task_id for run in _runs(store)] == ["manual"]


def test_a_store_without_link_tasks_is_not_changed(store):
    _add_task(store, "daily", trigger_type="schedule", schedule="daily", scheduled_time="09:00")
    cdb._migrate_retire_task_links()
    assert _task(store, "daily").status == "active"
    assert _runs(store) == []


def test_the_stored_api_tokens_are_deleted(store):
    with store.engine.begin() as conn:
        conn.execute(text("CREATE TABLE api_tokens (id VARCHAR, token_hash VARCHAR)"))
        conn.execute(text("INSERT INTO api_tokens VALUES ('one', 'hash')"))
    cdb._migrate_drop_api_tokens()
    cdb._migrate_drop_api_tokens()
    assert "api_tokens" not in inspect(store.engine).get_table_names()


def test_the_start_runs_both_migrations(store, monkeypatch):
    calls = []
    for name in [name for name in vars(cdb) if name.startswith("_migrate_")]:
        monkeypatch.setattr(cdb, name, lambda *args, _name=name, **kwargs: calls.append(_name))
    cdb.init_db()
    assert calls.index("_migrate_add_task_v2_columns") < calls.index("_migrate_retire_task_links")
    assert "_migrate_drop_api_tokens" in calls


@pytest.mark.parametrize("model", [task_routes.TaskCreate, task_routes.TaskUpdate])
@pytest.mark.parametrize("trigger", ["webhook", "", "SCHEDULE"])
def test_the_task_routes_refuse_another_trigger(model, trigger):
    with pytest.raises(ValidationError):
        model(trigger_type=trigger)


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["webhook", "SCHEDULE", ["event"]])
async def test_the_task_tool_refuses_another_trigger(store, trigger):
    _add_task(store, "daily", trigger_type="schedule", schedule="daily", scheduled_time="09:00")
    for request in (
        {"action": "create", "name": "new", "prompt": "Say hello", "trigger_type": trigger},
        {"action": "edit", "task_id": "daily", "trigger_type": trigger},
    ):
        result = await system_tools.do_manage_tasks(json.dumps(request), owner="ana")
        assert result == {"error": "trigger_type must be one of: schedule, event", "exit_code": 1}
    assert _task(store, "new") is None
    assert _task(store, "daily").trigger_type == "schedule"


@pytest.mark.asyncio
async def test_resume_without_a_next_run_is_refused(store):
    _add_task(store, "unplanned", trigger_type="schedule", schedule=None, status="paused")

    with pytest.raises(HTTPException) as refused:
        await _route("/api/tasks/{task_id}/resume", "POST")(SimpleNamespace(), "unplanned")
    assert refused.value.status_code == 400
    assert "Edit its schedule" in refused.value.detail

    result = await system_tools.do_manage_tasks(
        json.dumps({"action": "resume", "task_id": "unplanned"}), owner="ana")
    assert result == {"error": "This task has no next run. Edit its schedule, then resume it.", "exit_code": 1}
    assert _task(store, "unplanned").status == "paused"


@pytest.mark.asyncio
async def test_resume_with_a_schedule_plans_the_next_run(store):
    _add_task(store, "daily", trigger_type="schedule", schedule="daily", scheduled_time="09:00",
              status="paused")
    answer = await _route("/api/tasks/{task_id}/resume", "POST")(SimpleNamespace(), "daily")
    assert answer["status"] == "active" and answer["next_run"]
    assert _task(store, "daily").next_run is not None


def test_the_task_script_resumes_only_a_planned_task(store, monkeypatch, capsys):
    script = load_script("odysseus-tasks")
    monkeypatch.setattr(script, "SessionLocal", store.sessions)
    _add_task(store, "unplanned", trigger_type="schedule", schedule=None, status="paused")
    _add_task(store, "daily", trigger_type="schedule", schedule="daily", scheduled_time="09:00",
              status="paused")

    with pytest.raises(SystemExit) as stopped:
        script.cmd_resume(SimpleNamespace(id="unplanned", pretty=False))
    assert stopped.value.code not in (0, None)
    assert _task(store, "unplanned").status == "paused"

    script.cmd_resume(SimpleNamespace(id="daily", pretty=False))
    assert _task(store, "daily").status == "active"
    assert _task(store, "daily").next_run is not None


async def _resume_by_route(store):
    await _route("/api/tasks/{task_id}/resume", "POST")(SimpleNamespace(), "daily")


async def _resume_by_tool(store):
    await system_tools.do_manage_tasks(json.dumps({"action": "resume", "task_id": "daily"}), owner="ana")


async def _resume_by_script(store):
    script = load_script("odysseus-tasks")
    script.SessionLocal = store.sessions
    script.cmd_resume(SimpleNamespace(id="daily", pretty=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [_resume_by_route, _resume_by_tool, _resume_by_script])
async def test_resume_plans_the_next_run_in_the_time_zone_of_the_task(store, resume):
    with store.sessions() as db:
        db.add(CrewMember(id="crew", owner="ana", name="Assistant", timezone="Asia/Tokyo"))
        db.commit()
    _add_task(store, "daily", trigger_type="schedule", schedule="daily", scheduled_time="09:00",
              status="paused", crew_member_id="crew")

    await resume(store)

    task = _task(store, "daily")
    assert (task.status, task.next_run.hour) == ("active", 0)
