"""Local IPC bridge for long-running automation process."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import os
import threading
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    from system.kernel.terminal import KernelTerminal

from agent_core.interfaces import (
    AgentHooks,
    AgentRunInput,
    AgentRunResult,
    InjectMessageCommand,
)
from agent_core.permissions.ask_user_registry import ask_user_ipc_stream_notify_scope

from .core_gateway import AutomationCoreGateway

# base64 图片可能数 MB，默认 64KB readline limit 远远不够
_STREAM_LIMIT = 32 * 1024 * 1024  # 32 MB
_STREAM_RECOVERY_MAXLEN = 100
# 长工具/权限等待期间可能没有任何 delta；定期写一行以免客户端 readline 空闲超时。
# 测试可 monkeypatch 为更短间隔；<=0 关闭 keepalive。
_STREAM_KEEPALIVE_INTERVAL_SECONDS = 15.0
logger = logging.getLogger(__name__)
_IPC_PEER_UID: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar(
    "ipc_peer_uid", default=None
)


_IPC_ERROR_HINTS: dict[str, str] = {
    "ReadTimeout": "多为等待远端 HTTP 响应超时（如 LLM/API 较慢），可重试或稍后再试。",
    "ConnectTimeout": "连接远端超时，请检查网络与代理。",
    "WriteTimeout": "发送请求超时，可检查上行网络。",
    "PoolTimeout": "连接池耗尽或获取连接超时。",
}


def _format_ipc_error(exc: BaseException) -> str:
    """将异常格式化为可读字符串，避免 str(exc) 为空导致前端只拿到通用报错。"""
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

    hint = _IPC_ERROR_HINTS.get(type(exc).__name__, "")
    if hint:
        text = f"{text} {hint}"
    return text


def _ipc_error_info(exc: BaseException) -> Optional[Dict[str, Any]]:
    """把异常归一成结构化错误描述，随 final 事件一起发给前端（分类失败返回 None）。"""
    try:
        from agent_core.llm.error_info import classify_llm_error

        return classify_llm_error(exc).to_dict()
    except Exception:  # noqa: BLE001
        return None


def _scheduled_job_briefs(
    *, enabled_only: bool = False, limit: int = 100
) -> List[Dict[str, Any]]:
    """JobDefinition 仓库的紧凑列表，供 /schedule 与 IPC 使用。"""
    from system.automation.calendar import schedule_fields_for_job
    from system.automation.repositories import JobDefinitionRepository

    items = JobDefinitionRepository().get_all()
    if enabled_only:
        items = [job for job in items if job.enabled]
    items.sort(key=lambda job: job.updated_at, reverse=True)
    items = items[: max(1, int(limit))]
    briefs: List[Dict[str, Any]] = []
    for job in items:
        fields = schedule_fields_for_job(job)
        payload = job.payload_template if isinstance(job.payload_template, dict) else {}
        text = str(payload.get("instruction") or payload.get("name") or "")
        text = " ".join(text.split())
        if len(text) > 80:
            text = text[:77] + "…"
        briefs.append(
            {
                "job_name": job.job_name,
                "enabled": bool(job.enabled),
                "job_type": job.job_type,
                "schedule_desc": fields["schedule_desc"],
                "next_run_at": fields["next_run_at"],
                "remaining_runs": fields["remaining_runs"],
                "instruction_preview": text,
            }
        )
    return briefs


def default_socket_path() -> str:
    test_dir = os.environ.get("SCHEDULE_AGENT_TEST_DATA_DIR")
    if test_dir:
        return str(Path(test_dir) / "automation" / "automation.sock")
    return str(Path("data") / "automation" / "automation.sock")


@dataclass
class IPCServerPolicy:
    expire_check_interval_seconds: int = 60


class AutomationIPCServer:
    """JSON-RPC-like unix socket server for driving AutomationCoreGateway."""

    def __init__(
        self,
        gateway: AutomationCoreGateway,
        *,
        owner_id: str = "root",
        source: str = "cli",
        socket_path: Optional[str] = None,
        policy: Optional[IPCServerPolicy] = None,
        terminal: Optional["KernelTerminal"] = None,
    ) -> None:
        self._gateway = gateway
        self._owner_id = owner_id.strip() or "root"
        self._source = source.strip() or "cli"
        self._socket_path = socket_path or default_socket_path()
        self._policy = policy or IPCServerPolicy()
        self._terminal = terminal
        self._server: Optional[asyncio.base_events.Server] = None
        self._stopped = asyncio.Event()
        self._client_active_session: Dict[str, str] = {}
        # Per IPC client_id: stream disconnect recoveries must not leak across users.
        self._stream_recoveries_by_client: Dict[str, deque[Dict[str, Any]]] = (
            defaultdict(lambda: deque(maxlen=_STREAM_RECOVERY_MAXLEN))
        )
        self._auth_store: Any = None
        self._agent_endpoint: Any = None
        self._channel_sessions: Dict[str, Any] = {}
        self._auth_contexts: Dict[str, Any] = {}
        self._thread_stores: Dict[str, Any] = {}
        self._thread_stores_lock = threading.Lock()

    def _trim_client_state(self, max_entries: int = 2048) -> None:
        """Evict oldest idle client_id entries to keep per-client dicts bounded."""
        for mapping in (
            self._channel_sessions,
            self._auth_contexts,
            self._client_active_session,
        ):
            while len(mapping) > max_entries:
                oldest = next(iter(mapping))
                mapping.pop(oldest, None)

    @property
    def socket_path(self) -> str:
        return self._socket_path

    async def start(self) -> None:
        path = Path(self._socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(path), limit=_STREAM_LIMIT
        )
        # Restrict socket permissions to root + deploy user group (0o660) when the
        # parent directory belongs to a non-root deploy user, so isolated m_* bash
        # sandbox users cannot connect to automation.sock while root daemon and
        # deploy-user CLI/Feishu/Dashboard/Shuiyuan services connect seamlessly.
        try:
            dir_st = path.parent.stat()
            if os.geteuid() == 0 and (dir_st.st_uid != 0 or dir_st.st_gid != 0):
                os.chown(path, dir_st.st_uid, dir_st.st_gid)
                path.chmod(0o660)
            else:
                path.chmod(0o660)
        except OSError:
            path.chmod(0o660)
        self._stopped.clear()

    async def stop_accepting(self) -> None:
        """Stop accepting new IPC requests and drain Coordinator workers while DB stores stay open."""
        self._stopped.set()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        replay_task = getattr(self, "_pending_replay_task", None)
        if replay_task is not None and not replay_task.done():
            replay_task.cancel()
            await asyncio.gather(replay_task, return_exceptions=True)
        coord = getattr(self, "_thread_coordinator", None)
        if coord is not None:
            shutdown_fn = getattr(coord, "shutdown", None)
            if callable(shutdown_fn):
                try:
                    await shutdown_fn()
                except Exception:
                    logger.debug("thread coordinator shutdown error", exc_info=True)
            from system.automation.thread_session import clear_thread_runtime

            clear_thread_runtime(coordinator=coord)
            self._thread_coordinator = None
        path = Path(self._socket_path)
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass

    def close_stores(self) -> None:
        """Close ThreadStore and AuthStore connections strictly after all tasks have drained."""
        with self._thread_stores_lock:
            for store in list(self._thread_stores.values()):
                try:
                    store.close()
                except Exception:
                    pass
            self._thread_stores.clear()
        if getattr(self, "_auth_store", None) is not None:
            try:
                self._auth_store.close()
            except Exception:
                pass
            self._auth_store = None

    async def stop(self) -> None:
        await self.stop_accepting()
        self.close_stores()

    # 空闲连接超时：客户端建立连接后若超过此时长无数据，服务端关闭连接释放协程。
    _READ_IDLE_TIMEOUT: float = 1800.0  # 30 分钟

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer_token = _IPC_PEER_UID.set(self._peer_uid(writer))
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(
                        reader.readline(), timeout=self._READ_IDLE_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    break  # 空闲超时，关闭连接
                if not raw:
                    break
                req_id = None
                try:
                    req = json.loads(raw.decode("utf-8"))
                    req_id = req.get("id")
                    method = str(req.get("method") or "")
                    params = req.get("params") or {}
                    if method == "run_turn_stream":
                        await self._handle_run_turn_stream(
                            req_id, params, writer, reader=reader
                        )
                        continue
                    result = await self._dispatch(method, params)
                    payload = {"id": req_id, "ok": True, "result": result}
                except (Exception, asyncio.CancelledError) as exc:
                    payload = {
                        "id": req_id,
                        "ok": False,
                        "error": _format_ipc_error(exc),
                    }
                writer.write(
                    (
                        json.dumps(payload, ensure_ascii=False, default=str) + "\n"
                    ).encode("utf-8")
                )
                await writer.drain()
        finally:
            _IPC_PEER_UID.reset(peer_token)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_run_turn_stream(
        self,
        req_id: Any,
        params: Dict[str, Any],
        writer: asyncio.StreamWriter,
        *,
        reader: Optional[asyncio.StreamReader] = None,
    ) -> None:
        client_id = self._client_key(str(params.get("client_id") or "default"))
        if client_id not in self._client_active_session:
            self._client_active_session[client_id] = f"{self._source}:{self._owner_id}"
        active_session = self._client_active_session[client_id]
        text = str(params.get("text") or "")
        metadata = params.get("metadata")
        trace_events: list[dict[str, Any]] = []
        stream_closed = False
        stream_disconnect_logged = False
        recovery_sent = False

        def _mark_stream_disconnected(exc: BaseException) -> None:
            nonlocal stream_closed, stream_disconnect_logged
            stream_closed = True
            if stream_disconnect_logged:
                return
            stream_disconnect_logged = True
            logger.info(
                "automation ipc client disconnected during run_turn_stream "
                "(session_id=%s, client_id=%s, error=%s)",
                active_session,
                client_id,
                exc,
            )

        async def _send_event(event_type: str, payload: Dict[str, Any]) -> bool:
            if stream_closed:
                return False
            line = {"id": req_id, "stream": True, "event": event_type, **payload}
            try:
                writer.write(
                    (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8")
                )
                await writer.drain()
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
            ) as exc:
                _mark_stream_disconnected(exc)
                return False
            return True

        async def _on_trace_event(evt: Dict[str, Any]) -> None:
            trace_events.append(evt)
            await _send_event("trace", {"data": evt})

        async def _on_assistant_delta(delta: str) -> None:
            if not delta:
                return
            await _send_event("assistant_delta", {"delta": delta})

        async def _on_reasoning_delta(delta: str) -> None:
            if not delta:
                return
            await _send_event("reasoning_delta", {"delta": delta})

        hooks = AgentHooks(
            on_trace_event=_on_trace_event,
            on_assistant_delta=_on_assistant_delta,
            on_reasoning_delta=_on_reasoning_delta,
        )

        async def _forward_ask_user_stream(
            batch_id: str, payload: Dict[str, Any]
        ) -> None:
            await _send_event(
                "feishu_ask_user_notify",
                {"batch_id": batch_id, "payload": payload},
            )

        async def _forward_permission_stream(
            permission_id: str, payload: Dict[str, Any]
        ) -> None:
            await _send_event(
                "feishu_permission_notify",
                {"permission_id": permission_id, "payload": payload},
            )

        async def _keepalive_loop() -> None:
            interval = float(_STREAM_KEEPALIVE_INTERVAL_SECONDS)
            if interval <= 0:
                return
            while True:
                await asyncio.sleep(interval)
                if stream_closed:
                    return
                if not await _send_event("keepalive", {}):
                    return

        keepalive_task = asyncio.create_task(_keepalive_loop())
        try:
            meta_dict: Dict[str, Any] = metadata if isinstance(metadata, dict) else {}
            _ci = meta_dict.get("content_items")
            if isinstance(_ci, list) and _ci:
                logger.info(
                    "ipc_server: run_turn_stream received %d content_items (types=%s)",
                    len(_ci),
                    [str(i.get("type")) for i in _ci[:3]],
                )

            # Pass IPC stream forward functions through metadata to the scheduler,
            # where ContextVars will be properly restored (scheduler dispatches via
            # create_task which does NOT inherit ContextVars from this scope).
            async def _forward_workspace_notice(message: str) -> None:
                await _send_event("workspace_notice", {"message": message})

            meta_dict["_ipc_ask_user_forward"] = _forward_ask_user_stream
            meta_dict["_ipc_permission_forward"] = _forward_permission_stream
            meta_dict["_ipc_permission_session_id"] = active_session
            meta_dict["_ipc_workspace_notice_forward"] = _forward_workspace_notice

            # 所有对话输入均强制走已认证的 AgentEndpoint / Thread 入口，不再允许未登录回落。
            from system.automation.auth.models import AuthRequired
            from system.automation.endpoint import AgentRequest

            auth = self._auth_contexts.get(client_id)
            if auth is None:
                raise AuthRequired("未登录")
            runtime_metadata = {
                key: meta_dict.pop(key)
                for key in list(meta_dict)
                if key.startswith("_ipc_")
            }
            runtime_metadata["_endpoint_hooks"] = hooks
            ch_sess = self._channel_sessions.get(client_id)
            cancel_on_disconnect = bool(params.get("cancel_on_disconnect")) or (
                ch_sess is not None and ch_sess.channel_id == "dsh"
            )
            req_tid = str(params.get("thread_id") or "").strip() or None
            turn_task = asyncio.create_task(
                self._endpoint().handle_input(
                    auth,
                    AgentRequest(
                        text=text,
                        thread_id=req_tid,
                        content_refs=(
                            list(meta_dict.get("content_refs") or [])
                            if isinstance(meta_dict.get("content_refs"), list)
                            else []
                        ),
                        metadata=meta_dict,
                        runtime_metadata=runtime_metadata,
                    ),
                )
            )
            eof_task: Optional[asyncio.Task[bytes]] = None
            disconnected_abort = False
            if cancel_on_disconnect and reader is not None:
                eof_task = asyncio.create_task(reader.read(1))
            try:
                if eof_task is not None:
                    done, _ = await asyncio.wait(
                        {turn_task, eof_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if eof_task in done and not turn_task.done():
                        try:
                            chunk = eof_task.result()
                        except Exception:
                            chunk = b""
                        if chunk == b"":
                            disconnected_abort = True
                            _mark_stream_disconnected(
                                ConnectionResetError("client closed stream socket")
                            )
                            cancelled = False
                            try:
                                cancelled = await self._endpoint().cancel_thread(
                                    auth, req_tid
                                )
                            except Exception:
                                logger.debug(
                                    "disconnect cancel_thread failed thread=%s",
                                    req_tid,
                                    exc_info=True,
                                )
                            if not turn_task.done():
                                turn_task.cancel()
                            # 仅当 Coordinator 未命中活跃 turn 时才回退 terminal.cancel，避免并发双取消竞态。
                            if not cancelled and self._terminal is not None:
                                cancel_sid = (
                                    f"thread:{auth.owner_ref}:{req_tid}"
                                    if req_tid
                                    else active_session
                                )
                                if cancel_sid and not cancel_sid.endswith(":"):
                                    try:
                                        await self._terminal.cancel(cancel_sid)
                                    except Exception:
                                        pass
                handle = await turn_task
            finally:
                if eof_task is not None and not eof_task.done():
                    eof_task.cancel()
                    try:
                        await eof_task
                    except (asyncio.CancelledError, Exception):
                        pass
            if disconnected_abort:
                return
            active_session = f"thread:{auth.owner_ref}:{handle.thread_id}"
            self._client_active_session[client_id] = active_session
            result_meta = dict(handle.result_metadata or {})
            result_meta["thread_id"] = handle.thread_id
            result_meta["head_seq"] = handle.head_seq
            result = AgentRunResult(
                output_text=handle.output_text,
                metadata=result_meta,
                attachments=list(handle.attachments or []),
            )
            if stream_closed:
                recovery_sent = True
                self._buffer_stream_recovery(
                    active_session, req_id, meta_dict, result, client_id=client_id
                )
            usage = self._gateway.get_token_usage(session_id=active_session)
            turn_count = self._gateway.get_turn_count(session_id=active_session)
            sent_final = await _send_event(
                "final",
                {
                    "ok": True,
                    "result": {
                        "output_text": result.output_text,
                        "metadata": result.metadata,
                        "attachments": getattr(result, "attachments", []),
                        "trace_events": trace_events,
                        "token_usage": usage,
                        "turn_count": turn_count,
                    },
                },
            )
            if not sent_final and not recovery_sent:
                self._buffer_stream_recovery(
                    active_session, req_id, meta_dict, result, client_id=client_id
                )
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            # 客户端在流式对话过程中主动断开连接（例如用户 Ctrl+C 或退出 CLI），
            # writer 已失效，继续写入只会产生噪音日志。此处记录一条调试信息后静默结束。
            _mark_stream_disconnected(exc)
        except asyncio.CancelledError as exc:
            # 业务级取消（如 session 被 scheduler skip），需要给客户端明确的 final 事件
            try:
                await _send_event(
                    "final",
                    {
                        "ok": False,
                        "error": _format_ipc_error(exc),
                        "error_info": _ipc_error_info(exc),
                    },
                )
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                logger.warning(
                    "failed to send cancel final event to disconnected client "
                    "(session_id=%s, client_id=%s, error=%s)",
                    active_session,
                    client_id,
                    exc,
                )
        except Exception as exc:
            # 非连接类错误：尽量向仍然存活的客户端发送 final 错误事件；
            # 若此时连接也已断开，则忽略第二次 BrokenPipe/ConnectionReset。
            try:
                await _send_event(
                    "final",
                    {
                        "ok": False,
                        "error": _format_ipc_error(exc),
                        "error_info": _ipc_error_info(exc),
                    },
                )
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                logger.warning(
                    "failed to send error final event to disconnected client "
                    "(session_id=%s, client_id=%s, error=%s)",
                    active_session,
                    client_id,
                    exc,
                )
        finally:
            keepalive_task.cancel()
            try:
                await keepalive_task
            except asyncio.CancelledError:
                pass

    def _buffer_stream_recovery(
        self,
        session_id: str,
        request_id: Any,
        metadata: Dict[str, Any],
        result: AgentRunResult,
        *,
        client_id: str,
    ) -> None:
        """Keep a completed result available after its streaming IPC client disconnects."""
        from system.automation.core_gateway import (
            sanitize_json_list,
            sanitize_push_metadata,
        )

        result_meta = result.metadata if isinstance(result.metadata, dict) else {}
        output_text = result.output_text or ""
        attachments = sanitize_json_list(getattr(result, "attachments", []))
        if not output_text.strip() and not attachments:
            return

        recovery_meta: Dict[str, Any] = {}
        for key, value in metadata.items():
            if key.startswith("feishu_") or key in {"source", "user_id"}:
                recovery_meta[key] = value
        recovery_meta.update(sanitize_push_metadata(result_meta))
        recovery_meta["_stream_recovery"] = True

        entry = {
            "request_id": str(request_id or ""),
            "session_id": session_id,
            "output_text": output_text,
            "metadata": recovery_meta,
            "attachments": attachments,
        }
        channel_session = self._channel_sessions.get(client_id)
        channel_id = (
            str(getattr(channel_session, "channel_id", "") or "").strip()
            if channel_session is not None
            else ""
        )
        bucket_key = (
            f"channel:{channel_id}"
            if channel_id in {"feishu", "dsh", "shuiyuan"}
            else client_id
        )
        self._stream_recoveries_by_client[bucket_key].append(entry)
        logger.info(
            "buffered stream recovery result "
            "(session_id=%s, request_id=%s, bucket=%s, queue_size=%d)",
            session_id,
            str(request_id or "")[:8],
            bucket_key,
            len(self._stream_recoveries_by_client[bucket_key]),
        )

    def _poll_stream_recoveries(self, client_id: str) -> list[Dict[str, Any]]:
        results: list[Dict[str, Any]] = []
        queue = self._stream_recoveries_by_client.get(client_id)
        if queue:
            results.extend(queue)
            queue.clear()
        channel_session = self._channel_sessions.get(client_id)
        channel_id = (
            str(getattr(channel_session, "channel_id", "") or "").strip()
            if channel_session is not None
            else ""
        )
        if channel_id in {"feishu", "dsh", "shuiyuan"}:
            ch_queue = self._stream_recoveries_by_client.get(f"channel:{channel_id}")
            if ch_queue:
                results.extend(ch_queue)
                ch_queue.clear()
        return results

    def _serialize_run_result_for_push(
        self, request_id: str, session_id: str, result: AgentRunResult
    ) -> Dict[str, Any]:
        from system.automation.core_gateway import (
            sanitize_json_list,
            sanitize_push_metadata,
        )

        return {
            "request_id": request_id,
            "session_id": session_id,
            "output_text": result.output_text,
            "metadata": sanitize_push_metadata(getattr(result, "metadata", None)),
            "attachments": sanitize_json_list(getattr(result, "attachments", [])),
        }

    def _peer_uid(self, writer: asyncio.StreamWriter) -> Optional[int]:
        from system.automation.auth.peercred import read_peer_uid

        return read_peer_uid(writer.get_extra_info("socket"))

    def _client_key(self, client_id: str) -> str:
        """登录状态按连接的 uid 隔开，避免别的本地用户复用 client_id。"""
        uid = _IPC_PEER_UID.get()
        raw = (client_id or "").strip() or "default"
        if uid is None:
            return raw
        return f"uid:{int(uid)}:{raw}"

    def _require_session_access(
        self,
        client_id: str,
        session_id: str,
        *,
        allow_channel_push: bool = False,
        request_ids: list[str] | None = None,
    ) -> None:
        from system.automation.auth.models import AuthError, AuthRequired
        from system.automation.thread_session import parse_thread_session_id

        sid = (session_id or "").strip()
        auth = self._auth_contexts.get(client_id)
        if sid.startswith("thread:"):
            parsed = parse_thread_session_id(sid)
            owner = parsed[0] if parsed is not None else ""
            if auth is not None and (
                str(getattr(auth, "owner_ref", "") or "") == owner
                or str(getattr(auth, "role", "") or "") == "admin"
            ):
                return
            if allow_channel_push:
                channel_session = self._channel_sessions.get(client_id)
                if channel_session is not None and channel_session.channel_id in {
                    "feishu",
                    "dsh",
                    "shuiyuan",
                }:
                    if self._gateway.frontend_of_session(sid) == channel_session.channel_id:
                        return
                    checker = getattr(self._gateway, "is_push_leased_to", None)
                    if (
                        callable(checker)
                        and request_ids
                        and checker(sid, request_ids, channel_session.channel_id)
                    ):
                        return
            raise AuthRequired("未登录")

        # 非 thread:* session ID（如 cron/system 会话）：仅管理员或持有对应通道租约的网关可操作。
        if auth is not None and str(getattr(auth, "role", "") or "") == "admin":
            return
        if allow_channel_push:
            channel_session = self._channel_sessions.get(client_id)
            if channel_session is not None:
                if self._gateway.frontend_of_session(sid) == channel_session.channel_id:
                    return
                checker = getattr(self._gateway, "is_push_leased_to", None)
                if (
                    callable(checker)
                    and request_ids
                    and checker(sid, request_ids, channel_session.channel_id)
                ):
                    return
        if auth is None:
            raise AuthRequired("未登录")
        raise AuthError("无权访问该会话")

    def init_thread_runtime(self):
        """Eagerly initialize AuthStore, ThreadCoordinator, wake runner and pending replay."""
        return self._endpoint()

    def _endpoint(self):
        if self._agent_endpoint is not None:
            return self._agent_endpoint
        from pathlib import Path

        from agent_core.config import get_config
        from agent_core.thread.store import ThreadStore
        from system.automation.auth.models import AuthContext
        from system.automation.auth.store import AuthStore, default_auth_db_path
        from system.automation.endpoint import AgentEndpoint, AgentRequest
        from system.automation.thread_coordinator import CommitPayload, ThreadCoordinator
        from system.automation.turn_profile import (
            build_thread_core_profile,
            build_turn_profile,
        )

        auth_db_path = default_auth_db_path()
        self._auth_store = AuthStore(auth_db_path)
        try:
            from system.automation.auth.store import resolve_local_channel_ipc_token

            verification_token = (
                os.environ.get("FEISHU_VERIFICATION_TOKEN", "").strip()
                or str(
                    getattr(get_config().feishu, "verification_token", None) or ""
                ).strip()
            )
            if verification_token:
                self._auth_store.set_channel_token("feishu", verification_token)
            else:
                local_tok = resolve_local_channel_ipc_token(
                    "feishu",
                    auth_db_path=auth_db_path,
                    create_if_missing=not self._auth_store.has_channel_token("feishu"),
                )
                if local_tok:
                    self._auth_store.set_channel_token("feishu", local_tok)

            for local_channel in ("shuiyuan", "dsh"):
                env_key = f"MACCHIATO_{local_channel.upper()}_IPC_TOKEN"
                env_tok = os.environ.get(env_key, "").strip()
                if env_tok:
                    self._auth_store.set_channel_token(local_channel, env_tok)
                    continue
                local_tok = resolve_local_channel_ipc_token(
                    local_channel,
                    auth_db_path=auth_db_path,
                    create_if_missing=not self._auth_store.has_channel_token(
                        local_channel
                    ),
                )
                if local_tok:
                    self._auth_store.set_channel_token(local_channel, local_tok)
        except Exception:
            logger.debug("failed to initialize local channel tokens", exc_info=True)

        def store_for(owner_ref: str) -> ThreadStore:
            ref = (owner_ref or "").strip()
            if (
                not ref
                or ref in {".", ".."}
                or "/" in ref
                or "\\" in ref
                or ".." in ref
            ):
                raise ValueError("非法 owner_ref")
            with self._thread_stores_lock:
                cached = self._thread_stores.get(ref)
                if cached is not None:
                    return cached
                principal = self._auth_store.get_principal(ref)
                space = (
                    None
                    if principal is not None
                    else self._auth_store.get_space(ref)
                )
                if principal is None and space is None:
                    raise ValueError("未知 owner_ref")
                memory_dir = (
                    principal.memory_dir
                    if principal is not None
                    else space.memory_dir
                )
                Path(memory_dir).mkdir(parents=True, exist_ok=True)
                store = ThreadStore(str(Path(memory_dir) / "threads.db"), ref)
                try:
                    pool = getattr(
                        getattr(self._gateway, "_kernel_scheduler", None),
                        "core_pool",
                        None,
                    )
                    if pool is not None:
                        pool.subagent_manager.recover_orphaned_runs(store)
                except Exception:
                    logger.debug(
                        "ipc: recover_orphaned_runs skipped owner=%s",
                        ref,
                        exc_info=True,
                    )
                self._thread_stores[ref] = store
                return store

        async def runner(auth, thread_id, request, _record, _base_seq, _profile):
            metadata = dict(request.metadata)
            metadata["source"] = auth.channel_id
            metadata["user_id"] = auth.owner_ref
            metadata["memory_owner"] = auth.owner_ref
            metadata["content_refs"] = list(request.content_refs)
            owner_memory_dir = str(auth.memory_dir or "").strip()
            if not owner_memory_dir:
                principal = self._auth_store.get_principal(auth.owner_ref)
                space = (
                    None
                    if principal is not None
                    else self._auth_store.get_space(auth.owner_ref)
                )
                owner_memory_dir = (
                    principal.memory_dir
                    if principal is not None
                    else space.memory_dir
                    if space is not None
                    else ""
                )
            if owner_memory_dir:
                metadata["_memory_owner_dir"] = owner_memory_dir
            owner_os_user = str(auth.os_user or "").strip()
            if not owner_os_user:
                principal = self._auth_store.get_principal(auth.owner_ref)
                if principal is not None:
                    owner_os_user = self._auth_store.resolve_principal_os_user(principal)
                else:
                    space = self._auth_store.get_space(auth.owner_ref)
                    if space is not None:
                        owner_os_user = space.os_user
            if owner_os_user:
                metadata["_principal_os_user"] = owner_os_user
            legacy_key = None
            principal_for_profile = self._auth_store.get_principal(auth.owner_ref)
            if principal_for_profile is not None:
                legacy_key = principal_for_profile.legacy_key
            metadata["_core_profile"] = build_thread_core_profile(
                auth,
                legacy_key=legacy_key,
                thread_id=thread_id,
                thread_store=store_for(auth.owner_ref),
                auth_store=self._auth_store,
            )
            dsh_preset = str(metadata.pop("dsh_permission_preset", "") or "").strip().lower()
            if (
                dsh_preset
                and auth.channel_id != "shuiyuan"
                and not str(getattr(auth, "author_ref", "") or "").startswith("ext:")
            ):
                prof = metadata["_core_profile"]
                if dsh_preset in ("danger-full-access", "yolo"):
                    is_admin = str(getattr(auth, "role", "") or "") == "admin"
                    is_group = str(getattr(auth, "owner_ref", "") or "").startswith("s_")
                    if is_admin and not is_group:
                        prof.approval_bypass_enabled = True
                elif dsh_preset in ("workspace-write", "auto"):
                    prof.approval_bypass_enabled = False
                    prof.approvals_reviewer = "auto_review"
                elif dsh_preset in ("read-only", "ask"):
                    prof.approval_bypass_enabled = False
                    prof.approvals_reviewer = "user"
            hooks = metadata.pop("_endpoint_hooks", None)
            commit_sink: list[CommitPayload] = []
            metadata["_thread_commit_sink"] = commit_sink
            session_id = f"thread:{auth.owner_ref}:{thread_id}"
            if "_ipc_permission_forward" in metadata:
                metadata["_ipc_permission_session_id"] = session_id
            from system.automation.thread_session import register_thread_session_channel

            register_thread_session_channel(session_id, auth.channel_id)
            try:
                result = await self._gateway.inject_message(
                    InjectMessageCommand(
                        session_id=session_id,
                        input=AgentRunInput(text=request.text, metadata=metadata),
                    ),
                    hooks=hooks if isinstance(hooks, AgentHooks) else None,
                )
            except asyncio.CancelledError:
                partial = commit_sink[-1] if commit_sink else None
                if isinstance(partial, CommitPayload) and partial.status == "interrupted":
                    return partial
                raise
            except Exception as exc:
                partial = commit_sink[-1] if commit_sink else None
                if isinstance(partial, CommitPayload) and partial.status == "interrupted":
                    partial.original_error = exc
                    return partial
                raise
            payload = commit_sink[-1] if commit_sink else None
            if not isinstance(payload, CommitPayload):
                raise RuntimeError("AgentCore 未返回 Thread 提交载荷")
            from system.automation.core_gateway import (
                sanitize_json_list,
                sanitize_push_metadata,
            )

            payload.output_text = result.output_text
            payload.attachments = sanitize_json_list(
                getattr(result, "attachments", None)
            )
            payload.result_metadata = sanitize_push_metadata(
                getattr(result, "metadata", None)
            )
            return payload

        def _build_system_auth(owner_ref: str, channel_id: str, endpoint_id: str) -> AuthContext:
            principal = self._auth_store.get_principal(owner_ref)
            if principal is not None:
                return AuthContext(
                    principal_id=principal.principal_id,
                    owner_ref=principal.principal_id,
                    channel_id=channel_id or "cli",
                    endpoint_id=endpoint_id or "system",
                    binding_id="",
                    role=principal.role,
                    author_ref=principal.principal_id,
                    os_user=self._auth_store.resolve_principal_os_user(principal),
                    memory_dir=principal.memory_dir,
                    thread_scope_id=endpoint_id or "system",
                )
            space = self._auth_store.get_space(owner_ref)
            if space is not None:
                return AuthContext(
                    principal_id=space.space_id,
                    owner_ref=space.space_id,
                    channel_id=channel_id or space.channel_id or "feishu",
                    endpoint_id=endpoint_id or space.external_id,
                    binding_id="",
                    role="user",
                    author_ref=space.space_id,
                    os_user=space.os_user,
                    memory_dir=space.memory_dir,
                    thread_scope_id=space.external_id,
                )
            raise ValueError(f"未知 owner_ref: {owner_ref}")

        def wake_runner_factory(store: ThreadStore, thread_id: str):
            owner_ref = store.owner_ref
            session_id = f"thread:{owner_ref}:{thread_id}"

            async def _wake_runner(record: Any, base_seq: int) -> CommitPayload:
                from agent_core.tools.bash_job_notify import (
                    build_feishu_inject_metadata,
                )
                from system.automation.thread_session import (
                    INBOX_WAKE_CUE,
                    channel_of_thread_session,
                    feishu_chat_hint_for_thread_session,
                )

                channel = channel_of_thread_session(session_id) or "cli"
                auth = _build_system_auth(owner_ref, channel, "thread_inbox")
                profile = build_turn_profile(auth)
                wake_text = str(
                    getattr(getattr(record, "input", None), "text", None)
                    or INBOX_WAKE_CUE
                )
                metadata: Dict[str, Any] = {
                    "source": auth.channel_id,
                    "user_id": auth.owner_ref,
                    "memory_owner": auth.owner_ref,
                    "inbox_wake": True,
                    "_thread_store": store,
                    "_thread_id": thread_id,
                    "_thread_owner_ref": auth.owner_ref,
                    "_thread_turn_id": record.turn_id,
                    "_thread_base_seq": base_seq,
                    "_thread_profile": profile,
                    "_thread_author_ref": auth.author_ref,
                    "_thread_channel_id": auth.channel_id,
                    "_thread_endpoint_id": auth.endpoint_id,
                }
                if auth.memory_dir:
                    metadata["_memory_owner_dir"] = auth.memory_dir
                if auth.os_user:
                    metadata["_principal_os_user"] = auth.os_user
                legacy_key = None
                p_obj = self._auth_store.get_principal(auth.owner_ref)
                if p_obj is not None:
                    legacy_key = p_obj.legacy_key
                metadata["_core_profile"] = build_thread_core_profile(
                    auth,
                    legacy_key=legacy_key,
                    thread_id=thread_id,
                    thread_store=store,
                    auth_store=self._auth_store,
                )
                hooks = None
                core_pool = getattr(
                    getattr(self._gateway, "_kernel_scheduler", None),
                    "core_pool",
                    None,
                )
                feishu_md = build_feishu_inject_metadata(
                    session_id,
                    core_pool,
                    chat_id_hint=feishu_chat_hint_for_thread_session(session_id),
                    markdown_header_title="后台事件",
                )
                if feishu_md:
                    raw_hooks = feishu_md.pop("_hooks", None)
                    if isinstance(raw_hooks, AgentHooks):
                        hooks = raw_hooks
                    metadata.update(feishu_md)
                commit_sink: list[CommitPayload] = []
                metadata["_thread_commit_sink"] = commit_sink
                try:
                    result = await self._gateway.inject_message(
                        InjectMessageCommand(
                            session_id=session_id,
                            input=AgentRunInput(text=wake_text, metadata=metadata),
                        ),
                        hooks=hooks,
                    )
                except asyncio.CancelledError:
                    partial = commit_sink[-1] if commit_sink else None
                    if (
                        isinstance(partial, CommitPayload)
                        and partial.status == "interrupted"
                    ):
                        return partial
                    raise
                except Exception as exc:
                    partial = commit_sink[-1] if commit_sink else None
                    if (
                        isinstance(partial, CommitPayload)
                        and partial.status == "interrupted"
                    ):
                        partial.original_error = exc
                        return partial
                    raise
                payload = commit_sink[-1] if commit_sink else None
                if not isinstance(payload, CommitPayload):
                    raise RuntimeError("AgentCore 未返回 Thread 唤醒提交载荷")
                payload.output_text = result.output_text
                # 推送唤醒回复到前端（已清理内部 metadata，绝不污染 JSON 队列）。
                if hasattr(self._gateway, "enqueue_push_result"):
                    self._gateway.enqueue_push_result(
                        session_id,
                        f"wake-{thread_id}-{record.turn_id}",
                        result,
                    )
                # 注意：cron 子线程的延迟归档统一在 ThreadCoordinator._worker commit_turn()
                # 之后执行，避免在仍有第二个并发后台任务进入 inbox 时过早归档。
                return payload

            return _wake_runner

        def _make_pending_runner(owner_ref: str, store: ThreadStore):
            async def _pending_runner(record: Any, base_seq: int) -> CommitPayload:
                channel = str(getattr(record, "channel_id", "") or "cli")
                endpoint_id = str(getattr(record, "endpoint_id", "") or "recovery")
                auth = _build_system_auth(owner_ref, channel, endpoint_id)
                # Preserve original author_ref (e.g. ext:* unbound group guest) so
                # block_side_effects is never dropped on crash replay!
                orig_author = str(getattr(record, "author_ref", "") or "").strip()
                if orig_author and orig_author != auth.author_ref:
                    from dataclasses import replace as _replace_dc

                    auth = _replace_dc(auth, author_ref=orig_author)
                profile = build_turn_profile(auth)
                raw_input = getattr(record, "input", None)
                text = str(getattr(raw_input, "text", "") or "")
                content_refs = list(getattr(raw_input, "content_refs", None) or [])
                base_meta = dict(getattr(raw_input, "metadata", None) or {})
                req = AgentRequest(
                    text=text,
                    thread_id=record.thread_id,
                    content_refs=content_refs,
                    metadata={
                        **base_meta,
                        "_thread_store": store,
                        "_thread_id": record.thread_id,
                        "_thread_owner_ref": auth.owner_ref,
                        "_thread_turn_id": record.turn_id,
                        "_thread_base_seq": base_seq,
                        "_thread_profile": profile,
                        "_thread_author_ref": auth.author_ref,
                        "_thread_channel_id": auth.channel_id,
                        "_thread_endpoint_id": auth.endpoint_id,
                    },
                )
                payload = await runner(
                    auth, record.thread_id, req, record, base_seq, profile
                )
                # Push replayed reply back to frontend so crash-replayed turns are not lost.
                if (
                    hasattr(self._gateway, "enqueue_push_result")
                    and (payload.output_text.strip() or payload.attachments)
                ):
                    sid = f"thread:{auth.owner_ref}:{record.thread_id}"
                    self._gateway.enqueue_push_result(
                        sid,
                        f"replay-{record.thread_id}-{record.turn_id}",
                        AgentRunResult(
                            output_text=payload.output_text,
                            metadata=dict(payload.result_metadata or {}),
                            attachments=list(payload.attachments or []),
                        ),
                    )
                return payload

            return _pending_runner

        # 交互回合超时与 subagent_max_seconds 解耦，避免正常长对话在 600s 被误杀。
        submit_timeout: float | None = 3600.0
        try:
            raw_to = getattr(get_config().agent, "turn_timeout_seconds", None)
            if raw_to is not None:
                val = float(raw_to)
                submit_timeout = None if val <= 0 else val
        except Exception:
            submit_timeout = 3600.0
        coordinator = ThreadCoordinator(
            submit_timeout_seconds=submit_timeout,
            wake_runner_factory=wake_runner_factory,
        )
        coordinator.set_wake_runner_factory(wake_runner_factory)
        self._thread_coordinator = coordinator
        from system.automation.thread_session import set_thread_runtime

        set_thread_runtime(coordinator=coordinator, store_for=store_for)
        self._schedule_pending_replay(
            coordinator, _make_pending_runner, wake_runner_factory, store_for
        )
        self._agent_endpoint = AgentEndpoint(
            self._auth_store, coordinator, store_for, runner
        )
        return self._agent_endpoint

    def _schedule_pending_replay(
        self,
        coordinator: Any,
        pending_runner_factory: Any,
        wake_runner_factory: Any,
        store_for: Any,
    ) -> None:
        if getattr(self, "_pending_replay_started", False):
            return
        self._pending_replay_started = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _replay_thread_group(
            owner: str, turns: list[Any]
        ) -> None:
            for turn in turns:
                try:
                    store = store_for(owner)
                    raw_in = getattr(turn, "input", None)
                    in_meta = getattr(raw_in, "metadata", None)
                    is_wake = bool(
                        getattr(turn, "kind", "") == "system"
                        and isinstance(in_meta, dict)
                        and in_meta.get("inbox_wake")
                    )
                    if is_wake and wake_runner_factory is not None:
                        turn_runner = wake_runner_factory(store, turn.thread_id)
                    else:
                        turn_runner = pending_runner_factory(owner, store)
                    await coordinator.resume_pending(
                        store, turn, turn_runner, is_wake=is_wake
                    )
                except Exception:
                    logger.exception(
                        "replay pending turn failed owner=%s thread=%s turn=%s",
                        owner,
                        getattr(turn, "thread_id", ""),
                        getattr(turn, "turn_id", ""),
                    )

        async def _replay() -> None:
            from system.automation.thread_recovery import pending_thread_turns

            by_thread: dict[tuple[str, str], list[Any]] = {}
            for owner, _db_path, turn in pending_thread_turns():
                key = (owner, str(getattr(turn, "thread_id", "")))
                by_thread.setdefault(key, []).append(turn)
            if not by_thread:
                return
            await asyncio.gather(
                *(
                    _replay_thread_group(owner, turns)
                    for (owner, _tid), turns in by_thread.items()
                ),
                return_exceptions=True,
            )

        self._pending_replay_task = loop.create_task(
            _replay(), name="thread-pending-replay"
        )

    async def _dispatch_thread(
        self, method: str, client_id: str, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        from system.automation.auth.models import (
            AuthError,
            AuthRequired,
            ChannelHello,
            ExternalIdentity,
        )
        from system.automation.endpoint import AgentRequest

        endpoint = self._endpoint()
        if method == "hello":
            session = endpoint.hello(
                ChannelHello(
                    channel_id=str(params.get("channel_id") or "cli"),
                    channel_token=params.get("channel_token"),
                    peer_uid=_IPC_PEER_UID.get(),
                    host_id=str(params.get("host_id") or "local"),
                    endpoint_id=str(params.get("endpoint_id") or client_id),
                )
            )
            self._channel_sessions.pop(client_id, None)
            self._channel_sessions[client_id] = session
            self._trim_client_state()
            return {"channel_id": session.channel_id, "peer_uid": session.peer_uid}

        session = self._channel_sessions.get(client_id)
        if session is None:
            raise AuthRequired("未登录")
        if method == "thread_bind_redeem":
            if session.channel_id not in {"feishu", "dsh"}:
                raise AuthError("当前渠道不支持绑定码兑换")
            external_id = str(params.get("external_id") or "").strip()
            if not external_id:
                raise AuthRequired(f"缺少 {session.channel_id} external_id")
            binding = self._auth_store.redeem_binding_code(
                str(params.get("code") or ""),
                channel_id=session.channel_id,
                external_id=external_id,
            )
            return {
                "binding_id": binding.binding_id,
                "principal_id": binding.principal_id,
                "channel_id": binding.channel_id,
                "external_id": binding.external_id,
            }
        if method == "thread_login":
            identity = None
            if session.channel_id != "cli":
                raw_meta = params.get("metadata")
                ext_meta = (
                    {str(k): str(v) for k, v in raw_meta.items() if v is not None}
                    if isinstance(raw_meta, dict)
                    else {}
                )
                identity = ExternalIdentity(
                    channel_id=session.channel_id,
                    external_id=str(params.get("external_id") or ""),
                    chat_id=params.get("chat_id"),
                    chat_type=str(params.get("chat_type") or "p2p"),
                    endpoint_id=str(params.get("endpoint_id") or session.endpoint_id or ""),
                    metadata=ext_meta,
                )
            auth = endpoint.authenticate(session, identity)
            self._auth_contexts.pop(client_id, None)
            self._auth_contexts[client_id] = auth
            endpoint.note_online(auth)
            active_tid = endpoint.active_thread(auth) or endpoint.existing_chat_thread(
                auth
            )
            self._client_active_session.pop(client_id, None)
            if active_tid:
                self._client_active_session[client_id] = (
                    f"thread:{auth.owner_ref}:{active_tid}"
                )
            else:
                self._client_active_session[client_id] = f"thread:{auth.owner_ref}:"
            self._trim_client_state()
            out = auth.as_dict()
            out["active_thread_id"] = active_tid or ""
            return out

        auth = self._auth_contexts.get(client_id)
        if auth is None:
            raise AuthRequired("未登录")
        if method in {
            "thread_switch",
            "thread_new",
            "thread_fork",
            "thread_archive",
            "thread_delete",
            "thread_rename",
            "thread_auto_title",
            "thread_cancel",
            "thread_main",
            "thread_promote_main",
            "subagent_followup",
            "subagent_cancel",
        }:
            if str(getattr(auth, "author_ref", "") or "").startswith("ext:"):
                raise AuthError("未绑定的外部身份不能修改群 Thread 状态")
        if method == "thread_whoami":
            return endpoint.whoami(auth)
        if method == "thread_rename":
            return endpoint.rename_thread(
                auth,
                str(params.get("thread_id") or ""),
                str(params.get("title") or ""),
            )
        if method == "thread_auto_title":
            raw_tid = params.get("thread_id")
            tid = str(raw_tid).strip() if raw_tid is not None else None
            return await endpoint.auto_title_thread(
                auth,
                tid or None,
                force=bool(params.get("force", False)),
            )
        if method == "thread_cancel":
            tid = str(params.get("thread_id") or "").strip() or None
            cancelled = await endpoint.cancel_thread(auth, tid)
            eff_tid = tid or endpoint.active_thread(auth) or ""
            if not cancelled and self._terminal is not None and eff_tid:
                try:
                    cancelled = (
                        await self._terminal.cancel(
                            f"thread:{auth.owner_ref}:{eff_tid}"
                        )
                        or cancelled
                    )
                except Exception:
                    pass
            head_seq = 0
            if eff_tid:
                try:
                    head_seq = endpoint.thread_head_seq(auth, eff_tid)
                except Exception:
                    head_seq = 0
            return {
                "cancelled": cancelled,
                "thread_id": eff_tid,
                "head_seq": head_seq,
                "status": "interrupted" if cancelled else "idle",
            }
        if method == "thread_list":
            raw_limit = params.get("limit")
            limit = 20
            if raw_limit is not None:
                try:
                    limit = max(1, min(500, int(raw_limit)))
                except (TypeError, ValueError):
                    limit = 20
            return {"threads": endpoint.list_threads(auth, limit=limit)}
        if method == "thread_history":
            raw_limit = params.get("limit")
            limit = 100
            if raw_limit is not None:
                try:
                    limit = max(1, min(1000, int(raw_limit)))
                except (TypeError, ValueError):
                    limit = 100
            raw_tid = params.get("thread_id")
            tid = str(raw_tid).strip() if raw_tid is not None else None
            if tid and tid.startswith("thread:"):
                parts = tid.split(":", 2)
                if len(parts) == 3:
                    tid = parts[2]
            raw_after = params.get("after_seq")
            after_seq = 0
            if raw_after is not None:
                try:
                    after_seq = max(0, int(raw_after))
                except (TypeError, ValueError):
                    after_seq = 0
            return {
                "messages": endpoint.list_messages(
                    auth, thread_id=tid or None, limit=limit, after_seq=after_seq
                )
            }
        if method in {"subagent_list", "subagent_detail", "subagent_followup", "subagent_cancel"}:
            from system.automation.thread_session import resolve_thread_store

            pool = getattr(
                getattr(self._gateway, "_kernel_scheduler", None),
                "core_pool",
                None,
            )
            if pool is None:
                raise RuntimeError("CorePool 尚未初始化")
            mgr = pool.subagent_manager
            store = resolve_thread_store(auth.owner_ref)
            if store is None:
                raise RuntimeError(f"无法解析 ThreadStore: {auth.owner_ref}")

            def _clean_tid(raw: Any) -> str:
                val = str(raw or "").strip()
                if val.startswith("thread:"):
                    parts = val.split(":", 2)
                    if len(parts) == 3:
                        val = parts[2].strip()
                return val

            if method == "subagent_list":
                parent_tid = _clean_tid(params.get("parent_thread_id") or params.get("thread_id"))
                if not parent_tid:
                    parent_tid = str(endpoint.active_thread(auth) or "").strip()
                raw_limit = params.get("limit")
                try:
                    limit = max(1, min(100, int(raw_limit))) if raw_limit is not None else 50
                except (TypeError, ValueError):
                    limit = 50
                rows = (
                    mgr.list_children(
                        auth.owner_ref, parent_tid, limit=limit, thread_store=store
                    )
                    if parent_tid
                    else []
                )
                parent_busy = False
                if parent_tid:
                    try:
                        from system.automation.thread_session import get_thread_coordinator

                        coord = get_thread_coordinator()
                        if coord is not None:
                            parent_busy = bool(
                                coord.is_running(parent_tid)
                                or coord.queued_count(parent_tid) > 0
                            )
                    except Exception:
                        parent_busy = False
                return {
                    "parent_thread_id": parent_tid,
                    "parent_busy": parent_busy,
                    "subagents": rows,
                }

            child_tid = _clean_tid(params.get("thread_id") or params.get("subagent_id"))
            if not child_tid:
                raise ValueError("缺少子任务 thread_id")
            parent_tid = _clean_tid(params.get("parent_thread_id"))

            if method == "subagent_detail":
                return mgr.get_detail(
                    auth.owner_ref,
                    child_tid,
                    caller_parent_thread_id=parent_tid or None,
                    thread_store=store,
                )

            if method == "subagent_cancel":
                meta = store.get_thread(child_tid)
                eff_parent = parent_tid or (meta.parent_thread_id if meta else "") or ""
                return await mgr.cancel(
                    auth.owner_ref,
                    eff_parent,
                    child_tid,
                    thread_store=store,
                )

            # method == "subagent_followup" (human V2 direct follow-up from UI)
            content = str(params.get("content") or "").strip()
            if not content:
                raise ValueError("追问内容不能为空")
            meta = store.get_thread(child_tid)
            if meta is None:
                raise KeyError(f"未找到子任务 Thread: {child_tid}")
            eff_parent = (
                parent_tid
                or (meta.parent_thread_id or "").strip()
                or str(endpoint.active_thread(auth) or "").strip()
            )
            if not eff_parent:
                raise ValueError("无法解析所属父 Thread")
            parent_sid = f"thread:{auth.owner_ref}:{eff_parent}"
            owner_os_user = None
            owner_mem_dir = None
            try:
                if auth.owner_ref.startswith("p_"):
                    principal = self._auth_store.get_principal(auth.owner_ref)
                    if principal is not None:
                        owner_os_user = principal.os_user
                        owner_mem_dir = principal.memory_dir
                elif auth.owner_ref.startswith("s_"):
                    space = self._auth_store.get_space(auth.owner_ref)
                    if space is not None:
                        owner_os_user = space.os_user
                        owner_mem_dir = space.memory_dir
            except Exception:
                pass
            return await mgr.send_followup(
                parent_sid,
                child_tid,
                content,
                require_reply=False,
                caller_role=str(getattr(auth, "role", "") or "user"),
                caller_os_user=owner_os_user,
                caller_memory_dir=owner_mem_dir,
                caller_channel_id=str(getattr(auth, "channel_id", "") or "dsh"),
                human_initiated=True,
                thread_store=store,
            )
        if method == "thread_switch":
            thread_id = endpoint.switch_thread(auth, str(params.get("thread_id") or ""))
            return {"thread_id": thread_id}
        if method == "thread_new":
            title = params.get("title")
            return {"thread_id": endpoint.new_thread(auth, None if title is None else str(title))}
        if method == "thread_fork":
            src_tid = str(
                params.get("source_thread_id") or params.get("thread_id") or ""
            ).strip()
            title = params.get("title")
            forked = endpoint.fork_thread(
                auth,
                src_tid,
                title=None if title is None else str(title),
            )
            self._client_active_session[client_id] = (
                f"thread:{auth.owner_ref}:{forked['thread_id']}"
            )
            return forked
        if method == "thread_follow":
            return {"thread_id": endpoint.follow_default(auth)}
        if method == "thread_main":
            tid = endpoint.switch_to_main(auth)
            self._client_active_session[client_id] = f"thread:{auth.owner_ref}:{tid}"
            return {"thread_id": tid}
        if method == "thread_promote_main":
            tid = str(params.get("thread_id") or "").strip()
            raw_title = params.get("title")
            title = "主对话" if raw_title is None else str(raw_title)
            raw_channels = params.get("reset_channels")
            if isinstance(raw_channels, list):
                reset_channels = tuple(str(c).strip() for c in raw_channels if str(c).strip())
            else:
                reset_channels = ("cli", "feishu")
            return endpoint.promote_main_thread(
                auth,
                tid,
                title=title,
                reset_channels=reset_channels,
            )
        if method in {"thread_delete", "thread_archive"}:
            thread_id = str(params.get("thread_id") or "").strip()
            if not thread_id:
                raise ValueError("thread_id 不能为空")
            archived = (
                endpoint.archive_thread(auth, thread_id)
                if method == "thread_archive"
                else endpoint.delete_thread(auth, thread_id)
            )
            if archived:
                try:
                    await self._gateway.expire_session(
                        reason="archived",
                        session_id=f"thread:{auth.owner_ref}:{thread_id}",
                    )
                except Exception:
                    logger.debug("thread_archive core evict skipped", exc_info=True)
                try:
                    from system.automation.topic_digest_worker import (
                        get_topic_digest_worker,
                    )

                    digest_worker = get_topic_digest_worker()
                    if digest_worker is not None:
                        store = endpoint._store_for(auth.owner_ref)
                        digest_worker.notify_thread_archived(store, thread_id)
                except Exception:
                    logger.debug("thread_archive digest trigger skipped", exc_info=True)
            return {"deleted": archived, "archived": archived}
        if method == "thread_bind_feishu":
            if (
                auth.channel_id != "cli"
                or auth.owner_ref != auth.principal_id
                or not auth.binding_id
            ):
                raise AuthError("只能在已绑定的 CLI 会话中签发飞书绑定码")
            code = self._auth_store.issue_binding_code(auth.principal_id, "feishu")
            return {"code": code, "channel_id": "feishu"}
        if method == "thread_bind_issue":
            target_channel = (
                str(params.get("channel_id") or "dsh").strip().lower() or "dsh"
            )
            if target_channel not in {"feishu", "dsh"}:
                raise ValueError(f"不支持签发该渠道绑定码: {target_channel}")
            if (
                auth.owner_ref != auth.principal_id
                or not auth.binding_id
                or str(getattr(auth, "author_ref", "") or "").startswith("ext:")
            ):
                raise AuthError("只能在已绑定的个人 Principal 会话中签发绑定码")
            if target_channel == "feishu" and auth.channel_id not in {"cli", "dsh"}:
                raise AuthError("飞书绑定码请从已绑定的 CLI 或 DSH 个人会话签发")
            code = self._auth_store.issue_binding_code(
                auth.principal_id, target_channel
            )
            return {
                "code": code,
                "channel_id": target_channel,
                "principal_id": auth.principal_id,
            }
        if method == "thread_input":
            handle = await endpoint.handle_input(
                auth, AgentRequest(text=str(params.get("text") or ""), thread_id=params.get("thread_id"))
            )
            return {
                "thread_id": handle.thread_id,
                "head_seq": handle.head_seq,
                "output_text": handle.output_text,
            }
        raise ValueError(f"未知 thread 方法: {method}")

    def _kernel_session_id(self, client_id: str, session_id: str) -> str:
        """把登录后的裸 thread id 补成内核 inflight 使用的 thread:{owner}:{id}。"""
        sid = (session_id or "").strip()
        if not sid or ":" in sid:
            return sid
        auth = self._auth_contexts.get(client_id)
        owner = str(getattr(auth, "owner_ref", "") or "").strip()
        if owner:
            return f"thread:{owner}:{sid}"
        active = str(self._client_active_session.get(client_id) or "")
        if active.startswith("thread:") and active.rsplit(":", 1)[-1] == sid:
            return active
        return sid

    def _chat_kernel_session(self, client_id: str, active_session: str) -> str:
        """审批开关落在这个登录身份正在聊的 Thread 上。

        ``active_thread`` 只看本连接的 override。斜杠命令每次新建连接，
        override 是空的，于是 ``/auto`` 会改到连接默认的旧 ``feishu:user:`` 会话，
        正在进行的 Thread 仍在等人工批准。
        """
        auth = self._auth_contexts.get(client_id)
        if auth is None:
            return active_session
        return self._endpoint().kernel_session_for_chat(auth)

    async def _dispatch(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        client_id = self._client_key(str(params.get("client_id") or "default"))
        if client_id not in self._client_active_session:
            self._client_active_session[client_id] = f"{self._source}:{self._owner_id}"
        active_session = self._client_active_session[client_id]

        if method == "ping":
            return {"status": "ok"}

        if method in {
            "hello",
            "thread_login",
            "thread_whoami",
            "thread_list",
            "thread_history",
            "thread_switch",
            "thread_new",
            "thread_fork",
            "thread_archive",
            "thread_rename",
            "thread_auto_title",
            "thread_cancel",
            "thread_follow",
            "thread_main",
            "thread_promote_main",
            "thread_delete",
            "thread_bind_feishu",
            "thread_bind_issue",
            "thread_bind_redeem",
            "thread_input",
            "subagent_list",
            "subagent_detail",
            "subagent_followup",
            "subagent_cancel",
        }:
            return await self._dispatch_thread(method, client_id, params)

        # 渠道级认证即可调用的回调/推送 RPC（须先 hello 通过渠道鉴权，或已完成 thread_login）。
        _CHANNEL_OR_AUTH_METHODS = {
            "resolve_permission",
            "resolve_remote_login_feishu",
            "resolve_ask_user",
            "submit_ask_user_fragment",
            "poll_stream_recoveries",
            "pending_push_sessions",
            "poll_frontend_push",
            "ack_push",
            "release_push",
            "poll_push",
        }
        auth = self._auth_contexts.get(client_id)
        channel_session = self._channel_sessions.get(client_id)
        if method in _CHANNEL_OR_AUTH_METHODS:
            if auth is None and channel_session is None:
                from system.automation.auth.models import AuthRequired

                raise AuthRequired("未登录")
        else:
            if auth is None:
                from system.automation.auth.models import AuthRequired

                raise AuthRequired("未登录")

        if auth is not None:
            if str(getattr(auth, "author_ref", "") or "").startswith("ext:") and method in {
                "clear_context",
                "compress_context",
                "goal_create",
                "model_switch",
                "model_add",
                "model_reload",
                "remote_workspace_use",
                "remote_workspace_release",
                "mcp_attach",
                "mcp_detach",
                "mcp_reload",
                "session_set_dangerous_mode",
                "session_set_review_mode",
                "session_switch",
                "session_delete",
                "session_expire",
            }:
                from system.automation.auth.models import AuthError

                raise AuthError("未绑定的外部身份无权执行该变更操作")
            if method in {"remote_workspace_use", "remote_workspace_release"} and (
                str(getattr(auth, "role", "") or "") != "admin"
                or auth.owner_ref != auth.principal_id
            ):
                from system.automation.auth.models import AuthError

                raise AuthError("仅管理员个人会话允许切换或释放远程工作区")
            if method in {
                "model_add",
                "model_reload",
                "mcp_attach",
                "mcp_detach",
                "mcp_reload",
                "terminal_queue",
                "terminal_automation_jobs",
                "terminal_agent_tasks",
                "terminal_usage_stats",
                "terminal_spawn",
                "terminal_create_user",
                "terminal_list_users",
            } and str(getattr(auth, "role", "") or "") != "admin":
                from system.automation.auth.models import AuthError

                raise AuthError(f"仅管理员可执行 {method}")
            endpoint = self._endpoint()
            active_tid = endpoint.active_thread(auth) or endpoint.existing_chat_thread(
                auth
            )
            if active_tid:
                active_session = f"thread:{auth.owner_ref}:{active_tid}"
                self._client_active_session[client_id] = active_session
            elif method in {
                "clear_context",
                "compress_context",
                "goal_create",
                "model_switch",
                "remote_workspace_use",
                "remote_workspace_release",
                "mcp_attach",
                "mcp_detach",
                "mcp_reload",
                "load_skill",
                "session_set_dangerous_mode",
                "session_set_review_mode",
            }:
                active_session = endpoint.kernel_session_for_chat(auth)
                self._client_active_session[client_id] = active_session
            else:
                # 严禁回落到 daemon 默认的 cli:root 会话。
                active_session = f"thread:{auth.owner_ref}:"
                self._client_active_session[client_id] = active_session
        if auth is not None and method.startswith("session_"):
            endpoint = self._endpoint()
            if method == "session_get":
                active_tid = endpoint.active_thread(
                    auth
                ) or endpoint.existing_chat_thread(auth)
                return {
                    "owner_id": auth.owner_ref,
                    "source": auth.channel_id,
                    "active_session_id": active_tid or "",
                }
            if method == "session_list":
                threads = endpoint.list_threads(auth, limit=200)
                return {
                    "sessions": [str(item.get("thread_id")) for item in threads],
                    "active_session_id": endpoint.active_thread(auth),
                }
            if method == "session_switch":
                thread_id = str(params.get("session_id") or "").strip()
                if not thread_id:
                    raise ValueError("session_id 不能为空")
                endpoint.switch_thread(auth, thread_id)
                return {"created": False, "active_session_id": thread_id}
            if method == "session_delete":
                thread_id = str(params.get("session_id") or "").strip()
                if not thread_id:
                    raise ValueError("session_id 不能为空")
                return {
                    "deleted": endpoint.delete_thread(auth, thread_id),
                    "active_session_id": endpoint.active_thread(auth),
                }
            if method == "session_expire":
                # Thread 模式：支持归档当前活跃或指定 Thread，并驱逐 CorePool 内存态。
                thread_id = str(params.get("session_id") or "").strip()
                current_active = endpoint.active_thread(auth) or ""
                if not thread_id:
                    thread_id = current_active
                if not thread_id:
                    return {"expired": False, "active_session_id": ""}
                if thread_id == current_active:
                    # 先切出新对话或清除 override，再归档原 Thread。
                    endpoint._clear_override(auth)
                deleted = endpoint.delete_thread(auth, thread_id)
                if deleted:
                    try:
                        await self._gateway.expire_session(
                            reason=str(params.get("reason") or "manual"),
                            session_id=f"thread:{auth.owner_ref}:{thread_id}",
                        )
                    except Exception:
                        logger.debug("thread session_expire core evict skipped", exc_info=True)
                return {
                    "expired": bool(deleted),
                    "active_session_id": endpoint.active_thread(auth),
                }

        if method == "clear_context":
            await self._gateway.clear_context_for_session(active_session)
            return {"ok": True}

        if method == "compress_context":
            keep_raw = params.get("keep_recent_turns")
            try:
                keep = int(keep_raw) if keep_raw is not None else None
            except (TypeError, ValueError):
                keep = None
            result = await self._gateway.compress_context_for_session(
                active_session, keep_recent_turns=keep
            )
            return {"ok": True, "result": result}

        if method == "goal_create":
            instruction = str(params.get("instruction") or "").strip()
            if not instruction:
                raise ValueError("instruction 不能为空")
            autostart = bool(params.get("autostart", True))
            feishu_chat_id = str(params.get("feishu_chat_id") or "").strip() or None
            result = await self._gateway.create_goal_for_session(
                active_session,
                instruction,
                autostart=autostart,
                feishu_chat_id=feishu_chat_id,
            )
            return result

        if method == "goal_list":
            include_completed = bool(params.get("include_completed", False))
            result = await self._gateway.list_goals_for_session(
                active_session,
                include_completed=include_completed,
            )
            return result

        if method == "list_scheduled_wakes":
            from agent_core.tools.agent_wake import list_wakes

            items = [
                wake
                for wake in list_wakes(session_id=active_session)
                if not wake.get("fired")
            ]
            return {
                "wakes": items,
                "count": len(items),
                "session_id": active_session,
            }

        if method == "list_scheduled_jobs":
            enabled_only = bool(params.get("enabled_only", False))
            limit_raw = params.get("limit", 100)
            try:
                limit = max(1, int(limit_raw))
            except (TypeError, ValueError):
                limit = 100
            jobs = _scheduled_job_briefs(enabled_only=enabled_only, limit=limit)
            return {"jobs": jobs, "total_returned": len(jobs)}

        if method == "list_user_tasks":
            query_type = str(params.get("query_type") or "todo").strip().lower()
            if query_type not in {"todo", "completed", "overdue", "all"}:
                query_type = "todo"
            from system.tools.storage_tools import GetTasksTool

            result = await GetTasksTool().execute(query_type=query_type)
            tasks = result.data if isinstance(result.data, list) else []
            briefs: List[Dict[str, Any]] = []
            for task in tasks:
                row = (
                    task.model_dump(mode="json")
                    if hasattr(task, "model_dump")
                    else task
                )
                if not isinstance(row, dict):
                    continue
                briefs.append(
                    {
                        "id": row.get("id"),
                        "title": row.get("title"),
                        "status": str(row.get("status") or ""),
                        "priority": str(row.get("priority") or ""),
                        "due_date": row.get("due_date") or "",
                        "overdue": bool(getattr(task, "is_overdue", False)),
                    }
                )
            return {
                "ok": bool(result.success),
                "tasks": briefs,
                "query_type": query_type,
                "message": result.message,
            }

        if method == "get_token_usage":
            usage = self._gateway.get_token_usage(session_id=active_session)
            return {"usage": usage}

        if method == "model_list":
            models = self._gateway.list_models(session_id=active_session)
            return {"models": models}

        if method == "model_switch":
            name = str(params.get("name") or "").strip()
            if not name:
                raise ValueError("name 不能为空")
            info = self._gateway.switch_model(name, session_id=active_session)
            return {"ok": True, "info": info}

        if method == "model_add":
            args = str(params.get("args") or "").strip()
            result = self._gateway.model_add(args, session_id=active_session)
            return {"ok": True, "result": result}

        if method == "model_reload":
            result = self._gateway.reload_models()
            return {"ok": True, "result": result}

        if method == "remote_workspace_use":
            login = str(params.get("login") or "").strip()
            if not login:
                raise ValueError("login 不能为空")
            requested_path = str(
                params.get("path") or params.get("requested_path") or "~"
            ).strip()
            profile = str(params.get("profile") or "dev").strip() or "dev"
            ttl_raw = params.get("ttl_seconds")
            ttl_seconds: Optional[int]
            try:
                ttl_seconds = int(ttl_raw) if ttl_raw is not None else None
            except (TypeError, ValueError):
                ttl_seconds = None
            state = await self._gateway.remote_workspace_use(
                session_id=active_session,
                login=login,
                requested_path=requested_path,
                profile=profile,
                ttl_seconds=ttl_seconds,
            )
            return {"ok": True, "state": state}

        if method == "remote_workspace_status":
            req_sid = str(params.get("session_id") or "").strip()
            target_sid = (
                self._kernel_session_id(client_id, req_sid)
                if req_sid
                else active_session
            )
            if req_sid:
                self._require_session_access(client_id, target_sid)
            return self._gateway.remote_workspace_status(target_sid)

        if method == "remote_workspace_release":
            return await self._gateway.remote_workspace_release(active_session)

        if method == "tool_exec":
            if auth is None or str(getattr(auth, "author_ref", "") or "").startswith(
                "ext:"
            ):
                from system.automation.auth.models import AuthError

                raise AuthError("未绑定的外部身份无权调用 tool_exec")
            if auth.owner_ref != auth.principal_id:
                from system.automation.auth.models import AuthError

                raise AuthError("仅个人 Principal 会话允许调用 tool_exec")
            req_sid = str(params.get("session_id") or "").strip()
            target_sid = (
                self._kernel_session_id(client_id, req_sid)
                if req_sid
                else active_session
            )
            if not target_sid or target_sid.endswith(":"):
                target_sid = self._endpoint().kernel_session_for_chat(auth)
            self._require_session_access(client_id, target_sid)
            tool_name = str(params.get("tool") or "").strip()
            raw_args = params.get("args")
            tool_args = dict(raw_args) if isinstance(raw_args, dict) else {}
            return await self._gateway.execute_tool_for_session(
                target_sid, tool_name, tool_args
            )

        if method == "mcp_list":
            return await self._gateway.mcp_list(active_session)

        if method == "mcp_attach":
            server_name = str(params.get("server_name") or "").strip()
            if not server_name:
                raise ValueError("server_name 不能为空")
            return await self._gateway.mcp_attach(
                server_name=server_name, session_id=active_session
            )

        if method == "mcp_detach":
            server_name = str(params.get("server_name") or "").strip()
            if not server_name:
                raise ValueError("server_name 不能为空")
            return await self._gateway.mcp_detach(
                server_name=server_name, session_id=active_session
            )

        if method == "mcp_reload":
            server_name = str(params.get("server_name") or "").strip()
            if not server_name:
                raise ValueError("server_name 不能为空")
            return await self._gateway.mcp_reload(
                server_name=server_name, session_id=active_session
            )

        if method == "load_skill":
            skill_name = str(params.get("skill_name") or "").strip()
            if not skill_name:
                raise ValueError("skill_name 不能为空")
            return await self._gateway.load_skill_for_session(
                skill_name, session_id=active_session
            )

        if method == "list_skills":
            return await self._gateway.list_skills_for_session(
                session_id=active_session
            )

        if method == "session_set_dangerous_mode":
            enabled = bool(params.get("enabled", False))
            if auth is not None:
                from system.automation.auth.models import AuthError

                if str(getattr(auth, "role", "") or "") != "admin":
                    raise AuthError("仅管理员可切换全自动跳过审批模式（/yolo）")
                if enabled and str(getattr(auth, "owner_ref", "") or "").startswith("s_"):
                    raise AuthError("群会话禁止开启跳过审批模式（/yolo）")
            return await self._gateway.set_dangerous_mode(
                enabled=enabled,
                session_id=self._chat_kernel_session(client_id, active_session),
            )

        if method == "session_set_review_mode":
            mode = str(params.get("mode") or "").strip()
            return await self._gateway.set_review_mode(
                mode=mode,
                session_id=self._chat_kernel_session(client_id, active_session),
            )

        if method == "session_get_review_mode":
            return self._gateway.get_review_mode_status(
                session_id=self._chat_kernel_session(client_id, active_session)
            )

        if method == "get_turn_count":
            turn_count = self._gateway.get_turn_count(session_id=active_session)
            return {"turn_count": turn_count}

        if method == "resolve_permission":
            # 卡片批准/拒绝由 feishu_ws_gateway 等独立进程触发，须在 daemon 内唤醒 Future
            from agent_core.permissions.wait_registry import (
                PermissionDecision,
            )
            from agent_core.permissions.wait_registry import (
                resolve_permission as _resolve_permission_wait,
            )

            pid = str(params.get("permission_id") or "").strip()
            if not pid:
                raise ValueError("permission_id 不能为空")
            allowed = bool(params.get("allowed"))
            clarify_requested = bool(params.get("clarify_requested"))
            path_prefix = params.get("path_prefix")
            path_grants = params.get("path_grants")
            if not isinstance(path_grants, list):
                path_grants = None
            note_raw = params.get("note")
            ui_merged: Optional[str] = None
            if clarify_requested:
                ui_merged = str(params.get("user_instruction") or "").strip()
            persist_acl = bool(params.get("persist_acl"))
            decision = PermissionDecision(
                allowed=allowed and not clarify_requested,
                path_prefix=str(path_prefix).strip() if path_prefix else None,
                path_grants=path_grants,
                note=None if note_raw is None else str(note_raw),
                clarify_requested=clarify_requested,
                user_instruction=ui_merged,
                persist_acl=persist_acl if allowed and not clarify_requested else False,
            )
            ok = _resolve_permission_wait(pid, decision)
            return {"ok": bool(ok)}

        if method == "resolve_remote_login_feishu":
            # 远程登录 pending 仅存于 automation_daemon（remote_worker_server 模块全局）。
            # feishu_ws_gateway 等独立进程必须通过 IPC 调用，否则会误判「已过期」。
            from system.automation.remote_worker_server import (
                resolve_remote_login_request_from_feishu as _resolve_remote_login_feishu,
            )

            rid = str(params.get("request_id") or "").strip()
            approve = bool(params.get("approve"))
            approver_open_id = str(params.get("approver_open_id") or "").strip()
            approver_user_id = str(params.get("approver_user_id") or "").strip()
            kind, msg, card = _resolve_remote_login_feishu(
                request_id=rid,
                approve=approve,
                approver_open_id=approver_open_id,
                approver_user_id=approver_user_id,
            )
            card_out = card if isinstance(card, dict) else None
            return {"kind": kind, "message": msg, "card": card_out}

        if method == "resolve_ask_user":
            from agent_core.permissions.ask_user_registry import (
                parse_answers_from_ipc_params,
            )
            from agent_core.permissions.ask_user_registry import (
                resolve_ask_user as _resolve_ask_user_wait,
            )

            bid = str(params.get("batch_id") or params.get("ask_user_id") or "").strip()
            if not bid:
                raise ValueError("batch_id 不能为空")
            decision = parse_answers_from_ipc_params(
                params if isinstance(params, dict) else {}
            )
            ok = _resolve_ask_user_wait(bid, decision)
            return {"ok": bool(ok)}

        if method == "submit_ask_user_fragment":
            from agent_core.permissions.ask_user_registry import (
                AskUserAnswer,
            )
            from agent_core.permissions.ask_user_registry import (
                submit_ask_user_fragment as _submit_au_fragment,
            )

            bid = str(params.get("batch_id") or "").strip()
            qid = str(params.get("question_id") or "").strip()
            if not bid or not qid:
                raise ValueError("batch_id / question_id 不能为空")
            so_raw = params.get("selected_option")
            ct_raw = params.get("custom_text")
            answer = AskUserAnswer(
                question_id=qid,
                selected_option=(
                    str(so_raw).strip()
                    if so_raw is not None and str(so_raw).strip()
                    else None
                ),
                custom_text=(
                    str(ct_raw).strip()
                    if ct_raw is not None and str(ct_raw).strip()
                    else None
                ),
            )
            ok, detail, snap = _submit_au_fragment(bid, answer)
            card = None
            if ok and snap:
                from frontend.feishu.ask_user_card import (
                    build_ask_user_card_from_registry_snapshot,
                )

                card = build_ask_user_card_from_registry_snapshot(snap, qid)
            return {"ok": bool(ok), "detail": detail, "card": card}

        if method == "poll_stream_recoveries":
            return {"results": self._poll_stream_recoveries(client_id)}

        if method == "pending_push_sessions":
            sessions: list[str] = []
            if hasattr(self._gateway, "pending_push_sessions"):
                sessions = list(self._gateway.pending_push_sessions())
            return {"sessions": sessions}

        if method == "poll_frontend_push":
            # 按前端租出还没确认的结果。队列里的原件留到 ack 或 release。
            frontend = str(params.get("frontend") or "").strip()
            from system.automation.auth.models import AuthRequired

            if channel_session is None or channel_session.channel_id != frontend:
                raise AuthRequired("未登录")
            results = []
            if frontend and hasattr(self._gateway, "lease_frontend_push"):
                for sid, request_id, result in self._gateway.lease_frontend_push(
                    frontend
                ):
                    results.append(
                        self._serialize_run_result_for_push(request_id, sid, result)
                    )
            return {"results": results, "frontend": frontend}

        if method == "ack_push":
            session_id = str(params.get("session_id") or "").strip()
            request_ids = params.get("request_ids")
            self._require_session_access(
                client_id,
                session_id,
                allow_channel_push=True,
                request_ids=request_ids if isinstance(request_ids, list) else None,
            )
            removed = 0
            if (
                session_id
                and isinstance(request_ids, list)
                and hasattr(self._gateway, "ack_push_payloads")
            ):
                removed = self._gateway.ack_push_payloads(session_id, request_ids)
            return {"removed": removed, "session_id": session_id}

        if method == "release_push":
            session_id = str(params.get("session_id") or "").strip()
            request_ids = params.get("request_ids")
            self._require_session_access(
                client_id,
                session_id,
                allow_channel_push=True,
                request_ids=request_ids if isinstance(request_ids, list) else None,
            )
            count_attempt = params.get("count_attempt", True)
            kept = 0
            if (
                session_id
                and isinstance(request_ids, list)
                and hasattr(self._gateway, "release_push_leases")
            ):
                kept = self._gateway.release_push_leases(
                    session_id,
                    request_ids,
                    count_attempt=bool(count_attempt),
                )
            return {"kept": kept, "session_id": session_id}

        if method == "poll_push":
            # 非阻塞轮询：批量取出该 session 所有 [out] 队列结果（统一出口）
            # 显式 session_id 时不依赖当前客户端切到的会话。
            session_id = str(params.get("session_id") or "").strip() or active_session
            self._require_session_access(
                client_id, session_id, allow_channel_push=True
            )
            results = []
            if hasattr(self._gateway, "poll_push_result"):
                while True:
                    envelope = self._gateway.poll_push_result(session_id)
                    if envelope is None:
                        break
                    request_id, result = envelope
                    results.append(
                        self._serialize_run_result_for_push(
                            request_id, session_id, result
                        )
                    )
            return {"results": results, "session_id": session_id}

        if method == "run_turn":
            text = str(params.get("text") or "")
            metadata = params.get("metadata")
            trace_events: list[dict[str, Any]] = []

            async def _on_trace_event(evt: Dict[str, Any]) -> None:
                trace_events.append(evt)

            hooks = AgentHooks(on_trace_event=_on_trace_event)
            meta_dict: Dict[str, Any] = metadata if isinstance(metadata, dict) else {}
            from system.automation.endpoint import AgentRequest

            handle = await self._endpoint().handle_input(
                auth,
                AgentRequest(
                    text=text,
                    thread_id=meta_dict.get("thread_id"),
                    content_refs=(
                        list(meta_dict.get("content_refs") or [])
                        if isinstance(meta_dict.get("content_refs"), list)
                        else []
                    ),
                    metadata=meta_dict,
                    runtime_metadata={"_endpoint_hooks": hooks},
                ),
            )
            active_session = f"thread:{auth.owner_ref}:{handle.thread_id}"
            self._client_active_session[client_id] = active_session
            result_meta = dict(handle.result_metadata or {})
            result_meta["thread_id"] = handle.thread_id
            result_meta["head_seq"] = handle.head_seq
            result = AgentRunResult(
                output_text=handle.output_text,
                metadata=result_meta,
                attachments=list(handle.attachments or []),
            )
            usage = self._gateway.get_token_usage(session_id=active_session)
            turn_count = self._gateway.get_turn_count(session_id=active_session)
            return {
                "output_text": result.output_text,
                "metadata": result.metadata,
                "attachments": list(getattr(result, "attachments", None) or []),
                "trace_events": trace_events,
                "token_usage": usage,
                "turn_count": turn_count,
            }

        # ── KernelTerminal 系统控制台 RPC ─────────────────────────────────
        if method.startswith("terminal_"):
            if self._terminal is None:
                raise ValueError("KernelTerminal not available")
            t = self._terminal
        else:
            t = None
        if t is not None:
            if method == "terminal_ps":
                cores = [asdict(c) for c in t.ps()]
                if auth is not None and str(getattr(auth, "role", "") or "") != "admin":
                    prefix = f"thread:{auth.owner_ref}:"
                    cores = [
                        c
                        for c in cores
                        if str(c.get("session_id") or "").startswith(prefix)
                    ]
                return {"cores": cores}

            if method == "terminal_top":
                return asdict(t.top())

            if method == "terminal_queue":
                return t.queue()

            if method == "terminal_automation_jobs":
                return t.automation_tracked_jobs()

            if method == "terminal_agent_tasks":
                lim = params.get("limit", 25)
                try:
                    limit_i = int(lim)
                except (TypeError, ValueError):
                    limit_i = 25
                return t.agent_task_queue_status(limit=limit_i)

            if method == "terminal_usage_stats":
                range_s = params.get("range")
                from_day = params.get("from_day")
                to_day = params.get("to_day")
                provider_key = params.get("provider_key")
                return t.usage_stats(
                    range=(str(range_s).strip() if range_s is not None else "7d")
                    or "7d",
                    from_day=(str(from_day).strip() if from_day is not None else None)
                    or None,
                    to_day=(str(to_day).strip() if to_day is not None else None)
                    or None,
                    provider_key=(
                        str(provider_key).strip() if provider_key is not None else None
                    )
                    or None,
                )

            if method == "terminal_inspect":
                session_id = self._kernel_session_id(
                    client_id, str(params.get("session_id") or "")
                )
                if not session_id:
                    raise ValueError("session_id 不能为空")
                self._require_session_access(client_id, session_id)
                return asdict(t.inspect(session_id))

            if method == "terminal_kill":
                session_id = self._kernel_session_id(
                    client_id, str(params.get("session_id") or "")
                )
                if not session_id:
                    raise ValueError("session_id 不能为空")
                self._require_session_access(client_id, session_id)
                await t.kill(session_id)
                return {"ok": True}

            if method == "terminal_cancel":
                session_id = self._kernel_session_id(
                    client_id, str(params.get("session_id") or "")
                )
                if not session_id:
                    raise ValueError("session_id 不能为空")
                self._require_session_access(client_id, session_id)
                cancelled = await t.cancel(session_id)
                return {"cancelled": cancelled}

            if method == "terminal_spawn":
                session_id = str(params.get("session_id") or "").strip()
                if not session_id:
                    raise ValueError("session_id 不能为空")
                self._require_session_access(client_id, session_id)
                source = str(params.get("source") or "system").strip() or "system"
                user_id = str(params.get("user_id") or "root").strip() or "root"
                core_info = await t.spawn(session_id, source=source, user_id=user_id)
                return asdict(core_info)

            if method == "terminal_attach":
                session_id = self._kernel_session_id(
                    client_id, str(params.get("session_id") or "")
                )
                text = str(params.get("text") or "")
                if not session_id:
                    raise ValueError("session_id 不能为空")
                self._require_session_access(client_id, session_id)
                result = await t.attach(session_id, text)
                return {
                    "output_text": result.output_text,
                    "metadata": getattr(result, "metadata", {}),
                    "attachments": getattr(result, "attachments", []),
                }

            if method == "terminal_create_user":
                user_id = str(params.get("user_id") or "").strip()
                if not user_id:
                    raise ValueError("user_id 不能为空")
                frontend = str(params.get("frontend") or "cli").strip() or "cli"
                warm_spawn = bool(params.get("warm_spawn", False))
                return await t.create_logic_user(
                    user_id, frontend=frontend, warm_spawn=warm_spawn
                )

            if method == "terminal_list_users":
                frontend = str(params.get("frontend") or "cli").strip() or "cli"
                return t.list_logic_users(frontend=frontend)

            raise ValueError(f"unknown terminal method: {method}")

        raise ValueError(f"unknown method: {method}")


class AutomationIPCClient:
    """Async client for AutomationIPCServer."""

    def __init__(
        self,
        *,
        owner_id: str = "root",
        source: str = "cli",
        username: str = "",
        client_id: str | None = None,
        socket_path: Optional[str] = None,
        timeout_seconds: float = 300.0,
    ) -> None:
        self.owner_id = owner_id.strip() or "root"
        self.source = source.strip() or "cli"
        self.username = username.strip()
        self.active_session_id = f"{self.source}:{self.owner_id}"
        self._socket_path = socket_path or default_socket_path()
        self._timeout_seconds = float(timeout_seconds)
        self._token_usage_cache: Dict[str, Any] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "call_count": 0,
            "cost_yuan": 0.0,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 0,
        }
        self._turn_count_cache = 0
        self._client_id = client_id or f"{os.getpid()}-{id(self)}"
        self._thread_endpoint_ready = False
        self._auth_role: str = ""
        self._owner_ref: str = ""

    @property
    def config(self) -> Any:
        return None

    @staticmethod
    def _resolve_channel_token(
        channel: str,
        *,
        explicit_token: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        ch = (channel or "").strip().lower()
        meta = metadata or {}
        if ch == "feishu":
            token = (
                explicit_token
                or meta.get("channel_token")
                or meta.get("feishu_channel_token")
                or os.environ.get("FEISHU_VERIFICATION_TOKEN")
            )
            if not token:
                try:
                    from agent_core.config import get_config

                    token = getattr(get_config().feishu, "verification_token", None)
                except Exception:
                    token = None
        else:
            env_key = f"MACCHIATO_{ch.upper()}_IPC_TOKEN"
            token = (
                explicit_token
                or meta.get("channel_token")
                or os.environ.get(env_key)
            )
        if not token and ch in {"feishu", "shuiyuan", "dsh"}:
            try:
                from system.automation.auth.store import (
                    resolve_local_channel_ipc_token,
                )

                token = resolve_local_channel_ipc_token(ch)
            except Exception:
                token = None
        return str(token).strip() or None

    @staticmethod
    def _resolve_feishu_channel_token(
        explicit_token: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        return AutomationIPCClient._resolve_channel_token(
            "feishu", explicit_token=explicit_token, metadata=metadata
        )

    async def connect(self) -> None:
        # Binding lives in AuthStore; hydrate the in-memory Endpoint session BEFORE
        # session_get so CLI immediately adopts its real active Thread ID.
        if self.source == "cli":
            await self._ensure_thread_endpoint({})
        if not self._thread_endpoint_ready:
            self.active_session_id = ""
            return
        data = await self._request("session_get", {})
        self.owner_id = str(data.get("owner_id") or self.owner_id)
        self.source = str(data.get("source") or self.source)
        active = str(data.get("active_session_id") or "").strip()
        if active:
            self.active_session_id = active

    async def close(self) -> None:
        return

    async def thread_login(self) -> Dict[str, Any]:
        if not self._thread_endpoint_ready and self.source == "cli":
            await self._request(
                "hello",
                {
                    "channel_id": "cli",
                    "host_id": os.environ.get("MACCHIATO_HOST_ID", "local"),
                    "endpoint_id": self._client_id,
                },
            )
        result = await self._request("thread_login", {})
        if isinstance(result, dict):
            self._auth_role = str(result.get("role") or "")
            self._owner_ref = str(result.get("owner_ref") or "")
            active_tid = str(result.get("active_thread_id") or "").strip()
            if active_tid:
                self.active_session_id = active_tid
        self._thread_endpoint_ready = True
        return result

    async def thread_list(self, *, limit: int = 20) -> Dict[str, Any]:
        await self._require_thread_endpoint()
        return await self._thread_request("thread_list", {"limit": limit})

    async def hello_channel(self, channel_token: Optional[str] = None) -> Dict[str, Any]:
        """Authenticate a channel-level IPC session (e.g., Feishu / Shuiyuan / DSH)."""
        channel = self.source or "cli"
        token = self._resolve_channel_token(channel, explicit_token=channel_token)
        return await self._request(
            "hello",
            {
                "channel_id": channel,
                "channel_token": token,
                "host_id": os.environ.get("MACCHIATO_HOST_ID", "local"),
                "endpoint_id": self._client_id,
            },
        )

    async def thread_switch(self, thread_id: str) -> Dict[str, Any]:
        await self._require_thread_endpoint()
        res = await self._thread_request(
            "thread_switch", {"thread_id": thread_id}
        )
        tid = str(res.get("thread_id") or thread_id).strip()
        if tid:
            self.active_session_id = tid
        return res

    async def thread_new(self, title: Optional[str] = None) -> Dict[str, Any]:
        await self._require_thread_endpoint()
        res = await self._thread_request("thread_new", {"title": title})
        tid = str(res.get("thread_id") or "").strip()
        if tid:
            self.active_session_id = tid
        return res

    async def thread_follow(self) -> Dict[str, Any]:
        await self._require_thread_endpoint()
        res = await self._thread_request("thread_follow", {})
        tid = str(res.get("thread_id") or "").strip()
        if tid:
            self.active_session_id = tid
        return res

    async def thread_delete(self, thread_id: str) -> Dict[str, Any]:
        await self._require_thread_endpoint()
        return await self._thread_request(
            "thread_delete", {"thread_id": thread_id}
        )

    async def thread_bind_feishu(self) -> Dict[str, Any]:
        await self._require_thread_endpoint()
        return await self._thread_request("thread_bind_feishu", {})

    async def thread_redeem_feishu(
        self, code: str, *, external_id: str | None = None
    ) -> Dict[str, Any]:
        token = self._resolve_feishu_channel_token()
        await self._request(
            "hello",
            {
                "channel_id": "feishu",
                "channel_token": token,
                "host_id": os.environ.get("MACCHIATO_HOST_ID", "local"),
                "endpoint_id": self._client_id,
            },
        )
        result = await self._request(
            "thread_bind_redeem",
            {
                "code": str(code or "").strip(),
                "external_id": str(
                    external_id or getattr(self, "feishu_open_id", "") or ""
                ).strip(),
            },
        )
        return result

    async def _require_thread_endpoint(
        self, metadata: Dict[str, Any] | None = None
    ) -> None:
        """Ensure Endpoint auth is hydrated; raise a clear error when it cannot."""
        ok = await self._ensure_thread_endpoint(metadata or {})
        if ok:
            return
        raise RuntimeError(
            "未登录 Endpoint。本机 UID 需要先绑定到 Principal（历史 /login 或迁移会写入）；"
            "绑定已存在时应在 connect 时自动恢复。可先执行 /login 排查。"
        )

    async def _thread_request(
        self, method: str, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Issue a thread_* IPC call; re-hydrate auth once if the daemon forgot us."""
        try:
            return await self._request(method, params)
        except RuntimeError as exc:
            if "未登录" not in str(exc):
                raise
            # Daemon restart / auth_contexts eviction: binding may still be valid.
            self._thread_endpoint_ready = False
            await self._require_thread_endpoint()
            return await self._request(method, params)

    async def _ensure_thread_endpoint(self, metadata: Dict[str, Any]) -> bool:
        """Authenticate the channel when its binding is available.

        AuthStore login_bindings are durable. The daemon only keeps
        ``_auth_contexts[client_id]`` in memory, so each CLI process (or after a
        daemon restart) must re-run hello + thread_login. peer_uid from the Unix
        socket is the durable CLI identity key.
        """
        if self._thread_endpoint_ready:
            return True
        channel = self.source or "cli"
        try:
            channel_token = self._resolve_channel_token(channel, metadata=metadata)
            await self._request(
                "hello",
                {
                    "channel_id": channel,
                    "channel_token": channel_token,
                    "host_id": os.environ.get("MACCHIATO_HOST_ID", "local"),
                    "endpoint_id": self._client_id,
                },
            )
            if channel == "cli":
                login_params: Dict[str, Any] = {}
            elif channel == "shuiyuan":
                login_params = {
                    "external_id": str(
                        metadata.get("shuiyuan_username")
                        or metadata.get("external_id")
                        or self.owner_id
                        or ""
                    ).strip(),
                    "chat_type": "p2p",
                }
            elif channel == "dsh":
                login_params = {
                    "external_id": str(
                        metadata.get("external_id") or self.owner_id or ""
                    ).strip(),
                    "chat_type": "p2p",
                }
            else:
                chat_type = str(metadata.get("feishu_chat_type") or "p2p")
                chat_id = str(metadata.get("feishu_chat_id") or "")
                external_id = str(
                    metadata.get("feishu_open_id")
                    or metadata.get("feishu_user_id")
                    or (chat_id if chat_type != "p2p" else "")
                )
                login_params = {
                    "external_id": external_id,
                    "chat_id": chat_id or None,
                    "chat_type": chat_type,
                }
            login_info = await self._request("thread_login", login_params)
            if isinstance(login_info, dict):
                self._auth_role = str(login_info.get("role") or "")
                self._owner_ref = str(login_info.get("owner_ref") or "")
                active_tid = str(login_info.get("active_thread_id") or "").strip()
                if active_tid:
                    self.active_session_id = active_tid
            self._thread_endpoint_ready = True
            return True
        except Exception as exc:
            if channel == "feishu":
                if "未登录" in str(exc):
                    raise RuntimeError(
                        "飞书尚未绑定。请先在 CLI 执行 /bind feishu 获取绑定码，"
                        "再在飞书发送 /bind <6位绑定码>。"
                    ) from exc
                raise
            if channel in {"shuiyuan", "dsh"}:
                raise
            return False

    async def ping(self) -> bool:
        try:
            await self._request("ping", {})
            return True
        except Exception:
            return False

    async def _request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(self._socket_path, limit=_STREAM_LIMIT),
            timeout=self._timeout_seconds,
        )
        req = {
            "id": f"{self._client_id}:{method}",
            "method": method,
            "params": {"client_id": self._client_id, **params},
        }
        try:
            writer.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            await asyncio.wait_for(writer.drain(), timeout=self._timeout_seconds)
            raw = await asyncio.wait_for(
                reader.readline(), timeout=self._timeout_seconds
            )
        finally:
            writer.close()
            await writer.wait_closed()
        if not raw:
            raise RuntimeError("empty response from automation ipc server")
        payload = json.loads(raw.decode("utf-8"))
        if not payload.get("ok"):
            raise RuntimeError(str(payload.get("error") or "automation ipc error"))
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    async def list_sessions(self) -> list[str]:
        if self._thread_endpoint_ready:
            data = await self._thread_request("thread_list", {"limit": 200})
            threads = data.get("threads")
            if not isinstance(threads, list):
                return []
            return [str(item.get("thread_id")) for item in threads if isinstance(item, dict)]
        data = await self._request("session_list", {})
        self.active_session_id = str(
            data.get("active_session_id") or self.active_session_id
        )
        sessions = data.get("sessions")
        if not isinstance(sessions, list):
            return []
        return [str(s) for s in sessions]

    async def switch_session(
        self, session_id: str, *, create_if_missing: bool = True
    ) -> bool:
        if self._thread_endpoint_ready:
            sid = str(session_id or "").strip()
            if not sid:
                raise ValueError("session_id 不能为空")
            await self._thread_request("thread_switch", {"thread_id": sid})
            self.active_session_id = sid
            return False
        data = await self._request(
            "session_switch",
            {"session_id": session_id, "create_if_missing": create_if_missing},
        )
        self.active_session_id = str(data.get("active_session_id") or session_id)
        return bool(data.get("created", False))

    async def expire_session(
        self, session_id: Optional[str] = None, *, reason: str = "manual"
    ) -> bool:
        if self._thread_endpoint_ready:
            sid = str(session_id or "").strip()
            if sid:
                deleted = await self.thread_delete(sid)
                return bool(deleted.get("deleted", False))
            return False
        payload: Dict[str, Any] = {"reason": reason}
        if session_id:
            payload["session_id"] = session_id
        data = await self._request("session_expire", payload)
        maybe_active = data.get("active_session_id")
        if isinstance(maybe_active, str) and maybe_active:
            self.active_session_id = maybe_active
        return bool(data.get("expired", False))

    async def delete_session(self, session_id: str) -> bool:
        if self._thread_endpoint_ready:
            data = await self.thread_delete(session_id)
            return bool(data.get("deleted", False))
        data = await self._request(
            "session_delete",
            {"session_id": session_id},
        )
        # 如果服务器端将 active_session_id 回退，这里也同步一下。
        maybe_active = data.get("active_session_id")
        if isinstance(maybe_active, str) and maybe_active:
            self.active_session_id = maybe_active
        return bool(data.get("deleted", False))

    async def clear_context(self) -> None:
        await self._request("clear_context", {})

    async def compress_context(
        self,
        keep_recent_turns: Optional[int] = None,
    ) -> Dict[str, Any]:
        """请求 daemon 侧对当前 session 的上下文做主动压缩。

        返回结构化结果（``compressed`` / ``messages_before`` / ``messages_after``
        / ``summary_chars`` / ``current_tokens`` / ``threshold_tokens`` / ``model``
        / ``compression_round`` / ``session_loaded`` 等），由前端格式化为人类可读消息。
        """
        params: Dict[str, Any] = {}
        if isinstance(keep_recent_turns, int) and keep_recent_turns > 0:
            params["keep_recent_turns"] = keep_recent_turns
        data = await self._request("compress_context", params)
        result = data.get("result")
        return dict(result) if isinstance(result, dict) else {}

    async def create_goal(
        self,
        instruction: str,
        *,
        autostart: bool = True,
        feishu_chat_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """为当前 session 创建 Agent 工作目标（/goal 命令）。"""
        params: Dict[str, Any] = {
            "instruction": instruction,
            "autostart": autostart,
        }
        cid = str(feishu_chat_id or "").strip()
        if cid:
            params["feishu_chat_id"] = cid
        data = await self._request("goal_create", params)
        return dict(data)

    async def list_goals(
        self,
        *,
        include_completed: bool = False,
    ) -> Dict[str, Any]:
        """列出当前 session 的 Agent 工作目标。"""
        data = await self._request(
            "goal_list",
            {"include_completed": include_completed},
        )
        return dict(data)

    async def list_scheduled_wakes(self) -> Dict[str, Any]:
        """列出当前会话尚未触发的 schedule_wake。"""
        data = await self._request("list_scheduled_wakes", {})
        return dict(data)

    async def list_scheduled_jobs(
        self,
        *,
        enabled_only: bool = False,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """列出 JobDefinition 仓库里的定时任务。"""
        data = await self._request(
            "list_scheduled_jobs",
            {"enabled_only": enabled_only, "limit": int(limit)},
        )
        return dict(data)

    async def list_user_tasks(self, *, query_type: str = "todo") -> Dict[str, Any]:
        """列出用户待办（与 get_tasks 工具同一份数据）。"""
        data = await self._request(
            "list_user_tasks",
            {"query_type": query_type},
        )
        return dict(data)

    async def list_models(self) -> List[Dict[str, Any]]:
        """列出 daemon 侧当前 session 可用的 LLM provider。"""
        data = await self._request("model_list", {})
        models = data.get("models")
        if not isinstance(models, list):
            return []
        return [dict(m) for m in models if isinstance(m, dict)]

    async def switch_model(self, name: str) -> Dict[str, Any]:
        """请求 daemon 侧切换当前 session 的 LLM provider。"""
        data = await self._request("model_switch", {"name": name})
        info = data.get("info")
        return dict(info) if isinstance(info, dict) else {}

    async def add_model(self, args: str) -> Dict[str, Any]:
        """转发 ``/model add ...`` 全文给 daemon 解析并注册（daemon 是模型目录权威）。

        返回 ``{"help": str}`` 或 ``{"registered": [...], "persisted": bool, "switched": {...}}``。
        """
        data = await self._request("model_add", {"args": str(args or "")})
        result = data.get("result")
        return dict(result) if isinstance(result, dict) else {}

    async def reload_models(self) -> Dict[str, Any]:
        """让 daemon 重新读取磁盘上的模型目录（config.yaml + providers.d + _runtime.yaml）。"""
        data = await self._request("model_reload", {})
        result = data.get("result")
        return dict(result) if isinstance(result, dict) else {}

    async def remote_workspace_use(
        self,
        *,
        login: str,
        path: str = "~",
        profile: str = "dev",
        ttl_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Enable remote workspace mode for the current daemon session."""
        payload: Dict[str, Any] = {
            "login": login,
            "path": path,
            "profile": profile,
        }
        if ttl_seconds is not None:
            payload["ttl_seconds"] = int(ttl_seconds)
        data = await self._request("remote_workspace_use", payload)
        state = data.get("state")
        return dict(state) if isinstance(state, dict) else {}

    async def remote_workspace_status(self) -> Dict[str, Any]:
        """Return remote workspace state for the current daemon session."""
        return await self._request("remote_workspace_status", {})

    async def remote_workspace_release(self) -> Dict[str, Any]:
        """Release remote workspace mode for the current daemon session."""
        return await self._request("remote_workspace_release", {})

    async def mcp_list(self) -> Dict[str, Any]:
        return await self._request("mcp_list", {})

    async def mcp_attach(self, *, server_name: str) -> Dict[str, Any]:
        return await self._request("mcp_attach", {"server_name": server_name})

    async def mcp_detach(self, *, server_name: str) -> Dict[str, Any]:
        return await self._request("mcp_detach", {"server_name": server_name})

    async def mcp_reload(self, *, server_name: str) -> Dict[str, Any]:
        return await self._request("mcp_reload", {"server_name": server_name})

    async def load_skill(self, *, skill_name: str) -> Dict[str, Any]:
        """Force-load a skill into the active session context (same as load_skill tool)."""
        return await self._request("load_skill", {"skill_name": skill_name})

    async def list_skills(self) -> Dict[str, Any]:
        """List skills visible to the active session (local or remote workspace)."""
        return await self._request("list_skills", {})

    async def set_dangerous_mode(self, *, enabled: bool) -> Dict[str, Any]:
        """Enable/disable dangerous approval-bypass mode for active session."""
        return await self._request(
            "session_set_dangerous_mode",
            {"enabled": bool(enabled)},
        )

    async def set_review_mode(self, *, mode: str) -> Dict[str, Any]:
        """Set boundary review mode for the active session: user or auto_review."""
        return await self._request("session_set_review_mode", {"mode": mode})

    async def get_review_mode(self) -> Dict[str, Any]:
        """Get boundary review mode and whether yolo bypass is on."""
        return await self._request("session_get_review_mode", {})

    async def get_token_usage(self) -> dict:
        data = await self._request("get_token_usage", {})
        usage = data.get("usage")
        if isinstance(usage, dict):
            self._token_usage_cache = {**self._token_usage_cache, **usage}
        return dict(self._token_usage_cache)

    async def get_turn_count(self) -> int:
        data = await self._request("get_turn_count", {})
        try:
            self._turn_count_cache = int(data.get("turn_count", 0))
        except Exception:
            self._turn_count_cache = 0
        return self._turn_count_cache

    async def resolve_permission(
        self,
        *,
        permission_id: str,
        allowed: bool,
        path_prefix: Optional[str] = None,
        path_grants: Optional[list[dict[str, str]]] = None,
        note: Optional[str] = None,
        clarify_requested: bool = False,
        user_instruction: Optional[str] = None,
        persist_acl: bool = False,
    ) -> bool:
        """在 daemon 进程内调用 resolve_permission（跨进程网关须用此接口）。

        persist_acl 应仅由飞书卡片等人类交互回填；勿由自动化逻辑伪造。"""
        payload: Dict[str, Any] = {
            "permission_id": permission_id,
            "allowed": allowed,
            "path_prefix": path_prefix,
            "path_grants": path_grants,
            "note": note,
            "clarify_requested": clarify_requested,
            "persist_acl": persist_acl,
        }
        if user_instruction is not None:
            payload["user_instruction"] = user_instruction
        data = await self._request("resolve_permission", payload)
        return bool(data.get("ok"))

    async def resolve_remote_login_feishu(
        self,
        *,
        request_id: str,
        approve: bool,
        approver_open_id: str = "",
        approver_user_id: str = "",
    ) -> tuple[str, str, Optional[Dict[str, Any]]]:
        """在 daemon 进程内解析远程登录审批（网关进程须走此接口）。"""
        data = await self._request(
            "resolve_remote_login_feishu",
            {
                "request_id": request_id,
                "approve": approve,
                "approver_open_id": approver_open_id,
                "approver_user_id": approver_user_id,
            },
        )
        kind = str(data.get("kind") or "warning")
        msg = str(data.get("message") or "")
        card = data.get("card")
        return kind, msg, card if isinstance(card, dict) else None

    async def resolve_ask_user(
        self,
        *,
        batch_id: str,
        answers: List[Dict[str, Any]],
    ) -> bool:
        """在 daemon 进程内调用 resolve_ask_user（跨进程网关须用此接口）。

        answers 每项建议包含 question_id、selected_option 与/或 custom_text。
        """
        payload: Dict[str, Any] = {
            "batch_id": batch_id,
            "answers": answers,
        }
        data = await self._request("resolve_ask_user", payload)
        return bool(data.get("ok"))

    async def submit_ask_user_fragment(
        self,
        *,
        batch_id: str,
        question_id: str,
        selected_option: Optional[str] = None,
        custom_text: Optional[str] = None,
    ) -> tuple[bool, str, Optional[Dict[str, Any]]]:
        """飞书分题提交：在 daemon 内合并 partial，集齐后唤醒 ask_user Future。

        第三项为刷新后的卡片 JSON（与 request_permission 回调更新卡片一致）；失败或无刷新时为 None。
        """
        payload: Dict[str, Any] = {
            "batch_id": batch_id,
            "question_id": question_id,
        }
        if selected_option is not None:
            payload["selected_option"] = selected_option
        if custom_text is not None:
            payload["custom_text"] = custom_text
        data = await self._request("submit_ask_user_fragment", payload)
        card = data.get("card")
        return (
            bool(data.get("ok")),
            str(data.get("detail") or ""),
            card if isinstance(card, dict) else None,
        )

    async def poll_push(self, session_id: Optional[str] = None) -> list:
        """非阻塞轮询 inject_turn 推送结果列表（空则返回 []）。

        供 CLI 后台通知循环调用：有新的 subagent 完成通知时，主 agent 会在后台处理
        并通过 inject_turn 产生回复，该回复通过此接口推送给前端展示。
        传入 session_id 时直接取该会话的队列，不先切换当前会话。
        """
        payload: Dict[str, Any] = {}
        sid = str(session_id or "").strip()
        if sid:
            payload["session_id"] = sid
        data = await self._request("poll_push", payload)
        results = data.get("results")
        return results if isinstance(results, list) else []

    async def pending_push_sessions(self) -> list:
        """kernel 输出队列里还有未取走结果的 session id。"""
        data = await self._request("pending_push_sessions", {})
        sessions = data.get("sessions")
        return sessions if isinstance(sessions, list) else []

    async def poll_frontend_push(self) -> list:
        """租出本客户端所属前端尚未确认的结果。其它前端的队列不动。

        这些结果仍留在 kernel 队列里，送达后要 ack_push，发不出去则 release_push。
        """
        data = await self._request(
            "poll_frontend_push",
            {"frontend": self.source},
        )
        results = data.get("results")
        return results if isinstance(results, list) else []

    async def ack_push(self, session_id: str, request_ids: list) -> int:
        """确认这些结果已经送达，kernel 才把它们从队列删掉。"""
        data = await self._request(
            "ack_push",
            {"session_id": session_id, "request_ids": list(request_ids)},
        )
        try:
            return int(data.get("removed") or 0)
        except (TypeError, ValueError):
            return 0

    async def release_push(
        self,
        session_id: str,
        request_ids: list,
        *,
        count_attempt: bool = True,
    ) -> int:
        """没发出去：解除租约，结果留在队列里等下一轮。"""
        data = await self._request(
            "release_push",
            {
                "session_id": session_id,
                "request_ids": list(request_ids),
                "count_attempt": count_attempt,
            },
        )
        try:
            return int(data.get("kept") or 0)
        except (TypeError, ValueError):
            return 0

    async def poll_stream_recoveries(self) -> list:
        """Poll completed run_turn_stream results whose original IPC stream died."""
        data = await self._request("poll_stream_recoveries", {})
        results = data.get("results")
        return results if isinstance(results, list) else []

    async def run_turn(
        self, agent_input: AgentRunInput, hooks: AgentHooks | None = None
    ) -> AgentRunResult:
        metadata = dict(agent_input.metadata)
        use_thread_endpoint = await self._ensure_thread_endpoint(metadata)
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(self._socket_path, limit=_STREAM_LIMIT),
            timeout=self._timeout_seconds,
        )
        req = {
            "id": f"{self._client_id}:run_turn_stream",
            "method": "run_turn_stream",
            "params": {
                "client_id": self._client_id,
                "text": agent_input.text,
                "metadata": metadata,
                "thread_endpoint": use_thread_endpoint,
                "thread_id": metadata.get("thread_id"),
            },
        }
        writer.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        await asyncio.wait_for(writer.drain(), timeout=self._timeout_seconds)

        final_result: Optional[Dict[str, Any]] = None
        try:
            while True:
                raw = await asyncio.wait_for(
                    reader.readline(), timeout=self._timeout_seconds
                )
                if not raw:
                    break
                payload = json.loads(raw.decode("utf-8"))
                if not payload.get("stream"):
                    continue
                event_type = str(payload.get("event") or "")
                if event_type == "keepalive":
                    continue
                if event_type == "assistant_delta":
                    delta = str(payload.get("delta") or "")
                    if hooks and hooks.on_assistant_delta:
                        maybe = hooks.on_assistant_delta(delta)
                        if inspect.isawaitable(maybe):
                            await maybe
                    continue
                if event_type == "reasoning_delta":
                    delta = str(payload.get("delta") or "")
                    if hooks and hooks.on_reasoning_delta:
                        maybe = hooks.on_reasoning_delta(delta)
                        if inspect.isawaitable(maybe):
                            await maybe
                    continue
                if event_type == "trace":
                    evt = payload.get("data")
                    if isinstance(evt, dict) and hooks and hooks.on_trace_event:
                        maybe = hooks.on_trace_event(evt)
                        if inspect.isawaitable(maybe):
                            await maybe
                    continue
                if event_type == "feishu_ask_user_notify":
                    bid = str(payload.get("batch_id") or "").strip()
                    pl = payload.get("payload")
                    fn = (
                        getattr(hooks, "on_feishu_ask_user_notify", None)
                        if hooks
                        else None
                    )
                    if fn and bid and isinstance(pl, dict):
                        maybe = fn(bid, pl)
                        if inspect.isawaitable(maybe):
                            await maybe
                    continue
                if event_type == "feishu_permission_notify":
                    pid = str(payload.get("permission_id") or "").strip()
                    pl = payload.get("payload")
                    fn = (
                        getattr(hooks, "on_feishu_permission_notify", None)
                        if hooks
                        else None
                    )
                    if fn and pid and isinstance(pl, dict):
                        maybe = fn(pid, pl)
                        if inspect.isawaitable(maybe):
                            await maybe
                    continue
                if event_type == "workspace_notice":
                    msg = str(payload.get("message") or "").strip()
                    fn = getattr(hooks, "on_workspace_notice", None) if hooks else None
                    if fn and msg:
                        maybe = fn(msg)
                        if inspect.isawaitable(maybe):
                            await maybe
                    continue
                if event_type == "final":
                    if not payload.get("ok"):
                        err = RuntimeError(
                            str(payload.get("error") or "automation ipc error")
                        )
                        info = payload.get("error_info")
                        if isinstance(info, dict):
                            # 把结构化错误挂到异常上，前端可据此生成可读回执
                            try:
                                setattr(err, "error_info", info)
                            except Exception:  # noqa: BLE001
                                pass
                        raise err
                    result_data = payload.get("result")
                    final_result = result_data if isinstance(result_data, dict) else {}
                    break
        finally:
            writer.close()
            await writer.wait_closed()

        data = final_result or {}
        usage = data.get("token_usage")
        if isinstance(usage, dict):
            self._token_usage_cache = usage
        try:
            self._turn_count_cache = int(data.get("turn_count", self._turn_count_cache))
        except Exception:
            pass
        meta = data.get("metadata")
        meta_dict: Dict[str, Any] = meta if isinstance(meta, dict) else {}
        returned_tid = str(meta_dict.get("thread_id") or "").strip()
        if returned_tid:
            self.active_session_id = returned_tid
        attachments = data.get("attachments")
        if not isinstance(attachments, list):
            attachments = []
        output_text = str(data.get("output_text") or "")
        # 对端提前断开或网络中断时可能收不到 final 事件，避免飞书等前端完全无反馈
        if final_result is None and not output_text.strip():
            output_text = "连接已中断，未收到完整回复，请稍后重试。"
            meta_dict = {**meta_dict, "_ipc_error": "stream_incomplete"}
        return AgentRunResult(
            output_text=output_text,
            metadata=meta_dict,
            attachments=attachments,
        )

    # ── KernelTerminal 系统控制台（需 daemon 已注入 terminal）───────────────

    async def terminal_ps(self) -> list:
        """列出所有活跃 Core。返回 [CoreInfo 的 dict, ...]。"""
        data = await self._request("terminal_ps", {})
        cores = data.get("cores")
        return cores if isinstance(cores, list) else []

    async def terminal_top(self) -> Dict[str, Any]:
        """系统概览：active_cores, max_cores, queue_depth, inflight_tasks, uptime_seconds。"""
        data = await self._request("terminal_top", {})
        return data if isinstance(data, dict) else {}

    async def terminal_queue(self) -> Dict[str, Any]:
        """队列状态：queue_size, inflight_sessions, cancelled_sessions, active_task_count。"""
        data = await self._request("terminal_queue", {})
        return data if isinstance(data, dict) else {}

    async def terminal_automation_jobs(self) -> Dict[str, Any]:
        """AutomationScheduler 追踪的每个 job 的协程状态与定义摘要。"""
        data = await self._request("terminal_automation_jobs", {})
        return data if isinstance(data, dict) else {}

    async def terminal_agent_tasks(self, *, limit: int = 25) -> Dict[str, Any]:
        """AgentTask 持久化队列：pending/running 计数与最近任务列表。"""
        data = await self._request("terminal_agent_tasks", {"limit": int(limit)})
        return data if isinstance(data, dict) else {}

    async def terminal_usage_stats(
        self,
        *,
        range: str = "7d",
        from_day: Optional[str] = None,
        to_day: Optional[str] = None,
        provider_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按日 / 按模型聚合的 token 用量（图表友好结构）。"""
        params: Dict[str, Any] = {"range": range}
        if from_day:
            params["from_day"] = from_day
        if to_day:
            params["to_day"] = to_day
        if provider_key:
            params["provider_key"] = provider_key
        data = await self._request("terminal_usage_stats", params)
        return data if isinstance(data, dict) else {}

    async def terminal_inspect(self, session_id: str) -> Dict[str, Any]:
        """查看指定 session 的详细信息。"""
        return await self._request("terminal_inspect", {"session_id": session_id})

    async def terminal_kill(self, session_id: str) -> None:
        """终结指定 Core。"""
        await self._request("terminal_kill", {"session_id": session_id})

    async def terminal_cancel(self, session_id: str) -> bool:
        """取消该 session 正在运行的任务，不销毁 Core。返回是否取消了任务。"""
        data = await self._request("terminal_cancel", {"session_id": session_id})
        return bool(data.get("cancelled", False))

    async def terminal_spawn(
        self,
        session_id: str,
        *,
        source: str = "system",
        user_id: str = "root",
    ) -> Dict[str, Any]:
        """创建新 Core。返回 CoreInfo 的 dict。"""
        return await self._request(
            "terminal_spawn",
            {"session_id": session_id, "source": source, "user_id": user_id},
        )

    async def terminal_attach(self, session_id: str, text: str) -> AgentRunResult:
        """以系统身份向指定 session 发一条消息，等待 Agent 回复。"""
        data = await self._request(
            "terminal_attach",
            {"session_id": session_id, "text": text},
        )
        return AgentRunResult(
            output_text=str(data.get("output_text") or ""),
            metadata=data.get("metadata") or {},
            attachments=data.get("attachments") or [],
        )

    async def terminal_create_user(
        self,
        user_id: str,
        *,
        frontend: str = "cli",
        warm_spawn: bool = False,
    ) -> Dict[str, Any]:
        """在记忆库下创建逻辑用户目录布局；可选预热 Core 会话。"""
        data = await self._request(
            "terminal_create_user",
            {
                "user_id": user_id,
                "frontend": frontend,
                "warm_spawn": bool(warm_spawn),
            },
        )
        return data if isinstance(data, dict) else {}

    async def terminal_list_users(self, *, frontend: str = "cli") -> Dict[str, Any]:
        """列出某 frontend 下已有记忆目录的用户 id。"""
        data = await self._request("terminal_list_users", {"frontend": frontend})
        return data if isinstance(data, dict) else {}
