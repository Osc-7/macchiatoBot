"""
InternalLoader — 在每次 LLM 调用前，动态组装完整的请求 Payload。

对应架构图 Bottom Left 中 Loader 组件：
    Prompt | Context | Messages | Tool Result

职责边界：
- 以数据组装为主；Kimi Files API 上传在启用 ``vendor_files_api`` 时于 assemble 内发生
- 从 AgentCore 的公开属性读取状态，避免与 AgentCore 强耦合
- 由 AgentCore.run_loop() 在每次直接调用 LLM 前使用
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List

if TYPE_CHECKING:
    from agent_core.agent.agent import AgentCore

from agent_core.context.message_sanitize import normalize_tool_sequence

logger = logging.getLogger(__name__)


def _strip_orphan_tool_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Backward-compatible wrapper around the shared tool-sequence normalizer."""
    return normalize_tool_sequence(messages)[0]


@dataclass
class LLMPayload:
    """组装好的 LLM 请求 Payload，供 LLMClient 直接使用。"""

    system: str
    messages: List[Dict[str, Any]]
    tools: List[Dict[str, Any]]


class InternalLoader:
    """
    内部 Loader：从 AgentCore 状态组装 LLM 请求 Payload。

    类比 OS Kernel 在发起系统调用前的参数准备阶段，负责将：
    - Prompt（系统提示、记忆上下文、摘要）
    - Context（当前对话消息历史）
    - Tools（当前可见工具快照）
    打包成一次完整的 LLM 请求。
    """

    def assemble(self, agent: "AgentCore") -> LLMPayload:
        """
        从 AgentCore 状态动态组装 LLMPayload。

        每次 LLM 调用前调用，确保 Prompt/Context/Tools 都是最新状态。
        若 agent._core_profile 不为 None，则对工具列表进行用户态过滤（双重防御的第一层）。
        """
        system_prompt = agent._build_system_prompt()
        messages, repair_stats = normalize_tool_sequence(agent._context.get_messages())
        if any(repair_stats.values()):
            logger.warning(
                "InternalLoader: normalized tool sequence for session=%s stats=%s",
                getattr(agent, "_session_id", "?"),
                repair_stats,
            )

        # 注入待处理的多模态内容（图片/视频）
        if agent._pending_multimodal_items:
            messages = agent._append_pending_multimodal_messages(messages)
            agent._pending_multimodal_items.clear()

        try:
            caps_vision = bool(agent._llm_client.capabilities.vision)
            has_vision_provider = bool(agent._llm_client.vision_provider_name)
            vision_supported = caps_vision or not has_vision_provider
            enable_native_file_blocks = bool(
                getattr(agent._llm_client, "supports_native_file_blocks", False)
            )
            supported_file_mime_types = list(
                getattr(agent._llm_client.capabilities, "file_input_mime_types", ())
                or ()
            )
        except Exception:
            vision_supported = True
            enable_native_file_blocks = False
            supported_file_mime_types = []

        kimi_files = agent._build_kimi_files_client()
        if kimi_files is not None:
            from agent_core.agent.media_helpers import persist_kimi_ms_urls_in_context

            persist_kimi_ms_urls_in_context(
                agent._context.messages, kimi_files=kimi_files
            )

        from agent_core.agent.media_helpers import hydrate_messages_for_api

        messages = hydrate_messages_for_api(
            messages,
            current_turn_id=agent._current_turn_id,
            vision_supported=vision_supported,
            enable_native_file_blocks=enable_native_file_blocks,
            supported_file_mime_types=supported_file_mime_types,
            kimi_files=kimi_files,
        )

        # 工具快照：统一由工作集决定首轮暴露 + 后续 search_tools 扩展的可见集
        agent._last_snapshot = agent._working_set.build_snapshot(agent._tool_registry)
        tools = agent._last_snapshot.openai_tools
        visible_names: set = set(agent._last_snapshot.tool_names)

        # 用户态权限过滤：根据 CoreProfile 与每轮 TurnProfile 限制 LLM 可见的工具集
        profile = getattr(agent, "_core_profile", None)
        turn_profile = getattr(agent, "_turn_profile", None)
        deny_extra = (
            getattr(turn_profile, "deny_tools_extra", frozenset())
            if turn_profile is not None
            else frozenset()
        )
        block_side_effects = bool(
            getattr(turn_profile, "block_side_effects", False)
            if turn_profile is not None
            else False
        )
        registry = getattr(agent, "_tool_registry", None)

        def _is_visible_tool(name: str) -> bool:
            if not name:
                return False
            if profile is not None and not profile.is_tool_allowed(name):
                return False
            if deny_extra and name in deny_extra:
                return False
            if block_side_effects and name not in {"search_tools", "call_tool"}:
                from agent_core.thread.journal import tool_has_side_effect

                impl = registry.get(name) if registry is not None else None
                defn = (
                    impl.get_definition()
                    if impl is not None and callable(getattr(impl, "get_definition", None))
                    else getattr(impl, "definition", None)
                )
                if tool_has_side_effect(name, defn):
                    return False
            return True

        if profile is not None or deny_extra or block_side_effects:
            tools = [
                t
                for t in tools
                if _is_visible_tool(t.get("function", {}).get("name", ""))
            ]
            visible_names = {
                name for name in visible_names if _is_visible_tool(name)
            }

        agent._current_visible_tools = visible_names
        return LLMPayload(system=system_prompt, messages=messages, tools=tools)
