"""
AgentKernel — 纯 IO 调度器（工具执行 + 生命周期管理）。

类比操作系统内核的 syscall 处理器：
- AgentCore 持有 LLMClient，自主完成多轮 LLM 推理（类比 CPU 自执行）
- 系统调用类型：
    ToolCallAction        — IO 中断（工具执行）
    ReturnAction          — 进程退出（本轮处理完成）
    ContextOverflowAction — 上下文溢出信号（暂停 → 压缩 → 恢复）[KNL-004 实现]
    CoreStatsAction       — kill 前资源上报（由 kill() 方法驱动）

设计优势：
1. AgentCore 多轮推理无需 Kernel 上下文切换，自旋效率更高
2. 工具调用仍由 Kernel 统一执行，安全策略集中可控（KNL-005 加权限校验）
3. 计费/监控状态在 Core 内积累，由 Kernel 在 kill 时通过 CoreStatsAction 收集
4. 多 Agent 协作天然等价于工具调用，无需额外设计
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from agent_core.agent.tool_path_resolution import (
    apply_workspace_path_resolution_to_tool_args,
)
from agent_core.interfaces import AgentHooks, AgentRunResult
from agent_core.kernel_interface import (
    ContextOverflowAction,
    CoreStatsAction,
    KernelAction,
    ReturnAction,
    ToolCallAction,
    ToolResultEvent,
)
from system.kernel.summary_prompt import (
    COMPRESS_SUMMARY_USER_APPEND,
    SUMMARY_USER_APPEND,
    resolve_summary_system_message,
)

if TYPE_CHECKING:
    from agent_core.agent.agent import AgentCore

    # VersionedToolRegistry 由 system.tools 统一导出，避免直接依赖 agent_core.tools 装配细节
    from system.tools import VersionedToolRegistry

logger = logging.getLogger(__name__)


async def _emit_trace_hooks(hooks: Optional[AgentHooks], event: Dict[str, Any]) -> None:
    """与 AgentCore._emit_trace 一致：触发 on_trace_event（支持 sync/async）。"""
    if hooks is None or hooks.on_trace_event is None:
        return
    maybe = hooks.on_trace_event(event)
    if inspect.isawaitable(maybe):
        await maybe


class AgentKernel:
    """
    Agent 系统内核：纯 IO 调度器。

    只持有 ToolRegistry（工具执行权）。
    通过 async generator 协议驱动 AgentCore 的 run_loop()，
    响应系统调用：ToolCallAction / ReturnAction / ContextOverflowAction。
    通过 kill() 方法收集 CoreStatsAction 完成进程回收前的资源上报。

    LLM 推理、Prompt 组装、logging、tracing 全部由 AgentCore 内部完成。

    用法::

        kernel = AgentKernel(tool_registry)
        result = await kernel.run(agent_core, turn_id=1, hooks=hooks)
        stats  = await kernel.kill(agent_core)   # 回收前调用
    """

    def __init__(
        self,
        tool_registry: "VersionedToolRegistry",
        # 以下参数保留仅为向后兼容，不再使用
        llm_client: Any = None,
        loader: Any = None,
        session_logger: Any = None,
    ) -> None:
        self._tools = tool_registry

    async def run(
        self,
        agent: "AgentCore",
        turn_id: int = 0,
        hooks: Optional[AgentHooks] = None,
        on_signal: Optional[Callable[[], None]] = None,
        *,
        channel_metadata: Optional[Dict[str, Any]] = None,
    ) -> AgentRunResult:
        """
        驱动 AgentCore 的 run_loop()。

        channel_metadata: 来自 KernelRequest.metadata 的渠道字段（如 feishu_chat_id），
        会并入工具 __execution_context__，供 request_permission、ask_user 等推送到对应前端。

        响应的系统调用：
        - ToolCallAction        → 执行工具，结果 asend 回 Core
        - ReturnAction          → 终止，返回 AgentRunResult
        - ContextOverflowAction → 占位处理（KNL-004 实现完整逻辑）

        on_signal: 每次收到 ReturnAction 或 ToolCallAction 时调用，用于刷新 TTL 等。
        """
        from agent_core.remote.workspace_switch import bind_kernel_agent

        bind_kernel_agent(agent)
        gen = agent.run_loop(turn_id=turn_id, hooks=hooks)
        action: KernelAction = await gen.__anext__()
        tool_names_called: set[str] = set()

        def _maybe_touch() -> None:
            if on_signal:
                try:
                    on_signal()
                except Exception as exc:
                    logger.debug("AgentKernel.run: on_signal callback failed: %s", exc)

        while True:
            if isinstance(action, ReturnAction):
                _maybe_touch()
                meta: Dict[str, Any] = {"status": action.status}
                if tool_names_called:
                    meta["_tool_names_called"] = sorted(tool_names_called)
                return AgentRunResult(
                    output_text=action.message,
                    attachments=action.attachments,
                    metadata=meta,
                )

            elif isinstance(action, ToolCallAction):
                _maybe_touch()
                visible_tools = set(
                    getattr(agent, "_current_visible_tools", set()) or set()
                )
                if visible_tools and action.tool_name not in visible_tools:
                    from agent_core.tools.base import ToolResult as _ToolResult

                    denied_result = _ToolResult(
                        success=False,
                        data=None,
                        message=f"工具 '{action.tool_name}' 当前不在可见工作集中",
                        error="TOOL_NOT_VISIBLE",
                    )
                    action = await gen.asend(
                        ToolResultEvent(
                            tool_call_id=action.tool_call_id,
                            result=denied_result,
                        )
                    )
                    continue
                # 内核态权限校验（双重防御：InternalLoader 已在用户态过滤，此处强制兜底）
                profile = getattr(agent, "_core_profile", None)
                if profile is not None and not profile.is_tool_allowed(
                    action.tool_name
                ):
                    from agent_core.tools.base import ToolResult as _ToolResult

                    denied_result = _ToolResult(
                        success=False,
                        data=None,
                        message=f"权限拒绝：工具 '{action.tool_name}' 不在该 Core 的权限范围内",
                        error="PERMISSION_DENIED",
                    )
                    action = await gen.asend(
                        ToolResultEvent(
                            tool_call_id=action.tool_call_id,
                            result=denied_result,
                        )
                    )
                    continue

                turn_profile = getattr(agent, "_turn_profile", None)
                if turn_profile is not None and action.tool_name in getattr(
                    turn_profile, "deny_tools_extra", frozenset()
                ):
                    from agent_core.tools.base import ToolResult as _ToolResult

                    denied_result = _ToolResult(
                        success=False,
                        data=None,
                        message=f"权限拒绝：当前入口不允许工具 '{action.tool_name}'",
                        error="TURN_PROFILE_DENIED",
                    )
                    action = await gen.asend(
                        ToolResultEvent(
                            tool_call_id=action.tool_call_id,
                            result=denied_result,
                        )
                    )
                    continue

                # 优先使用 agent 自身的 per-session registry（已过 CoreProfile 过滤），
                # 避免 call_tool 通过全局 registry 绕过权限限制。
                agent_registry = getattr(agent, "_tool_registry", None) or self._tools
                parsed_args, parse_err = self._parse_arguments(action.arguments)
                # 展开 call_tool 内部目标工具，用于统一的 deny_tools_extra、block_side_effects 与 tool_journal。
                effective_tool_name = action.tool_name
                effective_tool_args: dict = (
                    dict(parsed_args) if isinstance(parsed_args, dict) else {}
                )
                if parse_err is None and isinstance(parsed_args, dict):
                    # 剥离模型可能伪造的顶层及嵌套 __* 内部控制字段
                    parsed_args = {
                        k: v
                        for k, v in parsed_args.items()
                        if not str(k).startswith("__")
                    }
                    if action.tool_name == "call_tool":
                        inner_name = str(parsed_args.get("name") or "").strip()
                        raw_inner_args = parsed_args.get("arguments")
                        if isinstance(raw_inner_args, dict):
                            clean_inner_args = {
                                k: v
                                for k, v in raw_inner_args.items()
                                if not str(k).startswith("__")
                            }
                            parsed_args["arguments"] = clean_inner_args
                        else:
                            clean_inner_args = {}
                        if inner_name == "call_tool":
                            from agent_core.tools.base import ToolResult as _ToolResult

                            denied_result = _ToolResult(
                                success=False,
                                data=None,
                                message="禁止通过 call_tool 递归调用 call_tool",
                                error="RECURSIVE_CALL_TOOL",
                            )
                            action = await gen.asend(
                                ToolResultEvent(
                                    tool_call_id=action.tool_call_id,
                                    result=denied_result,
                                )
                            )
                            continue
                        if inner_name:
                            effective_tool_name = inner_name
                            effective_tool_args = clean_inner_args
                            if (
                                turn_profile is not None
                                and inner_name
                                in getattr(turn_profile, "deny_tools_extra", ())
                            ):
                                from agent_core.tools.base import (
                                    ToolResult as _ToolResult,
                                )

                                denied_result = _ToolResult(
                                    success=False,
                                    data=None,
                                    message=f"权限拒绝：当前入口不允许调用工具 {inner_name}",
                                    error="TOOL_DENIED",
                                )
                                action = await gen.asend(
                                    ToolResultEvent(
                                        tool_call_id=action.tool_call_id,
                                        result=denied_result,
                                    )
                                )
                                continue

                tool_impl = agent_registry.get(effective_tool_name)
                tool_definition = (
                    tool_impl.get_definition()
                    if tool_impl is not None
                    and callable(getattr(tool_impl, "get_definition", None))
                    else getattr(tool_impl, "definition", None)
                )
                from agent_core.thread.journal import tool_has_side_effect

                is_side_effect = tool_has_side_effect(
                    effective_tool_name, tool_definition
                )
                if (
                    turn_profile is not None
                    and getattr(turn_profile, "block_side_effects", False)
                    and is_side_effect
                ):
                    from agent_core.tools.base import ToolResult as _ToolResult

                    denied_result = _ToolResult(
                        success=False,
                        data=None,
                        message="权限拒绝：未绑定的外部身份不能执行副作用工具",
                        error="SIDE_EFFECTS_BLOCKED",
                    )
                    action = await gen.asend(
                        ToolResultEvent(
                            tool_call_id=action.tool_call_id,
                            result=denied_result,
                        )
                    )
                    continue
                if parse_err is not None:
                    from agent_core.tools.base import ToolResult as _ToolResult

                    result = _ToolResult(
                        success=False,
                        error="INVALID_ARGUMENTS",
                        message=parse_err,
                        data=None,
                    )
                else:
                    try:
                        if action.tool_name == "switch_workspace":
                            from agent_core.remote.workspace_switch import (
                                kernel_admit_workspace_request,
                            )
                            from agent_core.tools.base import ToolResult as _ToolResult

                            denied = kernel_admit_workspace_request(parsed_args)
                            if isinstance(denied, _ToolResult):
                                result = denied
                                action = await gen.asend(
                                    ToolResultEvent(
                                        tool_call_id=action.tool_call_id,
                                        result=result,
                                    )
                                )
                                continue
                        # 注入执行上下文：让 bash / file_tools 等能感知当前 CoreProfile。
                        profile_mode = (
                            profile.effective_permission_mode()
                            if profile is not None
                            else "full"
                        )
                        source = getattr(agent, "_source", "")
                        user_id = getattr(agent, "_user_id", "")
                        bash_workspace_admin = bool(
                            getattr(profile, "bash_workspace_admin", False)
                        )
                        cfg = getattr(agent, "_config", None)
                        if cfg is not None:
                            from agent_core.agent.workspace_paths import (
                                is_bash_workspace_admin,
                            )

                            bash_workspace_admin = is_bash_workspace_admin(
                                cfg.command_tools,
                                source,
                                user_id,
                                profile,
                            )
                        frontend_id = (
                            str(getattr(turn_profile, "channel_id", "") or "").strip()
                            or (
                                str(getattr(profile, "frontend_id", "") or "").strip()
                                if profile is not None
                                else ""
                            )
                            or source
                            or "cli"
                        )
                        _ctx = {
                            "profile_mode": profile_mode,
                            "tool_template": (
                                getattr(profile, "tool_template", "default")
                                if profile is not None
                                else "default"
                            ),
                            "allow_dangerous_commands": (
                                getattr(profile, "allow_dangerous_commands", False)
                                if profile is not None
                                else False
                            ),
                            "approval_bypass_enabled": (
                                getattr(profile, "approval_bypass_enabled", False)
                                if profile is not None
                                else False
                            ),
                            "bash_workspace_admin": bash_workspace_admin,
                            "frontend_id": frontend_id,
                            "source": source,
                            "user_id": user_id,
                            "owner_ref": str(
                                getattr(agent, "_owner_ref", "") or user_id
                            ).strip(),
                            "os_user": str(getattr(agent, "_os_user", "") or "").strip(),
                            "memory_owner_dir": str(
                                getattr(agent, "_memory_owner_dir", "") or ""
                            ).strip(),
                            "session_id": getattr(agent, "_session_id", ""),
                            "parent_session_id": getattr(agent, "_parent_session_id", ""),
                            "_turn_profile": turn_profile,
                        }
                        _jmo = getattr(agent, "_job_memory_owner", None)
                        if _jmo:
                            _ctx["memory_owner"] = _jmo
                        if channel_metadata:
                            for _k in ("feishu_chat_id", "feishu_open_id"):
                                _v = channel_metadata.get(_k)
                                if _v is not None and str(_v).strip():
                                    _ctx[_k] = str(_v).strip()
                        from agent_core.permissions.auto_review import (
                            bind_review_chat,
                            build_review_snapshot,
                            consume_review_halt,
                            consume_review_notice,
                            reset_review_chat,
                            set_review_chat,
                        )

                        _ctx["turn_id"] = turn_id
                        _ctx["require_tool_purpose"] = True
                        _ctx["tool_purpose"] = str(parsed_args.get("purpose") or "").strip()
                        context = getattr(agent, "_context", None)
                        messages = (
                            getattr(context, "messages", None)
                            if context is not None
                            else None
                        )
                        _ctx["review_snapshot"] = build_review_snapshot(messages)
                        parsed_args["__execution_context__"] = _ctx
                        parsed_args["__require_purpose__"] = True
                        if effective_tool_name in {
                            "bash",
                            "read_file",
                            "write_file",
                            "modify_file",
                        }:
                            from agent_core.remote.workspace_state import (
                                resolve_remote_workspace_for_tool,
                            )
                            from agent_core.tools.base import ToolResult as _ToolResult

                            _, _rw_err, _rw_msg = await resolve_remote_workspace_for_tool(
                                str(_ctx.get("session_id") or "")
                            )
                            if _rw_err is not None:
                                result = _ToolResult(
                                    success=False,
                                    error=_rw_err,
                                    message=_rw_msg or "远程工作区不可用",
                                    metadata={"workspace_backend": "remote"},
                                )
                                action = await gen.asend(
                                    ToolResultEvent(
                                        tool_call_id=action.tool_call_id,
                                        result=result,
                                    )
                                )
                                continue
                        if cfg is not None:
                            parsed_args = apply_workspace_path_resolution_to_tool_args(
                                action.tool_name, parsed_args, cfg
                            )
                        perms = (
                            getattr(cfg, "permissions", None) if cfg is not None else None
                        )
                        profile_reviewer = (
                            getattr(profile, "approvals_reviewer", None)
                            if profile is not None
                            else None
                        )
                        if profile_reviewer in ("user", "auto_review"):
                            reviewer = profile_reviewer
                        else:
                            reviewer = (
                                getattr(perms, "approvals_reviewer", "user") or "user"
                            )
                        _ctx["approvals_reviewer"] = reviewer
                        from agent_core.permissions.review_gate import preview_review_gate

                        gate = preview_review_gate(
                            action.tool_name,
                            parsed_args,
                            _ctx,
                            registry=agent_registry,
                        )
                        _ctx["review_required"] = gate.required
                        _ctx["review_trigger"] = gate.trigger
                        await _emit_trace_hooks(
                            hooks,
                            {
                                "type": "tool_review_gate",
                                "turn_id": turn_id,
                                "tool_call_id": action.tool_call_id,
                                "name": action.tool_name,
                                "review_required": gate.required,
                                "review_trigger": gate.trigger,
                            },
                        )
                        chat_token = set_review_chat(
                            bind_review_chat(agent, cfg)
                            if reviewer == "auto_review"
                            else None
                        )
                        try:
                            from agent_core.thread.journal import (
                                finish_tool_journal,
                                replay_finished_tool,
                            )

                            replayed = None
                            try:
                                replayed = replay_finished_tool(
                                    agent, effective_tool_name, effective_tool_args
                                )
                            except Exception:
                                logger.debug(
                                    "AgentKernel: tool journal begin skipped tool=%s",
                                    action.tool_name,
                                    exc_info=True,
                                )
                            if replayed is not None:
                                result = replayed
                            else:
                                try:
                                    result = await agent_registry.execute(
                                        action.tool_name, **parsed_args
                                    )
                                except asyncio.CancelledError:
                                    interrupt_info = _ctx.get("_interrupt_info")
                                    recorder = getattr(
                                        agent, "record_tool_interrupt_info", None
                                    )
                                    if callable(recorder) and isinstance(
                                        interrupt_info, dict
                                    ):
                                        recorder(interrupt_info)
                                    raise
                                try:
                                    finish_tool_journal(agent, result)
                                except Exception:
                                    logger.debug(
                                        "AgentKernel: tool journal finish skipped tool=%s",
                                        action.tool_name,
                                        exc_info=True,
                                    )
                        finally:
                            reset_review_chat(chat_token)
                        if not isinstance(getattr(result, "metadata", None), dict):
                            result.metadata = {}
                        result.metadata["review_required"] = gate.required
                        result.metadata["review_trigger"] = gate.trigger
                        if consume_review_halt():
                            result.metadata["_halt_turn"] = True
                        notice = consume_review_notice()
                        if notice is not None:
                            result.metadata["review_decision"] = notice.decision
                            result.metadata["review_rationale"] = notice.rationale
                        tool_names_called.add(action.tool_name)
                        delegated = result.metadata.get("_delegated_tool_name")
                        if isinstance(delegated, str) and delegated:
                            tool_names_called.add(delegated)
                    except Exception as exc:
                        logger.exception(
                            "AgentKernel: tool call raised tool=%s call_id=%s",
                            action.tool_name,
                            action.tool_call_id,
                        )
                        from agent_core.tools.base import ToolResult as _ToolResult

                        result = _ToolResult(
                            success=False,
                            error="TOOL_CALL_FAILED",
                            message=(
                                f"工具 '{action.tool_name}' 的调用没有完成: {exc}"
                            ),
                        )
                action = await gen.asend(
                    ToolResultEvent(
                        tool_call_id=action.tool_call_id,
                        result=result,
                    )
                )

            elif isinstance(action, ContextOverflowAction):
                logger.info(
                    "AgentKernel: context overflow (tokens=%d, threshold=%d, session=%s), compressing…",
                    action.current_tokens,
                    action.threshold_tokens,
                    action.session_id,
                )
                from agent_core.kernel_interface import ContextCompressedEvent

                compressed_summary, messages_kept = await self.compress_context(agent)
                await _emit_trace_hooks(
                    hooks,
                    {
                        "type": "chat_history_summarized",
                        "message": "Chat History Summarized.",
                        "session_id": getattr(agent, "_session_id", "")
                        or action.session_id,
                        "messages_kept": messages_kept,
                        "current_tokens": action.current_tokens,
                        "threshold_tokens": action.threshold_tokens,
                        "had_summary": bool((compressed_summary or "").strip()),
                    },
                )
                action = await gen.asend(
                    ContextCompressedEvent(
                        compressed_summary=compressed_summary,
                        messages_kept=messages_kept,
                    )
                )

            elif isinstance(action, CoreStatsAction):
                # run_loop 中不应出现 CoreStatsAction，仅 run_loop_kill 会产生
                logger.warning("AgentKernel.run: unexpected CoreStatsAction, stopping")
                return AgentRunResult(
                    output_text="", metadata={"error": "unexpected_core_stats"}
                )

            else:
                logger.warning(
                    "AgentKernel: unknown action type %r, stopping", type(action)
                )
                return AgentRunResult(
                    output_text="", metadata={"error": "unknown_action"}
                )

    async def kill(self, agent: "AgentCore") -> CoreStatsAction:
        """
        向 Core 发出 Kill 指令，等待 CoreStatsAction 资源上报后返回。

        由 CorePool.evict() 调用，在 close() 之前执行。
        CorePool 拿到 CoreStatsAction 后再调用 SessionSummarizer.summarize_and_persist()。

        若 Core 不支持 run_loop_kill()（旧版兼容），返回空 CoreStatsAction。
        """
        run_loop_kill = getattr(agent, "run_loop_kill", None)
        if not callable(run_loop_kill):
            logger.warning(
                "AgentKernel.kill: agent does not support run_loop_kill, skipping"
            )
            return CoreStatsAction(session_id=getattr(agent, "_session_id", ""))

        try:
            gen = run_loop_kill()
            action = await gen.__anext__()
            if isinstance(action, CoreStatsAction):
                logger.debug(
                    "AgentKernel.kill: collected CoreStats session=%s turns=%d tokens=%d",
                    action.session_id,
                    action.turn_count,
                    action.token_usage.get("total_tokens", 0),
                )
                return action
            logger.warning("AgentKernel.kill: unexpected action type %r", type(action))
        except StopAsyncIteration:
            pass
        except Exception as exc:
            logger.warning("AgentKernel.kill: run_loop_kill failed: %s", exc)

        return CoreStatsAction(session_id=getattr(agent, "_session_id", ""))

    _SUMMARY_USER_PREFIX = "[会话进行中摘要]"

    @classmethod
    async def compress_context(
        cls,
        agent: "AgentCore",
        keep_recent_turns: Optional[int] = None,
    ) -> tuple[str, int]:
        """
        压缩对话上下文。可由 ``run()`` 内的 ContextOverflowAction 路径触发，
        也可由前端 ``/compress`` 命令路径主动触发——逻辑完全一致。

        1. 按 user 轮切分，保留最近 keep_recent_turns 轮；其余为待折叠段。
        2. 将待折叠段（含 assistant / tool / tool_result）原样交给 summary LLM，最后一条 user 为「请总结」。
        3. 若得到摘要：清空已折叠段，在 messages 里只留一条摘要 user，再拼上保留段；并写入 running_summary（checkpoint / 会话结束总结等元数据，不再单独注入主 system）。
        4. 若摘要失败：仅截断为保留段，不插入摘要消息。

        返回 (摘要文本, 压缩后 messages 条数)。
        """
        if keep_recent_turns is None:
            profile = getattr(agent, "_core_profile", None)
            keep_recent_turns = int(
                getattr(profile, "compress_keep_recent_turns", None)
                or getattr(
                    getattr(agent, "_config", None),
                    "compress_keep_recent_turns",
                    6,
                )
                or 6
            )
        ctx = getattr(agent, "_context", None)
        if ctx is None:
            return "", 0

        messages = ctx.get_messages()
        if len(messages) <= keep_recent_turns * 2:
            return "", len(messages)

        # 以 user 消息为轮次边界，保留最近 N 个完整轮次（可包含 assistant/tool 链）
        user_indices = [i for i, m in enumerate(messages) if m.get("role") == "user"]
        if len(user_indices) <= keep_recent_turns:
            return "", len(messages)
        split_idx = user_indices[-keep_recent_turns]
        old_messages = messages[:split_idx]
        new_messages = messages[split_idx:]

        # 剥离待折叠旧消息中的瞬态上下文包裹块（<shared-state*> / <memory-recall>），避免摘要套娃
        try:
            from agent_core.memory.live_state import strip_transient_context_blocks

            cleaned_old: list[dict[str, Any]] = []
            for m in old_messages:
                if m.get("role") == "user" and isinstance(m.get("content"), str):
                    stripped = strip_transient_context_blocks(m["content"])
                    cleaned_old.append({**m, "content": stripped or m["content"]})
                else:
                    cleaned_old.append(m)
            old_messages = cleaned_old
        except Exception:
            pass

        wm = getattr(agent, "_working_memory", None)
        fold_before = int(getattr(wm, "compression_round", 0) or 0) if wm else 0
        summary_text = await cls._summarize_messages(agent, old_messages)

        if summary_text.strip():
            # 压缩摘要为两节格式：[累计摘要] 留在上下文，[本段新增] 写入 recent_topic 章节
            cumulative, delta = cls._split_compress_summary(summary_text)
            summary_msg = {
                "role": "user",
                "content": (f"{cls._SUMMARY_USER_PREFIX}\n{cumulative}"),
            }
            ctx.messages = [summary_msg] + list(new_messages)
            if wm is not None:
                wm.running_summary = cumulative
                wm.compression_round = fold_before + 1
            cls._write_chapter_entry(agent, delta, round_no=fold_before + 1)
            cls._record_thread_fold(agent, summary_msg["content"], fold_before + 1)
        else:
            ctx.messages = list(new_messages)

        # 压缩后重置会话内 recall 去重集合与 LIVE_STATE 已读水位，使新窗口在下一轮自然对齐干净基线
        seen_keys = getattr(agent, "_seen_recall_keys", None)
        if isinstance(seen_keys, set):
            seen_keys.clear()
        t_store = getattr(agent, "_thread_store", None)
        t_id = getattr(agent, "_thread_id", None)
        if t_store is not None and t_id:
            try:
                t_store.update_thread_meta(str(t_id), {"seen_state_version": 0})
            except Exception:
                pass

        # 自动压缩路径与 /compress 一致：远程状态若仍有效，补一条切换提示。
        try:
            from agent_core.remote.workspace_notice import (
                reinject_remote_workspace_notice_if_active_async,
            )

            await reinject_remote_workspace_notice_if_active_async(agent)
        except Exception:
            pass

        # L2：压缩后保留段里的大 tool_result — scrub 超限 + 清扫陈旧
        shrink = getattr(agent, "_shrink_tool_results_before_llm", None)
        if callable(shrink):
            try:
                shrink()
            except Exception as exc:
                logger.warning(
                    "AgentKernel.compress_context: shrink tool_results failed: %s",
                    exc,
                )
        else:
            clearer = getattr(agent, "_maybe_clear_stale_tool_results", None)
            if callable(clearer):
                try:
                    clearer()
                except Exception as exc:
                    logger.warning(
                        "AgentKernel.compress_context: clear stale tool_results failed: %s",
                        exc,
                    )

        kept = len(ctx.messages)
        logger.info(
            "AgentKernel: compressed %d old messages → summary (%d chars), kept %d messages",
            len(old_messages),
            len(summary_text),
            kept,
        )
        return summary_text, kept

    @staticmethod
    def _split_compress_summary(text: str) -> tuple[str, str]:
        """拆分压缩摘要的 [累计摘要] / [本段新增] 两节；解析失败时两节均退回整段。"""
        import re

        m = re.search(r"\[累计摘要\]\s*(.*?)\[本段新增\]\s*(.*)", text, re.S)
        if not m:
            return text.strip(), text.strip()
        cumulative = m.group(1).strip()
        delta = m.group(2).strip()
        full = text.strip()
        return (cumulative or full), (delta or cumulative or full)

    @classmethod
    def _record_thread_fold(cls, agent: "AgentCore", summary: str, round_no: int) -> None:
        """Write the fold into the open turn buffer; only save standalone checkpoint when outside a turn."""
        buffer = getattr(agent, "_turn_buffer", None)
        if buffer is not None and hasattr(buffer, "add_fold"):
            try:
                buffer.add_fold(summary, round_no)
            except Exception as exc:
                logger.warning("AgentKernel: summary_fold buffer failed: %s", exc)
            # Do NOT overwrite committed ThreadCheckpoint mid-turn while _turn_buffer
            # is open (ctx.messages contains uncommitted user/tool messages from this turn).
            return
        store = getattr(agent, "thread_store", None)
        thread_id = getattr(agent, "thread_id", None)
        build = getattr(agent, "build_thread_checkpoint", None)
        if store is None or not thread_id or not callable(build):
            return
        try:
            store.save_checkpoint(thread_id, build())
        except Exception as exc:
            logger.warning("AgentKernel: early checkpoint failed: %s", exc)

    @classmethod
    def _write_chapter_entry(
        cls, agent: "AgentCore", delta: str, *, round_no: int
    ) -> None:
        """压缩成功后把「本段新增」写入 recent_topic 章节，并触发限格合并。

        仅 full 模式、非 cron 会话写入；QMD embed 走后台线程，不阻塞 turn。
        任何异常都只记日志，不影响压缩主流程。
        """
        try:
            if not getattr(agent, "_memory_enabled", False):
                return
            profile = getattr(agent, "_core_profile", None)
            if (getattr(profile, "mode", None) or "full") != "full":
                return
            session_id = getattr(agent, "_session_id", "") or ""
            if (
                session_id.startswith("cron:")
                or getattr(agent, "_thread_kind", None) == "cron"
            ):
                return
            mem_cfg = getattr(getattr(agent, "_config", None), "memory", None)
            if not getattr(mem_cfg, "recent_topic_write_on_compress", True):
                return
            ltm = getattr(agent, "_long_term_memory", None)
            if ltm is None or not delta.strip():
                return
            ltm.add_recent_topic(
                summary=delta.strip(),
                session_id=session_id,
                tags=["chapter", f"round:{round_no}"],
                defer_qmd=True,
            )
            ltm.merge_oldest_chapters(
                ltm.base_session_id(session_id),
                max_chapters=int(
                    getattr(mem_cfg, "recent_topic_max_chapters_per_base", 8) or 8
                ),
                merge_batch=int(getattr(mem_cfg, "recent_topic_merge_batch", 4) or 4),
            )
            ltm.embed_async()
        except Exception as exc:
            logger.warning("AgentKernel._write_chapter_entry failed: %s", exc)

    _SUMMARIZE_USER_APPEND = SUMMARY_USER_APPEND
    _COMPRESS_SUMMARIZE_USER_APPEND = COMPRESS_SUMMARY_USER_APPEND

    @staticmethod
    def _system_message_for_compression(agent: "AgentCore") -> str:
        """同 provider 时复用主对话 system prompt 命中缓存；独立 summary_model 时用精简摘要提示。"""
        return resolve_summary_system_message(agent)

    @staticmethod
    async def _summarize_messages(
        agent: "AgentCore",
        messages: list,
        *,
        user_append: Optional[str] = None,
    ) -> str:
        """待折叠段浅拷贝进 API messages（避免客户端就地改 dict 影响尚未替换的上下文），末尾追加「请总结」。"""
        llm = getattr(agent, "_summary_llm_client", None)
        if llm is None or not messages:
            return ""

        # 总结不继续对话：统一做结构归一化 + 多模态文本化，避免 orphan tool / media_ref
        # 在旁路请求里触发 provider 400。原消息列表不被修改。
        from agent_core.context.message_sanitize import prepare_messages_for_summary

        chat_messages, sanitize_stats = prepare_messages_for_summary(messages)
        if any(sanitize_stats.values()):
            logger.warning(
                "AgentKernel._summarize_messages: sanitized messages stats=%s",
                sanitize_stats,
            )
        if not chat_messages:
            return ""
        chat_messages.append(
            {
                "role": "user",
                "content": user_append or AgentKernel._COMPRESS_SUMMARIZE_USER_APPEND,
            }
        )

        system_message = AgentKernel._system_message_for_compression(agent)

        try:
            resp = await llm.chat(
                system_message=system_message,
                messages=chat_messages,
            )
            return (resp.content or "").strip() if resp else ""
        except Exception as exc:
            logger.warning("AgentKernel._summarize_messages: LLM call failed: %s", exc)
            return ""

    @staticmethod
    def _parse_arguments(arguments: Any) -> tuple[Dict[str, Any], Optional[str]]:
        """将工具参数统一解析为 dict。返回 (parsed_dict, None) 或 ({}, error_message)。"""
        if isinstance(arguments, dict):
            return arguments, None
        if isinstance(arguments, str):
            if not arguments.strip():
                return {}, "工具参数为空字符串"
            try:
                parsed = json.loads(arguments)
                if not isinstance(parsed, dict):
                    return {}, "工具参数必须是 JSON 对象"
                return parsed, None
            except (json.JSONDecodeError, ValueError):
                preview = arguments[:500] + (
                    "...(截断)" if len(arguments) > 500 else ""
                )
                return {}, f"工具参数 JSON 解析失败（可能为流式输出截断）: {preview}"
        return {}, "工具参数类型无效"
