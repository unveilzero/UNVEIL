from routes.session_routes import _context_info_tool_inventory


def test_context_info_reports_computer_tools_by_role(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import routes.session_routes as routes
    monkeypatch.setattr(routes, '_verify_session_owner', lambda *args: None)
    monkeypatch.setattr('src.tool_security.owner_is_admin_or_single_user', lambda owner: owner == 'admin')
    from fastapi import APIRouter
    monkeypatch.setattr(routes, 'router', APIRouter(prefix='/api'))
    session = SimpleNamespace(endpoint_url='', model='', cwd='')
    router = routes.setup_session_routes(SimpleNamespace(get_session=lambda sid: session), {})
    endpoint = next(route.endpoint for route in router.routes if route.path == '/api/session/{session_id}/context_info')
    async def policy_for(user):
        request = SimpleNamespace(state=SimpleNamespace(current_user=user))
        return (await endpoint(request, 'session-1', cwd=None))['tool_policy']
    assert asyncio.run(policy_for('admin')) == {'computer_tools': 'full', 'reason': 'single-user or admin'}
    assert asyncio.run(policy_for('alice')) == {'computer_tools': 'restricted', 'reason': 'non-admin owner'}


def test_context_info_tool_inventory_is_compact_backend_metadata():
    tools = _context_info_tool_inventory()
    names = {tool["name"] for tool in tools}

    assert "manage_skills" in names
    assert "ui_control" in names

    ui_control = next(tool for tool in tools if tool["name"] == "ui_control")
    assert ui_control["source"] == "backend"
    assert "description" in ui_control
    assert "schema" not in ui_control
    assert "parameters" not in ui_control


def test_context_info_tool_inventory_applies_limit():
    tools = _context_info_tool_inventory(limit=2)

    assert len(tools) == 2
