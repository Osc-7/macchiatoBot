"""Shared summary prompt fragments for kernel summarization paths."""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

STANDALONE_SUMMARY_SYSTEM_PROMPT = (
    "你是一个精准的对话摘要助手。请忠实归纳给定的对话历史，"
    "保留用户目标、偏好、关键事实、明确决定、当前进展、重要数据与待办事项；"
    "不要编造信息，不要输出寒暄或多余解释。"
)

SUMMARY_USER_APPEND = """Please summarize everything above. / 请总结上文内容。

请直接输出可用于后续对话延续的摘要正文：
- 保留用户目标、偏好、关键事实、明确决定、当前进展、工具结果中的重要数据、待办和未决问题。
- 压缩细枝末节，保留会影响后续判断的信息。
- 使用与对话一致的语言；不要寒暄，不要解释你在总结。"""

COMPRESS_SUMMARY_USER_APPEND = """Please summarize everything above. / 请总结上文内容。

上文是一次对话中被折叠的早期部分（开头可能带有一条 [会话进行中摘要]，那是更早内容的总结，属于已知背景）。
请输出两节，格式严格如下：

[累计摘要]
（截至目前全部内容的摘要，用于替换上文继续对话：保留用户目标、偏好、关键事实、明确决定、当前进展、工具结果中的重要数据、待办和未决问题；压缩细枝末节）

[本段新增]
（仅本次折叠段中相对 [会话进行中摘要] 之后新发生的事：新推进的工作、新结论、新决定、新的待办或状态变化；不重复已知背景；150 字以内）

使用与对话一致的语言；不要寒暄，不要解释你在总结。"""


def resolve_summary_system_message(agent: Any, summary_llm_client: Any = None) -> str:
    """
    选择摘要调用的 system_message：
    - 当摘要 client 与主对话 client 指向同一 provider 时，复用完整 system prompt 以命中前缀缓存；
    - 当配置了独立的 summary_model（不同 provider，无共享前缀缓存）时，使用轻量摘要 system prompt，
      避免每次摘要白烧大量人设/技能 token 或挤占小模型上下文窗口。
    """
    main_client = getattr(agent, "_llm_client", None)
    sum_client = (
        summary_llm_client
        if summary_llm_client is not None
        else getattr(agent, "_summary_llm_client", None)
    )
    main_prov = getattr(main_client, "active_provider_name", None)
    sum_prov = getattr(sum_client, "active_provider_name", None)
    if (
        isinstance(main_prov, str)
        and isinstance(sum_prov, str)
        and main_prov
        and sum_prov
        and main_prov != sum_prov
    ):
        return STANDALONE_SUMMARY_SYSTEM_PROMPT

    builder = getattr(agent, "_build_system_prompt", None)
    if callable(builder):
        try:
            return (builder() or "").strip()
        except Exception as exc:
            logger.warning(
                "resolve_summary_system_message: _build_system_prompt failed: %s", exc
            )
    return ""
