"""System prompt assembly for AgentCore."""

from __future__ import annotations

from typing import Any, List

from agent_core.memory import RecallResult
from agent_core.prompts.loader import PromptMode
from agent_core.prompts.loader import build_system_prompt as build_prompt
from agent_core.prompts.loader import get_recipe, resolve_skills_roots
from agent_core.remote.workspace_state import (
    get_remote_workspace_skills_index,
    get_remote_workspace_state,
)


def _format_topic_ts(created_at: str, tz_name: str) -> str:
    """把 entries 的 UTC ISO 时间格式化为本地 ``MM-DD HH:mm``（跨年带年份）。

    created_at 为空或解析失败时原样返回前 10 位，保证注入不因脏数据中断。
    """
    if not created_at:
        return ""
    try:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo

        dt = datetime.fromisoformat(created_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(ZoneInfo(tz_name))
        now = datetime.now(ZoneInfo(tz_name))
        if local.year != now.year:
            return local.strftime("%Y-%m-%d %H:%M")
        return local.strftime("%m-%d %H:%M")
    except Exception:
        return created_at[:10]


def _digest_section_lines(
    title: str,
    highlights: list | None,
    content_md: str | None,
    *,
    max_len: int = 800,
) -> list[str]:
    """Render one digest. Skip highlight bullets already present in the body."""
    lines = [title]
    content = (content_md or "").strip()
    extra: list[str] = []
    for item in (highlights or [])[:5]:
        text = str(item or "").strip()
        if not text:
            continue
        if text in content or f"- {text}" in content:
            continue
        extra.append(f"- {text}")
    lines.extend(extra)
    if content:
        excerpt = content if len(content) <= max_len else content[:max_len] + "\n..."
        if extra:
            lines.append("")
        lines.append(excerpt)
    return lines


def _visible_scopes(agent: Any) -> set:
    """返回当前 Core 可见的记忆 scope 集合；无 profile 时视为全部可见（向后兼容）。"""
    profile = getattr(agent, "_core_profile", None)
    if profile is None:
        return {"working", "long_term", "content", "chat"}
    scopes = getattr(profile, "visible_memory_scopes", None) or []
    return set(scopes)


def _loader_prompt_mode(agent: Any) -> PromptMode:
    """映射 CoreProfile.mode → build_system_prompt 的 mode。

    - full / sub：全量片段（identity、soul、Workspace 引导等）；子 Agent 与主会话一致。
    - background：minimal（time → safety → tools + 条件 runtime），省 token。
    """
    profile = getattr(agent, "_core_profile", None)
    if profile is None:
        return "full"
    m = getattr(profile, "mode", None) or "full"
    if m == "background":
        return "minimal"
    return "full"


def build_agent_system_prompt(agent: Any) -> str:
    """Build the current system prompt from agent runtime state.

    ``build_system_prompt`` 的 ``mode`` 由 ``CoreProfile.mode`` 决定：``full`` 与 ``sub`` 均用
    全量片段；仅 ``background`` 用 ``minimal``（无人设块与 Workspace 引导文件段）。

    工作记忆不再单独注入 system：会话状态即 ``ConversationContext.messages`` 滑动窗口
    （含 Kernel 折叠产生的 ``[会话进行中摘要]`` user 条）；长期记忆等仍见「# 记忆上下文」。
    """
    scopes = _visible_scopes(agent)

    turn_profile = getattr(agent, "_turn_profile", None)
    core_profile = getattr(agent, "_core_profile", None)
    recipe_key = (
        str(getattr(turn_profile, "prompt_recipe", "") or "").strip()
        or str(getattr(turn_profile, "channel_id", "") or "").strip()
        or str(getattr(core_profile, "frontend_id", "") or "").strip()
        or getattr(agent, "_source", "cli")
        or "cli"
    )
    recipe = get_recipe(recipe_key)
    session_id = getattr(agent, "_session_id", "") or ""
    remote_state = get_remote_workspace_state(session_id)
    remote_active = remote_state is not None
    remote_skills_index = (
        get_remote_workspace_skills_index(session_id) if remote_active else ""
    )

    skills_roots = None
    skills_override = None
    if remote_active:
        # Remote mode: never inject daemon-local skill index.
        skills_override = remote_skills_index or ""
    else:
        skills_roots = resolve_skills_roots(
            agent._config,
            source=getattr(agent, "_source", "cli") or "cli",
            user_id=getattr(agent, "_user_id", "root") or "root",
            profile=getattr(agent, "_core_profile", None),
            os_user=getattr(agent, "_os_user", None),
        )
    prompt = build_prompt(
        config=agent._config,
        has_web_extractor=agent._tool_registry.has("extract_web_content"),
        has_file_tools=agent._tool_registry.has("read_file"),
        mode=_loader_prompt_mode(agent),
        recipe=recipe,
        skills_roots=skills_roots,
        skills_index_override=skills_override,
    )

    # 标准 Agent 行为：full / sub 模式下在本地工作区自动加载 AGENTS.md / CLAUDE.md / .macchiato/rules / .cursor/rules 等规范。
    # 远程工作区激活时绝不注入本机工作区规则，避免上下文串台。
    if _loader_prompt_mode(agent) == "full" and not remote_active:
        try:
            from agent_core.prompts.workspace_rules import (
                format_workspace_rules_section,
                resolve_workspace_rule_roots_for_agent,
            )

            rule_roots = resolve_workspace_rule_roots_for_agent(agent)
            workspace_rules_section = format_workspace_rules_section(rule_roots)
        except Exception:
            workspace_rules_section = ""
        if workspace_rules_section:
            prompt += "\n\n" + workspace_rules_section

    if agent._memory_enabled:
        parts: List[str] = []
        # long_term: recent_topics + MEMORY.md
        if "long_term" in scopes:
            owner_id = None
            if getattr(agent, "_source", "") == "shuiyuan":
                # 水源多用户前端：按用户名拆分最近话题，避免不同源友的长期记忆串线
                owner_id = getattr(agent, "_user_id", None)
            recent_topics = agent._long_term_memory.get_recent_topics(
                agent._config.memory.recall_top_n,
                owner_id=owner_id,
            )
            if recent_topics:
                tz_name = (
                    getattr(getattr(agent._config, "time", None), "timezone", None)
                    or "Asia/Shanghai"
                )
                parts.append("## 最近话题")
                parts.append(
                    "（按时间从旧到新排列，越靠后越新；同一事项的状态以最新条目为准，"
                    "旧条目中未被新条目延续的待办/未决视为已失效）"
                )
                for topic in recent_topics:
                    ts_prefix = _format_topic_ts(topic.created_at, tz_name)
                    parts.append(f"- [{ts_prefix}] {topic.content}")
            md_content = agent._long_term_memory.read_memory_md()
            if md_content and len(md_content) > 50:
                inject_limit = getattr(
                    agent._config.memory, "memory_md_inject_chars", None
                )
                if inject_limit and len(md_content) > inject_limit:
                    excerpt = (
                        md_content[:inject_limit]
                        + "\n\n...（MEMORY.md 超出注入上限 "
                        + f"{inject_limit} 字符，其余内容需 read_file 查看全文）"
                    )
                else:
                    excerpt = md_content
                parts.append("\n## 核心记忆 (MEMORY.md)")
                parts.append(excerpt)
        # long_term / content: recall 结果
        if any(s in scopes for s in ("long_term", "content")):
            recall_ctx = getattr(agent, "_last_recall_result", RecallResult())
            recall_text = recall_ctx.to_context_string()
            if recall_text:
                parts.append(f"\n{recall_text}")
        if parts:
            prompt += "\n\n# 记忆上下文\n\n" + "\n".join(parts)

    # automation 摘要：仅注入给管理员或非多租户隔离会话，避免全局摘要泄漏给普通成员或群 Space
    digest_sections: List[str] = []
    daily_digest = None
    weekly_digest = None
    _digest_profile = getattr(agent, "_core_profile", None)
    _digest_uid = str(getattr(agent, "_user_id", "") or "")
    _allow_global_digest = True
    if _digest_uid.startswith(("p_", "s_")):
        _allow_global_digest = bool(
            _digest_profile is not None
            and getattr(_digest_profile, "bash_workspace_admin", False)
            and not _digest_uid.startswith("s_")
        )
    if recipe.include_digest and "long_term" in scopes and _allow_global_digest:
        try:
            from system.automation.repositories import (  # type: ignore[import]
                DigestRepository,
            )

            digest_repo = DigestRepository()
            daily_digest = digest_repo.latest("daily")
            weekly_digest = digest_repo.latest("weekly")
        except Exception:
            daily_digest = None
            weekly_digest = None

    if daily_digest is not None:
        digest_sections.extend(
            _digest_section_lines(
                "## 最近日摘要",
                daily_digest.highlights,
                daily_digest.content_md,
            )
        )

    if weekly_digest is not None:
        if digest_sections:
            digest_sections.append("")
        digest_sections.extend(
            _digest_section_lines(
                "## 最近周摘要",
                weekly_digest.highlights,
                weekly_digest.content_md,
            )
        )

    if recipe.include_digest and digest_sections:
        prompt += "\n\n# 自动化摘要\n\n" + "\n".join(digest_sections)

    profile = getattr(agent, "_core_profile", None)
    mode = getattr(profile, "mode", None) or "full"
    if mode != "background":
        goal_store = getattr(agent, "_goal_store", None)
        if goal_store is not None:
            goals_text = goal_store.to_prompt_string()
            if goals_text:
                prompt += "\n\n# 当前目标\n\n" + goals_text

    # 可变运行环境放在 system prompt 最后：daemon 事实、当前绑定、在线机器。
    # 主机名与路径在此现算，不写入 prompts/*.md。
    try:
        from agent_core.remote.workspace_switch import (
            format_runtime_environment_section,
        )

        runtime_section = format_runtime_environment_section(agent)
    except Exception:
        runtime_section = ""
    if runtime_section:
        prompt += "\n\n" + runtime_section

    has_any_tools = False
    try:
        has_any_tools = len(agent._tool_registry) > 0
    except Exception:
        has_any_tools = True
    if has_any_tools and mode != "background":
        prompt += (
            "\n\n每次工具调用都必须填写 purpose：用一句话说明这次调用要完成什么、依据是什么。"
            "不要写「调用工具」。"
        )
    return prompt
