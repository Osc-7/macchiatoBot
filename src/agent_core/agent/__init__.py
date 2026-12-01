"""Agent 模块 - 主 Agent 循环实现。"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = ["AgentCore"]


def __getattr__(name: str) -> Any:
    if name == "AgentCore":
        value = importlib.import_module(".agent", __name__).AgentCore
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
