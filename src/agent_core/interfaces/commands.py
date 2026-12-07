"""Automation -> Core 命令模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict

from .models import AgentRunInput

# 统一约定：metadata 保留字段（由框架层写入/维护）
RESERVED_METADATA_KEYS = frozenset(
    {
        "session_id",
        "channel",
        "source",
        "request_id",
    }
)


@dataclass(frozen=True)
class InjectMessageCommand:
    """从外部通道注入消息。"""

    session_id: str
    input: AgentRunInput
    source: str = "external"
    metadata: Dict[str, Any] = field(default_factory=dict)
