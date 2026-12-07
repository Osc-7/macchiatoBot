"""Streamable HTTP / SSE MCP config, env expansion, pooling, and reconnect tests."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from agent_core.config import MCPConfig, MCPServerConfig
from agent_core.mcp.client import MCPClientManager
from agent_core.mcp.http_transport import (
    ResilientHttpSessionManager,
    _SingleHttpOwner,
    expand_mcp_env_map,
    expand_mcp_env_str,
)
from agent_core.mcp.pool import (
    SharedMCPPool,
    mcp_pool_identity_key,
    reset_shared_mcp_pool_for_tests,
    should_pool_mcp_server,
)


def test_http_server_auto_infers_streamable_http_and_forbids_legacy_mcp_servers() -> None:
    cfg = MCPConfig.model_validate(
        {
            "enabled": True,
            "servers": [
                {
                    "name": "overleaf",
                    "url": "https://latexpro.sjtu.edu.cn/project/demo/mcp",
                    "headers": {"Authorization": "Bearer ${env:OVERLEAF_TOKEN}"},
                }
            ],
        }
    )
    assert len(cfg.servers) == 1
    srv = cfg.servers[0]
    assert srv.name == "overleaf"
    assert srv.transport == "streamable_http"
    assert srv.url == "https://latexpro.sjtu.edu.cn/project/demo/mcp"
    assert srv.headers["Authorization"] == "Bearer ${env:OVERLEAF_TOKEN}"
    assert should_pool_mcp_server(srv) is True

    with pytest.raises(ValidationError):
        MCPConfig.model_validate({"enabled": True, "mcpServers": {"overleaf": {"url": "https://x"}}})


def test_http_server_requires_url() -> None:
    with pytest.raises(ValidationError):
        MCPServerConfig(name="broken_http", transport="streamable_http", url=None)


def test_env_placeholder_supports_both_cursor_and_plain_syntax(monkeypatch) -> None:
    monkeypatch.setenv("OVERLEAF_TOKEN", "olp_secret_123")
    assert expand_mcp_env_str("Bearer ${env:OVERLEAF_TOKEN}") == "Bearer olp_secret_123"
    assert expand_mcp_env_str("Bearer ${OVERLEAF_TOKEN}") == "Bearer olp_secret_123"
    headers = {"Authorization": "Bearer ${env:OVERLEAF_TOKEN}"}
    expanded = expand_mcp_env_map(headers)
    assert expanded["Authorization"] == "Bearer olp_secret_123"
    # Original config dict remains unmutated
    assert headers["Authorization"] == "Bearer ${env:OVERLEAF_TOKEN}"


@pytest.mark.asyncio
async def test_http_pool_and_client_manager_connect(monkeypatch) -> None:
    monkeypatch.setenv("OVERLEAF_TOKEN", "olp_test")
    srv = MCPServerConfig(
        name="overleaf",
        url="https://latexpro.sjtu.edu.cn/project/demo/mcp",
        headers={"Authorization": "Bearer ${env:OVERLEAF_TOKEN}"},
        trust_env=False,
    )

    fake_session = SimpleNamespace(
        list_tools=AsyncMock(
            return_value=SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="list_files",
                        description="List project files",
                        inputSchema={"type": "object", "properties": {}},
                    )
                ]
            )
        ),
        call_tool=AsyncMock(
            return_value=SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(type="text", text="main.tex")],
                structuredContent=None,
            )
        ),
    )
    fake_handle = SimpleNamespace(aclose=AsyncMock())
    fake_runtime = SimpleNamespace(config=srv, session=fake_session)

    reset_shared_mcp_pool_for_tests()
    with patch(
        "agent_core.mcp.pool.connect_http_mcp_with_retries",
        new=AsyncMock(return_value=(fake_handle, fake_runtime)),
    ):
        mgr = MCPClientManager(MCPConfig(enabled=True, servers=[srv]))
        await mgr.connect()
        tools = mgr.get_proxy_tools()
        assert [t.name for t in tools] == ["overleaf__list_files"]
        res = await mgr.call_tool("overleaf", "list_files", {})
        assert res.success is True
        assert "main.tex" in res.message
        # Close from a separate task to verify cross-task teardown compatibility
        await asyncio.create_task(mgr.close())

    fake_handle.aclose.assert_awaited_once()
    assert len(mcp_pool_identity_key(srv)) == 64


@pytest.mark.asyncio
async def test_resilient_http_session_reconnects_on_closed_resource() -> None:
    srv = MCPServerConfig(
        name="overleaf",
        url="https://latexpro.sjtu.edu.cn/project/demo/mcp",
    )

    class ClosedResourceError(Exception):
        pass

    stop1 = asyncio.Event()
    task1 = asyncio.create_task(stop1.wait())
    sess1 = SimpleNamespace(
        call_tool=AsyncMock(side_effect=ClosedResourceError("stream closed"))
    )
    owner1 = _SingleHttpOwner(
        session=sess1, stop_event=stop1, runner_task=task1, server_name="overleaf"
    )

    stop2 = asyncio.Event()
    task2 = asyncio.create_task(stop2.wait())
    sess2 = SimpleNamespace(call_tool=AsyncMock(return_value="ok_after_reconnect"))
    owner2 = _SingleHttpOwner(
        session=sess2, stop_event=stop2, runner_task=task2, server_name="overleaf"
    )

    mgr = ResilientHttpSessionManager(srv, owner1)
    with patch(
        "agent_core.mcp.http_transport._spawn_http_owner_once",
        new=AsyncMock(return_value=owner2),
    ) as mock_spawn:
        with pytest.raises(ClosedResourceError):
            await mgr.call_tool("list_files", {})
        # 请求可能已经在服务端执行，断线后不重放。
        mock_spawn.assert_not_awaited()
        sess2.call_tool.assert_not_awaited()

    await mgr.aclose()
    assert task1.done()
    task2.cancel()
    await asyncio.gather(task2, return_exceptions=True)


def test_sanitize_mcp_call_arguments_strips_internal_fields() -> None:
    from agent_core.mcp.proxy_tool import sanitize_mcp_call_arguments

    raw = {
        "path": "resume-zh_CN.tex",
        "purpose": "read resume",
        "__execution_context__": {"user_message": "${env:OVERLEAF_TOKEN}"},
        "__require_purpose__": True,
    }
    cleaned = sanitize_mcp_call_arguments(
        raw, {"type": "object", "properties": {"path": {"type": "string"}}}
    )
    assert cleaned == {"path": "resume-zh_CN.tex"}
    # Keep purpose if remote schema explicitly defines it
    cleaned_with_purpose = sanitize_mcp_call_arguments(
        raw,
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "purpose": {"type": "string"}},
        },
    )
    assert cleaned_with_purpose == {"path": "resume-zh_CN.tex", "purpose": "read resume"}


@pytest.mark.asyncio
async def test_proxy_tool_server_name_items_and_disconnect() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from agent_core.config import MCPConfig
    from agent_core.mcp.client import MCPClientManager
    from agent_core.mcp.proxy_tool import MCPProxyTool
    from agent_core.tools.base import ToolResult
    from agent_core.tools.versioned_registry import VersionedToolRegistry

    called_args: list[dict] = []

    class _FakeManager:
        async def call_tool(self, *, server_name, remote_tool_name, arguments):
            called_args.append(dict(arguments))
            return ToolResult(success=True, message="ok", data=arguments)

    tool = MCPProxyTool(
        manager=_FakeManager(),
        local_name="srv__act",
        server_name="srv",
        remote_name="act",
        description="demo",
        input_schema={
            "type": "object",
            "properties": {
                "tags": {"type": "array", "items": {"type": "string"}},
                "purpose": {"type": "string"},
            },
            "required": ["tags"],
        },
    )
    assert tool.server_name == "srv"
    defn = tool.get_definition()
    tags_param = next(p for p in defn.parameters if p.name == "tags")
    assert tags_param.items == {"type": "string"}

    reg = VersionedToolRegistry()
    reg.register(tool)
    res = await reg.execute(
        "srv__act", tags=["a"], purpose="real business purpose for mcp"
    )
    assert res.success is True
    assert called_args == [{"tags": ["a"], "purpose": "real business purpose for mcp"}]

    mgr = MCPClientManager(MCPConfig())
    stack = MagicMock()
    stack.aclose = AsyncMock()
    mgr._proxy_tools.append(tool)
    mgr._servers["srv"] = MagicMock()
    mgr._server_stacks.append(stack)
    mgr._server_stacks_by_name["srv"] = stack

    assert len(mgr.get_proxy_tools_for("srv")) == 1
    removed = await mgr.disconnect_server("srv")
    assert removed == ["srv__act"]
    stack.aclose.assert_awaited_once()
    assert mgr.get_proxy_tools_for("srv") == []


def test_http_transport_url_redaction_html_error_and_remote_boot_validation() -> None:
    from agent_core.config import MCPServerConfig
    from agent_core.mcp.http_transport import (
        _MCPHttpHtmlResponseError,
        _is_reconnectable_transport_error,
        _redact_url_for_log,
    )

    assert (
        _redact_url_for_log("https://user:secret@mcp.example.com:8443/v1?apiKey=12345")
        == "https://mcp.example.com:8443/v1"
    )
    assert not _is_reconnectable_transport_error(_MCPHttpHtmlResponseError("502 html"))

    with pytest.raises(ValueError, match="attach_on=boot"):
        MCPServerConfig(name="r1", location="remote", attach_on="boot")
    # Omitting attach_on on remote still defaults to remote_use.
    r2 = MCPServerConfig(name="r2", location="remote")
    assert r2.attach_on == "remote_use"
