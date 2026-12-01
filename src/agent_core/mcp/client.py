"""
MCP 客户端管理器。

管理多个 MCP Server 连接，并提供远程工具调用能力。
外部 stdio MCP（如 Tavily、Discourse）通过进程内共享池复用子进程；本地 mcp_server.py 仍独占连接。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import AsyncExitStack
from typing import Any, Dict, List, Optional

from agent_core.config import MCPConfig, MCPServerConfig
from agent_core.tools.base import ToolResult

from .http_transport import connect_http_mcp_with_retries
from .pool import get_shared_mcp_pool, should_pool_mcp_server
from .proxy_tool import MCPProxyTool
from .stdio_transport import MCPServerRuntime, connect_stdio_mcp_with_retries

logger = logging.getLogger(__name__)

# OpenAI / DeepSeek 等端点对 function.name 常要求 ^[a-zA-Z0-9_-]+$，不得含「.」。
_MCP_NAME_BAD_CHARS = re.compile(r"[^a-zA-Z0-9_-]+")


def mcp_openai_safe_local_name(local_prefix: str, remote_name: str) -> str:
    """
    生成本地注册用的 MCP 代理工具名，仅含 [a-zA-Z0-9_-]。

    使用「prefix__remote」双下划线分隔，与旧版「prefix.remote」对应。
    """

    def _seg(s: str) -> str:
        t = _MCP_NAME_BAD_CHARS.sub("_", (s or "").strip())
        t = re.sub(r"_+", "_", t).strip("_")
        return t or "x"

    a, b = _seg(local_prefix), _seg(remote_name)
    return f"{a}__{b}"


class MCPClientManager:
    """MCP 客户端连接与工具调用管理。"""

    def __init__(self, config: MCPConfig):
        self._config = config
        self._exit_stack = AsyncExitStack()
        self._server_stacks: List[AsyncExitStack] = []
        self._server_stacks_by_name: Dict[str, Any] = {}
        self._servers: Dict[str, MCPServerRuntime] = {}
        self._proxy_tools: List[MCPProxyTool] = []
        self._connected = False
        self._pooled_release_keys: List[str] = []
        self._pool_key_by_server: Dict[str, str] = {}

    def _alloc_proxy_local_name(self, local_prefix: str, remote_name: str) -> str:
        base = mcp_openai_safe_local_name(local_prefix, remote_name)
        name = base
        n = 2
        while any(t.name == name for t in self._proxy_tools):
            name = f"{base}__{n}"
            n += 1
        return name

    async def connect(self) -> None:
        """连接所有启用的 MCP Server，并构建代理工具。"""
        if self._connected:
            return

        try:
            from mcp import ClientSession, StdioServerParameters  # noqa: F401
            from mcp.client.stdio import stdio_client  # noqa: F401
        except ImportError as e:
            raise RuntimeError(
                "未安装 mcp 依赖，请先执行: source init.sh（或 uv sync --all-groups）"
            ) from e

        pool = get_shared_mcp_pool()

        for server in self._config.servers:
            if not server.enabled:
                continue
            if getattr(server, "location", "local") != "local":
                continue
            if getattr(server, "attach_on", "boot") != "boot":
                continue
            if server.transport == "stdio":
                if not (server.command or "").strip():
                    continue
            elif server.transport in {"streamable_http", "sse"}:
                if not (server.url or "").strip():
                    continue
            else:
                continue

            await self._connect_one_server(server, pool=pool)

        self._connected = True
        if self._servers:
            logger.info(
                "MCP connect done: %d server(s) ready, %d tool(s)",
                len(self._servers),
                len(self._proxy_tools),
            )
        else:
            logger.warning("MCP connect done: no servers available (all failed or disabled)")

    async def connect_server(self, server_name: str) -> List[MCPProxyTool]:
        """Incrementally connect one local MCP server and return new proxy tools."""
        name = (server_name or "").strip()
        server = next((s for s in self._config.servers if s.name == name), None)
        if server is None:
            raise ValueError(f"未知 MCP server: {name}")
        if getattr(server, "location", "local") != "local":
            raise ValueError(f"MCP server {name} 不是 location=local，不能本机 connect_server")
        if not server.enabled:
            raise ValueError(f"MCP server {name} 未启用")
        if name in self._servers:
            return self.get_proxy_tools_for(name)

        try:
            from mcp import ClientSession, StdioServerParameters  # noqa: F401
            from mcp.client.stdio import stdio_client  # noqa: F401
        except ImportError as e:
            raise RuntimeError(
                "未安装 mcp 依赖，请先执行: source init.sh（或 uv sync --all-groups）"
            ) from e

        before = {t.name for t in self._proxy_tools}
        await self._connect_one_server(server, pool=get_shared_mcp_pool())
        if name in self._servers:
            self._connected = True
        return [t for t in self._proxy_tools if t.name not in before]

    async def disconnect_server(self, server_name: str) -> List[str]:
        """Disconnect one local MCP server and remove its proxy tools."""
        name = (server_name or "").strip()
        removed = [t.name for t in self._proxy_tools if t.server_name == name]
        self._proxy_tools = [t for t in self._proxy_tools if t.server_name != name]
        pool_key = self._pool_key_by_server.pop(name, None)
        if pool_key:
            if pool_key in self._pooled_release_keys:
                self._pooled_release_keys.remove(pool_key)
            await get_shared_mcp_pool().release(pool_key)
        self._servers.pop(name, None)
        exclusive_stack = self._server_stacks_by_name.pop(name, None)
        if exclusive_stack is not None:
            if exclusive_stack in self._server_stacks:
                self._server_stacks.remove(exclusive_stack)
            await exclusive_stack.aclose()
        return removed

    def get_proxy_tools_for(self, server_name: str) -> List[MCPProxyTool]:
        name = (server_name or "").strip()
        return [t for t in self._proxy_tools if t.server_name == name]

    async def _connect_one_server(self, server: MCPServerConfig, *, pool: Any) -> None:
        if should_pool_mcp_server(server):
            pooled = await pool.acquire(server)
            if pooled is None:
                return
            pool_key, runtime, tool_metas = pooled
            self._servers[server.name] = runtime
            self._pool_key_by_server[server.name] = pool_key
            self._pooled_release_keys.append(pool_key)

            for remote_name, description, input_schema in tool_metas:
                local_prefix = server.tool_name_prefix or server.name
                local_name = self._alloc_proxy_local_name(
                    str(local_prefix), str(remote_name)
                )

                self._proxy_tools.append(
                    MCPProxyTool(
                        manager=self,
                        local_name=local_name,
                        server_name=server.name,
                        remote_name=remote_name,
                        description=description,
                        input_schema=input_schema,
                    )
                )
            return

        if server.transport in {"streamable_http", "sse"}:
            connected = await connect_http_mcp_with_retries(server)
        else:
            connected = await connect_stdio_mcp_with_retries(server)
        if connected is None:
            return
        attempt_stack, runtime = connected
        self._servers[server.name] = runtime

        try:
            tool_resp = await asyncio.wait_for(
                runtime.session.list_tools(),
                timeout=server.init_timeout_seconds,
            )
        except Exception as exc:
            logger.warning(
                "MCP server %s list_tools failed (skipping): %s (%s)",
                server.name,
                type(exc).__name__,
                exc,
            )
            await attempt_stack.aclose()
            del self._servers[server.name]
            return

        tools = getattr(tool_resp, "tools", []) or []
        for tool in tools:
            remote_name = getattr(tool, "name", "")
            if not remote_name:
                continue
            local_prefix = server.tool_name_prefix or server.name
            local_name = self._alloc_proxy_local_name(
                str(local_prefix), str(remote_name)
            )

            self._proxy_tools.append(
                MCPProxyTool(
                    manager=self,
                    local_name=local_name,
                    server_name=server.name,
                    remote_name=remote_name,
                    description=getattr(tool, "description", "") or "MCP 远程工具",
                    input_schema=getattr(tool, "inputSchema", None)
                    or getattr(tool, "input_schema", None)
                    or {"type": "object", "properties": {}},
                )
            )

        self._server_stacks.append(attempt_stack)
        self._server_stacks_by_name[server.name] = attempt_stack

    def get_proxy_tools(self) -> List[MCPProxyTool]:
        """获取已构建的 MCP 代理工具列表。"""
        return list(self._proxy_tools)

    async def call_tool(
        self,
        server_name: str,
        remote_tool_name: str,
        arguments: Dict[str, Any],
    ) -> ToolResult:
        """调用指定 MCP Server 的远程工具。"""
        runtime = self._servers.get(server_name)
        if runtime is None:
            return ToolResult(
                success=False,
                error="MCP_SERVER_NOT_FOUND",
                message=f"MCP Server 不存在或未连接: {server_name}",
            )

        timeout_seconds = (
            runtime.config.call_timeout_seconds or self._config.call_timeout_seconds
        )
        pool_key = self._pool_key_by_server.get(server_name)

        async def _invoke():
            return await runtime.session.call_tool(
                remote_tool_name, arguments=arguments
            )

        try:
            pool = get_shared_mcp_pool()
            if pool_key:
                async with pool.locked_session_call(pool_key):
                    result = await asyncio.wait_for(
                        _invoke(),
                        timeout=timeout_seconds,
                    )
            else:
                result = await asyncio.wait_for(
                    _invoke(),
                    timeout=timeout_seconds,
                )
            return self._convert_call_result(result)
        except asyncio.TimeoutError:
            return ToolResult(
                success=False,
                error="MCP_TOOL_TIMEOUT",
                message=f"MCP 工具调用超时: {server_name}.{remote_tool_name}",
                metadata={"timeout_seconds": timeout_seconds},
            )
        except Exception as e:
            return ToolResult(
                success=False,
                error="MCP_TOOL_CALL_FAILED",
                message=f"MCP 工具调用失败: {server_name}.{remote_tool_name}: {str(e)}",
            )

    async def close(self) -> None:
        """关闭所有 MCP 连接。"""
        if (
            not self._connected
            and not self._pooled_release_keys
            and not self._server_stacks
            and not self._servers
        ):
            return
        pool = get_shared_mcp_pool()
        for key in list(self._pooled_release_keys):
            try:
                await pool.release(key)
            except Exception as exc:
                logger.warning("MCP pool release failed for %s: %s", key[:12], exc)
        self._pooled_release_keys.clear()
        self._pool_key_by_server.clear()

        for stack in list(self._server_stacks):
            try:
                await stack.aclose()
            except Exception as exc:
                logger.warning("MCP server stack aclose failed: %s", exc)
        self._server_stacks.clear()
        self._server_stacks_by_name.clear()
        try:
            await self._exit_stack.aclose()
        except Exception as exc:
            logger.warning("MCP exit_stack aclose failed: %s", exc)
        self._servers.clear()
        self._proxy_tools.clear()
        self._connected = False

    def _convert_call_result(self, call_result: Any) -> ToolResult:
        """将 MCP 工具调用结果转换为本地 ToolResult。"""
        is_error = bool(
            getattr(call_result, "isError", False)
            or getattr(call_result, "is_error", False)
        )
        content = getattr(call_result, "content", None)
        structured = getattr(call_result, "structuredContent", None) or getattr(
            call_result, "structured_content", None
        )

        text_parts: List[str] = []
        serialized_content = []
        if isinstance(content, list):
            for block in content:
                serialized = self._serialize(block)
                serialized_content.append(serialized)
                if isinstance(serialized, dict) and "text" in serialized:
                    text_parts.append(str(serialized.get("text", "")))
                elif isinstance(serialized, str):
                    text_parts.append(serialized)

        data: Any = structured if structured is not None else serialized_content
        message = "\n".join([t for t in text_parts if t]).strip()
        if not message:
            message = "MCP 工具执行失败" if is_error else "MCP 工具执行成功"

        return ToolResult(
            success=not is_error,
            data=data,
            message=message,
            error="MCP_TOOL_ERROR" if is_error else None,
        )

    def _serialize(self, obj: Any) -> Any:
        """尽量将对象转换为可 JSON 序列化结构。"""
        if obj is None:
            return None
        if isinstance(obj, (str, int, float, bool, list, dict)):
            return obj
        if hasattr(obj, "model_dump"):
            return obj.model_dump()
        if hasattr(obj, "dict"):
            return obj.dict()
        try:
            return json.loads(json.dumps(obj, default=str))
        except Exception:
            return str(obj)
