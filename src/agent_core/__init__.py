"""
Agent Core — 核心执行层。

包含 AgentCore、LLM 客户端、工具系统、上下文管理、记忆系统、内核协议（action/loader）。
顶层采用惰性导出，避免导入轻量原语（如 ``agent_core.thread.store``）时拉起整套运行时。
"""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AgentCore": (".agent.agent", "AgentCore"),
    "CoreSessionAdapter": (".adapters.core_session_adapter", "CoreSessionAdapter"),
    "ConversationContext": (".context", "ConversationContext"),
    "TimeContext": (".context", "TimeContext"),
    "get_time_context": (".context", "get_time_context"),
    "AgentHooks": (".interfaces", "AgentHooks"),
    "AgentRunInput": (".interfaces", "AgentRunInput"),
    "AgentRunResult": (".interfaces", "AgentRunResult"),
    "AgentSessionState": (".interfaces", "AgentSessionState"),
    "CoreEvent": (".interfaces", "CoreEvent"),
    "CoreSession": (".interfaces", "CoreSession"),
    "ExpireSessionCommand": (".interfaces", "ExpireSessionCommand"),
    "InjectMessageCommand": (".interfaces", "InjectMessageCommand"),
    "RESERVED_METADATA_KEYS": (".interfaces", "RESERVED_METADATA_KEYS"),
    "RunTurnCommand": (".interfaces", "RunTurnCommand"),
    "merge_run_metadata": (".interfaces", "merge_run_metadata"),
    "LLMClient": (".llm", "LLMClient"),
    "LLMResponse": (".llm", "LLMResponse"),
    "ToolCall": (".llm", "ToolCall"),
    "BaseTool": (".tools", "BaseTool"),
    "ToolDefinition": (".tools", "ToolDefinition"),
    "ToolParameter": (".tools", "ToolParameter"),
    "ToolRegistry": (".tools", "ToolRegistry"),
    "ToolResult": (".tools", "ToolResult"),
    "KernelAction": (".kernel_interface", "KernelAction"),
    "KernelEvent": (".kernel_interface", "KernelEvent"),
    "KernelRequest": (".kernel_interface", "KernelRequest"),
    "ReturnAction": (".kernel_interface", "ReturnAction"),
    "ToolCallAction": (".kernel_interface", "ToolCallAction"),
    "ToolResultEvent": (".kernel_interface", "ToolResultEvent"),
    "InternalLoader": (".kernel_interface", "InternalLoader"),
    "LLMPayload": (".kernel_interface", "LLMPayload"),
}

__all__ = list(_LAZY_EXPORTS.keys())


def __getattr__(name: str) -> Any:
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = spec
    mod = importlib.import_module(module_name, __name__)
    value = getattr(mod, attr_name)
    globals()[name] = value
    return value
