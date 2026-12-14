"""Native in-process AgentCore runner executing directly on a child Thread."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from agent_core.config import get_config
from agent_core.kernel_interface import CoreProfile, KernelRequest
from system.automation.thread_coordinator import CommitPayload
from system.multi_agent.models import (
    ExternalAgentInfo,
    RunnerKind,
    SubagentOutcome,
)
from system.multi_agent.runners.base import RunnerContext

logger = logging.getLogger(__name__)

SUBAGENT_COMMUNICATION_TOOLS: tuple[str, ...] = (
    "send_message_to_agent",
    "reply_to_message",
    "list_agents",
    "wait_for_agent_message",
)

READ_ONLY_DENY_TOOLS: tuple[str, ...] = (
    "write_file",
    "modify_file",
    "delete_file",
    "switch_workspace",
    "memory_store",
    "memory_update",
    "add_event",
    "add_task",
    "update_event",
    "update_task",
    "delete_schedule_data",
    "create_scheduled_job",
    "delete_scheduled_job",
)


def _merge_allowed_tools(
    allowed_tools: Optional[list[str]],
    *,
    add_bash: bool = False,
) -> Optional[list[str]]:
    if allowed_tools is None:
        return None
    merged = list(allowed_tools)
    for name in SUBAGENT_COMMUNICATION_TOOLS:
        if name not in merged:
            merged.append(name)
    if add_bash and "bash" not in merged:
        merged.append("bash")
    return merged


def _build_subagent_profile(ctx: RunnerContext) -> CoreProfile:
    """Build a ``mode='sub'`` CoreProfile inheriting parent's OwnerContext & permissions."""
    cfg = ctx.config if ctx.config is not None else get_config()
    parent_entry = (
        ctx.core_pool.get_entry(ctx.parent_session_id)
        if ctx.core_pool is not None
        else None
    )
    parent_prof = getattr(parent_entry, "profile", None) if parent_entry is not None else None

    parent_deny: list[str] = []
    parent_allowed: Optional[list[str]] = None
    parent_template: Optional[str] = None
    allow_dangerous = False
    approval_bypass = False
    approvals_reviewer: Optional[str] = None
    bash_ws_admin = False
    allow_ws_switch = False
    perm_mode: Optional[str] = None
    canonical_frontend = (
        "shuiyuan"
        if (ctx.caller_channel_id or "").strip().lower() == "shuiyuan"
        else ("space" if ctx.owner_ref.startswith("s_") else "principal")
    )

    if parent_prof is not None:
        parent_deny = list(getattr(parent_prof, "deny_tools", None) or [])
        if getattr(parent_prof, "allowed_tools", None) is not None:
            parent_allowed = list(parent_prof.allowed_tools)
        parent_template = getattr(parent_prof, "tool_template", None)
        allow_dangerous = bool(getattr(parent_prof, "allow_dangerous_commands", False))
        approval_bypass = bool(getattr(parent_prof, "approval_bypass_enabled", False))
        approvals_reviewer = getattr(parent_prof, "approvals_reviewer", None)
        bash_ws_admin = bool(getattr(parent_prof, "bash_workspace_admin", False))
        allow_ws_switch = bool(getattr(parent_prof, "allow_workspace_switch", False))
        efn = getattr(parent_prof, "effective_permission_mode", None)
        perm_mode = efn() if callable(efn) else getattr(parent_prof, "mode", None)
        p_fe = str(getattr(parent_prof, "frontend_id", "") or "").strip()
        if p_fe in ("principal", "space", "shuiyuan"):
            canonical_frontend = p_fe

    # Tool whitelist intersection with parent's allowed_tools (if any)
    requested_allowed = ctx.spec.allowed_tools
    if parent_allowed is not None and requested_allowed is not None:
        effective_allowed: Optional[list[str]] = [
            t for t in requested_allowed if t in set(parent_allowed)
        ]
    elif requested_allowed is not None:
        effective_allowed = list(requested_allowed)
    else:
        effective_allowed = parent_allowed

    add_bash = bool(
        effective_allowed is not None and "bash" in set(effective_allowed)
    )
    final_allowed = _merge_allowed_tools(effective_allowed, add_bash=add_bash)

    default_iters = getattr(cfg.agent, "subagent_max_iterations", 15)
    max_iters = (
        int(ctx.spec.max_iterations)
        if ctx.spec.max_iterations is not None and int(ctx.spec.max_iterations) > 0
        else int(default_iters)
    )
    max_tokens = getattr(cfg.agent, "subagent_max_tokens", None)
    max_ctx_tokens = getattr(cfg.agent, "subagent_max_context_tokens", None)

    profile = CoreProfile.default_sub(
        allowed_tools=final_allowed,
        frontend_id=canonical_frontend,
        dialog_window_id=ctx.owner_ref,
        max_iterations_override=max_iters,
        max_total_tokens=max_tokens,
        max_context_tokens=max_ctx_tokens,
    )
    profile.deny_tools = list(parent_deny)
    profile.tool_template = parent_template
    profile.permission_mode = perm_mode  # type: ignore[assignment]
    profile.allow_dangerous_commands = allow_dangerous
    profile.approval_bypass_enabled = approval_bypass
    profile.approvals_reviewer = approvals_reviewer
    profile.bash_workspace_admin = bash_ws_admin
    profile.allow_workspace_switch = allow_ws_switch

    if ctx.spec.access_mode == "read_only":
        deny_set = set(profile.deny_tools)
        for tool_name in READ_ONLY_DENY_TOOLS:
            if tool_name not in deny_set:
                profile.deny_tools.append(tool_name)
                deny_set.add(tool_name)
        profile.allow_dangerous_commands = False
        profile.approval_bypass_enabled = False
        profile.bash_workspace_admin = False
        profile.allow_workspace_switch = False
    return profile


def _format_initial_prompt(ctx: RunnerContext) -> str:
    mode_line = (
        "- 访问模式：read_only（技术层只读限制，禁止修改/写入/删除文件或状态）。\n"
        if ctx.spec.access_mode == "read_only"
        else ""
    )
    header = (
        f"[系统说明] 你是一个运行在子 Thread 上的子任务 Agent。\n"
        f"- 你的 Thread ID: {ctx.child_thread_id}\n"
        f"- 你的 Session ID: {ctx.child_session_id}\n"
        f"- 父会话 Session ID: {ctx.parent_session_id}\n"
        f"{mode_line}"
        f"- 规则：完成任务后直接输出最终结果作为本轮回复，系统会自动把结果投递给父 Thread，**不要**额外调用 `send_message_to_agent` 汇报完成。\n"
        f"- 仅在任务中途确实需要向父会话或兄弟子任务提问/协作时，才调用 `send_message_to_agent`。\n"
    )
    parts = [header]
    if ctx.spec.context and ctx.spec.context.strip():
        parts.append(f"[背景上下文]\n{ctx.spec.context.strip()}\n")
    parts.append(f"[任务]\n{ctx.spec.task.strip()}")
    return "\n".join(parts)


class NativeRunner:
    """Runs macchiatoBot's native AgentCore directly on ``thread:{owner_ref}:{child_tid}``."""

    kind: RunnerKind = "native"

    def __init__(self) -> None:
        self._active_sessions: dict[str, tuple[str, Any]] = {}

    async def _inherit_parent_remote_workspace(
        self, ctx: RunnerContext, profile: CoreProfile
    ) -> tuple[bool, Optional[str], str]:
        """If parent has an active remote workspace, open a matching handle for the child session."""
        from agent_core.remote.workspace_state import (
            activate_remote_workspace,
            get_remote_workspace_state,
            release_remote_workspace,
        )

        parent_remote = get_remote_workspace_state(ctx.parent_session_id)
        if parent_remote is None or not getattr(parent_remote, "is_active", False):
            return False, None, ""
        try:
            from agent_core.remote.worker_registry import get_remote_worker_registry

            registry = get_remote_worker_registry()
            if not registry.is_connected(parent_remote.login):
                return False, None, ""
            opened = await registry.open_workspace(
                login=parent_remote.login,
                session_id=ctx.child_session_id,
                requested_path=parent_remote.requested_path,
                profile=parent_remote.profile,
            )
            child_state = activate_remote_workspace(
                session_id=ctx.child_session_id,
                login=parent_remote.login,
                requested_path=parent_remote.requested_path,
                resolved_path=opened.resolved_path,
                device_label=opened.device_label,
                profile=parent_remote.profile,
                ttl_seconds=None,
            )
            notice = ""
            try:
                from agent_core.remote.skills_index import (
                    refresh_remote_skills_best_effort,
                )
                from agent_core.remote.workspace_notice import (
                    format_remote_workspace_switch_notice,
                )

                await refresh_remote_skills_best_effort(
                    session_id=ctx.child_session_id, login=parent_remote.login
                )
                notice = format_remote_workspace_switch_notice(
                    child_state, reason="activated"
                )
            except Exception:
                logger.debug(
                    "NativeRunner: remote skills/notice failed for child %s",
                    ctx.child_thread_id,
                    exc_info=True,
                )
            try:
                from agent_core.mcp.session_overlay import get_mcp_session_overlay

                if ctx.core_pool is not None:
                    agent = await ctx.core_pool.acquire(
                        ctx.child_session_id,
                        source=profile.frontend_id,
                        user_id=ctx.owner_ref,
                        profile=profile,
                        os_user=ctx.caller_os_user,
                        memory_owner_dir=ctx.caller_memory_dir,
                    )
                    await get_mcp_session_overlay().attach_remote_for_session(
                        session_id=ctx.child_session_id,
                        login=parent_remote.login,
                        agent=agent,
                    )
            except Exception:
                logger.debug(
                    "NativeRunner: remote MCP attach skipped for child %s",
                    ctx.child_thread_id,
                    exc_info=True,
                )
            return True, parent_remote.login, notice
        except Exception as exc:
            logger.warning(
                "NativeRunner: inherit parent remote workspace failed (child=%s): %s",
                ctx.child_thread_id,
                exc,
            )
            release_remote_workspace(ctx.child_session_id)
            return False, None, ""

    async def _cleanup_remote_workspace(
        self, child_session_id: str, remote_login: Optional[str]
    ) -> None:
        from agent_core.remote.workspace_state import release_remote_workspace

        try:
            from agent_core.mcp.session_overlay import get_mcp_session_overlay

            await get_mcp_session_overlay().detach_all_remote(child_session_id)
        except Exception:
            logger.debug("NativeRunner: detach remote MCP failed", exc_info=True)
        if remote_login:
            try:
                from agent_core.remote.worker_registry import get_remote_worker_registry

                await get_remote_worker_registry().close_workspace(
                    login=remote_login, session_id=child_session_id
                )
            except Exception:
                logger.debug("NativeRunner: close remote workspace failed", exc_info=True)
        release_remote_workspace(child_session_id)

    async def _execute_turn(
        self, ctx: RunnerContext, prompt_text: str
    ) -> SubagentOutcome:
        if ctx.scheduler is None:
            return SubagentOutcome(
                status="failed",
                error="KernelScheduler 不可用，无法执行 Native subagent",
            )

        cfg = ctx.config if ctx.config is not None else get_config()
        timeout_s = float(
            ctx.spec.timeout_seconds
            if ctx.spec.timeout_seconds is not None and ctx.spec.timeout_seconds > 0
            else getattr(cfg.agent, "subagent_max_seconds", 600)
        )
        profile = _build_subagent_profile(ctx)
        remote_bound, remote_login, remote_notice = (
            await self._inherit_parent_remote_workspace(ctx, profile)
        )
        if remote_notice:
            prompt_text = f"{remote_notice}\n\n{prompt_text}"

        self._active_sessions[ctx.child_thread_id] = (
            ctx.child_session_id,
            ctx.scheduler,
        )

        recent_tools: list[dict[str, Any]] = []
        step_counter = [0]

        def _make_progress_hooks() -> Any:
            if ctx.on_progress is None:
                return None
            from agent_core.interfaces.models import AgentHooks

            cb = ctx.on_progress

            async def _on_trace(ev: dict[str, Any]) -> None:
                if not isinstance(ev, dict):
                    return
                ev_type = str(ev.get("type") or "").strip()
                name = str(ev.get("name") or ev.get("tool_name") or "").strip()
                if not name and ev_type not in ("tool_call", "tool_result"):
                    return
                step_counter[0] += 1
                status = "completed" if ev_type == "tool_result" else "in_progress"
                item = {
                    "title": name or ev_type,
                    "status": status,
                }
                recent_tools.append(item)
                if len(recent_tools) > 8:
                    del recent_tools[:-8]
                try:
                    await cb(
                        {
                            "phase": "running",
                            "step_count": step_counter[0],
                            "current_tool": item["title"],
                            "current_status": status,
                            "recent_tools": list(recent_tools),
                        }
                    )
                except Exception:
                    pass

            return AgentHooks(on_trace_event=_on_trace)

        # Attach parent_session_id / task_description metadata to CorePool entry if live
        def _build_metadata(
            *,
            turn_id: Optional[int] = None,
            base_seq: Optional[int] = None,
            commit_sink: Optional[list[CommitPayload]] = None,
        ) -> dict[str, Any]:
            md: dict[str, Any] = {
                "source": ctx.caller_channel_id or "cli",
                "user_id": ctx.owner_ref,
                "memory_owner": ctx.owner_ref,
                "parent_session_id": ctx.parent_session_id,
                "subagent_thread_id": ctx.child_thread_id,
                "_thread_store": ctx.thread_store,
                "_thread_id": ctx.child_thread_id,
                "_thread_owner_ref": ctx.owner_ref,
                "_thread_author_ref": ctx.owner_ref,
                "_thread_channel_id": ctx.caller_channel_id or "cli",
                "_thread_endpoint_id": f"subagent:{ctx.parent_thread_id}",
                "_subagent_parent_session_id": ctx.parent_session_id,
                "_subagent_task_description": ctx.spec.task,
            }
            hooks = _make_progress_hooks()
            if hooks is not None:
                md["_hooks"] = hooks
            if ctx.caller_os_user:
                md["_principal_os_user"] = ctx.caller_os_user
            if ctx.caller_memory_dir:
                md["_memory_owner_dir"] = ctx.caller_memory_dir
            if ctx.feishu_chat_id:
                md["feishu_chat_id"] = ctx.feishu_chat_id
            if turn_id is not None:
                md["_thread_turn_id"] = turn_id
            if base_seq is not None:
                md["_thread_base_seq"] = base_seq
            if commit_sink is not None:
                md["_thread_commit_sink"] = commit_sink
            return md

        try:
            if ctx.coordinator is not None:
                from agent_core.thread.models import TurnInput

                result_box: dict[str, Any] = {}

                async def _coord_runner(record: Any, base_seq: int) -> CommitPayload:
                    commit_sink: list[CommitPayload] = []
                    md = _build_metadata(
                        turn_id=record.turn_id,
                        base_seq=base_seq,
                        commit_sink=commit_sink,
                    )
                    req = KernelRequest.create(
                        text=prompt_text,
                        session_id=ctx.child_session_id,
                        frontend_id=profile.frontend_id,
                        priority=-1,
                        metadata=md,
                        profile=profile,
                    )
                    handle = await ctx.scheduler.submit(req)
                    res = await ctx.scheduler.wait_result(
                        handle, timeout_seconds=timeout_s
                    )
                    result_box["result"] = res
                    payload = commit_sink[-1] if commit_sink else None
                    if not isinstance(payload, CommitPayload):
                        from agent_core.thread.models import (
                            NewEvent,
                            ThreadCheckpoint,
                        )

                        out = str(getattr(res, "output_text", "") or "")
                        payload = CommitPayload(
                            events=[
                                NewEvent(
                                    kind="user_message",
                                    role="user",
                                    text=prompt_text,
                                    payload={"content": prompt_text},
                                    author_ref=ctx.owner_ref,
                                ),
                                NewEvent(
                                    kind="assistant_message",
                                    role="assistant",
                                    text=out,
                                    payload={"content": out},
                                    author_ref="assistant",
                                ),
                            ],
                            checkpoint=ThreadCheckpoint(
                                thread_id=ctx.child_thread_id,
                                upto_seq=base_seq,
                            ),
                            output_text=out,
                        )
                    return payload

                await asyncio.wait_for(
                    ctx.coordinator.submit(
                        ctx.thread_store,
                        ctx.child_thread_id,
                        TurnInput(text=prompt_text),
                        _coord_runner,
                        kind="subagent",
                        channel_id=ctx.caller_channel_id or "cli",
                        endpoint_id=f"subagent:{ctx.parent_thread_id}",
                        author_ref=ctx.owner_ref,
                        timeout_seconds=timeout_s + 15.0,
                    ),
                    timeout=timeout_s + 20.0,
                )
                res = result_box.get("result")
                out_text = str(getattr(res, "output_text", "") or "")
                return SubagentOutcome(status="completed", output_text=out_text)

            # Lightweight fallback when ThreadCoordinator is not wired (e.g. direct scheduler tests)
            md = _build_metadata()
            req = KernelRequest.create(
                text=prompt_text,
                session_id=ctx.child_session_id,
                frontend_id=profile.frontend_id,
                priority=-1,
                metadata=md,
                profile=profile,
            )
            handle = await ctx.scheduler.submit(req)
            res = await ctx.scheduler.wait_result(handle, timeout_seconds=timeout_s)
            out_text = str(getattr(res, "output_text", "") or "")
            return SubagentOutcome(status="completed", output_text=out_text)
        except (TimeoutError, asyncio.TimeoutError):
            try:
                await ctx.scheduler.cancel_session_tasks(ctx.child_session_id)
            except Exception:
                logger.debug(
                    "NativeRunner: cancel_session_tasks failed on timeout child=%s",
                    ctx.child_thread_id,
                    exc_info=True,
                )
            return SubagentOutcome(
                status="failed",
                error=f"子任务运行超过最大时长 {int(timeout_s)}s，已被强制终止",
            )
        except asyncio.CancelledError:
            try:
                await ctx.scheduler.cancel_session_tasks(ctx.child_session_id)
            except Exception:
                pass
            raise
        except Exception as exc:
            logger.warning(
                "NativeRunner: child thread %s failed: %s",
                ctx.child_thread_id,
                exc,
                exc_info=True,
            )
            return SubagentOutcome(status="failed", error=str(exc))
        finally:
            self._active_sessions.pop(ctx.child_thread_id, None)
            if remote_bound:
                await self._cleanup_remote_workspace(ctx.child_session_id, remote_login)
            # Evict child Core immediately after Thread commit: all durable state is in
            # threads.db and will be transparently restored on any future follow-up turn.
            if ctx.core_pool is not None:
                try:
                    await ctx.core_pool.evict(
                        ctx.child_session_id, shutdown=False, release_remote=False
                    )
                except Exception:
                    logger.debug(
                        "NativeRunner: evict child %s failed",
                        ctx.child_session_id,
                        exc_info=True,
                    )

    async def run(self, ctx: RunnerContext) -> SubagentOutcome:
        return await self._execute_turn(ctx, _format_initial_prompt(ctx))

    async def send_followup(
        self, ctx: RunnerContext, message: str
    ) -> SubagentOutcome:
        return await self._execute_turn(ctx, message)

    async def cancel(self, child_thread_id: str) -> bool:
        pair = self._active_sessions.get(child_thread_id)
        if pair is None:
            return False
        child_session_id, scheduler = pair
        try:
            return bool(await scheduler.cancel_session_tasks(child_session_id))
        except Exception:
            logger.debug(
                "NativeRunner: cancel failed for child=%s",
                child_thread_id,
                exc_info=True,
            )
            return False

    async def describe_agents(
        self, *, caller_role: str = "admin"
    ) -> list[ExternalAgentInfo]:
        _ = caller_role
        return []

    async def close(self) -> None:
        for tid in list(self._active_sessions):
            await self.cancel(tid)
