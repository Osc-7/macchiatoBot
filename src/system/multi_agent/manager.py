"""Thread-native SubagentManager orchestrating Native, Zed ACP, and A2A runners."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, Optional

from agent_core.config import Config, get_config
from system.automation.thread_session import (
    channel_of_thread_session,
    deliver_thread_inbox,
    feishu_chat_hint_for_thread_session,
    get_thread_coordinator,
    make_thread_session_id,
    parse_thread_session_id,
    resolve_thread_store,
    wake_thread_inbox_if_pending,
)
from system.multi_agent.models import (
    ExternalAgentInfo,
    RunnerKind,
    RunStatus,
    SubagentArtifact,
    SubagentHandle,
    SubagentOutcome,
    SubagentSpec,
    TERMINAL_RUN_STATUSES,
    WAITABLE_DONE_STATUSES,
)
from system.multi_agent.runners.a2a_runner import A2ARunner
from system.multi_agent.runners.acp_runner import ACPRunner
from system.multi_agent.runners.base import RunnerContext, SubagentRunner
from system.multi_agent.runners.native_runner import NativeRunner

if TYPE_CHECKING:
    from agent_core.thread.models import ThreadMeta
    from agent_core.thread.store import ThreadStore
    from system.automation.thread_coordinator import ThreadCoordinator
    from system.kernel.core_pool import CorePool
    from system.kernel.scheduler import KernelScheduler

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _role_allowed(caller_role: str, allowed_roles: list[str]) -> bool:
    role = (caller_role or "user").strip().lower()
    allowed = [str(r).strip().lower() for r in (allowed_roles or []) if str(r).strip()]
    if not allowed:
        return role == "admin"
    return "*" in allowed or role in allowed


def _format_smart_preview(
    text: str,
    *,
    child_thread_id: str,
    inline_limit: int = 2500,
    edge_chars: int = 1200,
) -> tuple[str, bool]:
    """Return ``(preview, was_truncated)`` keeping both head and tail so conclusions are never lost."""
    src = (text or "").strip()
    if len(src) <= inline_limit:
        return src, False
    omitted = len(src) - edge_chars * 2
    head = src[:edge_chars].rstrip()
    tail = src[-edge_chars:].lstrip()
    body = (
        f"{head}\n\n"
        f"…（中间省略 {omitted} 字符，完整内容请调用 "
        f"get_subagent_status(thread_id='{child_thread_id}', include_full_result=True)）…\n\n"
        f"{tail}"
    )
    return body, True


@dataclass
class _LiveRun:
    child_thread_id: str
    child_session_id: str
    parent_thread_id: str
    parent_session_id: str
    owner_ref: str
    runner: RunnerKind
    agent_name: Optional[str]
    task: Optional[asyncio.Task[None]] = None
    wake_on_complete: bool = True
    consumed_by_wait: bool = False
    cancelled_by_parent: bool = False
    batch_id: Optional[str] = None
    human_initiated: bool = False
    followup_prompt: Optional[str] = None
    progress: dict[str, Any] = field(default_factory=dict)
    last_progress_persist_monotonic: float = 0.0


@dataclass
class _BatchBarrier:
    batch_id: str
    parent_session_id: str
    parent_thread_id: str
    owner_ref: str
    child_ids: list[str]
    completed: dict[str, SubagentOutcome] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    finalized: bool = True
    notified: bool = False


class SubagentManager:
    """Daemon-wide manager for Thread-native subagents and external ACP/A2A runs.

    Every subagent task is stored as a durable child Thread (``kind='subagent'``)
    in the caller's ``ThreadStore``. Runtime execution is delegated to a pluggable
    :class:`SubagentRunner` (``native``, ``acp``, or ``a2a``).
    """

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        scheduler: Optional["KernelScheduler"] = None,
        coordinator: Optional["ThreadCoordinator"] = None,
        config: Optional[Config] = None,
    ) -> None:
        self._core_pool = core_pool
        self._scheduler = scheduler
        self._coordinator = coordinator
        self._config = config
        self._runners: dict[RunnerKind, SubagentRunner] = {}
        self._live: dict[str, _LiveRun] = {}
        self._waiters: dict[str, list[asyncio.Future[dict[str, Any]]]] = {}
        self._batches: dict[str, _BatchBarrier] = {}
        # Register built-in Native, Zed ACP, and Linux Foundation A2A runners
        self.register_runner(NativeRunner())
        self.register_runner(ACPRunner(config=config))
        self.register_runner(A2ARunner(config=config))

    def begin_batch(
        self,
        *,
        batch_id: str,
        parent_session_id: str,
        parent_thread_id: str,
        owner_ref: str,
    ) -> None:
        """Open a parallel batch barrier before spawning children so fast completions cannot race."""
        bid = str(batch_id or "").strip()
        if not bid:
            return
        self._batches[bid] = _BatchBarrier(
            batch_id=bid,
            parent_session_id=parent_session_id,
            parent_thread_id=parent_thread_id,
            owner_ref=owner_ref,
            child_ids=[],
            finalized=False,
        )

    async def finalize_batch(self, batch_id: str, child_ids: list[str]) -> None:
        bid = str(batch_id or "").strip()
        batch = self._batches.get(bid)
        if batch is None:
            return
        cleaned = [str(cid).strip() for cid in child_ids if str(cid).strip()]
        if not cleaned:
            self._batches.pop(bid, None)
            return
        batch.child_ids = cleaned
        batch.finalized = True
        if not batch.notified and all(cid in batch.completed for cid in batch.child_ids):
            batch.notified = True
            self._batches.pop(bid, None)
            await self._deliver_batch_inbox(batch)

    def register_batch(
        self,
        *,
        batch_id: str,
        parent_session_id: str,
        parent_thread_id: str,
        owner_ref: str,
        child_ids: list[str],
    ) -> None:
        """Register a parallel batch barrier so parent inbox wakes once when all children finish."""
        bid = str(batch_id or "").strip()
        cleaned = [str(cid).strip() for cid in child_ids if str(cid).strip()]
        if not bid or not cleaned:
            return
        self._batches[bid] = _BatchBarrier(
            batch_id=bid,
            parent_session_id=parent_session_id,
            parent_thread_id=parent_thread_id,
            owner_ref=owner_ref,
            child_ids=cleaned,
            finalized=True,
        )

    def _make_progress_callback(
        self, live: _LiveRun, store: "ThreadStore"
    ):
        async def _on_progress(payload: dict[str, Any]) -> None:
            if not isinstance(payload, dict):
                return
            snap = dict(payload)
            snap["updated_at"] = _utc_now()
            live.progress = snap
            now = time.monotonic()
            if now - live.last_progress_persist_monotonic >= 1.5:
                live.last_progress_persist_monotonic = now
                try:
                    store.update_thread_meta(live.child_thread_id, {"progress": snap})
                except Exception:
                    pass

        return _on_progress

    def notify_parent_query_from_child(
        self,
        *,
        child_session_id: str,
        parent_session_id: str,
        message_id: str,
        content: str,
    ) -> bool:
        """If parent is blocked inside ``wait_subagent`` waiting on this child, wake it immediately.

        Prevents deadlock when a running Native subagent sends a ``require_reply=True`` P2P
        query to its parent while the parent turn is suspended in ``wait_subagent``.
        """
        c_parsed = parse_thread_session_id(child_session_id)
        if c_parsed is None:
            return False
        owner_ref, child_tid = c_parsed
        live = self._live.get(child_tid)
        if live is None or live.parent_session_id != parent_session_id:
            return False
        waiters = self._waiters.pop(child_tid, [])
        if not waiters:
            return False
        store = resolve_thread_store(owner_ref)
        snapshot: dict[str, Any]
        if store is not None:
            try:
                snapshot = self.format_status_from_store(
                    store, child_tid, include_full_result=False
                )
            except Exception:
                snapshot = {"thread_id": child_tid, "subagent_id": child_tid}
        else:
            snapshot = {"thread_id": child_tid, "subagent_id": child_tid}
        snapshot["status"] = "waiting_parent_reply"
        snapshot["pending_query"] = {
            "message_id": message_id,
            "sender_session": child_session_id,
            "content": content,
        }
        woke = False
        for fut in waiters:
            if not fut.done():
                fut.set_result(snapshot)
                woke = True
        return woke

    def attach_runtime(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        scheduler: Optional["KernelScheduler"] = None,
        coordinator: Optional["ThreadCoordinator"] = None,
        config: Optional[Config] = None,
    ) -> None:
        if core_pool is not None:
            self._core_pool = core_pool
        if scheduler is not None:
            self._scheduler = scheduler
        if coordinator is not None:
            self._coordinator = coordinator
        if config is not None:
            self._config = config

    def register_runner(self, runner: SubagentRunner) -> None:
        self._runners[runner.kind] = runner

    def get_runner(self, kind: RunnerKind) -> Optional[SubagentRunner]:
        return self._runners.get(kind)

    @property
    def config(self) -> Config:
        return self._config if self._config is not None else get_config()

    def _effective_scheduler(self) -> Optional["KernelScheduler"]:
        if self._scheduler is not None:
            return self._scheduler
        if self._core_pool is not None:
            return getattr(self._core_pool, "_scheduler", None)
        return None

    def _effective_coordinator(self) -> Optional["ThreadCoordinator"]:
        if self._coordinator is not None:
            return self._coordinator
        return get_thread_coordinator()

    def _resolve_store(self, owner_ref: str) -> "ThreadStore":
        store = resolve_thread_store(owner_ref)
        if store is None:
            raise RuntimeError(
                f"无法为 owner_ref={owner_ref} 解析 ThreadStore（请确认守护进程 Thread 运行时已就绪）"
            )
        return store

    def resolve_runner_and_agent(
        self,
        *,
        runner: Optional[str] = None,
        agent_name: Optional[str] = None,
        caller_role: str = "user",
    ) -> tuple[RunnerKind, Optional[str]]:
        """Resolve (runner_kind, agent_name) and validate authorization for external agents."""
        req_runner = (runner or "").strip().lower() or None
        req_agent = (agent_name or "").strip() or None
        ma_cfg = self.config.multi_agent

        if req_runner is not None and req_runner not in ("native", "acp", "a2a"):
            raise ValueError(
                f"不支持的 runner={req_runner!r}，可选值为 native / acp / a2a"
            )

        if req_agent is None:
            if req_runner in ("acp", "a2a"):
                raise ValueError(
                    f"使用外部 {req_runner} runner 时必须指定已在 multi_agent.{req_runner}_agents 中配置的 agent 名称"
                )
            return "native", None

        in_acp = req_agent in ma_cfg.acp_agents
        in_a2a = req_agent in ma_cfg.a2a_agents

        if req_runner == "native":
            raise ValueError("native runner 不接受外部 agent 名称")

        if req_runner == "acp":
            if not in_acp:
                raise ValueError(f"未找到名为 {req_agent!r} 的 ACP Agent 配置")
            cfg = ma_cfg.acp_agents[req_agent]
            if not cfg.enabled:
                raise ValueError(f"ACP Agent {req_agent!r} 已被禁用")
            if not _role_allowed(caller_role, cfg.allowed_roles):
                raise PermissionError(
                    f"当前角色 {caller_role!r} 无权调用 ACP Agent {req_agent!r}"
                )
            if "acp" not in self._runners:
                raise RuntimeError("ACPRunner 尚未注册")
            return "acp", req_agent

        if req_runner == "a2a":
            if not in_a2a:
                raise ValueError(f"未找到名为 {req_agent!r} 的 A2A Agent 配置")
            cfg = ma_cfg.a2a_agents[req_agent]
            if not cfg.enabled:
                raise ValueError(f"A2A Agent {req_agent!r} 已被禁用")
            if not _role_allowed(caller_role, cfg.allowed_roles):
                raise PermissionError(
                    f"当前角色 {caller_role!r} 无权调用 A2A Agent {req_agent!r}"
                )
            if "a2a" not in self._runners:
                raise RuntimeError("A2ARunner 尚未注册")
            return "a2a", req_agent

        # runner omitted, infer from agent_name
        if in_acp and in_a2a:
            raise ValueError(
                f"agent={req_agent!r} 同时存在于 acp_agents 与 a2a_agents，请显式指定 runner='acp' 或 'a2a'"
            )
        if in_acp:
            return self.resolve_runner_and_agent(
                runner="acp", agent_name=req_agent, caller_role=caller_role
            )
        if in_a2a:
            return self.resolve_runner_and_agent(
                runner="a2a", agent_name=req_agent, caller_role=caller_role
            )
        raise ValueError(
            f"未找到名为 {req_agent!r} 的外部 Agent（请先用 list_agents(scope='external') 查看可用列表）"
        )

    def _resolve_caller_role(
        self, owner_ref: str, parent_session_id: str, explicit_role: Optional[str] = None
    ) -> str:
        if explicit_role and explicit_role.strip():
            return explicit_role.strip().lower()
        if self._core_pool is not None:
            entry = self._core_pool.get_entry(parent_session_id)
            if entry is not None:
                prof = getattr(entry, "profile", None)
                if getattr(prof, "bash_workspace_admin", False):
                    return "admin"
        try:
            from system.automation.auth.store import AuthStore, default_auth_db_path

            auth = AuthStore(default_auth_db_path())
            try:
                p = auth.get_principal(owner_ref)
                if p is not None and p.role:
                    return str(p.role).strip().lower()
            finally:
                auth.close()
        except Exception:
            pass
        return "user"

    def _resolve_owner_paths(
        self,
        owner_ref: str,
        parent_session_id: str,
        *,
        os_user: Optional[str] = None,
        memory_dir: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[str]]:
        resolved_os = (os_user or "").strip() or None
        resolved_mem = (memory_dir or "").strip() or None
        if (not resolved_os or not resolved_mem) and self._core_pool is not None:
            entry = self._core_pool.get_entry(parent_session_id)
            agent = getattr(entry, "agent", None) if entry is not None else None
            if agent is not None:
                if not resolved_os:
                    resolved_os = str(getattr(agent, "_os_user", "") or "").strip() or None
                if not resolved_mem:
                    resolved_mem = (
                        str(getattr(agent, "_memory_owner_dir", "") or "").strip() or None
                    )
        return resolved_os, resolved_mem

    async def spawn(
        self,
        parent_session_id: str,
        spec: SubagentSpec,
        *,
        caller_role: Optional[str] = None,
        caller_os_user: Optional[str] = None,
        caller_memory_dir: Optional[str] = None,
        caller_channel_id: Optional[str] = None,
        feishu_chat_id: Optional[str] = None,
        thread_store: Optional["ThreadStore"] = None,
    ) -> SubagentHandle:
        """Create a persistent child Thread and launch the selected runner asynchronously."""
        parsed = parse_thread_session_id(parent_session_id)
        if parsed is None:
            raise ValueError(
                f"父会话必须是 Thread 会话 (thread:{{owner}}:{{thread_id}})，实际为: {parent_session_id!r}"
            )
        owner_ref, parent_thread_id = parsed
        role = self._resolve_caller_role(owner_ref, parent_session_id, caller_role)
        runner_kind, agent_name = self.resolve_runner_and_agent(
            runner=spec.runner, agent_name=spec.agent_name, caller_role=role
        )
        runner = self._runners.get(runner_kind)
        if runner is None:
            raise RuntimeError(f"未注册 {runner_kind} runner")

        store = thread_store if thread_store is not None else self._resolve_store(owner_ref)
        os_user, mem_dir = self._resolve_owner_paths(
            owner_ref,
            parent_session_id,
            os_user=caller_os_user,
            memory_dir=caller_memory_dir,
        )
        channel = (
            (caller_channel_id or "").strip()
            or channel_of_thread_session(parent_session_id)
            or "cli"
        )
        chat_hint = feishu_chat_id or feishu_chat_hint_for_thread_session(
            parent_session_id
        )

        title = (
            (spec.title or "").strip()
            or (
                f"[{agent_name}] {spec.task.strip()[:48]}"
                if agent_name
                else spec.task.strip()[:60]
            )
            or "subagent"
        )
        initial_meta: dict[str, Any] = {
            "runner": runner_kind,
            "agent_name": agent_name,
            "run_status": "running",
            "task_description": spec.task.strip(),
            "result_text": None,
            "error": None,
            "artifacts": [],
            "created_at": _utc_now(),
            "completed_at": None,
            "external_session_id": None,
            "external_task_id": None,
            "external_endpoint": None,
            "cwd": spec.cwd,
            "access_mode": spec.access_mode,
            "batch_id": spec.batch_id,
            "turn_count": 1,
            "progress": {"phase": "starting", "step_count": 0, "updated_at": _utc_now()},
        }
        child_meta = store.create_thread(
            kind="subagent",
            title=title,
            parent_thread_id=parent_thread_id,
            meta=initial_meta,
        )
        child_tid = child_meta.thread_id
        child_sid = make_thread_session_id(owner_ref, child_tid)

        normalized_spec = SubagentSpec(
            task=spec.task,
            runner=runner_kind,
            agent_name=agent_name,
            context=spec.context,
            allowed_tools=spec.allowed_tools,
            max_iterations=spec.max_iterations,
            cwd=spec.cwd,
            timeout_seconds=spec.timeout_seconds,
            wake_on_complete=spec.wake_on_complete,
            title=title,
            access_mode=spec.access_mode,
            batch_id=spec.batch_id,
        )

        live = _LiveRun(
            child_thread_id=child_tid,
            child_session_id=child_sid,
            parent_thread_id=parent_thread_id,
            parent_session_id=parent_session_id,
            owner_ref=owner_ref,
            runner=runner_kind,
            agent_name=agent_name,
            wake_on_complete=spec.wake_on_complete,
            batch_id=spec.batch_id,
            progress=dict(initial_meta["progress"]),
        )
        ctx = RunnerContext(
            owner_ref=owner_ref,
            parent_session_id=parent_session_id,
            parent_thread_id=parent_thread_id,
            child_thread_id=child_tid,
            child_session_id=child_sid,
            thread_store=store,
            spec=normalized_spec,
            caller_role=role,
            caller_os_user=os_user,
            caller_memory_dir=mem_dir,
            caller_channel_id=channel,
            feishu_chat_id=chat_hint,
            core_pool=self._core_pool,
            scheduler=self._effective_scheduler(),
            coordinator=self._effective_coordinator(),
            config=self.config,
            on_progress=self._make_progress_callback(live, store),
        )

        self._live[child_tid] = live
        live.task = asyncio.create_task(
            self._run_lifecycle(live, runner, ctx, turn_seq=1),
            name=f"subagent-{runner_kind}-{child_tid[:10]}",
        )

        return SubagentHandle(
            thread_id=child_tid,
            session_id=child_sid,
            parent_thread_id=parent_thread_id,
            parent_session_id=parent_session_id,
            owner_ref=owner_ref,
            runner=runner_kind,
            agent_name=agent_name,
            status="running",
            access_mode=spec.access_mode,
        )

    async def _run_lifecycle(
        self,
        live: _LiveRun,
        runner: SubagentRunner,
        ctx: RunnerContext,
        *,
        turn_seq: int,
        followup_message: Optional[str] = None,
    ) -> None:
        outcome: SubagentOutcome
        try:
            if followup_message is None:
                outcome = await runner.run(ctx)
            else:
                outcome = await runner.send_followup(ctx, followup_message)
        except asyncio.CancelledError:
            outcome = SubagentOutcome(
                status="cancelled",
                error="子任务已取消",
            )
            self._persist_outcome(ctx.thread_store, live, outcome)
            if self._live.get(live.child_thread_id) is live:
                self._live.pop(live.child_thread_id, None)
            self._resolve_waiters(live.child_thread_id, ctx.thread_store)
            return
        except Exception as exc:
            logger.warning(
                "SubagentManager: runner=%s child=%s raised: %s",
                live.runner,
                live.child_thread_id,
                exc,
                exc_info=True,
            )
            outcome = SubagentOutcome(status="failed", error=str(exc))

        if live.cancelled_by_parent:
            outcome = SubagentOutcome(
                status="cancelled",
                output_text=outcome.output_text,
                error=outcome.error or "子任务已被父会话取消",
                external_session_id=outcome.external_session_id,
                external_task_id=outcome.external_task_id,
                external_endpoint=outcome.external_endpoint,
            )

        self._persist_outcome(ctx.thread_store, live, outcome)
        if self._live.get(live.child_thread_id) is live:
            self._live.pop(live.child_thread_id, None)
        woke_waiters = self._resolve_waiters(live.child_thread_id, ctx.thread_store)
        if woke_waiters:
            live.consumed_by_wait = True

        # Batch barrier handling (create_parallel_subagents(..., batch_wake_mode="all"))
        if live.batch_id and live.batch_id in self._batches:
            batch = self._batches[live.batch_id]
            label = f"{live.runner}:{live.agent_name}" if live.agent_name else live.runner
            batch.completed[live.child_thread_id] = outcome
            batch.labels[live.child_thread_id] = label
            if (
                batch.finalized
                and not batch.notified
                and batch.child_ids
                and all(cid in batch.completed for cid in batch.child_ids)
            ):
                batch.notified = True
                self._batches.pop(live.batch_id, None)
                if not live.consumed_by_wait and not live.cancelled_by_parent:
                    await self._deliver_batch_inbox(batch)
            return

        if live.human_initiated and not live.cancelled_by_parent:
            await self._deliver_human_followup_sync(live, outcome, turn_seq=turn_seq)
            return

        should_notify_parent = (
            live.wake_on_complete
            and not live.consumed_by_wait
            and not live.cancelled_by_parent
        )

        if should_notify_parent:
            await self._deliver_parent_inbox(live, outcome, turn_seq=turn_seq)

    def _persist_outcome(
        self,
        store: "ThreadStore",
        live: _LiveRun,
        outcome: SubagentOutcome,
    ) -> None:
        final_progress = dict(live.progress or {})
        final_progress["phase"] = outcome.status
        final_progress["updated_at"] = _utc_now()
        patch: dict[str, Any] = {
            "run_status": outcome.status,
            "result_text": outcome.output_text or None,
            "error": outcome.error,
            "artifacts": [a.to_dict() for a in (outcome.artifacts or [])],
            "completed_at": (
                _utc_now() if outcome.status in TERMINAL_RUN_STATUSES else None
            ),
            "progress": final_progress,
        }
        if outcome.external_session_id:
            patch["external_session_id"] = outcome.external_session_id
        if outcome.external_task_id:
            patch["external_task_id"] = outcome.external_task_id
        if outcome.external_endpoint:
            patch["external_endpoint"] = outcome.external_endpoint
        try:
            store.update_thread_meta(live.child_thread_id, patch)
        except Exception:
            logger.warning(
                "SubagentManager: failed to persist outcome for child=%s",
                live.child_thread_id,
                exc_info=True,
            )

    def _resolve_waiters(self, child_thread_id: str, store: "ThreadStore") -> bool:
        waiters = self._waiters.pop(child_thread_id, [])
        if not waiters:
            return False
        snapshot = self.format_status_from_store(
            store, child_thread_id, include_full_result=True
        )
        resolved_any = False
        for fut in waiters:
            if not fut.done():
                fut.set_result(snapshot)
                resolved_any = True
        return resolved_any

    async def _deliver_human_followup_sync(
        self, live: _LiveRun, outcome: SubagentOutcome, *, turn_seq: int
    ) -> None:
        """Passively sync a human right-sidebar follow-up into the parent Thread's inbox (wake=False)."""
        label = (
            f"{live.runner}:{live.agent_name}" if live.agent_name else live.runner
        )
        preview_src = (
            outcome.output_text.strip()
            if outcome.output_text
            else (outcome.error or "")
        )
        preview, _ = _format_smart_preview(
            preview_src,
            child_thread_id=live.child_thread_id,
            inline_limit=1600,
            edge_chars=750,
        )
        prompt_snip = (live.followup_prompt or "").strip()[:300]
        text = (
            f"[人工在子任务 {live.child_thread_id} ({label}) 补充了一轮交互]\n"
            f"人工追问：{prompt_snip}\n"
            f"子任务回复（{outcome.status}）：\n{preview or '（无正文）'}"
        )
        payload = {
            "subagent_id": live.child_thread_id,
            "thread_id": live.child_thread_id,
            "session_id": live.child_session_id,
            "runner": live.runner,
            "agent": live.agent_name,
            "status": outcome.status,
            "summary": preview,
            "text": text,
            "human_initiated": True,
            "artifact_count": len(outcome.artifacts or []),
        }
        dedupe_key = f"subagent:human:{live.child_thread_id}:t{turn_seq}:{outcome.status}"
        deliver_thread_inbox(
            live.parent_session_id,
            kind="subagent",
            payload=payload,
            wake=False,
            dedupe_key=dedupe_key,
            text=text,
        )

    async def _deliver_batch_inbox(self, batch: _BatchBarrier) -> None:
        """Deliver one consolidated wake event when all children in a parallel batch finish."""
        total = len(batch.child_ids)
        ok_cnt = sum(
            1
            for cid in batch.child_ids
            if batch.completed.get(cid) and batch.completed[cid].status == "completed"
        )
        lines = [f"[并行子任务批次完成（{ok_cnt}/{total} 成功）]"]
        for cid in batch.child_ids:
            out = batch.completed.get(cid)
            label = batch.labels.get(cid) or "subagent"
            if out is None:
                lines.append(f"- {cid} ({label}): 未知状态")
                continue
            raw = (out.output_text or "").strip() or (out.error or "")
            snip, _ = _format_smart_preview(
                raw, child_thread_id=cid, inline_limit=700, edge_chars=320
            )
            lines.append(f"- {cid} ({label}) [{out.status}]:\n{snip or '（无正文）'}")
        lines.append(
            "（如需任意子任务的完整输出或执行轨迹，请调用 get_subagent_status(thread_id=..., include_full_result=True, include_trace=True)）"
        )
        text = "\n".join(lines)
        payload = {
            "batch_id": batch.batch_id,
            "thread_ids": list(batch.child_ids),
            "status": "completed" if ok_cnt == total else "partial",
            "summary": f"并行批次 {ok_cnt}/{total} 完成",
            "text": text,
        }
        delivered = deliver_thread_inbox(
            batch.parent_session_id,
            kind="subagent",
            payload=payload,
            wake=True,
            dedupe_key=f"subagent_batch:{batch.batch_id}",
            text=text,
        )
        if delivered:
            wake_thread_inbox_if_pending(
                batch.parent_session_id,
                scheduler=self._effective_scheduler(),
                core_pool=self._core_pool,
                chat_id_hint=feishu_chat_hint_for_thread_session(
                    batch.parent_session_id
                ),
            )

    async def _deliver_parent_inbox(
        self, live: _LiveRun, outcome: SubagentOutcome, *, turn_seq: int
    ) -> None:
        label = (
            f"{live.runner}:{live.agent_name}" if live.agent_name else live.runner
        )
        preview_src = (
            outcome.output_text.strip()
            if outcome.output_text
            else (outcome.error or "")
        )
        preview, was_truncated = _format_smart_preview(
            preview_src, child_thread_id=live.child_thread_id
        )
        meta_bits: list[str] = []
        step_cnt = int((live.progress or {}).get("step_count") or 0)
        if step_cnt > 0:
            meta_bits.append(f"工具步数 {step_cnt}")
        perm_decs = (outcome.metadata or {}).get("permission_decisions") or []
        denied_cnt = sum(
            1 for p in perm_decs if isinstance(p, dict) and p.get("status") == "denied"
        )
        if denied_cnt > 0:
            meta_bits.append(f"拒权 {denied_cnt} 次")
        if outcome.artifacts:
            names = ", ".join(a.name for a in outcome.artifacts[:4] if a.name)
            meta_bits.append(f"产物: {names}" if names else f"产物 {len(outcome.artifacts)} 项")
        meta_line = f"[统计: {' | '.join(meta_bits)}]\n" if meta_bits else ""

        if outcome.status == "completed":
            tail_hint = (
                f"（输出已省略中间部分，如需全文或执行轨迹请调 get_subagent_status(thread_id='{live.child_thread_id}', include_full_result=True, include_trace=True)；"
                f"如需继续追问请调 send_message_to_agent）"
                if was_truncated
                else f"（如需查看工具轨迹请调 get_subagent_status(thread_id='{live.child_thread_id}', include_trace=True)；"
                f"如需继续追问请调 send_message_to_agent）"
            )
            text = (
                f"[子任务 {live.child_thread_id} ({label}) 完成]\n"
                f"{meta_line}"
                f"{preview}\n"
                f"{tail_hint}"
            )
        elif outcome.status == "waiting_input":
            text = (
                f"[子任务 {live.child_thread_id} ({label}) 等待输入]\n"
                f"{meta_line}"
                f"{preview}\n"
                f"（请调用 send_message_to_agent(target='{live.child_thread_id}', content=...) 回复该子任务以继续执行）"
            )
        else:
            text = (
                f"[子任务 {live.child_thread_id} ({label}) {outcome.status}]\n"
                f"{meta_line}"
                f"原因: {preview or '未知错误'}"
            )

        payload = {
            "subagent_id": live.child_thread_id,
            "thread_id": live.child_thread_id,
            "session_id": live.child_session_id,
            "runner": live.runner,
            "agent": live.agent_name,
            "status": outcome.status,
            "summary": preview[:240],
            "text": text,
            "artifact_count": len(outcome.artifacts or []),
        }
        dedupe_key = f"subagent:{live.child_thread_id}:t{turn_seq}:{outcome.status}"
        delivered = deliver_thread_inbox(
            live.parent_session_id,
            kind="subagent",
            payload=payload,
            wake=True,
            dedupe_key=dedupe_key,
            text=text,
        )
        if delivered:
            wake_thread_inbox_if_pending(
                live.parent_session_id,
                scheduler=self._effective_scheduler(),
                core_pool=self._core_pool,
                chat_id_hint=feishu_chat_hint_for_thread_session(
                    live.parent_session_id
                ),
            )

    def format_status_from_store(
        self,
        store: "ThreadStore",
        child_thread_id: str,
        *,
        include_full_result: bool = False,
        include_trace: bool = False,
    ) -> dict[str, Any]:
        meta = store.get_thread(child_thread_id)
        if meta is None:
            raise KeyError(f"未找到子 Thread: {child_thread_id}")
        info = dict(meta.meta or {})
        live = self._live.get(child_thread_id)
        run_status: str = str(info.get("run_status") or "completed")
        if live is not None and live.task is not None and not live.task.done():
            run_status = "running"

        row: dict[str, Any] = {
            "thread_id": meta.thread_id,
            "subagent_id": meta.thread_id,
            "session_id": make_thread_session_id(meta.owner_ref, meta.thread_id),
            "parent_thread_id": meta.parent_thread_id,
            "runner": info.get("runner") or "native",
            "status": run_status,
            "title": meta.title,
            "task_description": str(info.get("task_description") or "")[:240],
            "head_seq": meta.head_seq,
            "turn_count": int(info.get("turn_count") or 1),
            "created_at": info.get("created_at") or meta.created_at,
            "updated_at": meta.updated_at,
        }
        if info.get("agent_name"):
            row["agent"] = info["agent_name"]
        if info.get("access_mode"):
            row["access_mode"] = info["access_mode"]
        if info.get("completed_at"):
            row["completed_at"] = info["completed_at"]
        if info.get("external_session_id"):
            row["external_session_id"] = info["external_session_id"]
        if info.get("external_task_id"):
            row["external_task_id"] = info["external_task_id"]
        if info.get("error"):
            row["error"] = info["error"]
        progress = (live.progress if (live is not None and live.progress) else info.get("progress"))
        if isinstance(progress, dict) and progress:
            row["progress"] = progress
        artifacts = info.get("artifacts")
        if isinstance(artifacts, list) and artifacts:
            row["artifacts"] = artifacts
        res_text = info.get("result_text")
        if isinstance(res_text, str) and res_text:
            if include_full_result:
                row["result"] = res_text
            else:
                row["result_preview"] = (
                    res_text[:500] + ("…" if len(res_text) > 500 else "")
                )
        if include_trace:
            traces: list[dict[str, Any]] = []
            try:
                for ev in store.events_after(child_thread_id, 0):
                    if ev.kind == "tool_trace":
                        pl = ev.payload if isinstance(ev.payload, dict) else {}
                        traces.append(
                            {
                                "seq": ev.seq,
                                "text": ev.text,
                                "type": pl.get("type") or "tool_trace",
                                "title": pl.get("title") or pl.get("name") or "",
                                "status": pl.get("status") or "",
                                "source": pl.get("source") or "",
                                "reason": pl.get("reason") or "",
                                "created_at": ev.created_at,
                            }
                        )
            except Exception:
                pass
            row["trace"] = traces[-40:]
            row["trace_count"] = len(traces)
        return row

    def get_status(
        self,
        owner_ref: str,
        child_thread_id: str,
        *,
        caller_parent_thread_id: Optional[str] = None,
        include_full_result: bool = False,
        include_trace: bool = False,
        thread_store: Optional["ThreadStore"] = None,
    ) -> dict[str, Any]:
        store = thread_store if thread_store is not None else self._resolve_store(owner_ref)
        meta = store.get_thread(child_thread_id)
        if meta is None:
            raise KeyError(f"未找到子 Thread: {child_thread_id}")
        if (
            caller_parent_thread_id
            and meta.parent_thread_id
            and meta.parent_thread_id != caller_parent_thread_id
        ):
            raise PermissionError(
                f"子 Thread {child_thread_id} 不属于当前父 Thread {caller_parent_thread_id}"
            )
        return self.format_status_from_store(
            store,
            child_thread_id,
            include_full_result=include_full_result,
            include_trace=include_trace,
        )

    def list_children(
        self,
        owner_ref: str,
        parent_thread_id: str,
        *,
        limit: int = 50,
        thread_store: Optional["ThreadStore"] = None,
    ) -> list[dict[str, Any]]:
        """List child subagent threads attached to ``parent_thread_id`` (running first, then newest)."""
        store = thread_store if thread_store is not None else self._resolve_store(owner_ref)
        children = store.list_child_threads(
            parent_thread_id, kinds=["subagent"], include_archived=True, limit=limit
        )
        rows = [
            self.format_status_from_store(
                store, m.thread_id, include_full_result=False, include_trace=False
            )
            for m in children
        ]
        rows.sort(
            key=lambda r: (
                0 if r.get("status") == "running" else 1,
                str(r.get("updated_at") or ""),
            ),
            reverse=False,
        )
        # Running items sorted newest-first, non-running sorted newest-first
        running = sorted(
            [r for r in rows if r.get("status") == "running"],
            key=lambda r: str(r.get("updated_at") or ""),
            reverse=True,
        )
        rest = sorted(
            [r for r in rows if r.get("status") != "running"],
            key=lambda r: str(r.get("updated_at") or ""),
            reverse=True,
        )
        return running + rest

    def get_detail(
        self,
        owner_ref: str,
        child_thread_id: str,
        *,
        caller_parent_thread_id: Optional[str] = None,
        thread_store: Optional["ThreadStore"] = None,
    ) -> dict[str, Any]:
        """Return full status, progress, artifacts, and chronological events for UI inspection."""
        store = thread_store if thread_store is not None else self._resolve_store(owner_ref)
        status = self.get_status(
            owner_ref,
            child_thread_id,
            caller_parent_thread_id=caller_parent_thread_id,
            include_full_result=True,
            include_trace=True,
            thread_store=store,
        )
        events_out: list[dict[str, Any]] = []
        try:
            for ev in store.events_after(child_thread_id, 0):
                pl = ev.payload if isinstance(ev.payload, dict) else {}
                events_out.append(
                    {
                        "seq": ev.seq,
                        "kind": ev.kind,
                        "role": ev.role,
                        "text": ev.text,
                        "author_ref": ev.author_ref,
                        "created_at": ev.created_at,
                        "payload": pl,
                    }
                )
        except Exception:
            pass
        status["events"] = events_out
        return status

    async def wait(
        self,
        owner_ref: str,
        parent_thread_id: str,
        child_thread_ids: list[str],
        *,
        wait_mode: Literal["any", "all"] = "any",
        wnohang: bool = False,
        timeout_seconds: float = 300.0,
        thread_store: Optional["ThreadStore"] = None,
    ) -> dict[str, Any]:
        store = thread_store if thread_store is not None else self._resolve_store(owner_ref)
        cleaned = [str(tid).strip() for tid in child_thread_ids if str(tid).strip()]
        if not cleaned:
            raise ValueError("缺少要等待的 thread_id")

        # Validate ownership and inspect initial states
        states: dict[str, dict[str, Any]] = {}
        for tid in cleaned:
            states[tid] = self.get_status(
                owner_ref,
                tid,
                caller_parent_thread_id=parent_thread_id,
                include_full_result=True,
                thread_store=store,
            )

        def _done_ids() -> list[str]:
            return [
                tid
                for tid in cleaned
                if states[tid].get("status") in WAITABLE_DONE_STATUSES
            ]

        if wnohang:
            done = _done_ids()
            cond = (len(done) >= 1) if wait_mode == "any" else (len(done) == len(cleaned))
            return {
                "wnohang": True,
                "wait_mode": wait_mode,
                "condition_met": cond,
                "thread_ids": cleaned,
                "children": [states[tid] for tid in cleaned],
            }

        done = _done_ids()
        if (wait_mode == "any" and done) or (
            wait_mode == "all" and len(done) == len(cleaned)
        ):
            primary_id = done[0]
            out: dict[str, Any] = {
                "wait_mode": wait_mode,
                "thread_ids": cleaned,
                "children": [states[tid] for tid in cleaned],
            }
            if wait_mode == "any":
                out["primary_thread_id"] = primary_id
                out["primary"] = states[primary_id]
            return out

        loop = asyncio.get_running_loop()
        pending_futs: dict[str, asyncio.Future[dict[str, Any]]] = {}
        for tid in cleaned:
            if states[tid].get("status") in WAITABLE_DONE_STATUSES:
                continue
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._waiters.setdefault(tid, []).append(fut)
            pending_futs[tid] = fut

        try:
            if wait_mode == "any":
                done_futs, _ = await asyncio.wait(
                    pending_futs.values(),
                    timeout=timeout_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done_futs:
                    raise asyncio.TimeoutError("wait_subagent timeout")
                first_tid: Optional[str] = None
                for tid, fut in pending_futs.items():
                    if fut in done_futs and not fut.cancelled():
                        states[tid] = fut.result()
                        if first_tid is None:
                            first_tid = tid
                # Refresh others
                for tid in cleaned:
                    if tid != first_tid:
                        states[tid] = self.format_status_from_store(
                            store, tid, include_full_result=True
                        )
                return {
                    "wait_mode": "any",
                    "primary_thread_id": first_tid or cleaned[0],
                    "primary": states[first_tid or cleaned[0]],
                    "thread_ids": cleaned,
                    "children": [states[tid] for tid in cleaned],
                }
            else:
                done_futs, pending_left = await asyncio.wait(
                    pending_futs.values(),
                    timeout=timeout_seconds,
                    return_when=asyncio.ALL_COMPLETED,
                )
                if pending_left:
                    raise asyncio.TimeoutError("wait_subagent timeout")
                for tid, fut in pending_futs.items():
                    if fut in done_futs and not fut.cancelled():
                        states[tid] = fut.result()
                return {
                    "wait_mode": "all",
                    "thread_ids": cleaned,
                    "children": [states[tid] for tid in cleaned],
                }
        finally:
            for tid, fut in pending_futs.items():
                lst = self._waiters.get(tid)
                if lst and fut in lst:
                    lst.remove(fut)
                    if not lst:
                        self._waiters.pop(tid, None)

    async def send_followup(
        self,
        parent_session_id: str,
        child_thread_id: str,
        message: str,
        *,
        require_reply: bool = True,
        timeout_seconds: float = 300.0,
        caller_role: Optional[str] = None,
        caller_os_user: Optional[str] = None,
        caller_memory_dir: Optional[str] = None,
        caller_channel_id: Optional[str] = None,
        human_initiated: bool = False,
        thread_store: Optional["ThreadStore"] = None,
    ) -> dict[str, Any]:
        """Send a follow-up turn to an existing child Thread (Native, ACP, or A2A)."""
        parsed = parse_thread_session_id(parent_session_id)
        if parsed is None:
            raise ValueError(f"非法父会话: {parent_session_id!r}")
        owner_ref, parent_thread_id = parsed
        store = thread_store if thread_store is not None else self._resolve_store(owner_ref)
        meta = store.get_thread(child_thread_id)
        if meta is None:
            raise KeyError(f"未找到目标子 Thread: {child_thread_id}")
        if meta.owner_ref != owner_ref:
            raise PermissionError("禁止跨 Principal/Space 发送子任务消息")

        live_existing = self._live.get(child_thread_id)
        if (
            live_existing is not None
            and live_existing.task is not None
            and not live_existing.task.done()
        ):
            raise RuntimeError(
                f"子任务 {child_thread_id} 当前仍在运行中，请先 wait_subagent 或等待完成后再追问"
            )

        info = dict(meta.meta or {})
        runner_kind: RunnerKind = info.get("runner") or "native"  # type: ignore[assignment]
        agent_name = info.get("agent_name")
        role = self._resolve_caller_role(owner_ref, parent_session_id, caller_role)
        if runner_kind in ("acp", "a2a"):
            self.resolve_runner_and_agent(
                runner=runner_kind, agent_name=agent_name, caller_role=role
            )
        runner = self._runners.get(runner_kind)
        if runner is None:
            raise RuntimeError(f"未注册 {runner_kind} runner")

        next_turn = int(info.get("turn_count") or 1) + 1
        start_progress = {"phase": "running", "step_count": 0, "updated_at": _utc_now()}
        store.update_thread_meta(
            child_thread_id,
            {
                "run_status": "running",
                "turn_count": next_turn,
                "error": None,
                "progress": start_progress,
            },
        )
        os_user, mem_dir = self._resolve_owner_paths(
            owner_ref,
            parent_session_id,
            os_user=caller_os_user,
            memory_dir=caller_memory_dir,
        )
        channel = (
            (caller_channel_id or "").strip()
            or channel_of_thread_session(parent_session_id)
            or "cli"
        )
        child_sid = make_thread_session_id(owner_ref, child_thread_id)
        saved_access_mode = info.get("access_mode")
        spec = SubagentSpec(
            task=str(info.get("task_description") or ""),
            runner=runner_kind,
            agent_name=agent_name,
            cwd=info.get("cwd"),
            timeout_seconds=timeout_seconds,
            wake_on_complete=(False if human_initiated else (not require_reply)),
            access_mode=saved_access_mode if saved_access_mode in ("read_only", "workspace_write", "full") else None,
        )
        live = _LiveRun(
            child_thread_id=child_thread_id,
            child_session_id=child_sid,
            parent_thread_id=meta.parent_thread_id or parent_thread_id,
            parent_session_id=parent_session_id,
            owner_ref=owner_ref,
            runner=runner_kind,
            agent_name=agent_name,
            wake_on_complete=(False if human_initiated else (not require_reply)),
            consumed_by_wait=require_reply,
            human_initiated=human_initiated,
            followup_prompt=message,
            progress=dict(start_progress),
        )
        ctx = RunnerContext(
            owner_ref=owner_ref,
            parent_session_id=parent_session_id,
            parent_thread_id=meta.parent_thread_id or parent_thread_id,
            child_thread_id=child_thread_id,
            child_session_id=child_sid,
            thread_store=store,
            spec=spec,
            caller_role=role,
            caller_os_user=os_user,
            caller_memory_dir=mem_dir,
            caller_channel_id=channel,
            feishu_chat_id=feishu_chat_hint_for_thread_session(parent_session_id),
            core_pool=self._core_pool,
            scheduler=self._effective_scheduler(),
            coordinator=self._effective_coordinator(),
            config=self.config,
            on_progress=self._make_progress_callback(live, store),
            extra={
                "external_session_id": info.get("external_session_id"),
                "external_task_id": info.get("external_task_id"),
                "external_endpoint": info.get("external_endpoint"),
            },
        )

        self._live[child_thread_id] = live

        if require_reply:
            task = asyncio.create_task(
                self._run_lifecycle(
                    live,
                    runner,
                    ctx,
                    turn_seq=next_turn,
                    followup_message=message,
                )
            )
            live.task = task
            await asyncio.wait_for(task, timeout=timeout_seconds + 10.0)
            return self.format_status_from_store(
                store, child_thread_id, include_full_result=True
            )

        live.task = asyncio.create_task(
            self._run_lifecycle(
                live,
                runner,
                ctx,
                turn_seq=next_turn,
                followup_message=message,
            ),
            name=f"subagent-followup-{runner_kind}-{child_thread_id[:10]}",
        )
        return {
            "thread_id": child_thread_id,
            "session_id": child_sid,
            "runner": runner_kind,
            "status": "running",
        }

    async def cancel(
        self,
        owner_ref: str,
        parent_thread_id: str,
        child_thread_id: str,
        *,
        thread_store: Optional["ThreadStore"] = None,
    ) -> dict[str, Any]:
        store = thread_store if thread_store is not None else self._resolve_store(owner_ref)
        meta = store.get_thread(child_thread_id)
        if meta is None:
            raise KeyError(f"未找到子 Thread: {child_thread_id}")
        if meta.parent_thread_id and meta.parent_thread_id != parent_thread_id:
            raise PermissionError(
                f"子 Thread {child_thread_id} 不属于当前父 Thread {parent_thread_id}"
            )

        live = self._live.get(child_thread_id)
        if live is not None:
            live.cancelled_by_parent = True
            runner = self._runners.get(live.runner)
            if runner is not None:
                try:
                    await runner.cancel(child_thread_id)
                except Exception:
                    logger.debug(
                        "SubagentManager: runner.cancel failed child=%s",
                        child_thread_id,
                        exc_info=True,
                    )
            if live.task is not None and not live.task.done():
                live.task.cancel()
                await asyncio.gather(live.task, return_exceptions=True)

        store.update_thread_meta(
            child_thread_id,
            {
                "run_status": "cancelled",
                "completed_at": _utc_now(),
                "error": "子任务已被父会话取消",
            },
        )
        self._resolve_waiters(child_thread_id, store)
        self._live.pop(child_thread_id, None)
        return self.format_status_from_store(
            store, child_thread_id, include_full_result=False
        )

    async def list_external_agents(
        self, *, caller_role: str = "user"
    ) -> list[ExternalAgentInfo]:
        out: list[ExternalAgentInfo] = []
        for kind in ("acp", "a2a"):
            runner = self._runners.get(kind)  # type: ignore[arg-type]
            if runner is None:
                continue
            try:
                out.extend(await runner.describe_agents(caller_role=caller_role))
            except Exception:
                logger.warning(
                    "SubagentManager: describe_agents failed for runner=%s",
                    kind,
                    exc_info=True,
                )
        return out

    def recover_orphaned_runs(self, store: "ThreadStore") -> int:
        """Mark stale 'running' subagent child threads left behind after a daemon crash."""
        recovered = 0
        for summary in store.list_threads(
            limit=200, include_archived=False, kinds=["subagent"]
        ):
            if summary.thread_id in self._live:
                continue
            status = str((summary.meta or {}).get("run_status") or "")
            if status == "running":
                store.update_thread_meta(
                    summary.thread_id,
                    {
                        "run_status": "failed",
                        "error": "daemon 重启导致运行中的子任务中断",
                        "completed_at": _utc_now(),
                    },
                )
                recovered += 1
        return recovered

    def list_live_runs(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for live in list(self._live.values()):
            out.append(
                {
                    "thread_id": live.child_thread_id,
                    "session_id": live.child_session_id,
                    "parent_thread_id": live.parent_thread_id,
                    "parent_session_id": live.parent_session_id,
                    "owner_ref": live.owner_ref,
                    "runner": live.runner,
                    "agent": live.agent_name,
                    "status": "running",
                }
            )
        return out

    async def close(self) -> None:
        for live in list(self._live.values()):
            live.cancelled_by_parent = True
            if live.task is not None and not live.task.done():
                live.task.cancel()
        if self._live:
            tasks = [
                live.task for live in self._live.values() if live.task is not None
            ]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        self._live.clear()
        for runner in list(self._runners.values()):
            try:
                await runner.close()
            except Exception:
                logger.debug(
                    "SubagentManager: runner.close failed kind=%s",
                    runner.kind,
                    exc_info=True,
                )
