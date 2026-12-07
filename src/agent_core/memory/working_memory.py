"""
工作记忆 - 会话内滑动窗口（ConversationContext.messages + token 估算）

折叠摘要以 ``[会话进行中摘要]`` user 消息存在于窗口内；``running_summary`` 仅作
checkpoint / 会话结束总结等元数据，不再单独注入主 system。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from agent_core.context.conversation import ConversationContext


def estimate_tokens(text: str) -> int:
    """粗略估算文本的 token 数（中文约 1.5 字/token，英文约 4 字符/token）。"""
    if not text:
        return 0
    chinese_chars = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    other_chars = len(text) - chinese_chars
    return int(chinese_chars / 1.5 + other_chars / 4) + 1


def estimate_messages_tokens(messages: List[Dict[str, Any]]) -> int:
    """估算消息列表的总 token 数。"""
    total = 0
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str):
            total += estimate_tokens(content)
        tool_calls = msg.get("tool_calls", [])
        if tool_calls:
            total += estimate_tokens(json.dumps(tool_calls, ensure_ascii=False))
        total += 4  # role/name overhead
    return total


class WorkingMemory:
    """
    滑动窗口与 token 估算。

    会话正文在 ``context.messages``；``running_summary`` 与 Kernel 压缩同步，供持久化等使用。
    """

    def __init__(
        self,
        context: ConversationContext,
        max_tokens: int = 8000,
    ):
        self._context = context
        self._max_tokens = max_tokens
        self._running_summary: Optional[str] = None
        # 已完成上下文自总结（折叠）的次数；供压缩提示与续写 bundle 元信息使用
        self._compression_round: int = 0

    @property
    def context(self) -> ConversationContext:
        return self._context

    @property
    def running_summary(self) -> Optional[str]:
        """与最近折叠摘要同步的文本（元数据）；主对话以 messages 为准。"""
        return self._running_summary

    @running_summary.setter
    def running_summary(self, value: Optional[str]) -> None:
        self._running_summary = value

    @property
    def compression_round(self) -> int:
        """已完成的自总结（上下文折叠）次数。"""
        return self._compression_round

    @compression_round.setter
    def compression_round(self, value: int) -> None:
        self._compression_round = max(0, int(value))

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    def get_current_tokens(self, actual_tokens: Optional[int] = None) -> int:
        """获取当前 token 数，优先使用 actual_tokens。"""
        if actual_tokens is not None and actual_tokens > 0:
            return actual_tokens
        return estimate_messages_tokens(self._context.get_messages())
