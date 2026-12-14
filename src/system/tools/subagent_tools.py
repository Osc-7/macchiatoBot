"""
Thread 原生 Subagent & 多 Agent 通信工具集（支持 Native / Zed ACP / Linux Foundation A2A）。

提供 9 个工具：
  1. create_subagent           — 创建子 Thread 任务（可选 native / 外部 ACP / 外部 A2A）
  2. create_parallel_subagents — 并行创建多个子 Thread 任务（支持混合后端，first-done 语义）
  3. list_agents               — 查询持久化子/兄弟/命名空间 Thread 或外部 ACP/A2A Agent 目录
  4. get_subagent_status       — 查询子 Thread 持久化状态、产物与结果（跨 daemon 重启可读）
  5. wait_subagent             — 阻塞等待一个或多个子 Thread 完成或进入 waiting_input
  6. cancel_subagent           — 取消运行中的子 Thread（透传 Native / ACP / A2A 取消信号）
  7. send_message_to_agent     — 向同 Owner 的 Thread 或外部 ACP/A2A 子 Thread 发送消息/多轮追问
  8. reply_to_message          — 回复收到的 P2P query 消息
  9. wait_for_agent_message    — 阻塞等待发给当前 Thread 的 P2P 消息

设计原则：
- 所有子任务落盘为 ``kind="subagent"`` 的真实子 Thread（``thread:{owner_ref}:{thread_id}``），
  不再维护易失内存 zombie 表，也不再需要 ``reap_subagent``。
- 严格遵守 Owner 边界（同一 Principal / Space），禁止跨 Principal 通信。
- ``mode="sub"`` 仅注册通信与发现工具（防递归孵化）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent_core.config import get_config
from agent_core.kernel_interface import AgentMessage, KernelRequest
from agent_core.tools.base import BaseTool, ToolDefinition, ToolParameter, ToolResult
from system.automation.thread_session import (
    deliver_thread_inbox,
    feishu_chat_hint_for_thread_session,
    is_thread_session,
    make_thread_session_id,
    parse_thread_session_id,
    resolve_thread_store,
    wake_thread_inbox_if_pending,
)
from system.multi_agent.constants import (
    METADATA_KEY_AGENT_MESSAGE,
    P2P_REQUEST_FRONTEND_TAG,
)
from system.multi_agent.manager import SubagentManager
from system.multi_agent.models import SubagentSpec
from system.multi_agent.registry import list_thread_agents, memory_namespace_key

if TYPE_CHECKING:
    from system.kernel.core_pool import CorePool
    from system.kernel.scheduler import KernelScheduler

logger = logging.getLogger(__name__)


def _resolve_manager(
    manager: Optional[SubagentManager], core_pool: Optional["CorePool"]
) -> Optional[SubagentManager]:
    if manager is not None:
        return manager
    if core_pool is not None:
        return getattr(core_pool, "subagent_manager", None)
    return None


def _resolve_scheduler(
    scheduler: Optional["KernelScheduler"], core_pool: Optional["CorePool"]
) -> Optional["KernelScheduler"]:
    if scheduler is not None:
        return scheduler
    if core_pool is not None:
        return getattr(core_pool, "_scheduler", None)
    return None


def _caller_role_from_exec_ctx(exec_ctx: dict[str, Any]) -> Optional[str]:
    """Extract trusted caller role from Kernel-injected ``__execution_context__``."""
    explicit = str(exec_ctx.get("caller_role") or "").strip().lower()
    if explicit:
        return explicit
    if exec_ctx.get("bash_workspace_admin") is True:
        return "admin"
    return None


def _resolve_child_thread_id(raw_id: Any, *, owner_ref: Optional[str] = None) -> str:
    """Accept either a bare thread_id (``t_xxx``) or a full ``thread:{owner}:{tid}``."""
    val = str(raw_id or "").strip()
    if not val:
        return ""
    parsed = parse_thread_session_id(val)
    if parsed is not None:
        p_owner, tid = parsed
        if owner_ref and p_owner != owner_ref:
            raise PermissionError(
                f"目标 Thread {val} 属于 {p_owner}，不允许跨 Owner ({owner_ref}) 访问"
            )
        return tid
    return val


def _guard_same_owner_p2p(
    sender_session_id: str,
    target_session_id: str,
    core_pool: Optional["CorePool"],
) -> Optional[ToolResult]:
    """Enforce strict Principal/Space isolation for P2P messaging."""
    s_parsed = parse_thread_session_id(sender_session_id)
    t_parsed = parse_thread_session_id(target_session_id)
    if s_parsed is not None and t_parsed is not None:
        if s_parsed[0] != t_parsed[0]:
            return ToolResult(
                success=False,
                message=(
                    f"禁止跨 Principal/Space 通信：发送方 {sender_session_id} 与目标 {target_session_id} "
                    "不属于同一 Owner"
                ),
                error="FORBIDDEN_CROSS_PRINCIPAL_P2P",
            )
        return None
    if s_parsed is not None or t_parsed is not None:
        if core_pool is not None:
            s_ns = memory_namespace_key(
                sender_session_id, core_pool.get_entry(sender_session_id), core_pool
            )
            t_ns = memory_namespace_key(
                target_session_id, core_pool.get_entry(target_session_id), core_pool
            )
            if s_ns == t_ns:
                return None
        return ToolResult(
            success=False,
            message=(
                f"禁止跨 Principal/Space 通信：{sender_session_id} -> {target_session_id}"
            ),
            error="FORBIDDEN_CROSS_PRINCIPAL_P2P",
        )
    return None


# =============================================================================
# Tool 1: create_subagent
# =============================================================================


class CreateSubagentTool(BaseTool):
    """创建单个子 Thread 任务（支持进程内 Native、外部 Zed ACP 与外部 A2A Agent）。"""

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        subagent_manager: Optional[SubagentManager] = None,
    ) -> None:
        self._core_pool = core_pool
        self._manager = subagent_manager

    @property
    def name(self) -> str:
        return "create_subagent"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="create_subagent",
            description="""创建一个异步子任务 Thread，立即返回 thread_id（不阻塞主对话）。

支持三种执行后端：
- **native**（默认）：在 daemon 进程内拉起 macchiatoBot 子 Agent，共享同一 Principal/Space 的记忆与工具权限。
- **acp**：通过 Zed Agent Client Protocol (stdio JSON-RPC) 派活给本机配置的外部 Coding Agent（如 Claude Code、Codex、Gemini CLI）。
- **a2a**：通过 Linux Foundation A2A 协议（HTTP JSON-RPC/SSE）派活给已配置的远端异构 Agent。

只需传 `agent="<配置名>"` 即可自动识别 acp/a2a；先调用 `list_agents(scope="external")` 查看已注册的外部 Agent。
完成后结果会持久化写入子 Thread 并通过父 Thread inbox 通知你，无需手动收割。""",
            parameters=[
                ToolParameter(
                    name="task",
                    type="string",
                    description="清晰、可独立执行的子任务描述",
                    required=True,
                ),
                ToolParameter(
                    name="agent",
                    type="string",
                    description="可选：已配置的外部 ACP 或 A2A Agent 名称（不填则使用内置 native AgentCore）",
                    required=False,
                ),
                ToolParameter(
                    name="runner",
                    type="string",
                    description="可选：显式指定执行后端：'native' | 'acp' | 'a2a'（传 agent 时通常自动推导）",
                    required=False,
                    enum=["native", "acp", "a2a"],
                ),
                ToolParameter(
                    name="context",
                    type="string",
                    description="可选：传给子任务的背景上下文信息",
                    required=False,
                ),
                ToolParameter(
                    name="allowed_tools",
                    type="array",
                    description="可选（仅 native 生效）：限制子任务允许使用的工具白名单",
                    required=False,
                    items={"type": "string"},
                ),
                ToolParameter(
                    name="cwd",
                    type="string",
                    description="可选（主要用于 acp）：子任务的工作目录路径",
                    required=False,
                ),
                ToolParameter(
                    name="max_iterations",
                    type="integer",
                    description="可选（仅 native 生效）：最大工具调用迭代次数",
                    required=False,
                ),
                ToolParameter(
                    name="timeout_seconds",
                    type="number",
                    description="可选：单次运行超时秒数",
                    required=False,
                ),
                ToolParameter(
                    name="access_mode",
                    type="string",
                    description="可选：技术层访问权限约束：'read_only'（硬禁止写/删/改）| 'workspace_write' | 'full'",
                    required=False,
                    enum=["read_only", "workspace_write", "full"],
                ),
                ToolParameter(
                    name="wake_on_complete",
                    type="boolean",
                    description="完成后是否通过父 Thread inbox 自动唤醒主会话（默认 true；若马上调用 wait_subagent 可保持默认，wait 会自动去重）",
                    required=False,
                    default=True,
                ),
            ],
            examples=[
                {
                    "description": "创建内置 native 子任务调研代码库",
                    "params": {
                        "task": "分析 src/agent_core/thread/ 的锁与并发策略并总结风险点",
                        "allowed_tools": ["read_file", "bash"],
                    },
                },
                {
                    "description": "通过 Zed ACP 派活给外部 Claude Code 执行重构",
                    "params": {
                        "agent": "claude-code",
                        "task": "为 src/foo.py 补充单元测试并跑通 pytest",
                        "cwd": "/home/ubuntu/project",
                    },
                },
                {
                    "description": "通过 A2A 委托远端研究 Agent 查询报告",
                    "params": {
                        "agent": "research-bot",
                        "task": "整理最近一周 vLLM 与 SGLang 的发布要点",
                    },
                },
            ],
            usage_notes=[
                "工具立即返回 {thread_id, session_id, runner, status:'running'}，不阻塞",
                "所有子任务持久化在当前 Owner 的 threads.db 中，无需 reap，随时可 get_subagent_status 或 send_message_to_agent 多轮追问",
                "调用外部 ACP/A2A Agent 仅限管理员在 config.yaml multi_agent 段预配置的白名单 Agent",
            ],
            tags=["subagent", "multi_agent", "acp", "a2a", "async"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        exec_ctx: Dict[str, Any] = kwargs.get("__execution_context__") or {}
        parent_sid = str(exec_ctx.get("session_id") or "").strip()
        if not parent_sid:
            return ToolResult(
                success=False,
                message="缺少 __execution_context__.session_id，无法创建子任务",
                error="MISSING_PARENT_SESSION",
            )
        task = str(kwargs.get("task") or "").strip()
        if not task:
            return ToolResult(
                success=False,
                message="缺少必填参数 task",
                error="MISSING_TASK",
            )
        manager = _resolve_manager(self._manager, self._core_pool)
        if manager is None:
            return ToolResult(
                success=False,
                message="SubagentManager 尚未初始化",
                error="MANAGER_UNAVAILABLE",
            )

        raw_allowed = kwargs.get("allowed_tools")
        allowed_tools = (
            [str(x).strip() for x in raw_allowed if str(x).strip()]
            if isinstance(raw_allowed, list)
            else None
        )
        raw_access = str(kwargs.get("access_mode") or "").strip().lower() or None
        if raw_access is not None and raw_access not in ("read_only", "workspace_write", "full"):
            return ToolResult(
                success=False,
                message=f"无效 access_mode={raw_access!r}，可选 read_only / workspace_write / full",
                error="INVALID_SUBAGENT_SPEC",
            )
        spec = SubagentSpec(
            task=task,
            runner=(str(kwargs.get("runner") or "native").strip().lower() or "native"),  # type: ignore[arg-type]
            agent_name=str(kwargs.get("agent") or "").strip() or None,
            context=str(kwargs.get("context") or "").strip() or None,
            allowed_tools=allowed_tools,
            max_iterations=(
                int(kwargs["max_iterations"])
                if kwargs.get("max_iterations") is not None
                else None
            ),
            cwd=str(kwargs.get("cwd") or "").strip() or None,
            timeout_seconds=(
                float(kwargs["timeout_seconds"])
                if kwargs.get("timeout_seconds") is not None
                else None
            ),
            wake_on_complete=bool(kwargs.get("wake_on_complete", True)),
            access_mode=raw_access,  # type: ignore[arg-type]
        )
        # If caller supplied agent without explicit runner, let manager infer acp/a2a
        if spec.agent_name and "runner" not in kwargs:
            spec.runner = ""  # type: ignore[assignment]

        try:
            handle = await manager.spawn(
                parent_sid,
                spec,
                caller_role=_caller_role_from_exec_ctx(exec_ctx),
                caller_os_user=exec_ctx.get("os_user"),
                caller_memory_dir=exec_ctx.get("memory_owner_dir"),
                caller_channel_id=exec_ctx.get("source"),
            )
            return ToolResult(
                success=True,
                data=handle.to_dict(),
                message=(
                    f"已创建子任务 Thread {handle.thread_id} "
                    f"(runner={handle.runner}"
                    f"{f', agent={handle.agent_name}' if handle.agent_name else ''})"
                ),
            )
        except PermissionError as exc:
            return ToolResult(
                success=False,
                message=str(exc),
                error="EXTERNAL_AGENT_FORBIDDEN",
            )
        except ValueError as exc:
            return ToolResult(
                success=False,
                message=str(exc),
                error="INVALID_SUBAGENT_SPEC",
            )
        except Exception as exc:
            logger.warning("create_subagent failed: %s", exc, exc_info=True)
            return ToolResult(
                success=False,
                message=f"创建子任务失败: {exc}",
                error="SPAWN_FAILED",
            )


# =============================================================================
# Tool 2: create_parallel_subagents
# =============================================================================


class CreateParallelSubagentsTool(BaseTool):
    """并行创建多个子 Thread 任务（支持混合 Native / ACP / A2A 后端）。"""

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        subagent_manager: Optional[SubagentManager] = None,
    ) -> None:
        self._core_pool = core_pool
        self._manager = subagent_manager

    @property
    def name(self) -> str:
        return "create_parallel_subagents"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="create_parallel_subagents",
            description="""一次性并行创建多个子任务 Thread，立即返回所有 thread_id（不阻塞）。

每个子项可独立指定 `agent` / `runner`（例如同时拉起一个本地 native 研究任务 + 一个 ACP Coding Agent + 一个远端 A2A Agent）。
每个子任务完成后独立写回父 Thread inbox，也可用 `wait_subagent(thread_ids=..., wait_mode="any"|"all")` 同步等待。""",
            parameters=[
                ToolParameter(
                    name="tasks",
                    type="array",
                    description=(
                        "子任务配置列表，每项为对象：{task (必填), agent?, runner?, context?, "
                        "allowed_tools?, access_mode?, cwd?, max_iterations?, timeout_seconds?, wake_on_complete?}"
                    ),
                    required=True,
                    items={"type": "object"},
                ),
                ToolParameter(
                    name="batch_wake_mode",
                    type="string",
                    description=(
                        "异步完成唤醒策略：'each'（默认，每个子任务完成各自唤醒一次）"
                        "或 'all'（批次全部到达终态后合并唤醒一次）"
                    ),
                    required=False,
                    default="each",
                    enum=["each", "all"],
                ),
            ],
            examples=[
                {
                    "description": "并行调研两个模块",
                    "params": {
                        "tasks": [
                            {"task": "检查认证模块潜在竞态"},
                            {"task": "检查存储层事务锁粒度"},
                        ]
                    },
                },
                {
                    "description": "混合编排：本地分析 + ACP 编码",
                    "params": {
                        "tasks": [
                            {"task": "梳理 API 变更清单"},
                            {
                                "agent": "claude-code",
                                "task": "按接口文档补齐单测",
                                "cwd": "/home/ubuntu/repo",
                            },
                        ]
                    },
                },
            ],
            usage_notes=[
                "各子任务独立并发执行；某一项参数非法时会在 errors 字段返回，不影响已创建的合法子任务",
            ],
            tags=["subagent", "parallel", "multi_agent", "acp", "a2a"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        exec_ctx: Dict[str, Any] = kwargs.get("__execution_context__") or {}
        parent_sid = str(exec_ctx.get("session_id") or "").strip()
        if not parent_sid:
            return ToolResult(
                success=False,
                message="缺少 __execution_context__.session_id，无法创建并行子任务",
                error="MISSING_PARENT_SESSION",
            )
        raw_tasks = kwargs.get("tasks")
        if isinstance(raw_tasks, str):
            try:
                raw_tasks = json.loads(raw_tasks)
            except json.JSONDecodeError:
                raw_tasks = None
        if not isinstance(raw_tasks, list) or not raw_tasks:
            return ToolResult(
                success=False,
                message="tasks 必须是非空数组",
                error="MISSING_TASKS",
            )

        manager = _resolve_manager(self._manager, self._core_pool)
        if manager is None:
            return ToolResult(
                success=False,
                message="SubagentManager 尚未初始化",
                error="MANAGER_UNAVAILABLE",
            )

        batch_wake_mode = str(kwargs.get("batch_wake_mode") or "each").strip().lower()
        if batch_wake_mode not in ("each", "all"):
            return ToolResult(
                success=False,
                message=f"无效 batch_wake_mode={batch_wake_mode!r}，可选 each / all",
                error="INVALID_SUBAGENT_SPEC",
            )
        batch_id = f"batch-{uuid.uuid4().hex[:10]}" if batch_wake_mode == "all" else None
        parsed_parent = parse_thread_session_id(parent_sid)
        if batch_id is not None and parsed_parent is not None:
            manager.begin_batch(
                batch_id=batch_id,
                parent_session_id=parent_sid,
                parent_thread_id=parsed_parent[1],
                owner_ref=parsed_parent[0],
            )

        handles: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_tasks):
            if not isinstance(item, dict) or not str(item.get("task") or "").strip():
                errors.append({"index": idx, "error": "缺少有效 task 字段"})
                continue
            raw_allowed = item.get("allowed_tools")
            allowed_tools = (
                [str(x).strip() for x in raw_allowed if str(x).strip()]
                if isinstance(raw_allowed, list)
                else None
            )
            agent_name = str(item.get("agent") or "").strip() or None
            explicit_runner = str(item.get("runner") or "").strip().lower()
            raw_access = str(item.get("access_mode") or "").strip().lower() or None
            if raw_access is not None and raw_access not in ("read_only", "workspace_write", "full"):
                errors.append({"index": idx, "error": f"无效 access_mode={raw_access!r}"})
                continue
            spec = SubagentSpec(
                task=str(item["task"]).strip(),
                runner=(explicit_runner or ("" if agent_name else "native")),  # type: ignore[arg-type]
                agent_name=agent_name,
                context=str(item.get("context") or "").strip() or None,
                allowed_tools=allowed_tools,
                max_iterations=(
                    int(item["max_iterations"])
                    if item.get("max_iterations") is not None
                    else None
                ),
                cwd=str(item.get("cwd") or "").strip() or None,
                timeout_seconds=(
                    float(item["timeout_seconds"])
                    if item.get("timeout_seconds") is not None
                    else None
                ),
                wake_on_complete=bool(item.get("wake_on_complete", True)),
                access_mode=raw_access,  # type: ignore[arg-type]
                batch_id=batch_id,
            )
            try:
                h = await manager.spawn(
                    parent_sid,
                    spec,
                    caller_role=_caller_role_from_exec_ctx(exec_ctx),
                    caller_os_user=exec_ctx.get("os_user"),
                    caller_memory_dir=exec_ctx.get("memory_owner_dir"),
                    caller_channel_id=exec_ctx.get("source"),
                )
                handles.append(h.to_dict())
            except Exception as exc:
                errors.append({"index": idx, "error": str(exc)})

        if not handles:
            if batch_id is not None:
                await manager.finalize_batch(batch_id, [])
            return ToolResult(
                success=False,
                data={"errors": errors},
                message=f"未能创建任何子任务: {errors}",
                error="NO_VALID_TASKS",
            )
        tids = [h["thread_id"] for h in handles]
        if batch_id is not None:
            await manager.finalize_batch(batch_id, tids)
        return ToolResult(
            success=True,
            data={
                "thread_ids": tids,
                "subagent_ids": tids,
                "items": handles,
                "count": len(handles),
                "status": "running",
                **({"batch_id": batch_id, "batch_wake_mode": batch_wake_mode} if batch_id else {}),
                **({"errors": errors} if errors else {}),
            },
            message=f"已并行创建 {len(handles)} 个子任务 Thread: {', '.join(tids)}",
        )


# =============================================================================
# Tool 3: list_agents
# =============================================================================


class ListAgentsTool(BaseTool):
    """列出持久化子/兄弟/命名空间 Thread 或已配置的外部 ACP/A2A Agent 目录。"""

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        subagent_manager: Optional[SubagentManager] = None,
    ) -> None:
        self._core_pool = core_pool
        self._manager = subagent_manager

    @property
    def name(self) -> str:
        return "list_agents"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="list_agents",
            description="""查看可用 Agent 与子任务 Thread 列表。

支持 4 种 scope：
- `my_children`（默认）：当前 Thread 派生的所有子任务 Thread（持久化自 threads.db，含运行中与已完成）
- `siblings`：与当前子任务同父 Thread 的兄弟子任务
- `namespace`：当前 Owner（Principal / Space）下的所有活跃 chat 与 subagent Thread
- `external`：已配置且当前角色有权调用的外部 Zed ACP（本地编码 Agent）与 Linux Foundation A2A（远端网络 Agent）目录（含 A2A skills）""",
            parameters=[
                ToolParameter(
                    name="scope",
                    type="string",
                    description="查询范围：'my_children' | 'siblings' | 'namespace' | 'external'",
                    required=False,
                    default="my_children",
                    enum=["my_children", "siblings", "namespace", "external"],
                ),
            ],
            examples=[
                {
                    "description": "查看当前会话派生的所有子任务",
                    "params": {"scope": "my_children"},
                },
                {
                    "description": "发现已配置的外部 ACP / A2A Agent 及其能力",
                    "params": {"scope": "external"},
                },
            ],
            usage_notes=[
                "调用外部 Agent 前建议先用 list_agents(scope='external') 确认准确 agent 名称与能力",
                "mode=sub 默认禁止 scope='namespace' 以缩小攻击面",
            ],
            tags=["subagent", "multi_agent", "acp", "a2a", "discovery"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        exec_ctx: Dict[str, Any] = kwargs.get("__execution_context__") or {}
        caller_sid = str(exec_ctx.get("session_id") or "").strip()
        if not caller_sid:
            return ToolResult(
                success=False,
                message="缺少 __execution_context__.session_id",
                error="MISSING_SESSION",
            )
        scope = str(kwargs.get("scope") or "my_children").strip().lower()
        if scope not in ("my_children", "siblings", "namespace", "external"):
            return ToolResult(
                success=False,
                message=f"无效 scope={scope!r}",
                error="INVALID_SCOPE",
            )

        if scope == "external":
            manager = _resolve_manager(self._manager, self._core_pool)
            if manager is None:
                return ToolResult(
                    success=True,
                    data={"scope": "external", "agents": [], "count": 0},
                    message="未配置外部 Agent",
                )
            parsed = parse_thread_session_id(caller_sid)
            owner_ref = parsed[0] if parsed else ""
            role = manager._resolve_caller_role(
                owner_ref, caller_sid, _caller_role_from_exec_ctx(exec_ctx)
            )
            ext_agents = await manager.list_external_agents(caller_role=role)
            rows = [a.to_dict() for a in ext_agents]
            return ToolResult(
                success=True,
                data={
                    "scope": "external",
                    "caller_session_id": caller_sid,
                    "agents": rows,
                    "count": len(rows),
                },
                message=f"发现 {len(rows)} 个可用外部 Agent",
            )

        # Restrict namespace scope for sub mode unless explicitly allowed
        if scope == "namespace" and self._core_pool is not None:
            entry = self._core_pool.get_entry(caller_sid)
            prof = getattr(entry, "profile", None) if entry is not None else None
            if getattr(prof, "mode", None) == "sub":
                cfg = get_config()
                if not getattr(cfg.agent, "list_agents_allow_namespace_for_subagent", False):
                    return ToolResult(
                        success=False,
                        message="子任务模式默认不允许使用 scope='namespace'，请使用 my_children 或 siblings",
                        error="NAMESPACE_SCOPE_FORBIDDEN_FOR_SUB",
                    )

        rows = list_thread_agents(
            scope=scope,  # type: ignore[arg-type]
            caller_session_id=caller_sid,
            pool=self._core_pool,
        )
        return ToolResult(
            success=True,
            data={
                "scope": scope,
                "caller_session_id": caller_sid,
                "agents": rows,
                "count": len(rows),
            },
            message=f"找到 {len(rows)} 个 Thread/Agent (scope={scope})",
        )


# =============================================================================
# Tool 4: get_subagent_status
# =============================================================================


class GetSubagentStatusTool(BaseTool):
    """查询子 Thread 的持久化状态、产物与完整结果（跨重启有效）。"""

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        subagent_manager: Optional[SubagentManager] = None,
    ) -> None:
        self._core_pool = core_pool
        self._manager = subagent_manager

    @property
    def name(self) -> str:
        return "get_subagent_status"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="get_subagent_status",
            description="""只读查询某个子任务 Thread 的状态、产物与结果。

状态直接持久化在 threads.db 中（daemon 重启后依然可查），支持 Native、Zed ACP 和 A2A 子任务。""",
            parameters=[
                ToolParameter(
                    name="thread_id",
                    type="string",
                    description="子任务 Thread ID（如 t_xxx，也兼容传完整 thread:{owner}:{tid}）",
                    required=False,
                ),
                ToolParameter(
                    name="subagent_id",
                    type="string",
                    description="thread_id 的别名（向后习惯兼容）",
                    required=False,
                ),
                ToolParameter(
                    name="include_full_result",
                    type="boolean",
                    description="是否返回完整结果正文（默认 false，仅返回前 500 字预览）",
                    required=False,
                    default=False,
                ),
                ToolParameter(
                    name="include_trace",
                    type="boolean",
                    description="是否返回子任务工具调用与权限裁决轨迹（默认 false）",
                    required=False,
                    default=False,
                ),
            ],
            examples=[
                {
                    "description": "查看子任务状态预览",
                    "params": {"thread_id": "t_abc123"},
                },
                {
                    "description": "拉取子任务完整输出与产物",
                    "params": {"thread_id": "t_abc123", "include_full_result": True},
                },
            ],
            usage_notes=[
                "只读操作，不会取消也不会修改子任务状态",
            ],
            tags=["subagent", "status", "multi_agent"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        exec_ctx: Dict[str, Any] = kwargs.get("__execution_context__") or {}
        parent_sid = str(exec_ctx.get("session_id") or "").strip()
        parsed = parse_thread_session_id(parent_sid)
        if parsed is None:
            return ToolResult(
                success=False,
                message="当前会话不是有效 Thread 会话",
                error="MISSING_EXECUTION_CONTEXT",
            )
        owner_ref, parent_tid = parsed
        raw_id = kwargs.get("thread_id") or kwargs.get("subagent_id")
        try:
            child_tid = _resolve_child_thread_id(raw_id, owner_ref=owner_ref)
        except PermissionError as exc:
            return ToolResult(
                success=False, message=str(exc), error="FORBIDDEN_NOT_YOUR_SUB"
            )
        if not child_tid:
            return ToolResult(
                success=False,
                message="缺少 thread_id 参数",
                error="MISSING_SUBAGENT_ID",
            )
        manager = _resolve_manager(self._manager, self._core_pool)
        if manager is None:
            return ToolResult(
                success=False,
                message="SubagentManager 尚未初始化",
                error="MANAGER_UNAVAILABLE",
            )
        try:
            data = manager.get_status(
                owner_ref,
                child_tid,
                caller_parent_thread_id=parent_tid,
                include_full_result=bool(kwargs.get("include_full_result", False)),
                include_trace=bool(kwargs.get("include_trace", False)),
            )
            return ToolResult(
                success=True,
                data=data,
                message=f"子任务 {child_tid} 状态: {data['status']} (runner={data['runner']})",
            )
        except KeyError as exc:
            return ToolResult(
                success=False, message=str(exc), error="SUBAGENT_NOT_FOUND"
            )
        except PermissionError as exc:
            return ToolResult(
                success=False, message=str(exc), error="FORBIDDEN_NOT_YOUR_SUB"
            )
        except Exception as exc:
            return ToolResult(
                success=False, message=str(exc), error="SUBAGENT_STATUS_ERROR"
            )


# =============================================================================
# Tool 5: wait_subagent
# =============================================================================


class WaitSubagentTool(BaseTool):
    """阻塞等待一个或多个子 Thread 完成或进入 waiting_input。"""

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        subagent_manager: Optional[SubagentManager] = None,
    ) -> None:
        self._core_pool = core_pool
        self._manager = subagent_manager

    @property
    def name(self) -> str:
        return "wait_subagent"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="wait_subagent",
            description="""等待一个或多个子任务 Thread 到达终态（completed / failed / cancelled）或 waiting_input。

阻塞等待拿到结果后会自动抑制重复的 inbox 完成唤醒，避免父会话被同一结果触发两遍。""",
            parameters=[
                ToolParameter(
                    name="thread_id",
                    type="string",
                    description="单个子任务 thread_id",
                    required=False,
                ),
                ToolParameter(
                    name="thread_ids",
                    type="array",
                    description="多个子任务 thread_id 列表",
                    required=False,
                    items={"type": "string"},
                ),
                ToolParameter(
                    name="subagent_id",
                    type="string",
                    description="thread_id 别名",
                    required=False,
                ),
                ToolParameter(
                    name="subagent_ids",
                    type="array",
                    description="thread_ids 别名",
                    required=False,
                    items={"type": "string"},
                ),
                ToolParameter(
                    name="wait_mode",
                    type="string",
                    description="'any'（任一完成即返回）或 'all'（全部完成再返回）",
                    required=False,
                    default="any",
                    enum=["any", "all"],
                ),
                ToolParameter(
                    name="wnohang",
                    type="boolean",
                    description="true 时非阻塞立即返回当前状态快照",
                    required=False,
                    default=False,
                ),
                ToolParameter(
                    name="timeout_seconds",
                    type="number",
                    description="最长等待秒数（默认读取 agent.subagent_wait_timeout_seconds）",
                    required=False,
                ),
            ],
            examples=[
                {
                    "description": "等待单个子任务完成并拿到全文",
                    "params": {"thread_id": "t_abc123"},
                },
                {
                    "description": "等待并行子任务全部完成",
                    "params": {
                        "thread_ids": ["t_1", "t_2"],
                        "wait_mode": "all",
                        "timeout_seconds": 300,
                    },
                },
            ],
            usage_notes=[
                "仅创建该子任务的父 Thread 可调用",
                "当远端 A2A 子任务进入 waiting_input 时也会立刻返回，方便父会话调用 send_message_to_agent 回复",
            ],
            tags=["subagent", "wait", "multi_agent"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        exec_ctx: Dict[str, Any] = kwargs.get("__execution_context__") or {}
        parent_sid = str(exec_ctx.get("session_id") or "").strip()
        parsed = parse_thread_session_id(parent_sid)
        if parsed is None:
            return ToolResult(
                success=False,
                message="当前会话不是有效 Thread 会话",
                error="MISSING_EXECUTION_CONTEXT",
            )
        owner_ref, parent_tid = parsed

        raw_list: list[Any] = []
        for k in ("thread_ids", "subagent_ids"):
            v = kwargs.get(k)
            if isinstance(v, list):
                raw_list.extend(v)
        for k in ("thread_id", "subagent_id"):
            v = kwargs.get(k)
            if v:
                raw_list.append(v)

        tids: list[str] = []
        try:
            for item in raw_list:
                tid = _resolve_child_thread_id(item, owner_ref=owner_ref)
                if tid and tid not in tids:
                    tids.append(tid)
        except PermissionError as exc:
            return ToolResult(
                success=False, message=str(exc), error="FORBIDDEN_NOT_YOUR_SUB"
            )

        if not tids:
            return ToolResult(
                success=False,
                message="请提供 thread_id 或 thread_ids",
                error="MISSING_SUBAGENT_ID",
            )
        wait_mode = str(kwargs.get("wait_mode") or "any").strip().lower()
        if wait_mode not in ("any", "all"):
            return ToolResult(
                success=False,
                message=f"无效 wait_mode={wait_mode!r}",
                error="INVALID_WAIT_MODE",
            )
        wnohang = bool(kwargs.get("wnohang", False))
        cfg = get_config()
        timeout_s = float(
            kwargs["timeout_seconds"]
            if kwargs.get("timeout_seconds") is not None
            else getattr(cfg.agent, "subagent_wait_timeout_seconds", 300)
        )
        manager = _resolve_manager(self._manager, self._core_pool)
        if manager is None:
            return ToolResult(
                success=False,
                message="SubagentManager 尚未初始化",
                error="MANAGER_UNAVAILABLE",
            )
        try:
            data = await manager.wait(
                owner_ref,
                parent_tid,
                tids,
                wait_mode=wait_mode,  # type: ignore[arg-type]
                wnohang=wnohang,
                timeout_seconds=timeout_s,
            )
            return ToolResult(
                success=True,
                data=data,
                message=f"wait_subagent 完成 (mode={wait_mode}, count={len(tids)})",
            )
        except asyncio.TimeoutError:
            return ToolResult(
                success=False,
                message=f"等待子任务超时（>{int(timeout_s)}s），子任务仍在后台运行",
                error="WAIT_SUBAGENT_TIMEOUT",
            )
        except KeyError as exc:
            return ToolResult(
                success=False, message=str(exc), error="SUBAGENT_NOT_FOUND"
            )
        except PermissionError as exc:
            return ToolResult(
                success=False, message=str(exc), error="FORBIDDEN_NOT_YOUR_SUB"
            )
        except Exception as exc:
            return ToolResult(
                success=False, message=str(exc), error="WAIT_SUBAGENT_ERROR"
            )


# =============================================================================
# Tool 6: cancel_subagent
# =============================================================================


class CancelSubagentTool(BaseTool):
    """取消运行中的子 Thread（透传 Native / Zed ACP / A2A 取消信号）。"""

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        subagent_manager: Optional[SubagentManager] = None,
    ) -> None:
        self._core_pool = core_pool
        self._manager = subagent_manager

    @property
    def name(self) -> str:
        return "cancel_subagent"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="cancel_subagent",
            description="""终止一个正在运行的子任务 Thread。

按子任务所属后端自动执行取消：
- native：取消内核 inflight 任务
- acp：发送 `session/cancel` 并优雅关闭外部子进程
- a2a：发送远端 `tasks/cancel` JSON-RPC 请求""",
            parameters=[
                ToolParameter(
                    name="thread_id",
                    type="string",
                    description="要取消的子任务 thread_id",
                    required=False,
                ),
                ToolParameter(
                    name="subagent_id",
                    type="string",
                    description="thread_id 别名",
                    required=False,
                ),
            ],
            examples=[
                {
                    "description": "取消指定子任务",
                    "params": {"thread_id": "t_abc123"},
                }
            ],
            usage_notes=["仅创建该子任务的父 Thread 可调用；历史事件保留在 threads.db 中供审计"],
            tags=["subagent", "cancel", "multi_agent"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        exec_ctx: Dict[str, Any] = kwargs.get("__execution_context__") or {}
        parent_sid = str(exec_ctx.get("session_id") or "").strip()
        parsed = parse_thread_session_id(parent_sid)
        if parsed is None:
            return ToolResult(
                success=False,
                message="当前会话不是有效 Thread 会话",
                error="MISSING_EXECUTION_CONTEXT",
            )
        owner_ref, parent_tid = parsed
        raw_id = kwargs.get("thread_id") or kwargs.get("subagent_id")
        try:
            child_tid = _resolve_child_thread_id(raw_id, owner_ref=owner_ref)
        except PermissionError as exc:
            return ToolResult(
                success=False, message=str(exc), error="FORBIDDEN_NOT_YOUR_SUB"
            )
        if not child_tid:
            return ToolResult(
                success=False,
                message="缺少 thread_id 参数",
                error="MISSING_SUBAGENT_ID",
            )
        manager = _resolve_manager(self._manager, self._core_pool)
        if manager is None:
            return ToolResult(
                success=False,
                message="SubagentManager 尚未初始化",
                error="MANAGER_UNAVAILABLE",
            )
        try:
            data = await manager.cancel(owner_ref, parent_tid, child_tid)
            return ToolResult(
                success=True,
                data=data,
                message=f"已取消子任务 {child_tid}",
            )
        except KeyError as exc:
            return ToolResult(
                success=False, message=str(exc), error="SUBAGENT_NOT_FOUND"
            )
        except PermissionError as exc:
            return ToolResult(
                success=False, message=str(exc), error="FORBIDDEN_NOT_YOUR_SUB"
            )
        except Exception as exc:
            return ToolResult(
                success=False, message=str(exc), error="CANCEL_SUBAGENT_ERROR"
            )


# =============================================================================
# Tool 7: send_message_to_agent
# =============================================================================


class SendMessageToAgentTool(BaseTool):
    """向同 Owner 下的 Thread 或外部 ACP/A2A 子 Thread 发送消息与多轮追问。"""

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        scheduler: Optional["KernelScheduler"] = None,
        subagent_manager: Optional[SubagentManager] = None,
    ) -> None:
        self._core_pool = core_pool
        self._scheduler = scheduler
        self._manager = subagent_manager

    @property
    def name(self) -> str:
        return "send_message_to_agent"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="send_message_to_agent",
            description="""向同一 Owner（Principal / Space）下的另一个 Thread 或子任务发送消息。

自动适配目标类型：
- **外部 ACP / A2A 子 Thread（含 waiting_input 状态）**：沿用原有 ACP sessionId 或 A2A contextId/taskId 发起多轮追问或补充输入，并把新一轮对话落盘到子 Thread。
- **已就绪/空闲的 Native 子 Thread**：在同一子 Thread 上续跑新一轮（完整保留上下文）。
- **活跃主 Thread 或运行中的 Native Thread**：写入目标 Thread inbox 并通过 ThreadCoordinator 唤醒处理。""",
            parameters=[
                ToolParameter(
                    name="target",
                    type="string",
                    description="目标 Thread ID（如 t_xxx）或完整 session_id（thread:{owner}:{tid}）",
                    required=False,
                ),
                ToolParameter(
                    name="session_id",
                    type="string",
                    description="target 的别名（兼容旧调用习惯）",
                    required=False,
                ),
                ToolParameter(
                    name="content",
                    type="string",
                    description="要发送的消息内容",
                    required=True,
                ),
                ToolParameter(
                    name="require_reply",
                    type="boolean",
                    description="true 时阻塞等待对方回复（默认 true）；false 时投递后立即返回",
                    required=False,
                    default=True,
                ),
                ToolParameter(
                    name="reply_timeout_seconds",
                    type="number",
                    description="等待回复的最大超时秒数（默认读取 agent.p2p_reply_timeout_seconds）",
                    required=False,
                ),
            ],
            examples=[
                {
                    "description": "向 ACP 子任务发起第二轮追问",
                    "params": {
                        "target": "t_abc123",
                        "content": "顺便把边界条件测试也补一下",
                        "require_reply": True,
                    },
                },
                {
                    "description": "向等待输入的 A2A 远端 Agent 补充答案",
                    "params": {
                        "target": "t_a2a456",
                        "content": "预算上限 500 美元，优先直飞",
                        "require_reply": True,
                    },
                },
                {
                    "description": "异步通知父 Thread 阶段性进展",
                    "params": {
                        "target": "thread:p_xxx:t_main",
                        "content": "已完成前半段扫描，发现 2 处潜在问题",
                        "require_reply": False,
                    },
                },
            ],
            usage_notes=[
                "严禁跨 Principal/Space 发送消息",
                "Native 子任务正常完成时直接输出最终答复即可，不要额外用本工具向父会话汇报完成",
            ],
            tags=["subagent", "p2p", "acp", "a2a", "multi_agent"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        exec_ctx: Dict[str, Any] = kwargs.get("__execution_context__") or {}
        sender_sid = str(exec_ctx.get("session_id") or "").strip()
        raw_target = str(kwargs.get("target") or kwargs.get("session_id") or "").strip()
        content = str(kwargs.get("content") or "").strip()
        require_reply = bool(kwargs.get("require_reply", True))

        if not raw_target:
            return ToolResult(
                success=False,
                message="缺少 target / session_id 参数",
                error="MISSING_SESSION_ID",
            )
        if not content:
            return ToolResult(
                success=False,
                message="缺少 content 参数",
                error="MISSING_CONTENT",
            )

        cfg = get_config()
        timeout_s = float(
            kwargs["reply_timeout_seconds"]
            if kwargs.get("reply_timeout_seconds") is not None
            else getattr(cfg.agent, "p2p_reply_timeout_seconds", 300)
        )

        sender_parsed = parse_thread_session_id(sender_sid)
        # Expand bare thread_id using sender's owner_ref
        target_sid = raw_target
        if not is_thread_session(target_sid) and ":" not in target_sid and sender_parsed is not None:
            target_sid = make_thread_session_id(sender_parsed[0], target_sid)

        guard_err = _guard_same_owner_p2p(sender_sid, target_sid, self._core_pool)
        if guard_err is not None:
            return guard_err

        manager = _resolve_manager(self._manager, self._core_pool)
        target_parsed = parse_thread_session_id(target_sid)

        # Case A: target is a child subagent Thread -> check if runner follow-up applies
        if (
            manager is not None
            and sender_parsed is not None
            and target_parsed is not None
            and target_parsed[0] == sender_parsed[0]
        ):
            store = resolve_thread_store(target_parsed[0])
            if store is not None:
                target_meta = store.get_thread(target_parsed[1])
                if target_meta is not None and target_meta.kind == "subagent":
                    runner_kind = str((target_meta.meta or {}).get("runner") or "native")
                    is_live_running = target_parsed[1] in manager._live
                    # ACP / A2A always go through runner.send_followup; idle native child Thread also uses send_followup
                    if runner_kind in ("acp", "a2a") or not is_live_running:
                        try:
                            res = await manager.send_followup(
                                sender_sid,
                                target_parsed[1],
                                content,
                                require_reply=require_reply,
                                timeout_seconds=timeout_s,
                                caller_role=_caller_role_from_exec_ctx(exec_ctx),
                                caller_os_user=exec_ctx.get("os_user"),
                                caller_memory_dir=exec_ctx.get("memory_owner_dir"),
                                caller_channel_id=exec_ctx.get("source"),
                                thread_store=store,
                            )
                            return ToolResult(
                                success=True,
                                data={
                                    "target_session": target_sid,
                                    "thread_id": target_parsed[1],
                                    "runner": runner_kind,
                                    "reply_content": res.get("result") or res.get("result_preview") or "",
                                    "status": res.get("status"),
                                    **({"artifacts": res["artifacts"]} if res.get("artifacts") else {}),
                                    **({"error": res["error"]} if res.get("error") else {}),
                                },
                                message=(
                                    f"已向子任务 {target_parsed[1]} ({runner_kind}) 发送追问"
                                    + (f"，状态: {res.get('status')}" if res.get("status") else "")
                                ),
                            )
                        except asyncio.TimeoutError:
                            return ToolResult(
                                success=False,
                                message=f"等待子任务 {target_parsed[1]} 回复超时 ({int(timeout_s)}s)",
                                error="P2P_REPLY_TIMEOUT",
                            )
                        except Exception as exc:
                            return ToolResult(
                                success=False,
                                message=f"向子任务 {target_parsed[1]} 发送消息失败: {exc}",
                                error="FOLLOWUP_FAILED",
                            )

        # Case B: Thread-to-Thread inbox P2P (active chat Thread or currently running native child Thread)
        scheduler = _resolve_scheduler(self._scheduler, self._core_pool)
        if scheduler is None:
            return ToolResult(
                success=False,
                message="KernelScheduler 不可用，无法发送 P2P 消息",
                error="SCHEDULER_UNAVAILABLE",
            )

        message_id = f"msg-{uuid.uuid4().hex[:12]}"
        msg_type = "query" if require_reply else "notify"
        agent_msg = AgentMessage(
            message_id=message_id,
            sender_session=sender_sid or "unknown",
            receiver_session=target_sid,
            message_type=msg_type,
            require_reply=require_reply,
        )
        formatted = (
            f"[来自 [{sender_sid}] 的消息（message_id={message_id}，"
            f"{'需要回复，请使用 reply_to_message 回复' if require_reply else '仅通知，无需回复'}）]\n"
            f"{content}"
        )

        waiter = None
        if require_reply:
            waiter = scheduler.register_p2p_reply_waiter(message_id)

        try:
            inbox_payload = {
                "message_id": message_id,
                "sender_session": sender_sid,
                "message_type": msg_type,
                "require_reply": require_reply,
                "content": content,
                "text": formatted,
            }
            wake_waiter_fn = getattr(scheduler, "wake_agent_inbox_waiter", None)
            woke_waiter = (
                callable(wake_waiter_fn)
                and wake_waiter_fn(target_sid, inbox_payload) is True
            )
            woke_parent_wait = False
            if require_reply and manager is not None and not woke_waiter:
                woke_parent_wait = manager.notify_parent_query_from_child(
                    child_session_id=sender_sid,
                    parent_session_id=target_sid,
                    message_id=message_id,
                    content=content,
                )
            delivered = woke_waiter or woke_parent_wait
            if not delivered and is_thread_session(target_sid):
                delivered = deliver_thread_inbox(
                    target_sid,
                    kind="p2p",
                    payload=inbox_payload,
                    wake=True,
                    dedupe_key=f"p2p:{message_id}",
                    text=formatted,
                )
                if delivered:
                    wake_thread_inbox_if_pending(
                        target_sid,
                        scheduler=scheduler,
                        core_pool=self._core_pool,
                        chat_id_hint=feishu_chat_hint_for_thread_session(target_sid),
                    )
            if not delivered:
                req = KernelRequest.create(
                    text=formatted,
                    session_id=target_sid,
                    frontend_id=P2P_REQUEST_FRONTEND_TAG,
                    metadata={
                        METADATA_KEY_AGENT_MESSAGE: agent_msg,
                        "p2p_sender_session": sender_sid,
                    },
                )
                scheduler.inject_turn(req)
        except Exception as exc:
            if require_reply:
                scheduler.cancel_p2p_reply_waiter(message_id)
            return ToolResult(
                success=False,
                message=f"投递消息失败: {exc}",
                error="INJECT_FAILED",
            )

        if not require_reply:
            return ToolResult(
                success=True,
                data={"message_id": message_id, "target_session": target_sid},
                message=f"已向 {target_sid} 投递通知消息 ({message_id})",
            )

        assert waiter is not None
        try:
            reply_info = await asyncio.wait_for(waiter, timeout=timeout_s)
            return ToolResult(
                success=True,
                data={
                    "message_id": message_id,
                    "target_session": target_sid,
                    "reply_content": reply_info.get("content", ""),
                    "reply_source": reply_info.get("source", "explicit"),
                },
                message=f"收到来自 {target_sid} 的回复",
            )
        except asyncio.TimeoutError:
            scheduler.cancel_p2p_reply_waiter(message_id)
            return ToolResult(
                success=False,
                message=f"等待 {target_sid} 回复超时 ({int(timeout_s)}s)",
                error="P2P_REPLY_TIMEOUT",
            )


# =============================================================================
# Tool 8: reply_to_message
# =============================================================================


class ReplyToMessageTool(BaseTool):
    """回复收到的 P2P query 消息。"""

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        scheduler: Optional["KernelScheduler"] = None,
    ) -> None:
        self._core_pool = core_pool
        self._scheduler = scheduler

    @property
    def name(self) -> str:
        return "reply_to_message"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="reply_to_message",
            description="""回复来自另一 Thread 的 P2P query 消息。

当收到带有 `message_id=...` 且标注需要回复的消息时，调用本工具传回 `correlation_id` 与 `sender_session_id`。""",
            parameters=[
                ToolParameter(
                    name="correlation_id",
                    type="string",
                    description="原消息的 message_id",
                    required=True,
                ),
                ToolParameter(
                    name="sender_session_id",
                    type="string",
                    description="原消息发送方的 session_id",
                    required=True,
                ),
                ToolParameter(
                    name="content",
                    type="string",
                    description="回复内容",
                    required=True,
                ),
            ],
            examples=[
                {
                    "description": "回复父会话的提问",
                    "params": {
                        "correlation_id": "msg-abc123",
                        "sender_session_id": "thread:p_xxx:t_main",
                        "content": "当前已定位到根因在 store.py 第 540 行",
                    },
                }
            ],
            usage_notes=["严禁跨 Principal/Space 回复"],
            tags=["subagent", "p2p", "reply", "multi_agent"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        exec_ctx: Dict[str, Any] = kwargs.get("__execution_context__") or {}
        my_sid = str(exec_ctx.get("session_id") or "").strip()
        corr_id = str(kwargs.get("correlation_id") or "").strip()
        sender_sid = str(kwargs.get("sender_session_id") or "").strip()
        content = str(kwargs.get("content") or "").strip()

        if not corr_id:
            return ToolResult(
                success=False,
                message="缺少 correlation_id",
                error="MISSING_CORRELATION_ID",
            )
        if not sender_sid:
            return ToolResult(
                success=False,
                message="缺少 sender_session_id",
                error="MISSING_SENDER_SESSION",
            )
        if not content:
            return ToolResult(
                success=False, message="缺少 content", error="MISSING_CONTENT"
            )

        guard_err = _guard_same_owner_p2p(my_sid, sender_sid, self._core_pool)
        if guard_err is not None:
            return guard_err

        scheduler = _resolve_scheduler(self._scheduler, self._core_pool)
        if scheduler is None:
            return ToolResult(
                success=False,
                message="KernelScheduler 不可用",
                error="SCHEDULER_UNAVAILABLE",
            )

        message_id = f"reply-{uuid.uuid4().hex[:12]}"
        if scheduler.has_p2p_reply_waiter(corr_id):
            scheduler.complete_p2p_reply(corr_id, content)
            return ToolResult(
                success=True,
                data={"message_id": message_id, "correlation_id": corr_id},
                message=f"已回复等待中的消息 {corr_id}",
            )

        formatted = (
            f"[来自 [{my_sid}] 的回复（correlation_id={corr_id}）]\n{content}"
        )
        try:
            reply_payload = {
                "message_id": message_id,
                "correlation_id": corr_id,
                "sender_session": my_sid,
                "message_type": "reply",
                "require_reply": False,
                "content": content,
                "text": formatted,
            }
            wake_waiter_fn = getattr(scheduler, "wake_agent_inbox_waiter", None)
            woke_waiter = (
                callable(wake_waiter_fn)
                and wake_waiter_fn(sender_sid, reply_payload) is True
            )
            delivered = woke_waiter
            if not delivered and is_thread_session(sender_sid):
                delivered = deliver_thread_inbox(
                    sender_sid,
                    kind="p2p_reply",
                    payload=reply_payload,
                    wake=True,
                    dedupe_key=f"p2p_reply:{message_id}",
                    text=formatted,
                )
                if delivered:
                    wake_thread_inbox_if_pending(
                        sender_sid,
                        scheduler=scheduler,
                        core_pool=self._core_pool,
                        chat_id_hint=feishu_chat_hint_for_thread_session(sender_sid),
                    )
            if not delivered:
                agent_msg = AgentMessage(
                    message_id=message_id,
                    sender_session=my_sid or "unknown",
                    receiver_session=sender_sid,
                    message_type="reply",
                    correlation_id=corr_id,
                    require_reply=False,
                )
                req = KernelRequest.create(
                    text=formatted,
                    session_id=sender_sid,
                    frontend_id=P2P_REQUEST_FRONTEND_TAG,
                    metadata={METADATA_KEY_AGENT_MESSAGE: agent_msg},
                )
                scheduler.inject_turn(req)
            scheduler.complete_p2p_reply(corr_id, content)
        except Exception as exc:
            return ToolResult(
                success=False, message=f"投递回复失败: {exc}", error="INJECT_FAILED"
            )
        return ToolResult(
            success=True,
            data={"message_id": message_id, "correlation_id": corr_id},
            message=f"已向 {sender_sid} 发送回复",
        )


# =============================================================================
# Tool 9: wait_for_agent_message
# =============================================================================


class WaitForAgentMessageTool(BaseTool):
    """阻塞等待发给当前 Thread 的下一条 P2P 消息。"""

    def __init__(
        self,
        *,
        core_pool: Optional["CorePool"] = None,
        scheduler: Optional["KernelScheduler"] = None,
    ) -> None:
        self._core_pool = core_pool
        self._scheduler = scheduler

    @property
    def name(self) -> str:
        return "wait_for_agent_message"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="wait_for_agent_message",
            description="阻塞等待其他同 Owner Agent 通过 send_message_to_agent 发给当前 Thread 的下一条 P2P 消息。",
            parameters=[
                ToolParameter(
                    name="timeout_seconds",
                    type="number",
                    description="最长等待秒数（默认读取 agent.subagent_wait_timeout_seconds）",
                    required=False,
                )
            ],
            examples=[
                {
                    "description": "等待兄弟 Agent 发来协作消息",
                    "params": {"timeout_seconds": 60},
                }
            ],
            usage_notes=["超时未收到消息返回 WAIT_INBOX_TIMEOUT"],
            tags=["subagent", "p2p", "wait", "multi_agent"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        exec_ctx: Dict[str, Any] = kwargs.get("__execution_context__") or {}
        my_sid = str(exec_ctx.get("session_id") or "").strip()
        if not my_sid:
            return ToolResult(
                success=False,
                message="缺少 __execution_context__.session_id",
                error="MISSING_SESSION",
            )
        scheduler = _resolve_scheduler(self._scheduler, self._core_pool)
        if scheduler is None:
            return ToolResult(
                success=False,
                message="KernelScheduler 不可用",
                error="SCHEDULER_UNAVAILABLE",
            )
        cfg = get_config()
        timeout_s = float(
            kwargs["timeout_seconds"]
            if kwargs.get("timeout_seconds") is not None
            else getattr(cfg.agent, "subagent_wait_timeout_seconds", 300)
        )
        # Fast path: if a P2P message already landed in this Thread's durable inbox
        # before wait_for_agent_message was invoked, claim and return it immediately
        # so sibling Agents never lose a wakeup due to timing races.
        parsed = parse_thread_session_id(my_sid)
        if parsed is not None:
            owner_ref, thread_id = parsed
            store = resolve_thread_store(owner_ref)
            if store is not None:
                try:
                    turn_id = int(exec_ctx.get("turn_id") or 0)
                except (TypeError, ValueError):
                    turn_id = 0
                try:
                    pending = store.pop_pending_inbox(
                        thread_id,
                        kinds=("p2p", "p2p_reply"),
                        consumed_turn_id=turn_id,
                    )
                except Exception as exc:
                    logger.warning(
                        "wait_for_agent_message: pop_pending_inbox failed for %s: %s",
                        my_sid,
                        exc,
                    )
                    pending = None
                if pending is not None:
                    payload = dict(pending.payload or {})
                    payload.setdefault("inbox_id", pending.inbox_id)
                    payload.setdefault("kind", pending.kind)
                    return ToolResult(
                        success=True,
                        data=payload,
                        message="收到来自其他 Agent 的 P2P 消息",
                    )

        fut = scheduler.register_agent_inbox_waiter(my_sid)
        try:
            payload = await asyncio.wait_for(fut, timeout=timeout_s)
            return ToolResult(
                success=True,
                data=payload,
                message="收到来自其他 Agent 的 P2P 消息",
            )
        except asyncio.TimeoutError:
            cancel_fn = getattr(scheduler, "cancel_agent_inbox_waiter", None)
            if callable(cancel_fn):
                cancel_fn(my_sid, expected=fut)
            return ToolResult(
                success=False,
                message=f"等待 P2P 消息超时 ({int(timeout_s)}s)",
                error="WAIT_INBOX_TIMEOUT",
            )
