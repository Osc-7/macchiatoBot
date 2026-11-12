"""工具调用目的：schema 注入、校验，以及从参数里拆出。

purpose 只用于审计和越界审查时的声明意图。执行前会从参数中移除，
具体工具看不到这个字段。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional, Tuple

from agent_core.tools.base import ToolResult

PURPOSE_DESCRIPTION = (
    "这次调用要完成什么、依据是什么。一句话，须具体到对象和结果，"
    "不要只写「调用工具」。"
)

_GENERIC_PURPOSES = frozenset(
    {
        "调用工具",
        "使用工具",
        "执行工具",
        "调用该工具",
        "使用该工具",
        "执行该工具",
        "call tool",
        "tool call",
        "execute tool",
        "use tool",
    }
)

PURPOSE_MIN_CHARS = 4
PURPOSE_MAX_CHARS = 200


def normalize_purpose(value: Any) -> str:
    return str(value or "").strip()


def purpose_rejection_message(value: Any) -> Optional[str]:
    """返回拒绝原因；合格时返回 None。"""
    text = normalize_purpose(value)
    if not text:
        return "缺少 purpose：用一句话说明这次调用要完成什么、依据是什么"
    if len(text) < PURPOSE_MIN_CHARS:
        return "purpose 过短：用一句话写清对象和要得到的结果"
    if len(text) > PURPOSE_MAX_CHARS:
        return f"purpose 超过 {PURPOSE_MAX_CHARS} 字，请收成一句话"
    if text.lower() in _GENERIC_PURPOSES:
        return "purpose 需要说明具体目的，不能只写「调用工具」"
    return None


def purpose_from_arguments(arguments: Any) -> str:
    """从模型给出的 arguments（dict 或 JSON 字符串）取出 purpose。"""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments else {}
        except json.JSONDecodeError:
            return ""
    if isinstance(arguments, dict):
        return normalize_purpose(arguments.get("purpose"))
    return ""


def take_purpose(kwargs: Dict[str, Any]) -> Tuple[str, Optional[ToolResult]]:
    """弹出 purpose 与内部开关。需要校验且不合格时返回 ToolResult。"""
    require = bool(kwargs.pop("__require_purpose__", False))
    text = normalize_purpose(kwargs.pop("purpose", None))
    if not require:
        return text, None
    message = purpose_rejection_message(text)
    if message is None:
        return text, None
    return text, ToolResult(
        success=False,
        error="MISSING_PURPOSE",
        message=message,
        metadata={"purpose": text} if text else {},
    )


def attach_purpose(result: ToolResult, purpose: str) -> None:
    text = normalize_purpose(purpose)
    if not text:
        return
    if not isinstance(result.metadata, dict):
        result.metadata = {}
    result.metadata["purpose"] = text


def purpose_schema_property() -> Dict[str, Any]:
    return {"type": "string", "description": PURPOSE_DESCRIPTION}
