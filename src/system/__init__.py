"""
System 层 — 调度、会话管理、内核执行。

顶层采用惰性导出，避免导入轻量子包（如 ``system.automation.auth``）时拉起整套内核与工具栈。
"""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AgentKernel": (".kernel", "AgentKernel"),
    "CorePool": (".kernel", "CorePool"),
    "KernelRequest": (".kernel", "KernelRequest"),
    "KernelScheduler": (".kernel", "KernelScheduler"),
    "OutputBus": (".kernel", "OutputBus"),
    "AgentTask": (".automation", "AgentTask"),
    "AgentTaskQueue": (".automation", "AgentTaskQueue"),
    "AutomationCoreGateway": (".automation", "AutomationCoreGateway"),
    "AutomationIPCClient": (".automation", "AutomationIPCClient"),
    "AutomationIPCServer": (".automation", "AutomationIPCServer"),
    "AutomationRuntime": (".automation", "AutomationRuntime"),
    "AutomationScheduler": (".automation", "AutomationScheduler"),
    "IPCServerPolicy": (".automation", "IPCServerPolicy"),
    "SessionCutPolicy": (".automation", "SessionCutPolicy"),
    "SessionManager": (".automation", "SessionManager"),
    "SessionRegistry": (".automation", "SessionRegistry"),
    "UsageStatsDB": (".automation", "UsageStatsDB"),
    "default_socket_path": (".automation", "default_socket_path"),
    "get_runtime": (".automation", "get_runtime"),
    "get_usage_stats_db": (".automation", "get_usage_stats_db"),
    "reset_runtime": (".automation", "reset_runtime"),
    "set_usage_stats_db": (".automation", "set_usage_stats_db"),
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
