"""
KernelScheduler — 单线程异步调度器。

类比 OS 进程调度器，InputQueue + dispatch_loop + create_task 实现跨 session 真并发

设计原则：
- asyncio.PriorityQueue 按 (priority, enqueued_at) 排序，高优先级先处理，同优先级 FIFO
- _dispatch_loop 使用 create_task，不 await 任务本身，让多个 session 的 IO 真正并发（协作式）
- submit() 语义收敛为「仅提交到 [in] 队列」，返回 request_id
- 所有结果统一经 OutputBus.publish() 广播；需要同步等待的一方按 request_id await
- 输出单出口：Scheduler 不持有 push_queues，消费方通过 subscribe_out() 自行缓冲
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Dict, Mapping, Optional, Union

from agent_core.interfaces import AgentHooks, AgentRunResult
from agent_core.kernel_interface import KernelRequest
from system.multi_agent.constants import (
    METADATA_KEY_AGENT_MESSAGE,
    P2P_REQUEST_FRONTEND_TAG,
)

from .output_bus import OutputBus

if TYPE_CHECKING:
    from .core_pool import CorePool
    from .kernel import AgentKernel

logger = logging.getLogger(__name__)

_IN_QUEUE_WARN_THRESHOLD = 500
# 对方没调 reply_to_message 时，只把本轮输出的末尾交回去，避免整段过程文本灌进对方上下文。
_P2P_FALLBACK_MAX_CHARS = 800


def _p2p_fallback_excerpt(output_text: str) -> str:
    text = (output_text or "").strip()
    if len(text) <= _P2P_FALLBACK_MAX_CHARS:
        return text
    tail = text[-_P2P_FALLBACK_MAX_CHARS:]
    return "…（本轮输出已截断，仅保留末尾）\n" + tail

# 调度器兜底捕获：部分异常（如某些 ReadTimeout）str(exc) 为空，需拼装可读说明
_KERNEL_TASK_ERR_HINTS: dict[str, str] = {
    "ReadTimeout": "多为等待远端 HTTP 响应超时（如 LLM/API 较慢），可重试或调大 read timeout。",
    "ConnectTimeout": "连接远端超时，请检查网络与代理。",
    "WriteTimeout": "发送请求超时，可检查上行网络。",
    "PoolTimeout": "连接池耗尽或获取连接超时。",
}


def _kernel_task_exception_detail(exc: BaseException) -> str:
    """生成写入用户端/会话日志的异常说明，避免 str(exc) 为空时无处可查。"""
    text = (str(exc) or "").strip()
    if not text:
        args = getattr(exc, "args", ()) or ()
        arg_bits = [str(a) for a in args if str(a).strip()]
        if arg_bits:
            text = f"{type(exc).__name__}: {', '.join(arg_bits)}"
        else:
            text = type(exc).__name__

    req = getattr(exc, "request", None)
    if req is not None:
        url = getattr(req, "url", None)
        if url:
            method = (getattr(req, "method", None) or "HTTP").upper()
            text = f"{text}（{method} {url}）"

    hint = _KERNEL_TASK_ERR_HINTS.get(type(exc).__name__, "")
    if hint:
        text = f"{text} {hint}"
    return text


def _classify_request_error(
    exc: BaseException,
    *,
    agent: Any = None,
    request: Any = None,
):
    """把请求级异常归一成 LLMErrorInfo；分类失败时返回 None（绝不抛）。"""
    try:
        from agent_core.llm.error_info import classify_llm_error

        provider_name = None
        model_name = None
        llm_client = getattr(agent, "_llm_client", None) if agent is not None else None
        if llm_client is not None:
            try:
                provider_name = llm_client.active_provider_name
            except Exception:  # noqa: BLE001
                provider_name = None
            try:
                model_name = llm_client.model
            except Exception:  # noqa: BLE001
                model_name = None
        return classify_llm_error(exc, provider=provider_name, model=model_name)
    except Exception:  # noqa: BLE001
        return None


def _request_source_and_user(request: Any) -> tuple[str, Optional[str]]:
    metadata = getattr(request, "metadata", None) or {}
    source = str(metadata.get("source") or getattr(request, "frontend_id", "") or "")
    user_id = metadata.get("user_id")
    return source, (str(user_id) if user_id else None)


def _request_user_text(request: Any, limit: int = 300) -> str:
    """取「用户真正说了什么」，而不是拼装后的完整 prompt。"""
    metadata = getattr(request, "metadata", None) or {}
    sy = metadata.get("shuiyuan_meta")
    if isinstance(sy, dict):
        raw = sy.get("user_message")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()[:limit]
    text = str(getattr(request, "text", "") or "")
    return text.strip()[:limit]


async def _notify_request_error(err_info: Any, *, request: Any, session_id: str) -> None:
    """把结构化错误推给 owner 飞书；失败只记日志。"""
    try:
        from system.kernel.error_notify import notify_operator_error

        source, user_id = _request_source_and_user(request)
        metadata = getattr(request, "metadata", None) or {}
        extra: Dict[str, str] = {}
        sy = metadata.get("shuiyuan_meta")
        if isinstance(sy, dict):
            if sy.get("topic_title"):
                extra["话题"] = str(sy["topic_title"])
            loc_bits = []
            if sy.get("topic_id"):
                loc_bits.append(f"topic {sy['topic_id']}")
            if sy.get("post_number"):
                loc_bits.append(f"#{sy['post_number']}")
            if loc_bits:
                extra["位置"] = " / ".join(loc_bits)
        await notify_operator_error(
            error=err_info,
            source=source or "unknown",
            session_id=session_id,
            user_id=user_id,
            user_text=_request_user_text(request),
            stage="模型请求",
            extra_lines=extra or None,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("KernelScheduler: 错误上报失败: %s", exc)


def _infer_memory_owner_from_session_id(session_id: str) -> tuple[str, str]:
    """从 session_id 推断记忆命名空间 (mem_source, mem_user_id)。

    P2P 工具使用 KernelRequest.frontend_id=P2P_REQUEST_FRONTEND_TAG 仅作投递标签，不得作为
    CoreProfile / CoreLifecycleLogger 的 source；此时用 session_id 反推真实 owner。
    """
    sid = (session_id or "").strip()
    if sid.startswith("thread:"):
        from system.automation.thread_session import parse_thread_session_id

        parsed = parse_thread_session_id(sid)
        if parsed is not None:
            ns = "space" if parsed[0].startswith("s_") else "principal"
            return ns, parsed[0]
    if sid.startswith("feishu:"):
        rest = sid[7:]
        parts = rest.split(":")
        if len(parts) >= 2 and parts[0] in ("user", "chat"):
            key = (parts[1] or "").strip()
            if key:
                return "feishu", key
        # 非标准 feishu session_id：去掉冒号以满足 memory_paths 约束
        safe = rest.replace(":", "_").strip()
        return "feishu", safe or "unknown"
    if ":" in sid:
        prefix, rest = sid.split(":", 1)
        p, r = prefix.strip(), rest.strip()
        return p, (r or "root")
    return "cli", "root"


def memory_owner_for_kernel_acquire(request: KernelRequest) -> tuple[str, str]:
    """解析 acquire(..., source=, user_id=) 使用的记忆 owner，供调度与单测断言。"""
    md = request.metadata if isinstance(request.metadata, dict) else {}
    mo_raw = str(md.get("memory_owner") or "").strip()
    profile = request.profile
    if mo_raw and ":" in mo_raw:
        mem_source, mem_user_id = mo_raw.split(":", 1)
        return mem_source.strip(), mem_user_id.strip()
    if profile and (profile.frontend_id or "").strip():
        mem_source = profile.frontend_id.strip()
        mem_user_id = (profile.dialog_window_id or "").strip() or "root"
        return mem_source, mem_user_id
    md_source = str(md.get("source") or "").strip()
    if md_source:
        mem_user_id = str(md.get("user_id") or "root").strip() or "root"
        return md_source, mem_user_id
    if (request.frontend_id or "").strip() == P2P_REQUEST_FRONTEND_TAG:
        return _infer_memory_owner_from_session_id(request.session_id)
    mem_source = str(request.frontend_id or "cli").strip() or "cli"
    mem_user_id = str(md.get("user_id") or "root").strip() or "root"
    return mem_source, mem_user_id


class SubmitHandle:
    """submit 返回句柄：可取 request_id，也可直接 await 结果。"""

    def __init__(self, request_id: str, scheduler: "KernelScheduler") -> None:
        self.request_id = request_id
        self._scheduler = scheduler

    def __await__(self):
        return self._scheduler.wait_result(self.request_id).__await__()


# ---------------------------------------------------------------------------
# KernelScheduler — 调度器
# ---------------------------------------------------------------------------


class KernelScheduler:
    """
    单线程异步调度器，类比 OS 进程调度器。

    - submit(): 将 KernelRequest 投入优先级队列，返回 request_id
    - _dispatch_loop(): 消费队列，每个请求 create_task 独立运行（跨 session 真并发）
    - 乱序完成：快任务先完成先产出到 OutputBus，慢任务继续后台执行

    输出模型：
    - 所有结果统一经 OutputBus.publish() 一个出口
    - submit 调用方通过 Future 精准获取结果
    - 其余消费方通过 subscribe_out() 注册 listener，自行决定缓冲/推送策略

    Usage::

        scheduler = KernelScheduler(kernel=kernel, core_pool=core_pool)
        await scheduler.start()
        request_id = await scheduler.submit(KernelRequest.create(text="...", session_id="..."))
        result = await scheduler.wait_result(request_id)  # 等待该请求完成
        await scheduler.stop()
    """

    def __init__(
        self,
        kernel: "AgentKernel",
        core_pool: "CorePool",
        *,
        hooks_factory: Optional[Callable[[KernelRequest], AgentHooks]] = None,
        ttl_scan_interval: float = 30.0,
    ) -> None:
        self._kernel = kernel
        self._core_pool = core_pool
        set_scheduler = getattr(self._core_pool, "set_scheduler", None)
        if callable(set_scheduler):
            set_scheduler(self)
        self._hooks_factory = hooks_factory
        self._ttl_scan_interval = ttl_scan_interval
        self._queue: asyncio.PriorityQueue[KernelRequest] = asyncio.PriorityQueue()
        self._out_bus = OutputBus()
        self._dispatch_task: Optional[asyncio.Task] = None
        self._ttl_task: Optional[asyncio.Task] = None
        self._stopped = asyncio.Event()
        self._active_tasks: set[asyncio.Task] = set()
        # 错误上报等 fire-and-forget 后台任务（持有引用，避免被 GC 回收）
        self._bg_tasks: set[asyncio.Task] = set()
        # session_id -> in-flight request count（用于阻止 TTL 驱逐运行中的 session）
        self._inflight_sessions: Dict[str, int] = defaultdict(int)
        # per-session 串行化锁：防止同一 session 的并发请求竞争 context/turn_id/DB 写入
        self._session_locks: Dict[str, asyncio.Lock] = {}
        self._session_locks_meta: asyncio.Lock = asyncio.Lock()
        # session_id -> 当前正在运行的 _run_and_route Tasks（用于 cancel_session_tasks）
        self._session_active_tasks: Dict[str, set[asyncio.Task]] = defaultdict(set)
        # 已取消的 session_id，用于拦截仍在队列中尚未 dispatch 的请求
        self._cancelled_sessions: set[str] = set()
        # 单调入队序号与每个 session 的取消水位线：cancel 只截断 cancel 之前入队的旧请求，绝不误杀之后新提交的请求
        self._enqueue_seq: int = 0
        self._request_enqueue_seq: Dict[str, int] = {}
        self._cancel_cutoff_seq: Dict[str, int] = {}
        # session_id -> 仍在优先级队列中、尚未被 dispatch 取出的请求数
        self._queued_by_session: Dict[str, int] = defaultdict(int)
        # send_message_to_agent(require_reply=True) 注册的等待：message_id -> Future[{content, source}]
        self._p2p_reply_waiters: Dict[str, "asyncio.Future[Dict[str, Any]]"] = {}
        # wait_for_agent_message：接收方 session_id -> Future[P2P 载荷]
        self._agent_inbox_waiters: Dict[str, asyncio.Future[Dict[str, Any]]] = {}

    async def start(self) -> None:
        """启动调度循环和 TTL 扫描后台任务。

        启动前先执行进程表重建：扫描 checkpoint.json，将上次 kernel 关闭前
        未过期的 Core 恢复到 pool 中，再交由 TTL 循环接管生命周期监控。
        """
        if self._dispatch_task is not None and not self._dispatch_task.done():
            return
        self._stopped.clear()

        # 进程表重建：扫描 checkpoints，恢复未过期 Core
        try:
            restored = await self._core_pool.restore_from_checkpoints()
            if restored:
                logger.info(
                    "KernelScheduler: restored %d session(s) from checkpoint", restored
                )
        except Exception as exc:
            logger.warning("KernelScheduler: restore_from_checkpoints failed: %s", exc)

        self._dispatch_task = asyncio.create_task(
            self._dispatch_loop(), name="kernel-scheduler-dispatch"
        )
        self._ttl_task = asyncio.create_task(
            self._ttl_loop(), name="kernel-scheduler-ttl"
        )
        logger.info(
            "KernelScheduler: started (ttl_scan_interval=%.0fs)",
            self._ttl_scan_interval,
        )

    async def stop(self) -> None:
        """停止调度器，等待所有活跃任务完成。"""
        self._stopped.set()
        for task in (self._dispatch_task, self._ttl_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
        # 关闭前写入 kernel 关闭时间戳，供下次启动用「关闭时间 - checkpoint 时间」判断是否过期
        try:
            from agent_core.agent.memory_paths import get_kernel_shutdown_at_path

            path = get_kernel_shutdown_at_path(self._core_pool._config.memory)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(str(time.time()), encoding="utf-8")
        except Exception as exc:
            logger.warning(
                "KernelScheduler: write kernel_last_shutdown_at failed: %s", exc
            )
        # Kernel 级停止时，确保回收所有仍在 CorePool 中的会话，避免遗留 active Core。
        # cancel_all() 必须在 try/finally 中，确保即使 evict_all() 抛出异常也能执行，
        # 否则所有挂起 Future 将永久悬挂。
        try:
            await self._core_pool.evict_all()
        except Exception as exc:
            logger.warning("KernelScheduler: evict_all on stop failed: %s", exc)
        finally:
            self._cancel_subagent_and_inbox_waiters()
            self._cancel_all_p2p_reply_waiters()
            self._out_bus.cancel_all()
            self._cancelled_sessions.clear()
            self._cancel_cutoff_seq.clear()
            self._request_enqueue_seq.clear()
        logger.info("KernelScheduler: stopped")

    def register_p2p_reply_waiter(
        self, message_id: str
    ) -> "asyncio.Future[Dict[str, Any]]":
        """供 send_message_to_agent(require_reply=True) 注册，等待 reply_to_message 唤醒。

        Future 结果是 ``{"content": str, "source": "explicit"|"fallback_last_message"}``：
        ``source`` 用来区分「对方主动调了 reply_to_message」与「turn 结束兜底拿到的最后一条输出」。
        """
        fut: "asyncio.Future[Dict[str, Any]]" = asyncio.get_running_loop().create_future()
        self._p2p_reply_waiters[message_id] = fut
        return fut

    def has_p2p_reply_waiter(self, message_id: str) -> bool:
        """对方 send_message(require_reply=True) 是否仍在阻塞等待本 correlation_id 的回复。"""
        fut = self._p2p_reply_waiters.get(message_id)
        return fut is not None and not fut.done()

    def complete_p2p_reply(
        self, message_id: str, reply_text: str, *, source: str = "explicit"
    ) -> bool:
        """reply_to_message 成功投递（或 turn 结束兜底）后调用，唤醒阻塞中的 send_message_to_agent。"""
        fut = self._p2p_reply_waiters.pop(message_id, None)
        if fut is None:
            return False
        if fut.done():
            return False
        fut.set_result({"content": reply_text, "source": source})
        return True

    def maybe_complete_p2p_reply_from_turn(
        self, request: Any, output_text: str
    ) -> bool:
        """P2P query 收信方没调 reply_to_message 时的兜底。

        仅当：请求是 P2P、AgentMessage 明确 require_reply、waiter 仍在阻塞（对方没超时也没显式回复）、
        且本轮确实产出了文本时，才用最后一条 assistant 文本完成 waiter，并打
        ``source="fallback_last_message"`` 标记——发送方据此知道这不是协议回复。
        """
        from system.multi_agent.constants import (
            METADATA_KEY_AGENT_MESSAGE,
            P2P_REQUEST_FRONTEND_TAG,
        )

        if (getattr(request, "frontend_id", "") or "").strip() != P2P_REQUEST_FRONTEND_TAG:
            return False
        md = getattr(request, "metadata", None)
        if not isinstance(md, dict):
            return False
        agent_msg = md.get(METADATA_KEY_AGENT_MESSAGE)
        message_id = str(getattr(agent_msg, "message_id", "") or "").strip()
        if not message_id or not bool(getattr(agent_msg, "require_reply", False)):
            return False
        if not self.has_p2p_reply_waiter(message_id):
            return False
        text = _p2p_fallback_excerpt(output_text)
        if not text:
            return False
        ok = self.complete_p2p_reply(
            message_id, text, source="fallback_last_message"
        )
        if ok:
            logger.warning(
                "P2P fallback: session=%s 未调用 reply_to_message，用本轮最后一条输出兜底 message_id=%s"
                "（%d 字符）",
                getattr(request, "session_id", "?"),
                message_id,
                len(text),
            )
        return ok

    def cancel_p2p_reply_waiter(self, message_id: str) -> None:
        """超时或投递失败时取消防抖，避免悬挂 Future。"""
        fut = self._p2p_reply_waiters.pop(message_id, None)
        if fut is not None and not fut.done():
            fut.cancel()

    def _cancel_all_p2p_reply_waiters(self) -> None:
        for _mid, fut in list(self._p2p_reply_waiters.items()):
            if not fut.done():
                fut.cancel()
        self._p2p_reply_waiters.clear()

    def register_agent_inbox_waiter(
        self, session_id: str
    ) -> asyncio.Future[Dict[str, Any]]:
        """子 Agent wait_for_agent_message：下一条 P2P 投递前注册（同 session 仅保留最新 waiter）。"""
        loop = asyncio.get_running_loop()
        old = self._agent_inbox_waiters.get(session_id)
        if old is not None and not old.done():
            old.cancel()
        fut = loop.create_future()
        self._agent_inbox_waiters[session_id] = fut
        return fut

    def wake_agent_inbox_waiter(
        self, session_id: str, payload: Dict[str, Any]
    ) -> bool:
        """若目标 session 正阻塞在 wait_for_agent_message，立即唤醒并交付消息，返回 True。"""
        sid = (session_id or "").strip()
        if not sid:
            return False
        fut = self._agent_inbox_waiters.pop(sid, None)
        if fut is None or fut.done():
            return False
        fut.set_result(dict(payload))
        return True

    def cancel_agent_inbox_waiter(
        self,
        session_id: str,
        *,
        expected: Optional[asyncio.Future[Dict[str, Any]]] = None,
    ) -> None:
        """超时或取消时清理 waiter，避免悬挂引用。"""
        sid = (session_id or "").strip()
        if not sid:
            return
        cur = self._agent_inbox_waiters.get(sid)
        if cur is None:
            return
        if expected is not None and cur is not expected:
            return
        self._agent_inbox_waiters.pop(sid, None)
        if not cur.done():
            cur.cancel()

    def _maybe_wake_agent_inbox_waiter(self, request: KernelRequest) -> None:
        """P2P 注入即将被本 session 处理时，先唤醒 wait_for_agent_message。"""
        if (request.frontend_id or "").strip() != P2P_REQUEST_FRONTEND_TAG:
            return
        md = request.metadata if isinstance(request.metadata, dict) else {}
        raw = md.get(METADATA_KEY_AGENT_MESSAGE)
        if raw is None:
            return
        from agent_core.kernel_interface.action import AgentMessage

        if not isinstance(raw, AgentMessage):
            return
        agent_msg = raw
        self.wake_agent_inbox_waiter(
            request.session_id,
            {
                "message_id": agent_msg.message_id,
                "sender_session": agent_msg.sender_session,
                "message_type": agent_msg.message_type,
                "content": request.text or "",
                "require_reply": agent_msg.require_reply,
            },
        )

    def _cancel_subagent_and_inbox_waiters(self) -> None:
        for fut in list(self._agent_inbox_waiters.values()):
            if not fut.done():
                fut.cancel()
        self._agent_inbox_waiters.clear()

    @staticmethod
    def _capture_interrupted_thread_commit(
        *,
        agent: Any,
        thread_store: Any,
        thread_id: str,
        thread_turn_id: Any,
        thread_base_seq: Any,
        thread_commit_sink: Any,
        auto_thread_fence: bool,
        session_id: str,
        reason: str,
        include_user_only: bool,
    ) -> bool:
        """Synchronously repair and emit a partial ``interrupted`` CommitPayload if worth keeping."""
        if agent is None or thread_store is None or not thread_id:
            return False
        if not auto_thread_fence and not (
            callable(thread_commit_sink) or isinstance(thread_commit_sink, list)
        ):
            return False
        finalize_fn = getattr(agent, "finalize_interrupted_turn", None)
        if not callable(finalize_fn):
            return False
        try:
            if not finalize_fn(reason=reason, include_user_only=include_user_only):
                return False
            from agent_core.thread.models import ThreadConflict
            from system.automation.thread_coordinator import CommitPayload

            checkpoint = agent.build_thread_checkpoint()
            events = agent.drain_thread_events()
            if not events:
                return False
            has_user = any(getattr(ev, "kind", "") == "user_input" for ev in events)
            consumed_inbox_ids = (
                list(getattr(agent, "_consumed_inbox_ids", []) or [])
                if has_user
                else []
            )
            if has_user:
                setattr(agent, "_consumed_inbox_ids", [])
            payload = CommitPayload(
                events=events,
                checkpoint=checkpoint,
                consumed_inbox_ids=consumed_inbox_ids,
                output_text="",
                status="interrupted",
                error=str(reason or "turn cancelled"),
            )
            delivered = False
            if callable(thread_commit_sink):
                thread_commit_sink(payload)
                delivered = True
            elif isinstance(thread_commit_sink, list):
                thread_commit_sink.append(payload)
                delivered = True
            if auto_thread_fence and thread_turn_id is not None and thread_base_seq is not None:
                try:
                    thread_store.commit_turn(
                        thread_id,
                        int(thread_turn_id),
                        base_seq=int(thread_base_seq),
                        events=payload.events,
                        checkpoint=payload.checkpoint,
                        consumed_inbox_ids=payload.consumed_inbox_ids,
                        turn_status="interrupted",
                        error=payload.error,
                    )
                except ThreadConflict as conflict_exc:
                    if "head 已变化" not in str(conflict_exc):
                        raise
                    refreshed = thread_store.refresh_running_base_seq(
                        thread_id, int(thread_turn_id)
                    )
                    thread_store.commit_turn(
                        thread_id,
                        int(thread_turn_id),
                        base_seq=refreshed,
                        events=payload.events,
                        checkpoint=payload.checkpoint,
                        consumed_inbox_ids=payload.consumed_inbox_ids,
                        turn_status="interrupted",
                        error=payload.error,
                    )
                delivered = True
            return delivered
        except Exception:
            logger.exception(
                "KernelScheduler: capture interrupted thread commit failed "
                "session=%s thread=%s",
                session_id,
                thread_id,
            )
            return False

    async def _get_session_lock(self, session_id: str) -> asyncio.Lock:
        """
        获取指定 session 的串行化锁，不存在时懒创建。

        同一 session 的并发请求在此排队，确保每次只有一个请求驱动 AgentCore，
        防止 context / turn_id / ChatHistoryDB 写入竞争。
        锁对象不主动清理（引用由 dict 持有），session 数量受 max_sessions 约束，内存开销可控。
        """
        async with self._session_locks_meta:
            if session_id not in self._session_locks:
                self._session_locks[session_id] = asyncio.Lock()
            return self._session_locks[session_id]

    @asynccontextmanager
    async def hold_session_lock(self, session_id: str) -> AsyncIterator[None]:
        """与 _run_and_route 共用 per-session 锁，供网关侧 goal 等直接改 AgentCore 时串行化。"""
        lock = await self._get_session_lock(session_id)
        async with lock:
            yield

    @staticmethod
    def _finalize_agent_wake_delivery(
        request: KernelRequest, *, confirmed: bool
    ) -> None:
        md = request.metadata if isinstance(request.metadata, dict) else {}
        wid = str(md.get("_wake_id") or "").strip()
        if not wid:
            return
        try:
            from agent_core.tools.agent_wake import (
                abort_wake_delivery,
                confirm_wake_delivered,
            )

            if confirmed:
                confirm_wake_delivered(wid)
            else:
                abort_wake_delivery(wid)
        except Exception as exc:
            logger.debug(
                "KernelScheduler: finalize agent_wake delivery failed wake_id=%s: %s",
                wid,
                exc,
            )

    async def submit(
        self,
        request: KernelRequest,
    ) -> SubmitHandle:
        """
        将请求投入 [in] 队列，返回 request_id。

        submit 只表达「提交」，不阻塞等待。
        若调用方要同步等待，可调用 wait_result(request_id)。
        """
        self._maybe_clear_cancelled(request.session_id)
        self._out_bus.register_waiter(request.request_id)
        self._track_enqueue(request.session_id, request.request_id)
        await self._queue.put(request)
        logger.debug(
            "KernelScheduler: queued request_id=%s session=%s priority=%d",
            request.request_id[:8],
            request.session_id,
            request.priority,
        )
        return SubmitHandle(request.request_id, self)

    async def wait_result(
        self,
        request_id: Union[str, SubmitHandle],
        timeout_seconds: Optional[float] = None,
    ) -> AgentRunResult:
        """等待指定 request_id 的执行结果。"""
        rid = (
            request_id.request_id
            if isinstance(request_id, SubmitHandle)
            else request_id
        )
        return await self._out_bus.wait_result(rid, timeout_seconds=timeout_seconds)

    def subscribe_out(
        self, session_id: str, callback: Callable[[str, AgentRunResult], Any]
    ) -> str:
        """订阅指定 session 的输出广播。"""
        return self._out_bus.subscribe(session_id, callback)

    def unsubscribe_out(self, session_id: str, subscription_id: str) -> None:
        """取消输出广播订阅。"""
        self._out_bus.unsubscribe(session_id, subscription_id)

    def inject_turn(self, request: KernelRequest) -> None:
        """
        注入一个不等待结果的 fire-and-forget 请求。

        与 submit() 的区别：
        - 不注册 request 等待位（调用方无需 await）
        - 直接 put_nowait 入队（优先级默认 -1，高于普通请求）
        - 完成后通过 OutputBus.publish() 广播给所有订阅者

        典型用途：
        - CorePool.on_sub_complete/on_sub_fail 唤醒父 session（first-done 语义）
        - SendMessageToAgentTool / ReplyToMessageTool 的 P2P 消息投递
        """
        qsize = self._queue.qsize()
        if qsize >= _IN_QUEUE_WARN_THRESHOLD:
            logger.warning(
                "KernelScheduler: input queue size %d exceeds threshold %d, "
                "inject_turn may cause backpressure",
                qsize,
                _IN_QUEUE_WARN_THRESHOLD,
            )
        self._maybe_clear_cancelled(request.session_id)
        self._track_enqueue(request.session_id, request.request_id)
        self._queue.put_nowait(request)
        text_len = len(request.text or "")
        source = (request.metadata or {}).get("source", request.frontend_id or "")
        logger.info(
            "KernelScheduler: inject_turn enqueued request_id=%s session_id=%s source=%s text_len=%s",
            request.request_id[:8],
            request.session_id,
            source,
            text_len,
            extra={"request_id": request.request_id, "session_id": request.session_id},
        )

    async def cancel_session_tasks(self, session_id: str) -> bool:
        """取消指定 session 当前正在执行或已入队的任务（绝不毒化之后新提交的请求）。

        按主流 harness 的 generation/watermark 语义处理：
        - 空闲 session（无活跃任务、无在途、无排队）：直接 no-op 返回 False，不留取消标记
        - 正在执行 (_session_active_tasks)：cancel 并等待其 finally / _cleanup 完成
        - 已入队尚未 dispatch：记录当前入队序号水位线 ``_cancel_cutoff_seq``，只跳过
          ``enqueue_seq <= cutoff`` 的旧请求；cancel 之后新提交的请求序号大于水位线，不受影响
        """
        cutoff = self._enqueue_seq
        tasks = self._session_active_tasks.get(session_id, set())
        active_tasks = [t for t in list(tasks) if not t.done()]
        has_queued = self._queued_by_session.get(session_id, 0) > 0
        has_inflight = self.session_inflight_request_count(session_id) > 0

        if not active_tasks and not has_queued and not has_inflight:
            self.clear_cancelled(session_id)
            logger.info(
                "KernelScheduler: cancel_session_tasks no-op for idle session_id=%s",
                session_id,
            )
            return False

        self._cancel_cutoff_seq[session_id] = max(
            cutoff, self._cancel_cutoff_seq.get(session_id, 0)
        )
        self._cancelled_sessions.add(session_id)
        cancelled_any = bool(active_tasks)
        for task in active_tasks:
            task.cancel()
        # 等待被取消的任务实际完成（finally 块跑完、done 回调 fired）。
        if active_tasks:
            _done, pending = await asyncio.wait(active_tasks, timeout=300.0)
            if pending:
                logger.error(
                    "KernelScheduler: cancel timeout for session_id=%s after 300s, "
                    "%d task(s) still pending, forcing clear_cancelled",
                    session_id,
                    len(pending),
                )
        self._maybe_clear_cancelled(session_id)
        if cancelled_any:
            logger.info(
                "KernelScheduler: cancelled %d active task(s) for session_id=%s",
                len(active_tasks),
                session_id,
            )
        else:
            logger.info(
                "KernelScheduler: marked queued session_id=%s as cancelled up to seq=%d",
                session_id,
                self._cancel_cutoff_seq.get(session_id, cutoff),
            )
        return cancelled_any

    async def _dispatch_loop(self) -> None:
        """
        分发循环主体。

        从优先级队列取出请求，每个请求 create_task 独立执行，
        不 await 任务本身，确保多 session 并发不互相阻塞。
        """
        while not self._stopped.is_set():
            try:
                request = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            self._track_dequeue(request.session_id)
            if self._is_request_cancelled(request):
                self._request_enqueue_seq.pop(request.request_id, None)
                logger.info(
                    "KernelScheduler: skipping cancelled queued request "
                    "session_id=%s request_id=%s",
                    request.session_id,
                    request.request_id[:8],
                )
                await self._out_bus.publish_error(
                    request.request_id,
                    asyncio.CancelledError("session cancelled while queued"),
                )
                self._finalize_agent_wake_delivery(request, confirmed=False)
                self._queue.task_done()
                self._maybe_clear_cancelled(request.session_id)
                continue

            task = asyncio.create_task(
                self._run_and_route(request),
                name=f"kernel-req-{request.request_id[:8]}",
            )
            self._active_tasks.add(task)
            self._session_active_tasks[request.session_id].add(task)

            def _cleanup(
                t: asyncio.Task,
                sid: str = request.session_id,
                rid: str = request.request_id,
            ) -> None:
                self._request_enqueue_seq.pop(rid, None)
                self._active_tasks.discard(t)
                task_set = self._session_active_tasks.get(sid)
                if task_set is not None:
                    task_set.discard(t)
                    if not task_set:
                        self._session_active_tasks.pop(sid, None)
                # 无论 task_set 是否为空，只要该 session 无已派发的 inflight 任务，
                # 就清除 cancel 标记。否则 skip 型任务的 _cleanup 会让 task_set
                # 永远非空，cancel 标记无法被清理，会话永久拒收新请求。
                if sid in self._cancelled_sessions:
                    self._maybe_clear_cancelled(sid)

            task.add_done_callback(_cleanup)
            # task_done() 使 queue.join() 能正确追踪完成状态
            task.add_done_callback(lambda _: self._queue.task_done())

    async def _ttl_loop(self) -> None:
        """
        TTL 扫描后台循环。

        每隔 ttl_scan_interval 秒扫描一次 CorePool，
        将超过 session_expired_seconds 的 Core 触发 evict 流程。
        """
        while not self._stopped.is_set():
            try:
                await asyncio.sleep(self._ttl_scan_interval)
            except asyncio.CancelledError:
                break
            await self._evict_expired()

    async def _evict_expired(self) -> None:
        """扫描并驱逐所有超时 session。"""
        expired = self._core_pool.scan_expired()
        if not expired:
            return
        runnable = [sid for sid in expired if self._inflight_sessions.get(sid, 0) <= 0]
        skipped = [sid for sid in expired if sid not in runnable]
        if skipped:
            logger.debug(
                "KernelScheduler: skip TTL evict for in-flight session(s): %s",
                skipped,
            )
        if not runnable:
            return
        logger.info(
            "KernelScheduler: TTL scan found %d expired session(s), evicting %d: %s",
            len(expired),
            len(runnable),
            runnable,
        )
        for session_id in runnable:
            try:
                await self._core_pool.evict(session_id)
                logger.info("KernelScheduler: evicted expired session %s", session_id)
            except Exception as exc:
                logger.warning(
                    "KernelScheduler: evict failed (session=%s): %s", session_id, exc
                )

    async def _run_and_route(self, request: KernelRequest) -> None:
        """
        执行单个请求并产出到 OutputBus。

        1. 标记 in-flight（防止 TTL 驱逐运行中的 session）
        2. 获取 per-session 锁（同 session 请求串行执行，防止 context 竞争）
        3. 从 CorePool 获取对应 session 的 AgentCore
        4. 调用 agent.prepare_turn() 执行前置处理（含 memory recall）
        5. 调用 AgentKernel.run() 驱动 AgentCore（上下文压缩由 run_loop 信号触发）
        6. 通过 OutputBus.publish() 广播结果（唯一出口）
        """
        session_id = request.session_id
        req_seq = self._request_enqueue_seq.pop(request.request_id, None)
        if self._is_request_cancelled(request, req_seq=req_seq):
            logger.info(
                "KernelScheduler: skipping cancelled session request session_id=%s request_id=%s",
                session_id,
                request.request_id[:8],
            )
            await self._out_bus.publish_error(
                request.request_id,
                asyncio.CancelledError("session cancelled before dispatch"),
            )
            # 兜底：无 inflight 且无排队时清除 stale cancel 标记。
            # 不用 _session_active_tasks——skip 型 task 自身仍在 set 里且未 done。
            self._maybe_clear_cancelled(session_id)
            self._finalize_agent_wake_delivery(request, confirmed=False)
            return

        self._maybe_wake_agent_inbox_waiter(request)

        self._inflight_sessions[session_id] += 1
        auto_thread_fence = False
        try:
            # 同 session 的并发请求在此排队，确保 context/turn_id/DB 写入不竞争
            session_lock = await self._get_session_lock(session_id)
            async with session_lock:
                agent = None
                turn_id = 0
                run_result = None
                thread_store = None
                thread_commit_sink = None
                thread_id = ""
                thread_turn_id = None
                thread_base_seq = None
                auto_thread_fence = False
                try:
                    # 准备钩子（inject_turn 可经 metadata 注入 Feishu 流式/trace，见 _feishu_hook_ctx finalize）
                    hooks = None
                    feishu_hook_ctx = None
                    if self._hooks_factory:
                        hooks = self._hooks_factory(request)
                    elif isinstance(request.metadata, dict):
                        feishu_hook_ctx = request.metadata.pop("_feishu_hook_ctx", None)
                        raw_hooks = request.metadata.pop("_hooks", None)
                        if isinstance(raw_hooks, AgentHooks):
                            hooks = raw_hooks

                    # 获取 AgentCore（懒加载）
                    # 记忆路径：优先 metadata.memory_owner（feishu:uid），与 job 配置一致；
                    # 否则用 CoreProfile.frontend_id/dialog_window_id；再否则 metadata.source/user_id。
                    # frontend_id=P2P 标签仅为投递语义，不得作为 mem_source（见 memory_owner_for_kernel_acquire）。
                    md = request.metadata if isinstance(request.metadata, dict) else {}
                    mo_raw = str(md.get("memory_owner") or "").strip()
                    thread_memory_owner_dir = str(
                        md.get("_memory_owner_dir") or ""
                    ).strip()
                    principal_os_user = str(md.get("_principal_os_user") or "").strip()
                    profile = request.profile
                    mem_source, mem_user_id = memory_owner_for_kernel_acquire(request)

                    acquire_kwargs = {
                        "source": mem_source,
                        "user_id": mem_user_id,
                        "profile": profile,
                    }
                    if thread_memory_owner_dir:
                        acquire_kwargs["memory_owner_dir"] = thread_memory_owner_dir
                    if principal_os_user:
                        acquire_kwargs["os_user"] = principal_os_user
                    agent = await self._core_pool.acquire(
                        request.session_id,
                        **acquire_kwargs,
                    )
                    # Endpoint-managed turns carry a ThreadStore and a durable
                    # turn fence through daemon-local metadata. Attach that
                    # state before prepare_turn so the user message and every
                    # tool result enter the same TurnBuffer.
                    thread_store = md.pop("_thread_store", None)
                    thread_commit_sink = md.pop("_thread_commit_sink", None)
                    md.pop("_memory_owner_dir", None)
                    md.pop("_principal_os_user", None)
                    thread_id = str(md.pop("_thread_id", "") or "").strip()
                    thread_owner_ref = str(
                        md.pop("_thread_owner_ref", "") or mem_user_id or ""
                    ).strip()
                    thread_turn_id = md.pop("_thread_turn_id", None)
                    thread_base_seq = md.pop("_thread_base_seq", None)
                    thread_profile = md.pop("_thread_profile", None)
                    auto_thread_fence = False
                    if thread_store is None or not thread_id:
                        from system.automation.thread_session import (
                            begin_injected_thread_turn,
                            parse_thread_session_id,
                            resolve_thread_store,
                        )

                        parsed_thread = parse_thread_session_id(session_id)
                        if parsed_thread is not None:
                            auto_owner, auto_thread_id = parsed_thread
                            auto_store = resolve_thread_store(auto_owner)
                            if auto_store is not None:
                                thread_store = auto_store
                                thread_id = auto_thread_id
                                thread_owner_ref = thread_owner_ref or auto_owner
                                turn_record, thread_base_seq = begin_injected_thread_turn(
                                    thread_store,
                                    thread_id,
                                    request.text,
                                    source=str(md.get("source") or "system"),
                                    frontend_id=str(request.frontend_id or ""),
                                )
                                thread_turn_id = turn_record.turn_id
                                auto_thread_fence = True
                                setattr(agent, "_auto_thread_fence", True)
                    if thread_store is not None and thread_id:
                        from dataclasses import replace

                        from agent_core.thread.context_builder import ContextBuilder
                        from agent_core.thread.runtime import _swap_chat_tools

                        current_thread_id = str(
                            getattr(agent, "thread_id", None)
                            or getattr(agent, "_thread_id", "")
                            or ""
                        )
                        prev_store = getattr(agent, "thread_store", None)
                        needs_resync = bool(getattr(agent, "_thread_needs_resync", False))
                        if (
                            needs_resync
                            or prev_store is not thread_store
                            or current_thread_id != thread_id
                        ):
                            state = thread_store.load_state(thread_id)
                            checkpoint = state.checkpoint
                            messages = ContextBuilder().build(state)
                            agent.restore_from_thread_checkpoint(
                                replace(
                                    checkpoint,
                                    thread_id=thread_id,
                                    recent_messages=messages,
                                )
                            )
                            if (
                                prev_store is not None
                                and prev_store is not thread_store
                                and callable(getattr(prev_store, "close", None))
                            ):
                                try:
                                    prev_store.close()
                                except Exception:
                                    pass
                            agent._thread_store = thread_store
                            agent._thread_id = thread_id
                            agent._thread_kind = state.thread.kind
                            agent._owner_ref = thread_owner_ref or mem_user_id
                            agent._thread_needs_resync = False
                            _swap_chat_tools(agent, thread_store)
                        elif not getattr(agent, "_thread_kind", None):
                            meta = thread_store.get_thread(thread_id)
                            if meta is not None:
                                agent._thread_kind = meta.kind
                        agent._turn_profile = thread_profile
                        agent._thread_content_refs = list(
                            md.get("content_refs") or []
                        )
                        agent.begin_thread_turn(
                            turn_id=int(thread_turn_id),
                            base_seq=int(thread_base_seq),
                            author_ref=str(md.pop("_thread_author_ref", "") or "")
                            or None,
                            channel_id=str(md.pop("_thread_channel_id", "") or "")
                            or None,
                            endpoint_id=str(md.pop("_thread_endpoint_id", "") or "")
                            or None,
                            inbox_wake=bool(md.get("inbox_wake")),
                        )
                    # 供工具层解析 MEMORY.md / 与任务 owner 对齐（即使 agent._source 曾为 cron:job）
                    setattr(agent, "_job_memory_owner", mo_raw or None)
                    # cron evict 摘要 opt-in 标志（core_pool.evict 读取；默认 cron 不写 recent_topic）
                    setattr(
                        agent,
                        "_job_write_recent_topic",
                        bool(md.get("write_recent_topic", False)),
                    )

                    # Core 级生命周期日志接入（在 prepare_turn 之前注入，确保用户消息被记录）
                    entry = self._core_pool.get_live_entry(session_id)
                    # 飞书 chat_id 与子 Thread 元数据：供工具 execution_context 与 terminal.ps
                    if isinstance(request.metadata, dict) and entry is not None:
                        fcid = str(request.metadata.get("feishu_chat_id") or "").strip()
                        if fcid:
                            entry.feishu_chat_id = fcid
                        sub_parent = str(
                            request.metadata.get("_subagent_parent_session_id") or ""
                        ).strip()
                        if sub_parent:
                            entry.parent_session_id = sub_parent
                        sub_task = str(
                            request.metadata.get("_subagent_task_description") or ""
                        ).strip()
                        if sub_task:
                            entry.task_description = sub_task
                    if entry is not None:
                        setattr(
                            agent,
                            "_parent_session_id",
                            str(getattr(entry, "parent_session_id", "") or "").strip(),
                        )
                    core_logger = (
                        getattr(entry, "logger", None) if entry is not None else None
                    )
                    if core_logger is not None and agent._session_logger is None:
                        agent._session_logger = core_logger  # type: ignore[assignment]

                    content_items = request.metadata.get("content_items")
                    if content_items:
                        logger.info(
                            "scheduler: injecting %d content_items into LLM context for session=%s (types=%s)",
                            len(content_items),
                            session_id,
                            [str(i.get("type")) for i in content_items[:3]],
                        )

                    # 前置处理：同步外部更新、memory recall、写入用户消息
                    turn_id = await agent.prepare_turn(request.text, content_items)

                    # Core 级生命周期日志：记录本轮输入（在 prepare_turn 之后可获得 turn_id）
                    if core_logger is not None:
                        try:
                            core_logger.on_turn_start(
                                turn_id, request.text, request_id=request.request_id
                            )
                        except Exception:
                            pass

                    # 驱动 AgentCore（on_signal: 每次 Return/Tool_call 时刷新 TTL）
                    def _on_signal() -> None:
                        self._core_pool.touch(session_id)

                    md_ch: Dict[str, Any] = {}
                    if isinstance(request.metadata, dict):
                        for _k in ("feishu_chat_id", "feishu_open_id"):
                            if _k in request.metadata and request.metadata[_k]:
                                md_ch[_k] = request.metadata[_k]

                    # Restore IPC stream ContextVars lost during scheduler dispatch.
                    # Scheduler's _dispatch_loop creates tasks via asyncio.create_task,
                    # which inherits ContextVars from _dispatch_loop, not from the IPC handler.
                    # Forward functions are passed through metadata instead.
                    ipc_ask_fwd = md.pop("_ipc_ask_user_forward", None)
                    ipc_perm_fwd = md.pop("_ipc_permission_forward", None)
                    ipc_perm_sid = md.pop("_ipc_permission_session_id", None)
                    ipc_ws_fwd = md.pop("_ipc_workspace_notice_forward", None)

                    _run_result_holder: Dict[str, Any] = {}

                    async def _do_run() -> None:
                        nonlocal feishu_hook_ctx
                        r = await self._kernel.run(
                            agent,
                            turn_id=turn_id,
                            hooks=hooks,
                            on_signal=_on_signal,
                            channel_metadata=md_ch or None,
                        )
                        if feishu_hook_ctx is not None:
                            r = await feishu_hook_ctx.finalize_after_run(r)
                        _run_result_holder["result"] = r

                    if ipc_ask_fwd or ipc_perm_fwd or ipc_perm_sid or ipc_ws_fwd:
                        from contextlib import AsyncExitStack

                        from agent_core.permissions.ask_user_registry import (
                            ask_user_ipc_stream_notify_scope,
                        )
                        from agent_core.permissions.wait_registry import (
                            permission_ipc_stream_notify_scope,
                            permission_session_notify_scope,
                        )
                        from agent_core.remote.workspace_notice import (
                            workspace_switch_notify_scope,
                        )

                        async with AsyncExitStack() as stack:
                            if ipc_perm_sid and ipc_perm_fwd:
                                await stack.enter_async_context(
                                    permission_session_notify_scope(
                                        ipc_perm_sid, ipc_perm_fwd
                                    )
                                )
                            if ipc_ask_fwd:
                                await stack.enter_async_context(
                                    ask_user_ipc_stream_notify_scope(ipc_ask_fwd)
                                )
                            if ipc_perm_fwd:
                                await stack.enter_async_context(
                                    permission_ipc_stream_notify_scope(ipc_perm_fwd)
                                )
                            if ipc_ws_fwd:
                                await stack.enter_async_context(
                                    workspace_switch_notify_scope(ipc_ws_fwd)
                                )
                            await _do_run()
                    else:
                        await _do_run()

                    run_result = _run_result_holder["result"]

                    # P2P query 兜底：收信方这一轮没调 reply_to_message 时，
                    # 用其最后一条输出完成发送方的 waiter（带 fallback 标记，避免静默超时）。
                    try:
                        self.maybe_complete_p2p_reply_from_turn(
                            request,
                            getattr(run_result, "output_text", "") or "",
                        )
                    except Exception:
                        logger.debug(
                            "KernelScheduler: p2p fallback hook failed request_id=%s",
                            request.request_id[:8],
                            exc_info=True,
                        )

                    # 后处理
                    await agent._finalize_turn(run_result)

                    if thread_store is not None and thread_id:
                        from agent_core.thread.models import ThreadConflict
                        from system.automation.thread_coordinator import CommitPayload

                        checkpoint = agent.build_thread_checkpoint()
                        events = agent.drain_thread_events()
                        consumed_inbox_ids = list(
                            getattr(agent, "_consumed_inbox_ids", []) or []
                        )
                        setattr(agent, "_consumed_inbox_ids", [])
                        payload = CommitPayload(
                            events=events,
                            checkpoint=checkpoint,
                            consumed_inbox_ids=consumed_inbox_ids,
                            output_text=run_result.output_text,
                        )
                        # NEVER put CommitPayload into run_result.metadata:
                        # OutputBus fans out run_result.metadata to JSON push
                        # queues (poll_frontend_push), where non-JSON objects
                        # crash serialization and drop the frontend connection.
                        if callable(thread_commit_sink):
                            thread_commit_sink(payload)
                        elif isinstance(thread_commit_sink, list):
                            thread_commit_sink.append(payload)
                        if auto_thread_fence:
                            try:
                                try:
                                    thread_store.commit_turn(
                                        thread_id,
                                        int(thread_turn_id),
                                        base_seq=int(thread_base_seq),
                                        events=payload.events,
                                        checkpoint=payload.checkpoint,
                                        consumed_inbox_ids=payload.consumed_inbox_ids,
                                    )
                                except ThreadConflict as conflict_exc:
                                    if "head 已变化" not in str(conflict_exc):
                                        raise
                                    refreshed = thread_store.refresh_running_base_seq(
                                        thread_id, int(thread_turn_id)
                                    )
                                    thread_store.commit_turn(
                                        thread_id,
                                        int(thread_turn_id),
                                        base_seq=refreshed,
                                        events=payload.events,
                                        checkpoint=payload.checkpoint,
                                        consumed_inbox_ids=payload.consumed_inbox_ids,
                                    )
                            except Exception:
                                logger.exception(
                                    "KernelScheduler: auto thread commit failed "
                                    "session=%s thread=%s turn=%s",
                                    session_id,
                                    thread_id,
                                    thread_turn_id,
                                )
                                try:
                                    thread_store.mark_turn(
                                        thread_id,
                                        int(thread_turn_id),
                                        "failed",
                                        error="auto commit failed",
                                    )
                                except Exception:
                                    logger.debug(
                                        "KernelScheduler: mark auto turn failed",
                                        exc_info=True,
                                    )

                    # Core 级生命周期日志：记录本轮输出（正常路径）
                    if core_logger is not None:
                        try:
                            core_logger.on_turn_end(
                                turn_id,
                                output_text=run_result.output_text,
                                metadata=run_result.metadata,
                                request_id=request.request_id,
                            )
                        except Exception:
                            pass

                    # 刷新 TTL（每次请求完成后更新活跃时间）
                    self._core_pool.touch(session_id)

                    # 统一发布到 OutputBus（唯一出口）：
                    # - submit 等待者通过 Future 获取结果
                    # - 所有 subscriber 通过 listener 回调获取结果
                    await self._out_bus.publish(session_id, request.request_id, run_result)
                    self._finalize_agent_wake_delivery(request, confirmed=True)

                except asyncio.CancelledError:
                    # 取消时优先构建同构的部分提交载荷（status="interrupted"），
                    # 保留 user_input、已完成工具与半截流式正文；仅在未产出载荷或提交失败时强制重载。
                    partial_preserved = self._capture_interrupted_thread_commit(
                        agent=agent,
                        thread_store=thread_store,
                        thread_id=thread_id,
                        thread_turn_id=thread_turn_id,
                        thread_base_seq=thread_base_seq,
                        thread_commit_sink=thread_commit_sink,
                        auto_thread_fence=auto_thread_fence,
                        session_id=session_id,
                        reason="turn cancelled",
                        include_user_only=True,
                    )
                    if agent is not None:
                        if (
                            not partial_preserved
                            and getattr(agent, "thread_store", None) is not None
                        ):
                            setattr(agent, "_thread_needs_resync", True)
                        try:
                            await agent._finalize_turn(None)
                        except Exception:
                            pass
                    # 异常/取消路径：记录 turn_end，保证每轮都有结束记录
                    entry = self._core_pool.get_live_entry(session_id)
                    core_logger = (
                        getattr(entry, "logger", None) if entry is not None else None
                    )
                    if core_logger is not None:
                        try:
                            core_logger.on_turn_end(
                                turn_id,
                                output_text="",
                                metadata={
                                    "cancelled": True,
                                    "partial_preserved": partial_preserved,
                                    "reason": "kernel task cancelled",
                                },
                                request_id=request.request_id,
                            )
                        except Exception:
                            pass
                    await self._out_bus.publish_error(
                        request.request_id,
                        asyncio.CancelledError("kernel task cancelled"),
                    )
                    self._finalize_agent_wake_delivery(request, confirmed=False)
                    raise
                except Exception as exc:
                    err_detail = _kernel_task_exception_detail(exc)
                    # 结构化错误信息：供前端兜底回复、owner 通知与日志诊断使用
                    err_info = _classify_request_error(exc, agent=agent, request=request)
                    # 若本轮已执行过工具或已流出正文，保留已完成进度并标 interrupted；
                    # 第 1 步纯硬错误（如 401/500 且 0 工具 0 正文）保持 failed 不污染历史。
                    partial_preserved = self._capture_interrupted_thread_commit(
                        agent=agent,
                        thread_store=thread_store,
                        thread_id=thread_id,
                        thread_turn_id=thread_turn_id,
                        thread_base_seq=thread_base_seq,
                        thread_commit_sink=thread_commit_sink,
                        auto_thread_fence=auto_thread_fence,
                        session_id=session_id,
                        reason=err_detail or str(exc) or "turn error",
                        include_user_only=False,
                    )
                    # 未产出部分提交时标记 Thread Core 下轮必须从已提交 Checkpoint 重载，避免未提交消息残留
                    if agent is not None:
                        if (
                            not partial_preserved
                            and getattr(agent, "thread_store", None) is not None
                        ):
                            setattr(agent, "_thread_needs_resync", True)
                        try:
                            await agent._finalize_turn(None)
                        except Exception:
                            pass
                    # 异常路径：记录 turn_end，保证每轮都有结束记录
                    entry = self._core_pool.get_live_entry(session_id)
                    core_logger = (
                        getattr(entry, "logger", None) if entry is not None else None
                    )
                    if core_logger is not None:
                        try:
                            err_output = f"[后台任务处理出错] {err_detail}"
                            core_logger.on_turn_end(
                                turn_id,
                                output_text=err_output,
                                metadata={
                                    "error": err_detail,
                                    "error_type": type(exc).__name__,
                                    "error_info": (
                                        err_info.to_dict() if err_info is not None else None
                                    ),
                                },
                                request_id=request.request_id,
                            )
                        except Exception:
                            pass
                    logger.exception(
                        "KernelScheduler: error processing request_id=%s: %s",
                        request.request_id[:8],
                        exc,
                    )
                    # 上报 owner（飞书卡片）；fire-and-forget，绝不影响主流程
                    if err_info is not None:
                        try:
                            task = asyncio.create_task(
                                _notify_request_error(
                                    err_info,
                                    request=request,
                                    session_id=session_id,
                                )
                            )
                            self._bg_tasks.add(task)
                            task.add_done_callback(self._bg_tasks.discard)
                        except Exception:
                            pass
                    # 区分两种错误投递路径：
                    # - 有 waiter（submit 路径）→ publish_error 以异常形式交给 await 方
                    # - 无 waiter（inject_turn 路径）→ publish 包装后的 AgentRunResult 给订阅者
                    if self._out_bus.has_waiter(request.request_id):
                        await self._out_bus.publish_error(request.request_id, exc)
                        self._finalize_agent_wake_delivery(request, confirmed=False)
                    else:
                        err_result = AgentRunResult(
                            output_text=f"[后台任务处理出错] {err_detail}",
                            metadata={
                                "_push_error": err_detail,
                                "_error_info": (
                                    err_info.to_dict() if err_info is not None else None
                                ),
                            },
                        )
                        await self._out_bus.publish(
                            session_id, request.request_id, err_result
                        )
                        self._finalize_agent_wake_delivery(request, confirmed=True)
        finally:
            remaining = self._inflight_sessions.get(session_id, 0) - 1
            if remaining > 0:
                self._inflight_sessions[session_id] = remaining
            else:
                self._inflight_sessions.pop(session_id, None)
            # 仅当该 session 已无任何已派发的 _run_and_route 在途时 flush
            if remaining == 0:
                try:
                    from agent_core.tools.bash_job_notify import (
                        flush_pending_for_session,
                    )

                    flush_pending_for_session(session_id)
                except Exception as exc:
                    logger.debug(
                        "KernelScheduler: flush_pending_for_session failed "
                        "session_id=%s: %s",
                        session_id,
                        exc,
                    )
                try:
                    from agent_core.tools.agent_wake import (
                        flush_pending_wakes_for_session,
                    )

                    flush_pending_wakes_for_session(session_id)
                except Exception as exc:
                    logger.debug(
                        "KernelScheduler: flush_pending_wakes_for_session failed "
                        "session_id=%s: %s",
                        session_id,
                        exc,
                    )
                # For Coordinator-managed turns, KernelScheduler.finally runs
                # BEFORE ThreadCoordinator._worker calls store.commit_turn(), so
                # waking here would race with stale base_seq. Only when this turn
                # was self-committed via auto_thread_fence (non-Coordinator caller
                # such as /goal or cron child thread) do we wake pending inbox here.
                if auto_thread_fence:
                    try:
                        from system.automation.thread_session import (
                            wake_thread_inbox_if_pending,
                        )

                        wake_thread_inbox_if_pending(
                            session_id, scheduler=self, core_pool=self._core_pool
                        )
                    except Exception:
                        logger.debug(
                            "KernelScheduler: post-auto-fence inbox wake skipped session=%s",
                            session_id,
                            exc_info=True,
                        )
                # 仅当无在途且无排队时清除 cancel（避免仍在队列中的请求被误放行）
                self._maybe_clear_cancelled(session_id)

    def _track_enqueue(
        self, session_id: str, request_id: Optional[str] = None
    ) -> int:
        self._enqueue_seq += 1
        seq = self._enqueue_seq
        sid = (session_id or "").strip()
        if sid:
            self._queued_by_session[sid] += 1
        if request_id:
            self._request_enqueue_seq[request_id] = seq
        return seq

    def _is_request_cancelled(
        self, request: KernelRequest, *, req_seq: Optional[int] = None
    ) -> bool:
        """判断请求是否应被取消。

        若存在按 session 记录的取消水位线 ``_cancel_cutoff_seq``，则只截断
        ``enqueue_seq <= cutoff`` 的旧请求；cancel 之后新入队的请求序号大于水位线，不被误杀。
        """
        sid = request.session_id
        if sid not in self._cancelled_sessions:
            return False
        cutoff = self._cancel_cutoff_seq.get(sid)
        if cutoff is None:
            return True
        effective_seq = (
            req_seq
            if req_seq is not None
            else self._request_enqueue_seq.get(request.request_id)
        )
        if effective_seq is None:
            return True
        return effective_seq <= cutoff

    def _track_dequeue(self, session_id: str) -> None:
        sid = (session_id or "").strip()
        if not sid:
            return
        remaining = self._queued_by_session.get(sid, 0) - 1
        if remaining <= 0:
            self._queued_by_session.pop(sid, None)
        else:
            self._queued_by_session[sid] = remaining

    def _maybe_clear_cancelled(self, session_id: str) -> None:
        """仅当该 session 无在途 dispatch 且无排队请求时清除 cancel 标记。"""
        sid = (session_id or "").strip()
        if not sid or sid not in self._cancelled_sessions:
            return
        if self.session_inflight_request_count(sid) > 0:
            return
        if self._queued_by_session.get(sid, 0) > 0:
            return
        self.clear_cancelled(sid)

    def session_inflight_request_count(self, session_id: str) -> int:
        """已为该 session 派发且尚未在 finally 中结案的 _run_and_route 数量（可能含等 session 锁的任务）。"""
        return int(self._inflight_sessions.get(session_id, 0))

    def clear_cancelled(self, session_id: str) -> None:
        """清除指定 session 的取消标记与取消水位线。"""
        self._cancelled_sessions.discard(session_id)
        self._cancel_cutoff_seq.pop(session_id, None)

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    @property
    def active_task_count(self) -> int:
        return len(self._active_tasks)

    @property
    def core_pool(self) -> "CorePool":
        """暴露 CorePool 供网关读取内核态 session 状态。"""
        return self._core_pool
