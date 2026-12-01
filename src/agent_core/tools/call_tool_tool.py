"""
通用工具执行器。

用于在 search_tools 发现工具后，通过 name + arguments 统一执行。
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from agent_core.agent.tool_path_resolution import (
    apply_workspace_path_resolution_to_tool_args,
)
from agent_core.config import get_config

from .base import BaseTool, ToolDefinition, ToolParameter, ToolResult
from .versioned_registry import VersionedToolRegistry

# 由 AgentCore 注入，用于对内层工具名做与 Kernel 一致的 CoreProfile 校验
ProfileGetter = Optional[Callable[[], Any]]


class CallToolTool(BaseTool):
    """通过工具名动态调用工具。"""

    def __init__(
        self,
        registry: VersionedToolRegistry,
        profile_getter: ProfileGetter = None,
    ):
        self._registry = registry
        self._profile_getter = profile_getter

    @property
    def name(self) -> str:
        return "call_tool"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description="按工具名执行工具。通常先通过 search_tools 查询工具，再调用此工具执行。",
            parameters=[
                ToolParameter(
                    name="name",
                    type="string",
                    description=(
                        "目标工具名称，须与 ToolRegistry 中已注册名一致，例如 add_event、get_tasks；"
                        "MCP 工具一般为「前缀__远端名」（双下划线），如 tavily__tavily_search（取决于 mcp.servers 里 "
                        "的 name / tool_name_prefix）。"
                    ),
                    required=True,
                ),
                ToolParameter(
                    name="arguments",
                    type="object",
                    description="目标工具参数对象（JSON object）",
                    required=False,
                    default={},
                ),
            ],
            usage_notes=[
                "name 必须是已注册的工具名称。",
                "arguments 需符合目标工具参数定义，并且包含 purpose。",
            ],
            tags=["工具", "执行"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        name = str(kwargs.get("name", "")).strip()
        if not name:
            return ToolResult(
                success=False,
                error="INVALID_ARGUMENTS",
                message="name 不能为空",
            )

        arguments = kwargs.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return ToolResult(
                success=False,
                error="INVALID_ARGUMENTS",
                message="arguments 必须是对象",
            )

        if not self._registry.has(name):
            return ToolResult(
                success=False,
                error="TOOL_NOT_FOUND",
                message=(
                    f"工具 '{name}' 不存在或当前会话未启用"
                    "（有些工具只在特定工具模板/渠道下可用；先 search_tools 查一下再调用）"
                ),
            )

        if name == "call_tool":
            return ToolResult(
                success=False,
                error="RECURSIVE_CALL_TOOL",
                message="禁止通过 call_tool 递归调用 call_tool",
            )
        if self._profile_getter is not None:
            profile = self._profile_getter()
            if profile is not None and not profile.is_tool_allowed(name):
                return ToolResult(
                    success=False,
                    error="PERMISSION_DENIED",
                    message=(f"权限拒绝：工具 '{name}' 不在该 Core 的权限范围内"),
                )

        # 透传 __execution_context__，否则内层工具（如 create_subagent）无法获取
        # 调用方的 session_id，导致 parent_session_id 为空。
        exec_ctx = kwargs.get("__execution_context__")
        turn_profile = (
            exec_ctx.get("_turn_profile") if isinstance(exec_ctx, dict) else None
        )
        if turn_profile is not None:
            if name in getattr(turn_profile, "deny_tools_extra", frozenset()):
                return ToolResult(
                    success=False,
                    error="TURN_PROFILE_DENIED",
                    message=f"权限拒绝：当前入口不允许工具 '{name}'",
                )
            if getattr(turn_profile, "block_side_effects", False):
                from agent_core.thread.journal import tool_has_side_effect

                inner_tool = self._registry.get(name)
                inner_def = (
                    inner_tool.get_definition()
                    if inner_tool is not None
                    and callable(getattr(inner_tool, "get_definition", None))
                    else getattr(inner_tool, "definition", None)
                )
                if tool_has_side_effect(name, inner_def):
                    return ToolResult(
                        success=False,
                        error="SIDE_EFFECTS_BLOCKED",
                        message="权限拒绝：未绑定的外部身份不能执行副作用工具",
                    )
        require_inner = isinstance(exec_ctx, dict) and bool(
            exec_ctx.get("require_tool_purpose")
        )
        # 严禁信任模型在 arguments 中伪造的 __execution_context__ / __* 内部控制字段。
        arguments = {
            k: v for k, v in arguments.items() if not str(k).startswith("__")
        }
        ctx = dict(exec_ctx) if isinstance(exec_ctx, dict) else None
        if ctx is not None:
            inner_purpose = arguments.get("purpose")
            if isinstance(inner_purpose, str) and inner_purpose.strip():
                ctx["tool_purpose"] = inner_purpose.strip()
            arguments = {**arguments, "__execution_context__": ctx}
        if require_inner:
            arguments = {**arguments, "__require_purpose__": True}

        arguments = apply_workspace_path_resolution_to_tool_args(
            name, arguments, get_config()
        )

        if name == "switch_workspace":
            from agent_core.remote.workspace_switch import (
                kernel_admit_workspace_request,
            )

            denied = kernel_admit_workspace_request(arguments)
            if denied is not None:
                denied.metadata["_delegated_tool_name"] = name
                return denied

        result = await self._registry.execute(name, **arguments)
        result.metadata["_delegated_tool_name"] = name
        return result
