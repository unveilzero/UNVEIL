"""Tools of an agent run: workspace reads, the egress gate and caller denials."""

from contextlib import nullcontext
import json

import pytest

from src.tool_capabilities import ToolRunSecurityContext


@pytest.fixture(autouse=True)
def optional_gate_enabled(monkeypatch):
    # Grant/taint assertions explicitly exercise the optional approval gate.
    monkeypatch.setattr("src.tool_capabilities.TOOL_APPROVAL_GATE_ENABLED", True)


async def _dispatch_workspace_tool(tmp_path, tool, content, context, **kwargs):
    from src.agent_runtime.authority import OperationGrant, RequestAuthority
    from src.tool_execution import execute_tool_block
    from src.tool_types import ToolBlock

    authority = RequestAuthority(
        "workspace-tool-test", "admin", "s", str(tmp_path),
        (OperationGrant(tool),),
    )
    return await execute_tool_block(
        ToolBlock(tool, content), owner="admin", session_id="s",
        workspace=str(tmp_path), request_authority=authority,
        security_context=context, **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["raw", "json", "batch"])
@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("tainted", [False, True])
async def test_http_fetch_stops_at_the_egress_gate_after_untrusted_context(tmp_path, monkeypatch, shape, scheme, tainted):
    seen = []
    url = f"{scheme}://example.com/public"

    def fetch(source, **kwargs):
        seen.append(source)
        return {"content": "public fixture content", "title": "Public"}

    monkeypatch.setattr("src.search.content.fetch_webpage_content", fetch)
    content = url if shape == "raw" else json.dumps({"url": url} if shape == "json" else {"urls": [url]})
    context = ToolRunSecurityContext(external_untrusted_context_seen=tainted)
    _, result = await _dispatch_workspace_tool(tmp_path, "web_fetch", content, context)
    if tainted:
        assert result["blocked"] and "network_egress" in result["error"]
        assert seen == []
    else:
        assert result["exit_code"] == 0 and "public fixture content" in result["output"]
        assert seen == [url]
        assert context.external_untrusted_context_seen


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["/workspace/secret.txt", "file:///workspace/secret.txt"])
@pytest.mark.parametrize("shape", ["raw", "json", "batch"])
async def test_authorized_local_web_fetch_remains_available(tmp_path, monkeypatch, source, shape):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    (tmp_path / "secret.txt").write_text("workspace-only fixture content")
    content = source if shape == "raw" else json.dumps({"url": source} if shape == "json" else {"urls": [source]})
    context = ToolRunSecurityContext()
    _, result = await _dispatch_workspace_tool(tmp_path, "web_fetch", content, context)
    assert result["exit_code"] == 0 and "workspace-only fixture content" in result["output"]
    assert context.external_untrusted_context_seen


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["open", "snapshot", "read"])
async def test_private_browser_local_page_stays_unavailable(tmp_path, monkeypatch, action):
    import src.agent_tools as agent_tools

    async def forbidden(*args):
        raise AssertionError("unsupported browser page operation reached handler")

    monkeypatch.setitem(agent_tools.TOOL_HANDLERS, "private_browser", forbidden)
    _, result = await _dispatch_workspace_tool(
        tmp_path, "private_browser", json.dumps({"action": action, "url": "file:///workspace/secret.txt"}),
        ToolRunSecurityContext(),
    )
    assert result["exit_code"] == 1
    assert result["executed"] is False
    assert result["failure_kind"] == "browser_page_authority_unavailable"


@pytest.mark.asyncio
async def test_disabled_tool_is_refused_before_the_approval_claim_and_the_bridge(tmp_path, monkeypatch):
    from src import tool_execution as execution

    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)

    class UntouchedApproval:
        @property
        def pending(self):
            raise AssertionError("disabled action inspected approval")

        def matches(self, **kwargs):
            raise AssertionError("disabled action inspected approval")

        def claim(self, **kwargs):
            raise AssertionError("disabled action consumed approval")

    async def bridge_route(*args):
        raise AssertionError("disabled action reached bridge")

    with execution.bind_execution_bridge(execution.AgentExecutionBridge(
        bridge_route, frozenset({"bash"}), "disabled-tool-test"
    )):
        _, result = await _dispatch_workspace_tool(
            tmp_path, "bash", "pwd",
            ToolRunSecurityContext(
                approval_gate_bypassed=True, unattended_tools=frozenset({"bash"}),
            ),
            exact_approval=UntouchedApproval(), disabled_tools={"bash"},
        )
    assert result["exit_code"] == 1 and result["blocked"]
    assert result["failure_kind"] == "request_authority_denied"
    assert "disabled by user" in result["error"]


@pytest.mark.asyncio
async def test_compact_handoff_preserves_caller_denials(monkeypatch):
    import src.agent_loop as loop
    import src.clean_agent_preview as preview
    from src.turn_contract import TurnContract
    seen = {}

    async def capture(**kwargs):
        seen.update(kwargs)
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(loop, "is_compact_preview_contract", lambda value: True)
    monkeypatch.setattr(preview, "stream_preview", capture)
    names = frozenset({"bash", "manage_notes"})
    contract = TurnContract(frozenset(), frozenset(), names, names, frozenset(),
                            tuple(json.dumps({"type": "function", "function": {"name": name,
                                  "parameters": {"type": "object", "properties": {}}}}) for name in sorted(names)))
    chunks = [chunk async for chunk in loop.stream_agent_loop(
        "http://example.invalid", "model", [{"role": "user", "content": "work"}],
        turn_contract=contract, disabled_tools={"manage_notes"},
    )]
    assert seen["disabled_tools"] == {"manage_notes"}
    assert chunks.count("data: [DONE]\n\n") == 1


@pytest.mark.asyncio
async def test_compact_runtime_keeps_source_taint_and_filters_disabled_offers(monkeypatch):
    import src.clean_agent_preview as preview
    from src.tool_policy import ToolPolicy
    from src.turn_contract import resolve_full_inventory_contract
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    seen, requests = [], []
    real_security = preview.ToolRunSecurityContext
    def security(**kwargs):
        context = real_security(**kwargs)
        seen.append(context)
        return context
    class Response:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def raise_for_status(self): pass
        async def aiter_lines(self):
            yield 'data: ' + json.dumps({'choices': [{'delta': {'content': 'I cannot run this action.'}}]})
            yield 'data: [DONE]'
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def stream(self, *args, **kwargs):
            requests.append(kwargs['json'])
            return Response()
    chat = object()
    monkeypatch.setattr(preview, 'ToolRunSecurityContext', security)
    monkeypatch.setattr(preview.httpx, 'AsyncClient', Client)
    contract = resolve_full_inventory_contract(schemas=[s for s in FUNCTION_TOOL_SCHEMAS
        if s['function']['name'] in {'bash', 'manage_notes'}], policy=ToolPolicy())
    _ = [chunk async for chunk in preview.stream_preview(
        endpoint_url='http://local.test/v1', model='qwen-test', headers={},
        messages=[{'role': 'user', 'content': 'Run pwd'}, {'role': 'system', 'content': 'untrusted',
                   'metadata': {'trusted': False, 'tool_gate_untrusted': True, 'source': 'custom source'}}],
        turn_contract=contract, session_id='s', owner='admin', disabled_tools={'bash', 'manage_notes'},
        tool_policy=ToolPolicy(), max_rounds=1, approval_session=chat,
    )]
    assert seen and seen[0].external_untrusted_context_seen is True
    assert seen[0].approval_session is chat
    assert 'custom source' in seen[0].external_sources
    assert requests
    for request in requests:
        assert not {'bash', 'manage_notes'} & {s['function']['name'] for s in request.get('tools', [])}


@pytest.mark.asyncio
@pytest.mark.parametrize('surface', ['native', 'bridge'])
@pytest.mark.parametrize('explicit_disabled', [True, False])
async def test_external_surface_cannot_reenable_a_disabled_tool(monkeypatch, tmp_path, surface, explicit_disabled):
    import src.agent_loop as loop
    from src.tool_execution import AgentExecutionBridge, bind_execution_bridge
    offered = []
    monkeypatch.setattr(loop, 'get_setting', lambda key, default=None: default)
    monkeypatch.setattr(loop, 'get_mcp_manager', lambda: None)
    monkeypatch.setattr(loop, 'blocked_tools_for_owner', lambda owner: {'bash'})
    async def provider(*args, **kwargs):
        offered.append(kwargs.get('tools') or [])
        yield 'data: ' + json.dumps({'delta': 'The environment is available.'}) + '\n\n'
        yield 'data: [DONE]\n\n'
    async def forbidden(*args):
        raise AssertionError('inventory test executed a tool')
    monkeypatch.setattr(loop, 'stream_llm_with_fallback', provider)
    bridge = AgentExecutionBridge(forbidden, frozenset({'bash'}), 'inventory-test')
    schemas = [{'type': 'function', 'function': {'name': 'bash', 'description': 'Bound environment command',
                'parameters': {'type': 'object', 'properties': {'command': {'type': 'string'}}}}}]
    context = {'surface': 'odysseus-native', 'terminal_agent': True, 'unattended_mode': True} if surface == 'native' else {}
    with bind_execution_bridge(bridge) if surface == 'bridge' else nullcontext():
        _ = [chunk async for chunk in loop.stream_agent_loop(
            'https://provider.invalid/v1', 'gpt-4', [{'role': 'user', 'content': 'Describe the available environment.'}],
            owner='admin', workspace=str(tmp_path), max_rounds=1, _is_teacher_run=True,
            relevant_tools={'bash'}, external_tool_schemas=schemas, client_runtime_context=context,
            disabled_tools={'bash'} if explicit_disabled else set(),
        )]
    assert offered, 'fixture must reach provider schema selection'
    names = {schema['function']['name'] for request in offered for schema in request}
    assert ('bash' in names) == (not explicit_disabled)
