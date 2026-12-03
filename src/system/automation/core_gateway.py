"""In-process Automation gateway for channel -> core dispatch."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional

from agent_core.interfaces import (
    AgentHooks,
    AgentRunInput,
    AgentRunResult,
    CoreSession,
    InjectMessageCommand,
)

if TYPE_CHECKING:
    from system.kernel import KernelScheduler

logger = logging.getLogger(__name__)


def _thread_store_for_session(session_id: str):
    from pathlib import Path

    from agent_core.thread.store import ThreadStore
    from system.automation.auth.store import AuthStore, default_auth_db_path
    from system.automation.thread_session import parse_thread_session_id

    parsed = parse_thread_session_id(session_id)
    if parsed is None:
        return None, None
    owner, thread_id = parsed
    auth = AuthStore(default_auth_db_path())
    try:
        owner_obj = auth.get_owner(owner)
        memory_dir = owner_obj.memory_dir if owner_obj is not None else ""
    finally:
        auth.close()
    if not memory_dir:
        return None, thread_id
    return ThreadStore(str(Path(memory_dir) / "threads.db"), owner), thread_id


_PUSH_ALLOWED_INTERNAL_KEYS = frozenset({"_error_info"})


def _sanitize_json_value(value: Any, *, _depth: int = 0) -> Any:
    """Recursively ensure push metadata is strictly JSON-serializable."""
    if _depth > 8:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            if key.startswith("_") and key not in _PUSH_ALLOWED_INTERNAL_KEYS:
                continue
            out[key] = _sanitize_json_value(v, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(item, _depth=_depth + 1) for item in value]
    return str(value)


def sanitize_push_metadata(raw: Any) -> Dict[str, Any]:
    """Strip internal ``_``-prefixed keys and non-JSON objects before push queue."""
    if not isinstance(raw, dict):
        return {}
    return _sanitize_json_value(raw, _depth=0)


def sanitize_json_list(raw: Any) -> list[Any]:
    """Ensure a list (e.g. attachments) is strictly JSON-serializable."""
    if not isinstance(raw, (list, tuple)):
        return []
    return [_sanitize_json_value(item, _depth=0) for item in raw]


def _persist_thread_remote_workspace(
    session_id: str, snapshot: Optional[Dict[str, Any]]
) -> None:
    """Persist remote workspace binding strictly onto the owning Thread's ``meta_json``."""
    store, thread_id = _thread_store_for_session(session_id)
    if store is None or not thread_id:
        return
    try:
        if store.get_thread(thread_id) is not None:
            store.update_thread_meta(thread_id, {"remote_workspace": snapshot})
    except Exception:
        logger.debug(
            "persist thread remote workspace skipped session=%s",
            session_id,
            exc_info=True,
        )
    finally:
        store.close()


def _saved_thread_remote_workspace(
    session_id: str,
) -> tuple[bool, Optional[Dict[str, Any]]]:
    """Return ``(has_explicit_key, snapshot_or_none)`` from the Thread's ``meta_json``."""
    store, thread_id = _thread_store_for_session(session_id)
    if store is None or not thread_id:
        return False, None
    try:
        meta = store.get_thread(thread_id)
        if meta is None or not isinstance(meta.meta, dict):
            return False, None
        if "remote_workspace" not in meta.meta:
            return False, None
        raw = meta.meta.get("remote_workspace")
        return True, (dict(raw) if isinstance(raw, dict) else None)
    except Exception:
        return False, None
    finally:
        store.close()


def _persist_thread_runtime_pref(
    session_id: str,
    *,
    approvals_reviewer: str | None = None,
    approval_bypass: bool | None = None,
) -> None:
    store, thread_id = _thread_store_for_session(session_id)
    if store is None or not thread_id:
        return
    try:
        store.set_runtime_prefs(
            thread_id,
            approvals_reviewer=approvals_reviewer,
            approval_bypass=approval_bypass,
            update_reviewer=approvals_reviewer is not None,
            update_bypass=approval_bypass is not None,
        )
    finally:
        store.close()


def _saved_thread_runtime_pref(session_id: str) -> tuple[str | None, bool | None]:
    store, thread_id = _thread_store_for_session(session_id)
    if store is None or not thread_id:
        return None, None
    try:
        return store.get_runtime_prefs(thread_id)
    except Exception:
        return None, None
    finally:
        store.close()

_PUSH_BUFFER_MAXLEN = 50
# 前端确认送达前，结果留在队列里。连续放弃或发送失败超过这么多次后丢弃，避免一条坏消息堵住后面的。
_PUSH_SEND_ATTEMPT_LIMIT = 30
# 派发出去到确认之间的租约。前端进程若在确认前退出，租约到期后同一条结果会再交出去。
_PUSH_LEASE_SECONDS = 120.0


def _enrich_content_refs_with_context(
    raw_refs: List[Any],
    *,
    source: str,
    user_id: str,
    os_user: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """在前端传入的 content_refs 上补齐 source/user_id/os_user，供 resolver 落盘到正确工作区。"""
    enriched: List[Dict[str, Any]] = []
    for raw in raw_refs or []:
        if isinstance(raw, dict):
            item = dict(raw)
        else:
            # 兼容已经是 ContentReference 的情况
            try:
                item = raw.to_dict()  # type: ignore[attr-defined]
            except Exception:
                continue
        extra = item.get("extra")
        extra_dict = dict(extra) if isinstance(extra, dict) else {}
        extra_dict.setdefault("source", source)
        extra_dict.setdefault("user_id", user_id)
        if (os_user or "").strip():
            extra_dict.setdefault("os_user", (os_user or "").strip())
        item["extra"] = extra_dict
        enriched.append(item)
    return enriched


_TEXT_PREVIEW_SUFFIXES = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".json",
        ".csv",
        ".tsv",
        ".yaml",
        ".yml",
        ".xml",
        ".html",
        ".htm",
        ".css",
        ".py",
        ".js",
        ".mjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".java",
        ".go",
        ".rs",
        ".c",
        ".cpp",
        ".h",
        ".sql",
        ".sh",
        ".log",
        ".ini",
        ".toml",
        ".tex",
    }
)


def _extract_staged_text_preview(path: Path, mime: str, limit: int = 8000) -> str:
    suffix = path.suffix.lower()
    mime_l = str(mime or "").strip().lower()
    is_text = mime_l.startswith("text/") or mime_l in {
        "application/json",
        "application/xml",
        "application/yaml",
        "application/javascript",
    }
    if not is_text and suffix not in _TEXT_PREVIEW_SUFFIXES:
        return ""
    try:
        raw = path.read_bytes()[: limit * 4]
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return ""
        if len(text) > limit:
            return f"{text[:limit]}\n...(内容已截断，完整内容请直接读取文件)"
        return text
    except Exception:
        return ""


def _stage_content_items_to_workspace(
    raw_items: List[Any],
    *,
    source: str,
    user_id: str,
    os_user: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """把带 ``stage_to_workspace`` 标记的预解析附件落盘到 Principal 授权工作区 uploads/dsh。"""
    import hashlib
    import mimetypes
    import os
    from pathlib import Path
    import pwd
    import shutil
    from agent_core.config import get_config
    from agent_core.agent.workspace_paths import ensure_workspace_owner_layout

    out: List[Dict[str, Any]] = []
    uploads_dir: Optional[Path] = None
    target_uid_gid: Optional[tuple[int, int]] = None

    for raw in raw_items or []:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        should_stage = bool(item.pop("stage_to_workspace", False))
        src_raw = str(item.get("path") or "").strip()
        if not should_stage or not src_raw:
            out.append(item)
            continue

        src_path = Path(src_raw)
        if not src_path.is_file():
            out.append(item)
            continue

        try:
            if uploads_dir is None:
                cfg = get_config()
                layout = ensure_workspace_owner_layout(
                    cfg.command_tools,
                    user_id or "unknown",
                    source=source or "dsh",
                    os_user=(os_user or "").strip() or None,
                )
                uploads_dir = Path(layout["owner_dir"]) / "uploads" / "dsh"
                uploads_dir.mkdir(parents=True, exist_ok=True)
                if (os_user or "").strip():
                    try:
                        pw = pwd.getpwnam(os_user.strip())
                        target_uid_gid = (pw.pw_uid, pw.pw_gid)
                    except KeyError:
                        target_uid_gid = None
                if target_uid_gid is not None:
                    for p in (uploads_dir.parent, uploads_dir):
                        try:
                            os.chown(p, target_uid_gid[0], target_uid_gid[1])
                        except OSError:
                            pass

            preferred = Path(str(item.get("name") or src_path.name)).name or "attachment.bin"
            safe_name = "".join(
                c if (c.isalnum() or c in "._-+") else "_" for c in preferred
            ).strip("._") or "attachment.bin"
            digest = hashlib.sha256(src_path.read_bytes()).hexdigest()[:8]
            dest_path = uploads_dir / f"{digest}_{safe_name}"
            shutil.copyfile(src_path, dest_path)
            try:
                os.chmod(dest_path, 0o644)
            except OSError:
                pass
            if target_uid_gid is not None:
                try:
                    os.chown(dest_path, target_uid_gid[0], target_uid_gid[1])
                except OSError:
                    pass

            item["path"] = str(dest_path)
            item.setdefault("name", preferred)
            if not str(item.get("mime_type") or "").strip():
                guessed, _ = mimetypes.guess_type(preferred)
                item["mime_type"] = guessed or "application/octet-stream"
            if (
                item.get("type") == "user_file"
                and not str(item.get("preview_text") or "").strip()
            ):
                preview = _extract_staged_text_preview(
                    dest_path, str(item.get("mime_type") or "")
                )
                if preview:
                    item["preview_text"] = preview
        except Exception as exc:
            logger.warning(
                "gateway: failed to stage attachment %s into workspace: %s",
                src_raw,
                exc,
            )
        out.append(item)
    return out


CoreSessionFactory = Callable[[str], CoreSession | Awaitable[CoreSession]]


@dataclass
class _QueuedPush:
    """一条还没被前端确认送达的输出。"""

    request_id: str
    result: AgentRunResult
    attempts: int = 0
    leased_until: float = 0.0
    leased_frontend: str = ""


@dataclass
class SessionCutPolicy:
    idle_timeout_minutes: int = 30
    daily_cutoff_hour: int = 4


class AutomationCoreGateway:
    """
    进程内 Automation 网关。

    将 CLI / 其他 channel 的输入转成 KernelRequest，通过 KernelScheduler 下发。
    请求投入 InputQueue，由 Scheduler 异步分发，支持跨 session 真并发和 OutputBus 结果等待。

    IPC 协议（AutomationIPCServer）和外部接口完全不变。
    """

    def __init__(
        self,
        core_session: Optional[CoreSession] = None,
        *,
        kernel_scheduler: "KernelScheduler",
        session_id: str = "",
        policy: Optional[SessionCutPolicy] = None,
        session_factory: Optional[CoreSessionFactory] = None,
        owner_id: str = "root",
        source: str = "cli",
        session_registry: Optional[Any] = None,
    ):
        _ = (session_factory, session_registry)
        self._kernel_scheduler: "KernelScheduler" = kernel_scheduler
        self._fallback_core_session: Optional[CoreSession] = core_session
        self._active_session_id = (session_id or "").strip()
        self._owner_id = owner_id.strip() or "root"
        self._source = source.strip() or "cli"
        self._policy = policy or SessionCutPolicy()
        self._last_activity: Dict[str, datetime] = {}
        if self._active_session_id:
            self._last_activity[self._active_session_id] = datetime.now()
        # 本地输出缓冲：通过 OutputBus subscriber 接收非 submit 的结果（inject_turn 等）
        self._pending_submits: set[str] = set()
        self._push_buffers: Dict[str, deque] = {}
        self._subscriptions: Dict[str, str] = {}  # session_id -> subscription_id

    @property
    def config(self):
        entry = (
            self._kernel_scheduler.core_pool.get_entry(self._active_session_id)
            if self._active_session_id
            else None
        )
        if entry is not None:
            return getattr(entry.agent, "config", None)
        if self._fallback_core_session is not None:
            return getattr(self._fallback_core_session, "config", None)
        return None

    @property
    def raw_core_session(self) -> CoreSession:
        if self._active_session_id:
            entry = self._kernel_scheduler.core_pool.get_entry(self._active_session_id)
            if entry is not None:
                return entry.agent
        if self._fallback_core_session is not None:
            return self._fallback_core_session
        raise RuntimeError(f"active session not found: {self._active_session_id}")

    @property
    def active_session_id(self) -> str:
        return self._active_session_id

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @property
    def source(self) -> str:
        return self._source

    async def list_sessions(self) -> list[str]:
        seen: set[str] = set()
        try:
            seen.update(self._kernel_scheduler.core_pool.list_sessions())
        except Exception:
            pass
        return sorted(seen)

    async def ensure_session(
        self, session_id: str, *, create_if_missing: bool = True
    ) -> bool:
        session_id = session_id.strip()
        if not session_id:
            raise ValueError("session_id 不能为空")
        existed = False
        try:
            existed = self._kernel_scheduler.core_pool.has_session(session_id)
        except Exception:
            pass
        if not existed and not create_if_missing:
            raise KeyError(f"session not found: {session_id}")
        self._last_activity[session_id] = datetime.now()
        return not existed

    async def switch_session(
        self, session_id: str, *, create_if_missing: bool = True
    ) -> bool:
        session_id = session_id.strip()
        if not session_id:
            raise ValueError("session_id 不能为空")
        created = await self.ensure_session(
            session_id, create_if_missing=create_if_missing
        )
        self._active_session_id = session_id
        await self.mark_activity(session_id)
        return created

    @property
    def has_scheduler(self) -> bool:
        """始终为 True；session 生命周期由 KernelScheduler._ttl_loop() 统一管理。"""
        return True

    def _ensure_subscribed(self, session_id: str) -> None:
        """确保已订阅指定 session 的 OutputBus 广播。"""
        if session_id in self._subscriptions:
            return
        sub_id = self._kernel_scheduler.subscribe_out(
            session_id,
            lambda req_id, result, _sid=session_id: self._on_session_output(
                _sid, req_id, result
            ),
        )
        self._subscriptions[session_id] = sub_id

    def _on_session_output(
        self, session_id: str, request_id: str, result: AgentRunResult
    ) -> None:
        """OutputBus listener 回调：跳过 submit 路径结果，缓冲其余结果供 poll_push_result 消费。"""
        if request_id in self._pending_submits:
            return
        self.enqueue_push_result(session_id, request_id, result)

    def enqueue_push_result(
        self, session_id: str, request_id: str, result: AgentRunResult
    ) -> None:
        """将已清理的推送结果放入前端输出队列（保证 metadata 严格可 JSON 序列化）。"""
        sanitized = AgentRunResult(
            output_text=getattr(result, "output_text", "") or "",
            metadata=sanitize_push_metadata(getattr(result, "metadata", None)),
            attachments=(
                list(getattr(result, "attachments", []) or [])
                if isinstance(getattr(result, "attachments", None), list)
                else []
            ),
        )
        if session_id not in self._push_buffers:
            self._push_buffers[session_id] = deque(maxlen=_PUSH_BUFFER_MAXLEN)
        self._push_buffers[session_id].append(
            _QueuedPush(request_id=request_id, result=sanitized)
        )
        logger.debug(
            "gateway: buffered output session_id=%s request_id=%s buf_size=%d",
            session_id,
            request_id[:8] if request_id else "",
            len(self._push_buffers[session_id]),
        )

    def poll_push_result(self, session_id: str) -> Optional[tuple[str, AgentRunResult]]:
        """非阻塞：弹出该 session 下一条没有租约的推送结果，无则返回 None。

        结果来源于 OutputBus subscriber 回调缓冲的 inject_turn 等非 submit 结果。
        返回 (request_id, result)。正在派发、尚未确认的结果不会被这里拿走。
        """
        buf = self._push_buffers.get(session_id)
        if not buf:
            return None
        now = time.monotonic()
        kept: deque[_QueuedPush] = deque(maxlen=_PUSH_BUFFER_MAXLEN)
        found: Optional[_QueuedPush] = None
        for item in buf:
            if found is None and item.leased_until <= now:
                found = item
                continue
            kept.append(item)
        if found is None:
            return None
        self._store_push_buffer(session_id, kept)
        return found.request_id, found.result

    def pending_push_sessions(self) -> List[str]:
        """kernel 输出队列里还有未确认结果的 session。"""
        return [sid for sid, buf in self._push_buffers.items() if buf]

    @staticmethod
    def frontend_of_session(session_id: str) -> str:
        """会话属于哪个前端：session_id 的第一段，如 feishu、shuiyuan、cli。

        ``thread:`` 会话按注册的 channel 路由推送；未注册时默认 cli。
        """
        sid = (session_id or "").strip()
        if sid.startswith("thread:"):
            from system.automation.thread_session import channel_of_thread_session

            return channel_of_thread_session(sid) or "cli"
        head, sep, _rest = sid.partition(":")
        return head if sep else ""

    def _store_push_buffer(self, session_id: str, buf: deque) -> None:
        if buf:
            self._push_buffers[session_id] = buf
        else:
            self._push_buffers.pop(session_id, None)

    def _drop_push(self, session_id: str, item: _QueuedPush) -> None:
        logger.error(
            "gateway: drop push after %d failed deliveries session_id=%s request_id=%s",
            item.attempts,
            session_id,
            (item.request_id or "")[:8],
        )

    def lease_frontend_push(
        self,
        frontend: str,
        *,
        lease_seconds: float = _PUSH_LEASE_SECONDS,
    ) -> List[tuple[str, str, AgentRunResult]]:
        """把该前端当前没有租约的结果标成派发中。原件留在队列里，直到 ack。

        其它前端的队列不动。上一次租约已经到期仍未确认的，记一次失败后再派发。
        """
        name = (frontend or "").strip()
        if not name:
            return []
        try:
            lease_for = float(lease_seconds)
        except (TypeError, ValueError):
            lease_for = _PUSH_LEASE_SECONDS
        if lease_for <= 0:
            lease_for = _PUSH_LEASE_SECONDS
        now = time.monotonic()
        leased: List[tuple[str, str, AgentRunResult]] = []
        for sid, buf in list(self._push_buffers.items()):
            if self.frontend_of_session(sid) != name or not buf:
                continue
            kept: deque[_QueuedPush] = deque(maxlen=_PUSH_BUFFER_MAXLEN)
            for item in buf:
                if item.leased_until > now:
                    kept.append(item)
                    continue
                if item.leased_until > 0:
                    item.attempts += 1
                if item.attempts > _PUSH_SEND_ATTEMPT_LIMIT:
                    self._drop_push(sid, item)
                    continue
                item.leased_until = now + lease_for
                item.leased_frontend = name
                kept.append(item)
                leased.append((sid, item.request_id, item.result))
            self._store_push_buffer(sid, kept)
        return leased

    def is_push_leased_to(
        self, session_id: str, request_ids: List[str], frontend: str
    ) -> bool:
        """Check whether the requested push items were leased to ``frontend``."""
        sid = (session_id or "").strip()
        name = (frontend or "").strip()
        wanted = {str(rid).strip() for rid in request_ids or [] if str(rid).strip()}
        if not sid or not name or not wanted:
            return False
        buf = self._push_buffers.get(sid)
        if not buf:
            return False
        matched = False
        for item in buf:
            if item.request_id in wanted:
                matched = True
                if item.leased_frontend != name:
                    return False
        return matched

    def ack_push_payloads(self, session_id: str, request_ids: List[str]) -> int:
        """前端确认送达后，从队列删除这些结果。"""
        sid = (session_id or "").strip()
        wanted = {str(rid).strip() for rid in request_ids or [] if str(rid).strip()}
        buf = self._push_buffers.get(sid)
        if not sid or not wanted or not buf:
            return 0
        kept: deque[_QueuedPush] = deque(maxlen=_PUSH_BUFFER_MAXLEN)
        removed = 0
        for item in buf:
            if item.request_id in wanted:
                removed += 1
                continue
            kept.append(item)
        self._store_push_buffer(sid, kept)
        return removed

    def release_push_leases(
        self,
        session_id: str,
        request_ids: List[str],
        *,
        count_attempt: bool = True,
    ) -> int:
        """解除租约，结果留在队列里，下一轮可以再派发。

        发送失败会计数，超过上限则丢弃。还不知道发给谁时不要计数，避免空转把结果丢掉。
        """
        sid = (session_id or "").strip()
        wanted = {str(rid).strip() for rid in request_ids or [] if str(rid).strip()}
        buf = self._push_buffers.get(sid)
        if not sid or not wanted or not buf:
            return 0
        kept: deque[_QueuedPush] = deque(maxlen=_PUSH_BUFFER_MAXLEN)
        still_queued = 0
        for item in buf:
            if item.request_id not in wanted:
                kept.append(item)
                continue
            if count_attempt:
                item.attempts += 1
            item.leased_until = 0.0
            if count_attempt and item.attempts > _PUSH_SEND_ATTEMPT_LIMIT:
                self._drop_push(sid, item)
                continue
            kept.append(item)
            still_queued += 1
        self._store_push_buffer(sid, kept)
        return still_queued

    async def run_turn(
        self,
        agent_input: AgentRunInput,
        hooks: AgentHooks | None = None,
    ) -> AgentRunResult:
        return await self._run_turn_via_scheduler(
            self._active_session_id, agent_input, hooks
        )

    async def _run_turn_via_scheduler(
        self,
        session_id: str,
        agent_input: AgentRunInput,
        hooks: AgentHooks | None = None,
    ) -> AgentRunResult:
        """
        通过 KernelScheduler 提交请求并等待结果。

        submit() 仅提交到 [in] 队列并返回 request_id；
        再通过 wait_result(request_id) 在 out 总线上等待结果。

        注意：Scheduler 只消费 metadata["content_items"]，不解析 content_refs。
        飞书等前端传 content_refs，此处需先解析为 content_items 再交给 Scheduler，
        确保当轮首条 LLM 请求即包含图片等多模态内容，而非让 AI 调用 attach_media。
        """
        from agent_core.content import ContentReference, resolve_content_refs
        from agent_core.kernel_interface import KernelRequest

        metadata = dict(agent_input.metadata)
        metadata.setdefault("source", self._source)
        metadata.setdefault("user_id", self._owner_id)
        # thread: 会话优先用 Principal/Space owner_ref 作为记忆与 user_id。
        if str(session_id or "").startswith("thread:"):
            from system.automation.thread_session import parse_thread_session_id

            parsed = parse_thread_session_id(session_id)
            if parsed is not None:
                owner_ref, _thread_id = parsed
                metadata.setdefault("memory_owner", owner_ref)
                metadata["user_id"] = owner_ref
                if not str(metadata.get("source") or "").strip():
                    metadata["source"] = "cli"
                # 若上游未带 Principal Linux 身份，尽量从 AuthStore 补齐。
                if not str(metadata.get("_principal_os_user") or "").strip():
                    try:
                        from system.automation.auth.store import AuthStore
                        import os
                        from pathlib import Path

                        auth_db = os.environ.get("MACCHIATO_AUTH_DB", "").strip()
                        if not auth_db:
                            test_dir = os.environ.get(
                                "SCHEDULE_AGENT_TEST_DATA_DIR", ""
                            ).strip()
                            if test_dir:
                                auth_db = str(Path(test_dir) / "auth" / "principals.db")
                        if not auth_db:
                            auth_db = "data/auth/principals.db"
                        store = AuthStore(auth_db)
                        try:
                            principal = store.get_principal(owner_ref)
                            if principal is not None:
                                metadata["_principal_os_user"] = (
                                    store.resolve_principal_os_user(principal)
                                )
                                metadata.setdefault(
                                    "_memory_owner_dir", principal.memory_dir
                                )
                            else:
                                space = store.get_space(owner_ref)
                                if space is not None:
                                    metadata["_principal_os_user"] = space.os_user
                                    metadata.setdefault(
                                        "_memory_owner_dir", space.memory_dir
                                    )
                        finally:
                            store.close()
                    except Exception:
                        logger.debug(
                            "gateway: principal os_user lookup failed session=%s",
                            session_id,
                            exc_info=True,
                        )
        if hooks is not None:
            metadata["_hooks"] = hooks

        # 前端（如 DSH）上传并预写到临时中转路径的附件：自动落盘到该 Principal 的授权工作区 uploads 目录，
        # 避免 OS 用户隔离导致 Agent 读不到 ~/.dsh/attachments，并自动为纯文本文件生成预览摘要。
        pre_items = metadata.get("content_items")
        if isinstance(pre_items, list) and pre_items:
            logger.info(
                "gateway: received pre-resolved content_items count=%d types=%s",
                len(pre_items),
                [str(i.get("type")) for i in pre_items[:3]],
            )
            metadata["content_items"] = _stage_content_items_to_workspace(
                pre_items,
                source=str(metadata.get("source") or self._source or "dsh"),
                user_id=str(
                    metadata.get("user_id") or self._owner_id or "unknown"
                ),
                os_user=str(metadata.get("_principal_os_user") or "").strip() or None,
            )

        # 将 content_refs（飞书 image_key 等）解析为 content_items，供 Scheduler 注入首轮 LLM
        raw_refs = metadata.get("content_refs")
        if isinstance(raw_refs, list) and raw_refs:
            try:
                refs = [
                    ContentReference.from_dict(r)
                    for r in _enrich_content_refs_with_context(
                        raw_refs,
                        source=str(metadata.get("source") or self._source or "feishu"),
                        user_id=str(
                            metadata.get("user_id") or self._owner_id or "unknown"
                        ),
                        os_user=str(metadata.get("_principal_os_user") or "").strip()
                        or None,
                    )
                ]
                content_items = await resolve_content_refs(refs)
                if content_items:
                    metadata["content_items"] = content_items
            except Exception as exc:
                logger.warning("content_refs resolve failed before scheduler: %s", exc)

        # 远程工作区激活时：把 daemon 本地附件镜像到 .macchiato/inbox，并改写文本路径
        turn_text = agent_input.text
        items_for_sync = metadata.get("content_items")
        if isinstance(items_for_sync, list) and items_for_sync:
            try:
                from agent_core.remote.attachment_sync import (
                    format_attachment_sync_notices,
                    sync_content_items_to_remote_inbox,
                )

                synced_items, turn_text, notices = (
                    await sync_content_items_to_remote_inbox(
                        session_id=session_id,
                        content_items=items_for_sync,
                        user_text=turn_text,
                    )
                )
                metadata["content_items"] = synced_items
                notice_block = format_attachment_sync_notices(notices)
                if notice_block:
                    # 升级提示等错误类 notice 写入文本；纯成功提示也保留一句。
                    turn_text = (
                        f"{turn_text}\n\n{notice_block}" if turn_text else notice_block
                    )
            except Exception as exc:
                logger.warning(
                    "remote attachment sync failed before scheduler: %s", exc
                )

        profile = metadata.pop("_core_profile", None)
        frontend_id = (
            str(metadata.get("source") or "").strip()
            or self._source
            or "cli"
        )
        request = KernelRequest.create(
            text=turn_text,
            session_id=session_id,
            frontend_id=frontend_id,
            metadata=metadata,
            profile=profile,
        )
        # 确保订阅该 session 的输出（用于接收后续 inject_turn 结果）
        self._ensure_subscribed(session_id)
        # 标记为 pending submit，listener 回调会跳过此 request_id 的结果
        self._pending_submits.add(request.request_id)
        try:
            submit_handle = await self._kernel_scheduler.submit(request)
            result: AgentRunResult = await self._kernel_scheduler.wait_result(
                submit_handle
            )
        except asyncio.CancelledError:
            cancel_fn = getattr(self._kernel_scheduler, "cancel_session_tasks", None)
            if callable(cancel_fn):
                try:
                    await cancel_fn(session_id)
                except Exception:
                    logger.debug(
                        "cancel_session_tasks failed on wait cancel session=%s",
                        session_id,
                        exc_info=True,
                    )
            raise
        finally:
            self._pending_submits.discard(request.request_id)
        await self.mark_activity(session_id)
        return result

    async def inject_message(
        self,
        command: InjectMessageCommand,
        hooks: AgentHooks | None = None,
    ) -> AgentRunResult:
        result = await self._run_turn_via_scheduler(
            command.session_id,
            command.input,
            hooks=hooks,
        )
        await self.mark_activity(command.session_id)
        return result

    async def mark_activity(self, session_id: Optional[str] = None) -> None:
        sid = session_id or self._active_session_id
        if sid:
            self._last_activity[sid] = datetime.now()

    async def should_expire_session(self, session_id: Optional[str] = None) -> bool:
        sid = session_id or self._active_session_id
        if not sid:
            return False
        now = datetime.now()
        last_activity = self._last_activity.get(sid)
        if last_activity is None:
            return False
        idle_seconds = (now - last_activity).total_seconds()
        if idle_seconds >= self._policy.idle_timeout_minutes * 60:
            return True
        if (
            last_activity.date() < now.date()
            and now.hour >= self._policy.daily_cutoff_hour
        ):
            return True
        if (
            last_activity.date() == now.date()
            and last_activity.hour < self._policy.daily_cutoff_hour <= now.hour
        ):
            return True
        return False

    async def expire_session(
        self, reason: str = "session_expire", *, session_id: Optional[str] = None
    ) -> None:
        sid = session_id or self._active_session_id
        if not sid:
            return
        try:
            await self._kernel_scheduler.core_pool.evict(sid, release_remote=True)
        except Exception as exc:
            logger.warning(
                "evict session failed (session_id=%s, reason=%s): %s",
                sid,
                reason,
                exc,
            )
        self._last_activity.pop(sid, None)

    async def expire_session_if_needed(self, reason: str = "session_expire") -> bool:
        sid = self._active_session_id
        if not await self.should_expire_session(sid):
            return False
        await self.expire_session(reason=reason, session_id=sid)
        return True

    async def finalize_session(self):
        entry = self._kernel_scheduler.core_pool.get_entry(self._active_session_id)
        if entry is not None:
            fn = getattr(entry.agent, "finalize_session", None)
            if callable(fn):
                maybe = fn()
                return await maybe if inspect.isawaitable(maybe) else maybe
        return None

    async def reset_session(self) -> None:
        entry = self._kernel_scheduler.core_pool.get_entry(self._active_session_id)
        if entry is not None:
            fn = getattr(entry.agent, "reset_session", None)
            if callable(fn):
                fn()
        await self.mark_activity(self._active_session_id)

    async def clear_context_for_session(self, session_id: str) -> None:
        entry = self._kernel_scheduler.core_pool.get_entry(session_id)
        if entry is not None:
            clear_fn = getattr(entry.agent, "clear_context", None)
            if callable(clear_fn):
                clear_fn()

    async def compress_context_for_session(
        self,
        session_id: str,
        *,
        keep_recent_turns: Optional[int] = None,
    ) -> Dict[str, Any]:
        """主动触发指定 session 的 AgentCore 压缩，返回结构化结果给 IPC 客户端。

        若 session 当前未驻留（CorePool 没有 live entry），返回未命中的占位结果。
        """
        entry = self._kernel_scheduler.core_pool.get_entry(session_id)
        if entry is None:
            return {
                "compressed": False,
                "summary": "",
                "summary_chars": 0,
                "messages_before": 0,
                "messages_after": 0,
                "kept": 0,
                "current_tokens": 0,
                "threshold_tokens": 0,
                "compression_round": 0,
                "model": "",
                "session_loaded": False,
            }
        fn = getattr(entry.agent, "compress_context", None)
        if not callable(fn):
            return {
                "compressed": False,
                "summary": "",
                "summary_chars": 0,
                "messages_before": 0,
                "messages_after": 0,
                "kept": 0,
                "current_tokens": 0,
                "threshold_tokens": 0,
                "compression_round": 0,
                "model": "",
                "session_loaded": True,
                "supported": False,
            }
        result = await fn(keep_recent_turns=keep_recent_turns)
        if isinstance(result, dict):
            result.setdefault("session_loaded", True)
            result.setdefault("supported", True)
            return result
        return {"compressed": False, "session_loaded": True, "supported": True}

    async def create_goal_for_session(
        self,
        session_id: str,
        instruction: str,
        *,
        autostart: bool = True,
        feishu_chat_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """为指定 session 创建 Agent 目标；可选 inject_turn 启动执行。"""
        from agent_core.tools.bash_job_notify import build_feishu_inject_metadata
        from system.kernel.scheduler import _infer_memory_owner_from_session_id

        text = str(instruction or "").strip()
        if not text:
            raise ValueError("instruction 不能为空")

        sid = str(session_id or "").strip()
        mem_source, mem_user_id = _infer_memory_owner_from_session_id(sid)

        await self.ensure_session(sid, create_if_missing=True)
        async with self._kernel_scheduler.hold_session_lock(sid):
            agent = await self._kernel_scheduler.core_pool.acquire(
                sid,
                source=mem_source,
                user_id=mem_user_id,
                create_if_missing=True,
            )
            create_fn = getattr(agent, "create_user_goal", None)
            if not callable(create_fn):
                raise RuntimeError("当前 Agent 不支持 goal 创建")
            goal = create_fn(text)
            await agent._finalize_turn(None)

        autostart_queued = False
        if autostart:
            from agent_core.kernel_interface import KernelRequest

            start_text = (
                f"[Goal] 用户通过 /goal 创建了目标 {goal.get('id', '')}。\n"
                f"任务：{text}\n\n"
                "请先 goal_update 拆解步骤（若尚无步骤），然后开始执行。"
            )
            self._ensure_subscribed(sid)
            chat_hint = str(feishu_chat_id or "").strip() or None
            inject_md: Dict[str, Any] = {
                "source": mem_source,
                "user_id": mem_user_id,
                "kind": "goal_start",
            }
            if chat_hint:
                inject_md["feishu_chat_id"] = chat_hint
                entry = self._kernel_scheduler.core_pool.get_entry(sid)
                if entry is not None:
                    entry.feishu_chat_id = chat_hint
            feishu_md = build_feishu_inject_metadata(
                sid,
                self._kernel_scheduler.core_pool,
                chat_id_hint=chat_hint,
                markdown_header_title="Goal 执行",
            )
            if feishu_md:
                inject_md.update(feishu_md)
            request = KernelRequest.create(
                text=start_text,
                session_id=sid,
                frontend_id="goal_start",
                metadata=inject_md,
            )
            self._kernel_scheduler.inject_turn(request)
            autostart_queued = True

        await self.mark_activity(sid)
        return {
            "ok": True,
            "goal": goal,
            "autostart_queued": autostart_queued,
            "session_id": sid,
        }

    async def list_goals_for_session(
        self,
        session_id: str,
        *,
        include_completed: bool = False,
    ) -> Dict[str, Any]:
        """列出指定 session 的 Agent 目标（session 未驻留时尝试加载）。"""
        from system.kernel.scheduler import _infer_memory_owner_from_session_id

        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        mem_source, mem_user_id = _infer_memory_owner_from_session_id(sid)
        await self.ensure_session(sid, create_if_missing=False)
        entry = self._kernel_scheduler.core_pool.get_entry(sid)
        if entry is None or entry.agent is None:
            try:
                agent = await self._kernel_scheduler.core_pool.acquire(
                    sid,
                    source=mem_source,
                    user_id=mem_user_id,
                    create_if_missing=False,
                )
            except KeyError:
                return {"ok": True, "goals": [], "session_loaded": False}
        else:
            agent = entry.agent
        list_fn = getattr(agent, "list_user_goals", None)
        if not callable(list_fn):
            return {
                "ok": False,
                "goals": [],
                "session_loaded": True,
                "supported": False,
            }
        goals = list_fn(include_completed=include_completed)
        return {
            "ok": True,
            "goals": goals,
            "session_loaded": True,
            "supported": True,
        }

    def clear_context(self) -> None:
        entry = self._kernel_scheduler.core_pool.get_entry(self._active_session_id)
        if entry is not None:
            clear_fn = getattr(entry.agent, "clear_context", None)
            if callable(clear_fn):
                clear_fn()

    _DEFAULT_USAGE = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "call_count": 0,
        "cost_yuan": 0.0,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 0,
    }

    def get_token_usage(self, session_id: Optional[str] = None) -> dict:
        sid = session_id or self._active_session_id
        entry = self._kernel_scheduler.core_pool.get_entry(sid)
        if entry is not None:
            fn = getattr(entry.agent, "get_token_usage", None)
            if callable(fn):
                result = fn()
                if isinstance(result, dict):
                    return {**self._DEFAULT_USAGE, **result}
        return dict(self._DEFAULT_USAGE)

    @staticmethod
    def _resolve_vision_provider_name_static(
        llm: Any, prov_map: Dict[str, Any]
    ) -> Optional[str]:
        vision_raw = getattr(llm, "vision_provider", None)
        vision_name: Optional[str] = (
            str(vision_raw) if vision_raw and str(vision_raw) in prov_map else None
        )
        if not vision_name:
            for n, ent in prov_map.items():
                caps_m = getattr(ent, "capabilities", None)
                if caps_m is not None and bool(getattr(caps_m, "vision", False)):
                    vision_name = str(n)
                    break
        return vision_name

    @staticmethod
    def _normalize_provider_key(key: str) -> str:
        """将 provider 名对齐到 ``config.llm.providers`` 的实际键（区分大小写不一致）。"""
        from agent_core.config import get_config

        raw = (key or "").strip()
        if not raw:
            return ""
        prov = getattr(get_config().llm, "providers", None) or {}
        if raw in prov:
            return raw
        rl = raw.lower()
        for k in prov:
            if k.lower() == rl:
                return k
        return raw

    def _canonical_active_provider_key(self, session_id: str) -> str:
        """
        当前会话「主对话」对应的 providers 键：预选 > live Agent 的 LLMClient > 全局 llm.active > 首个 provider。
        飞书与 CLI 共用；与仅依赖 AgentCore.list_models 内比较相比，可避免键名不一致导致全无 *。
        """
        from agent_core.config import get_config

        sid = (session_id or "").strip()
        pool = self._kernel_scheduler.core_pool
        if sid:
            pref = pool.get_session_preferred_llm_provider(sid)
            if pref:
                return self._normalize_provider_key(str(pref))
            live = pool.get_live_entry(sid)
            if live is not None and getattr(live, "agent", None) is not None:
                llm_c = getattr(live.agent, "_llm_client", None)
                if llm_c is not None:
                    an = getattr(llm_c, "active_provider_name", None)
                    # 仅采纳真实 str；单测里 CorePool 为 MagicMock 时 getattr 会得到 MagicMock，
                    # str(MagicMock) 不是合法 provider 名，会误伤 is_active。
                    if isinstance(an, str) and an.strip():
                        cand = self._normalize_provider_key(an)
                        prov_check = getattr(get_config().llm, "providers", None) or {}
                        if cand in prov_check or any(
                            k.lower() == cand.lower() for k in prov_check
                        ):
                            return cand
        llm = get_config().llm
        prov_map = getattr(llm, "providers", None) or {}
        if not prov_map:
            return ""
        a = getattr(llm, "active", None)
        if a:
            na = self._normalize_provider_key(str(a))
            if na in prov_map:
                return na
        return next(iter(prov_map.keys()))

    def _apply_model_list_active_flags(
        self, models: List[Dict[str, Any]], session_id: str
    ) -> None:
        """统一写入 is_active / is_vision_provider，避免各路径比较不一致。"""
        if not models:
            return
        from agent_core.config import get_config

        sid = (session_id or "").strip()
        active_key = self._canonical_active_provider_key(sid)
        llm = get_config().llm
        prov_map = getattr(llm, "providers", None) or {}
        vision_name = self._resolve_vision_provider_name_static(llm, prov_map)
        vision_key = (
            self._normalize_provider_key(str(vision_name)) if vision_name else ""
        )

        for m in models:
            if not isinstance(m, dict):
                continue
            row_key = self._normalize_provider_key(str(m.get("name") or ""))
            m["is_active"] = bool(active_key) and row_key == active_key
            m["is_vision_provider"] = bool(vision_key) and row_key == vision_key

    def _list_models_from_global_llm_config(
        self, session_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        尚无 live Core 时从配置构造列表（与 AgentCore.list_models 字段对齐）。
        ``CorePool`` 中若已有该 session 的预选主模型，则 ``is_active`` 以预选为准。
        """
        from agent_core.config import get_config
        from agent_core.llm.catalog import get_model_catalog

        out = get_model_catalog().snapshot(config=get_config())
        if not out:
            return []
        sid = (session_id or self._active_session_id or "").strip()
        self._apply_model_list_active_flags(out, sid)
        return out

    def list_models(self, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """列出 session 所在 agent 的可用 LLM provider。"""
        sid = session_id or self._active_session_id
        sid = (sid or "").strip()
        live = self._kernel_scheduler.core_pool.get_live_entry(sid)
        if live is not None and getattr(live, "agent", None) is not None:
            fn = getattr(live.agent, "list_models", None)
            if callable(fn):
                try:
                    result = fn()
                    if isinstance(result, list) and result:
                        out = list(result)
                        self._apply_model_list_active_flags(out, sid)
                        return out
                except Exception:
                    logger.debug(
                        "agent.list_models failed for session_id=%s", sid, exc_info=True
                    )
        return self._list_models_from_global_llm_config(session_id=sid)

    def _switch_result_from_config_provider(self, query: str) -> Dict[str, Any]:
        """无 live AgentCore 时根据配置构造与 ``AgentCore.switch_model`` 一致的结果字段。"""
        from agent_core.config import get_config
        from agent_core.llm.provider_resolve import resolve_llm_provider_key

        cfg = get_config()
        name = resolve_llm_provider_key(cfg.llm, query)
        prov_map = getattr(cfg.llm, "providers", {}) or {}
        prov = prov_map.get(name)
        if prov is None:
            raise ValueError(f"未知 provider: {query}；已注册：{list(prov_map.keys())}")
        caps_m = getattr(prov, "capabilities", None)
        vision_vp = self._resolve_vision_provider_name_static(cfg.llm, prov_map)
        return {
            "name": name,
            "model": prov.model,
            "api_model": prov.model,
            "vision": bool(getattr(caps_m, "vision", False)) if caps_m else False,
            "vision_provider": vision_vp,
        }

    def switch_model(
        self, name: str, session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """切换 session 的主对话 LLM provider。

        首选存在 ``CorePool`` 中：无 Core 时只更新池内记录，首轮 ``acquire`` 创建
        AgentCore 后在 ``_load`` 里应用；已有 Core 时同时更新 ``LLMClient``。
        """
        sid = session_id or self._active_session_id
        name = str(name).strip()
        if not name:
            raise ValueError("name 不能为空")

        pool = self._kernel_scheduler.core_pool
        pool.set_session_preferred_llm_provider(sid, name)

        live = pool.get_live_entry(sid)
        if live is not None and getattr(live, "agent", None) is not None:
            fn = getattr(live.agent, "switch_model", None)
            if not callable(fn):
                raise RuntimeError("当前 agent 不支持运行时 switch_model")
            result = fn(name)
            if not isinstance(result, dict):
                return {"name": str(name)}
            return result
        return self._switch_result_from_config_provider(name)

    # ------------------------------------------------------------------
    # 模型目录：运行时注册 / 磁盘重载（daemon 是目录的唯一权威）
    # ------------------------------------------------------------------
    def register_model(
        self,
        name: str,
        entry: Dict[str, Any],
        *,
        persist: bool = True,
        overwrite: bool = False,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """向全局目录注册一条 provider；已存活 Core 的 LLMClient 由 catalog 增量同步。

        Returns:
            dict: ``name / model / api_model / label / vision / vision_provider / generation / persisted``
        """
        from agent_core.config import get_config
        from agent_core.llm.catalog import (
            get_model_catalog,
            resolve_vision_provider_name,
        )

        key = str(name or "").strip()
        if not key:
            raise ValueError("name 不能为空")
        if not isinstance(entry, dict) or not entry:
            raise ValueError("provider 条目不能为空")

        cfg = get_config()
        catalog = get_model_catalog()
        pe = catalog.register(
            key, entry, persist=persist, overwrite=overwrite, config=cfg
        )
        caps = getattr(pe, "capabilities", None)
        return {
            "name": key,
            "model": pe.model,
            "api_model": pe.model,
            "label": getattr(pe, "label", None),
            "base_url": pe.base_url,
            "vision": bool(getattr(caps, "vision", False)) if caps else False,
            "vision_provider": resolve_vision_provider_name(cfg.llm),
            "generation": catalog.generation,
            "persisted": bool(persist),
        }

    def model_add(
        self, arg_text: str, *, session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """处理 ``/model add ...`` 全文：解析 → 逐条注册 → 可选切换当前会话。

        ``add help`` / 空参数返回帮助文本（``help`` 字段）。
        """
        from agent_core.llm.provider_runtime import (
            MODEL_ADD_HELP,
            parse_model_add_cli,
        )

        text = str(arg_text or "").strip()
        if not text.lower().startswith("add"):
            text = f"add {text}".strip()
        tail = text[3:].strip().lower()
        if not tail or tail in ("help", "-h", "--help"):
            return {"help": MODEL_ADD_HELP, "registered": []}

        req = parse_model_add_cli(text)
        registered: List[Dict[str, Any]] = []
        for item in req.entries:
            info = self.register_model(
                item.name,
                item.provider,
                persist=req.persist,
                overwrite=req.overwrite,
                session_id=session_id,
            )
            registered.append(info)

        result: Dict[str, Any] = {"registered": registered, "persisted": req.persist}
        if req.switch_to:
            result["switched"] = self.switch_model(req.switch_to, session_id=session_id)
        return result

    def reload_models(self) -> Dict[str, Any]:
        """重新解析磁盘上的 llm 段（config.yaml + providers.d + _runtime.yaml）并同步到所有存活 Core。"""
        from agent_core.config import get_config
        from agent_core.llm.catalog import get_model_catalog

        return get_model_catalog().reload_from_disk(config=get_config())

    def get_turn_count(self, session_id: Optional[str] = None) -> int:
        sid = session_id or self._active_session_id
        entry = self._kernel_scheduler.core_pool.get_entry(sid)
        if entry is None:
            return 0
        fn = getattr(entry.agent, "get_turn_count", None)
        if callable(fn):
            try:
                return int(fn())
            except Exception:
                return 0
        return 0

    async def _acquire_keeping_owner(
        self, sid: str, *, profile: Any = None, create_if_missing: bool = True
    ) -> Any:
        """沿用已加载 Core 或 session_id 推断的 source/user，避免用 daemon 的 cli/root 覆盖 Thread。"""
        from system.kernel.scheduler import _infer_memory_owner_from_session_id

        pool = self._kernel_scheduler.core_pool
        entry = pool.get_entry(sid)
        agent = getattr(entry, "agent", None) if entry is not None else None
        if agent is not None:
            source = str(getattr(agent, "_source", "") or "").strip() or self._source
            user_id = str(getattr(agent, "_user_id", "") or "").strip() or self._owner_id
        else:
            inferred_s, inferred_u = _infer_memory_owner_from_session_id(sid)
            source = inferred_s or self._source
            user_id = inferred_u or self._owner_id
        return await pool.acquire(
            sid,
            source=source,
            user_id=user_id,
            create_if_missing=create_if_missing,
            profile=profile,
        )

    async def set_dangerous_mode(
        self,
        *,
        enabled: bool,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Toggle dangerous approval-bypass mode for a session profile."""
        sid = (session_id or self._active_session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")

        pool = self._kernel_scheduler.core_pool
        # 先确保该 session 已按原有策略加载（含 checkpoint 恢复），避免覆盖既有 profile。
        await self._acquire_keeping_owner(sid, profile=None)
        entry = pool.get_entry(sid)
        if entry is None or getattr(entry, "profile", None) is None:
            raise RuntimeError(f"session profile not found: {sid}")
        profile = replace(entry.profile, approval_bypass_enabled=bool(enabled))
        _persist_thread_runtime_pref(sid, approval_bypass=bool(enabled))

        # 热更新该 session 的 profile，仅变更危险放行位。
        await self._acquire_keeping_owner(sid, profile=profile)
        await self.mark_activity(sid)
        return {
            "session_id": sid,
            "dangerous_mode_enabled": bool(profile.approval_bypass_enabled),
        }

    def get_dangerous_mode_status(
        self,
        *,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        sid = (session_id or self._active_session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        entry = self._kernel_scheduler.core_pool.get_entry(sid)
        enabled = False
        if entry is not None and getattr(entry, "profile", None) is not None:
            enabled = bool(getattr(entry.profile, "approval_bypass_enabled", False))
        else:
            _saved_reviewer, saved_bypass = _saved_thread_runtime_pref(sid)
            if saved_bypass is not None:
                enabled = bool(saved_bypass)
        return {"session_id": sid, "dangerous_mode_enabled": enabled}

    async def set_review_mode(
        self,
        *,
        mode: str,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Set this session's boundary reviewer: user or auto_review."""
        reviewer = (mode or "").strip().lower()
        if reviewer not in ("user", "auto_review"):
            raise ValueError("review mode 必须是 user 或 auto_review")
        sid = (session_id or self._active_session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        await self._acquire_keeping_owner(sid, profile=None)
        entry = self._kernel_scheduler.core_pool.get_entry(sid)
        if entry is None or getattr(entry, "profile", None) is None:
            raise RuntimeError(f"session profile not found: {sid}")
        profile = replace(entry.profile, approvals_reviewer=reviewer)
        _persist_thread_runtime_pref(sid, approvals_reviewer=reviewer)
        await self._acquire_keeping_owner(sid, profile=profile)
        await self.mark_activity(sid)
        return self.get_review_mode_status(session_id=sid)

    def get_review_mode_status(
        self,
        *,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        sid = (session_id or self._active_session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        entry = self._kernel_scheduler.core_pool.get_entry(sid)
        profile = getattr(entry, "profile", None) if entry is not None else None
        saved_reviewer, saved_bypass = _saved_thread_runtime_pref(sid)
        reviewer = getattr(profile, "approvals_reviewer", None) if profile else None
        if saved_reviewer in ("user", "auto_review"):
            reviewer = saved_reviewer
        if reviewer not in ("user", "auto_review"):
            from agent_core.config import get_config

            perms = getattr(get_config(), "permissions", None)
            reviewer = getattr(perms, "approvals_reviewer", None) or "user"
        yolo = (
            bool(getattr(profile, "approval_bypass_enabled", False))
            if profile
            else False
        )
        if saved_bypass is not None:
            yolo = saved_bypass
        effective = "yolo" if yolo else ("auto" if reviewer == "auto_review" else "ask")
        return {
            "session_id": sid,
            "approvals_reviewer": reviewer,
            "dangerous_mode_enabled": yolo,
            "effective_mode": effective,
        }

    def _reject_workspace_switch(self, session_id: str) -> None:
        """水源、定时任务等会话不能改远程绑定。"""
        from agent_core.kernel_interface.profile import may_switch_workspace

        sid = (session_id or "").strip()
        entry = None
        pool = getattr(self._kernel_scheduler, "core_pool", None)
        if pool is not None and sid:
            try:
                entry = pool.get_entry(sid)
            except Exception:  # noqa: BLE001
                entry = None
        profile = getattr(entry, "profile", None) if entry is not None else None
        agent = getattr(entry, "agent", None) if entry is not None else None
        source = str(getattr(agent, "_source", "") or self._source or "")
        if may_switch_workspace(profile, source=source, session_id=sid):
            return
        raise ValueError(
            "当前会话无权切换工作区。水源、定时任务等 Core 不能使用 /remote-use 或 /remote-release。"
        )

    async def remote_workspace_use(
        self,
        *,
        session_id: Optional[str] = None,
        login: str,
        requested_path: str,
        profile: str = "dev",
        ttl_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Enable remote workspace mode for a session and announce it in history."""
        from agent_core.remote.skills_index import refresh_remote_skills_best_effort
        from agent_core.remote.worker_registry import get_remote_worker_registry
        from agent_core.remote.workspace_notice import (
            append_workspace_switch_notice_async,
            format_remote_workspace_switch_notice,
        )
        from agent_core.remote.workspace_state import (
            activate_remote_workspace,
            get_remote_workspace_skills_index,
        )

        sid = session_id or self._active_session_id
        self._reject_workspace_switch(sid)
        prof = (
            profile
            if profile in {"strict", "dev", "host-user", "host-admin"}
            else "dev"
        )
        opened = await get_remote_worker_registry().open_workspace(
            login=login,
            session_id=sid,
            requested_path=requested_path,
            profile=prof,  # type: ignore[arg-type]
        )
        state = activate_remote_workspace(
            session_id=sid,
            login=login,
            requested_path=requested_path,
            profile=prof,  # type: ignore[arg-type]
            ttl_seconds=ttl_seconds,
            resolved_path=opened.resolved_path,
            device_label=opened.device_label,
        )
        enabled = None
        try:
            from agent_core.config import get_config

            enabled = list(getattr(get_config().skills, "enabled", None) or [])
        except Exception:
            enabled = None
        await refresh_remote_skills_best_effort(
            session_id=sid,
            login=login,
            enabled=enabled,
        )
        skill_count = None
        idx = get_remote_workspace_skills_index(sid)
        if idx:
            skill_count = sum(
                1 for line in idx.splitlines() if line.strip().startswith("- **")
            )

        agent = None
        mcp_line = None
        try:
            agent = await self._acquire_keeping_owner(
                sid, profile=None, create_if_missing=True
            )
            from agent_core.remote.mcp_lifecycle import (
                after_remote_workspace_activated,
                format_remote_mcp_notice_line,
            )

            mcp_rows = await after_remote_workspace_activated(agent, session_id=sid)
            mcp_line = format_remote_mcp_notice_line(mcp_rows) or None
        except Exception:
            logger.warning(
                "remote workspace mcp attach failed session_id=%s",
                sid,
                exc_info=True,
            )

        notice = format_remote_workspace_switch_notice(
            state,
            reason="activated",
            skill_count=skill_count,
            mcp_line=mcp_line,
        )
        try:
            if agent is None:
                agent = await self._acquire_keeping_owner(
                    sid, profile=None, create_if_missing=True
                )
            await append_workspace_switch_notice_async(agent, notice, persist=True)
        except Exception:
            logger.warning(
                "remote workspace notice inject failed session_id=%s",
                sid,
                exc_info=True,
            )
        from agent_core.remote.workspace_state import snapshot_remote_workspace

        _persist_thread_remote_workspace(sid, snapshot_remote_workspace(sid))
        from agent_core.remote.workspace_notice import (
            format_frontend_remote_switch_message,
            notify_workspace_switch_frontend,
        )

        await notify_workspace_switch_frontend(
            format_frontend_remote_switch_message(state)
        )
        await self.mark_activity(sid)
        payload = state.model_dump()
        payload["frontend_message"] = format_frontend_remote_switch_message(state)
        return payload

    def remote_workspace_status(
        self, session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        from agent_core.remote.worker_registry import get_remote_worker_registry
        from agent_core.remote.workspace_state import get_remote_workspace_state

        sid = session_id or self._active_session_id
        registry = get_remote_worker_registry()
        state = get_remote_workspace_state(sid)
        worker_online: Optional[bool] = None
        state_payload: Optional[Dict[str, Any]] = None
        if state is not None:
            worker_online = bool(registry.is_connected(state.login))
            state_payload = state.model_dump()
            state_payload["worker_online"] = worker_online
        else:
            has_saved, saved_snap = _saved_thread_remote_workspace(sid)
            if has_saved and isinstance(saved_snap, dict) and saved_snap.get("login"):
                login_s = str(saved_snap.get("login") or "")
                worker_online = bool(registry.is_connected(login_s))
                state_payload = dict(saved_snap)
                state_payload["worker_online"] = worker_online
        raw_snaps = (
            registry.connected_snapshots()
            if hasattr(registry, "connected_snapshots")
            else []
        )
        connected_workers = list(raw_snaps) if isinstance(raw_snaps, list) else []
        return {
            "active": state_payload is not None,
            # 绑定可跨 daemon 重启按 Thread 持久化；worker 在线与否以当前 WS 连接为准
            "worker_online": worker_online,
            "state": state_payload,
            "connected_workers": connected_workers,
        }

    async def execute_tool_for_session(
        self,
        session_id: str,
        tool_name: str,
        tool_args: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute a tool within ``session_id``'s isolated Core & workspace context."""
        from agent_core.agent.tool_path_resolution import (
            apply_workspace_path_resolution_to_tool_args,
        )
        from agent_core.agent.workspace_paths import is_bash_workspace_admin

        sid = (session_id or "").strip() or self._active_session_id
        clean_tool = (tool_name or "").strip()
        if not clean_tool:
            raise ValueError("tool 不能为空")
        agent = await self._acquire_keeping_owner(
            sid, profile=None, create_if_missing=True
        )
        kernel = getattr(self._kernel_scheduler, "_kernel", None)
        registry = (
            getattr(kernel, "_tool_registry", None)
            or getattr(agent, "_tool_registry", None)
            or getattr(agent, "_tool_catalog", None)
        )
        tool_impl = registry.get(clean_tool) if registry is not None else None
        if tool_impl is None:
            return {
                "success": False,
                "data": None,
                "message": f"未知工具: {clean_tool}",
                "error": "UNKNOWN_TOOL",
            }
        profile = getattr(agent, "_core_profile", None)
        if profile is not None and not profile.is_tool_allowed(clean_tool):
            return {
                "success": False,
                "data": None,
                "message": f"权限拒绝：当前会话不允许调用工具 {clean_tool}",
                "error": "TOOL_DENIED",
            }
        raw_args = dict(tool_args or {})
        parsed_args = {
            k: v for k, v in raw_args.items() if not str(k).startswith("__")
        }
        cfg = getattr(agent, "_config", None)
        source = str(getattr(agent, "_source", "") or "")
        user_id = str(getattr(agent, "_user_id", "") or "")
        bash_admin = bool(getattr(profile, "bash_workspace_admin", False))
        if cfg is not None:
            bash_admin = is_bash_workspace_admin(
                cfg.command_tools, source, user_id, profile
            )
        exec_ctx = {
            "profile_mode": (
                profile.effective_permission_mode() if profile is not None else "full"
            ),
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
            "bash_workspace_admin": bash_admin,
            "frontend_id": (
                str(getattr(profile, "frontend_id", "") or "").strip()
                or source
                or "dsh"
            ),
            "source": source,
            "user_id": user_id,
            "owner_ref": str(getattr(agent, "_owner_ref", "") or user_id).strip(),
            "os_user": str(getattr(agent, "_os_user", "") or "").strip(),
            "memory_owner_dir": str(
                getattr(agent, "_memory_owner_dir", "") or ""
            ).strip(),
            "session_id": getattr(agent, "_session_id", sid),
            "parent_session_id": getattr(agent, "_parent_session_id", ""),
            "require_tool_purpose": False,
            "tool_purpose": str(
                parsed_args.get("purpose") or parsed_args.get("description") or "dsh tool_exec"
            ).strip(),
        }
        parsed_args["__execution_context__"] = exec_ctx
        parsed_args["__require_purpose__"] = False
        if cfg is not None:
            parsed_args = apply_workspace_path_resolution_to_tool_args(
                clean_tool, parsed_args, cfg
            )
        res = await tool_impl.execute(**parsed_args)
        await self.mark_activity(sid)
        return {
            "success": bool(res.success),
            "data": res.data,
            "message": res.message,
            "error": res.error,
        }

    async def remote_workspace_release(
        self, session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        from agent_core.remote.worker_registry import get_remote_worker_registry
        from agent_core.remote.workspace_notice import (
            append_workspace_switch_notice_async,
            format_local_workspace_switch_notice,
        )
        from agent_core.remote.workspace_state import release_remote_workspace

        sid = session_id or self._active_session_id
        self._reject_workspace_switch(sid)
        agent = None
        try:
            agent = await self._acquire_keeping_owner(
                sid, profile=None, create_if_missing=False
            )
        except Exception:
            agent = None
        from agent_core.remote.mcp_lifecycle import before_remote_workspace_released

        await before_remote_workspace_released(agent, session_id=sid)

        old = release_remote_workspace(sid)
        _persist_thread_remote_workspace(sid, None)
        if old is not None:
            try:
                await get_remote_worker_registry().close_workspace(
                    login=old.login,
                    session_id=sid,
                )
            except Exception:
                logger.warning(
                    "remote workspace close failed session_id=%s login=%s",
                    sid,
                    old.login,
                    exc_info=True,
                )
            notice = format_local_workspace_switch_notice(previous=old)
            try:
                if agent is None:
                    agent = await self._acquire_keeping_owner(
                        sid, profile=None, create_if_missing=True
                    )
                await append_workspace_switch_notice_async(agent, notice, persist=True)
            except Exception:
                logger.warning(
                    "local workspace notice inject failed session_id=%s",
                    sid,
                    exc_info=True,
                )
        frontend_message = ""
        if old is not None:
            from agent_core.remote.workspace_notice import (
                format_frontend_daemon_switch_message,
                notify_workspace_switch_frontend,
            )
            from agent_core.remote.workspace_switch import (
                _session_daemon_workspace_root,
            )

            workspace_dir = (
                _session_daemon_workspace_root(agent) if agent is not None else ""
            )
            frontend_message = format_frontend_daemon_switch_message(
                previous=old, workspace_dir=workspace_dir
            )
            await notify_workspace_switch_frontend(frontend_message)
        await self.mark_activity(sid)
        return {
            "released": old is not None,
            "state": old.model_dump() if old is not None else None,
            "frontend_message": frontend_message,
        }

    async def mcp_list(self, session_id: Optional[str] = None) -> Dict[str, Any]:
        from agent_core.mcp.session_overlay import get_mcp_session_overlay

        sid = session_id or self._active_session_id
        agent = await self._acquire_keeping_owner(
            sid, profile=None, create_if_missing=True
        )
        rows = get_mcp_session_overlay().list_declared(agent)
        return {
            "servers": [
                {
                    "name": r.name,
                    "location": r.location,
                    "attach_on": r.attach_on,
                    "attached": r.attached,
                    "tool_count": len(r.tool_names),
                    "tool_names": list(r.tool_names),
                    "error": r.error,
                }
                for r in rows
            ]
        }

    async def mcp_attach(
        self, *, server_name: str, session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        from agent_core.mcp.session_overlay import get_mcp_session_overlay

        sid = session_id or self._active_session_id
        name = (server_name or "").strip()
        if not name:
            raise ValueError("server_name 不能为空")
        agent = await self._acquire_keeping_owner(
            sid, profile=None, create_if_missing=True
        )
        row = await get_mcp_session_overlay().attach(agent, name, session_id=sid)
        return {
            "ok": bool(row.attached) and not row.error,
            "server_name": row.name,
            "attached_tools": list(row.tool_names),
            "error": row.error,
        }

    async def mcp_detach(
        self, *, server_name: str, session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        from agent_core.mcp.session_overlay import get_mcp_session_overlay

        sid = session_id or self._active_session_id
        name = (server_name or "").strip()
        if not name:
            raise ValueError("server_name 不能为空")
        agent = await self._acquire_keeping_owner(
            sid, profile=None, create_if_missing=True
        )
        row = await get_mcp_session_overlay().detach(agent, name, session_id=sid)
        return {
            "ok": not row.error,
            "server_name": row.name,
            "detached_tools": list(row.tool_names),
            "error": row.error,
        }

    async def mcp_reload(
        self, *, server_name: str, session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        from agent_core.mcp.session_overlay import get_mcp_session_overlay

        sid = session_id or self._active_session_id
        name = (server_name or "").strip()
        if not name:
            raise ValueError("server_name 不能为空")
        agent = await self._acquire_keeping_owner(
            sid, profile=None, create_if_missing=True
        )
        row = await get_mcp_session_overlay().reload(agent, name, session_id=sid)
        return {
            "ok": bool(row.attached) and not row.error,
            "server_name": row.name,
            "attached_tools": list(row.tool_names),
            "error": row.error,
        }

    async def load_skill_for_session(
        self,
        skill_name: str,
        *,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """强制执行一次 ``load_skill``，并把结果写入会话上下文（等同模型调用该工具）。

        本地 / 远程路径由 ``LoadSkillTool`` 按当前 remote workspace 状态决定。
        """
        import json
        import uuid

        from system.kernel.scheduler import _infer_memory_owner_from_session_id
        from system.tools.load_skill_tool import LoadSkillTool

        name = (skill_name or "").strip()
        if not name:
            raise ValueError("skill_name 不能为空")
        sid = (session_id or self._active_session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")

        mem_source, mem_user_id = _infer_memory_owner_from_session_id(sid)
        await self.ensure_session(sid, create_if_missing=True)
        async with self._kernel_scheduler.hold_session_lock(sid):
            agent = await self._kernel_scheduler.core_pool.acquire(
                sid,
                source=mem_source,
                user_id=mem_user_id,
                create_if_missing=True,
                profile=None,
            )
            profile = getattr(agent, "_core_profile", None)
            exec_ctx: Dict[str, Any] = {
                "session_id": sid,
                "source": mem_source,
                "user_id": mem_user_id,
                "owner_ref": str(getattr(agent, "_owner_ref", "") or mem_user_id).strip(),
                "os_user": str(getattr(agent, "_os_user", "") or "").strip(),
                "memory_owner_dir": str(
                    getattr(agent, "_memory_owner_dir", "") or ""
                ).strip(),
            }
            if profile is not None:
                exec_ctx["bash_workspace_admin"] = bool(
                    getattr(profile, "bash_workspace_admin", False)
                )

            tool = LoadSkillTool(agent.config)
            result = await tool.execute(
                skill_name=name,
                __execution_context__=exec_ctx,
            )

            injected = False
            ctx = getattr(agent, "_context", None)
            if ctx is not None and hasattr(ctx, "add_assistant_message"):
                call_id = f"call_slash_skill_{uuid.uuid4().hex[:16]}"
                args_json = json.dumps({"skill_name": name}, ensure_ascii=False)
                ctx.add_assistant_message(
                    content=None,
                    tool_calls=[
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": "load_skill",
                                "arguments": args_json,
                            },
                        }
                    ],
                )
                ctx.add_tool_result(call_id, result)
                injected = True

            meta = result.metadata if isinstance(result.metadata, dict) else {}
            backend = str(meta.get("workspace_backend") or "local")
            return {
                "ok": bool(result.success),
                "skill_name": name,
                "injected": injected,
                "backend": backend,
                "error": result.error,
                "message": result.message or "",
            }

    async def list_skills_for_session(
        self, *, session_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """列出当前会话可见技能（远程工作区激活则列远程，否则列本地）。"""
        from agent_core.prompts.loader import (
            _format_skills_index,
            resolve_skills_roots,
        )
        from agent_core.remote.workspace_state import (
            get_remote_workspace_skills_index,
            get_remote_workspace_state,
        )
        from system.kernel.scheduler import _infer_memory_owner_from_session_id

        sid = (session_id or self._active_session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")

        mem_source, mem_user_id = _infer_memory_owner_from_session_id(sid)
        await self.ensure_session(sid, create_if_missing=True)
        async with self._kernel_scheduler.hold_session_lock(sid):
            agent = await self._kernel_scheduler.core_pool.acquire(
                sid,
                source=mem_source,
                user_id=mem_user_id,
                create_if_missing=True,
                profile=None,
            )
            remote_state = get_remote_workspace_state(sid)
            if remote_state is not None:
                from agent_core.remote.skills_index import (
                    refresh_remote_skills_best_effort,
                )

                await refresh_remote_skills_best_effort(
                    session_id=sid,
                    login=remote_state.login,
                    enabled=list(getattr(agent.config.skills, "enabled", None) or []),
                )
                index = get_remote_workspace_skills_index(sid).strip()
                return {
                    "ok": True,
                    "backend": "remote",
                    "index": index
                    or "当前远程工作区未发现技能（`.macchiato/skills` / `.agents/skills`）。",
                }

            profile = getattr(agent, "_core_profile", None)
            roots = resolve_skills_roots(
                agent.config,
                source=str(getattr(agent, "_source", "") or mem_source),
                user_id=str(getattr(agent, "_user_id", "") or mem_user_id),
                profile=profile,
                bash_workspace_admin=(
                    bool(getattr(profile, "bash_workspace_admin", False))
                    if profile is not None
                    else None
                ),
                os_user=getattr(agent, "_os_user", None),
            )
            enabled = list(getattr(agent.config.skills, "enabled", None) or [])
            index = _format_skills_index(enabled, skill_roots=roots).strip()
            return {
                "ok": True,
                "backend": "local",
                "index": index
                or "当前本地工作区未发现技能（`.macchiato/skills` / `.agents/skills`）。",
            }

    async def delete_session(self, session_id: str) -> bool:
        """从 CorePool 驱逐指定会话（Thread 归档由 AgentEndpoint.delete_thread 负责）。"""
        sid = (session_id or "").strip()
        if not sid or sid == self._active_session_id:
            return False
        existed = self._kernel_scheduler.core_pool.has_session(sid)
        if not existed:
            return False
        try:
            await self._kernel_scheduler.core_pool.evict(sid, release_remote=True)
        except Exception:
            pass
        self._last_activity.pop(sid, None)
        self._kernel_scheduler.core_pool.clear_session_preferred_llm_provider(sid)
        return True

    async def close(self) -> None:
        # 取消所有 OutputBus 订阅
        for session_id, sub_id in list(self._subscriptions.items()):
            try:
                self._kernel_scheduler.unsubscribe_out(session_id, sub_id)
            except Exception:
                pass
        self._subscriptions.clear()
        self._push_buffers.clear()
        self._last_activity.clear()
