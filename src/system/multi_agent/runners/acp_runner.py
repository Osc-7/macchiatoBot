"""Outbound Zed ACP (Agent Client Protocol) JSON-RPC 2.0 over stdio runner.

Bridges external local coding agents (Claude Code, Codex, Gemini CLI, OpenCode,
or any ACP-compliant subprocess) directly into macchiatoBot child Threads:
- Handshake: ``initialize`` -> optional ``authenticate`` -> ``session/new``
- Turn execution: ``session/prompt`` with streaming ``session/update`` notifications
- Bidirectional callbacks: ``session/request_permission`` (bridged to broker/policy),
  ``fs/read_text_file``, ``fs/write_text_file`` (strictly jailed to session cwd)
- Cancellation: ``session/cancel`` + graceful subprocess termination
- Warm multi-turn reuse with configurable ``idle_timeout_seconds``
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any, Optional

from agent_core.config import ACPAgentConfig, Config, get_config
from agent_core.thread.models import NewEvent, ThreadCheckpoint
from system.multi_agent.models import (
    ExternalAgentInfo,
    RunnerKind,
    SubagentArtifact,
    SubagentOutcome,
)
from system.multi_agent.runners.base import RunnerContext

logger = logging.getLogger(__name__)

_ENV_VAR_RE = re.compile(r"\$\{([^}]+)\}")
_STREAM_LIMIT = 16 * 1024 * 1024  # 16 MiB per JSON-RPC line
_READ_ONLY_MUTATING_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)"
    r"(?:rm|mv|cp|chmod|chown|chgrp|mkdir|rmdir|touch|truncate|dd|tee|ln|unlink|install|"
    r"systemctl\s+(?:start|stop|restart|reload|enable|disable)|"
    r"kill|pkill|killall|"
    r"git\s+(?:add|commit|push|reset|checkout|merge|rebase|cherry-pick|clean|stash|apply)|"
    r"sed\s+-i|perl\s+-i|pip\s+install|npm\s+install|apt(?:-get)?\s+install)\b"
    r"|(?:^|[^0-9])>>?\s*(?!/dev/null\b)",
    re.IGNORECASE,
)


def _is_mutating_shell_command(command: Optional[str]) -> bool:
    cmd = str(command or "").strip()
    if not cmd:
        return False
    return bool(_READ_ONLY_MUTATING_CMD_RE.search(cmd))


def _expand_env_value(raw: str) -> str:
    return _ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), ""), raw)


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text") or "")
        if "text" in content and isinstance(content["text"], str):
            return content["text"]
        if "content" in content:
            return _extract_text_from_content(content["content"])
        return ""
    if isinstance(content, list):
        return "".join(_extract_text_from_content(item) for item in content)
    return ""


def _pick_permission_option(
    options: list[dict[str, Any]], *, allow: bool
) -> Optional[str]:
    preferred = (
        ("allow_once", "allow_always", "allow")
        if allow
        else ("reject_once", "reject_always", "reject", "deny")
    )
    for want in preferred:
        for opt in options:
            if not isinstance(opt, dict):
                continue
            kind = str(opt.get("kind") or "").strip().lower()
            opt_id = str(opt.get("optionId") or opt.get("id") or "").strip()
            if opt_id and (kind == want or kind.startswith(want)):
                return opt_id
    if allow and options:
        first = options[0]
        if isinstance(first, dict):
            return str(first.get("optionId") or first.get("id") or "").strip() or None
    return None


def _extract_acp_tool_call_details(
    tool_call: dict[str, Any], default_cwd: Path
) -> tuple[str, str, Optional[str], str, list[Any], dict[str, Any]]:
    """Extract normalized permission metadata from an ACP ``toolCall`` payload."""
    from agent_core.permissions.broker import PathGrant

    kind = str(tool_call.get("kind") or "other").strip().lower() or "other"
    title = str(tool_call.get("title") or "").strip()
    raw_input = tool_call.get("rawInput")

    command: Optional[str] = None
    cwd_str = str(default_cwd)
    paths: list[str] = []

    def _add_path(val: Any) -> None:
        p = str(val or "").strip()
        if p and p not in paths and len(paths) < 8:
            paths.append(p)

    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict):
                _add_path(loc.get("path"))
            elif isinstance(loc, str):
                _add_path(loc)

    if isinstance(raw_input, dict):
        for key in ("command", "CommandLine", "cmd", "script"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                command = val.strip()
                break
        for key in ("cwd", "Cwd", "workingDirectory"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                cwd_str = val.strip()
                break
        for key in (
            "path",
            "Path",
            "file_path",
            "filePath",
            "TargetFile",
            "AbsolutePath",
            "DirectoryPath",
            "SearchPath",
        ):
            _add_path(raw_input.get(key))

    if not command and kind == "execute" and title:
        command = title

    access_mode = "read" if kind in ("read", "search", "fetch") else "write"
    path_grants = [PathGrant(path_prefix=p, access_mode=access_mode) for p in paths]

    short_title = title if len(title) <= 160 else (title[:159] + "…")
    compact: dict[str, Any] = {}
    for k in ("toolCallId", "kind", "status"):
        if tool_call.get(k) is not None:
            compact[k] = tool_call[k]
    if short_title and short_title != (command or ""):
        compact["title"] = short_title
    if paths:
        compact["paths"] = paths
    if isinstance(raw_input, dict):
        trimmed_input: dict[str, Any] = {}
        for k, v in raw_input.items():
            # Avoid duplicating command (already sent verbatim in PermissionRequest.command)
            if command and str(k) in ("command", "CommandLine", "cmd", "script"):
                continue
            s = (
                v
                if isinstance(v, str)
                else json.dumps(v, ensure_ascii=False, default=str)
            )
            trimmed_input[str(k)] = s if len(s) <= 200 else (s[:199] + "…")
        if trimmed_input:
            compact["rawInput"] = trimmed_input
    elif isinstance(raw_input, str) and raw_input.strip() and raw_input.strip() != (command or ""):
        compact["rawInput"] = (
            raw_input if len(raw_input) <= 200 else (raw_input[:199] + "…")
        )

    return short_title, kind, command, cwd_str, path_grants, compact


def _format_permission_diagnostic(permission_events: list[dict[str, Any]]) -> str:
    denied = [e for e in permission_events if e.get("status") == "denied"]
    if not denied:
        return ""
    lines = [f"[ACP 子任务未返回正文；共有 {len(denied)} 条权限请求被拒绝]"]
    for item in denied[:6]:
        title = str(item.get("title") or item.get("kind") or "tool").strip()
        src = str(item.get("source") or "denied").strip()
        reason = str(item.get("reason") or "").strip()
        tail = f"（{src}: {reason[:200]}）" if reason else f"（{src}）"
        lines.append(f"- {title}{tail}")
    if len(denied) > 6:
        lines.append(f"- …其余 {len(denied) - 6} 条略")
    return "\n".join(lines)


def _build_history_recap_from_store(
    thread_store: Any,
    child_thread_id: str,
    *,
    max_turns: int = 6,
    max_chars: int = 4000,
) -> str:
    """Build a compact transcript recap from child Thread events when ACP session cannot resume."""
    try:
        events = thread_store.events_after(child_thread_id, 0)
    except Exception:
        return ""
    entries: list[str] = []
    for ev in events or []:
        kind = str(getattr(ev, "kind", "") or "")
        text = str(getattr(ev, "text", "") or "").strip()
        if not text:
            continue
        if kind == "user_message":
            entries.append(f"用户/父任务: {text[:600]}")
        elif kind == "assistant_message":
            entries.append(f"你此前的回复: {text[:800]}")
    if not entries:
        return ""
    recent = entries[-(max_turns * 2) :]
    joined = "\n\n".join(recent)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined


class _ACPSession:
    """Live JSON-RPC 2.0 over stdio session with one ACP subprocess."""

    def __init__(
        self,
        *,
        child_thread_id: str,
        child_session_id: str,
        agent_name: str,
        agent_cfg: ACPAgentConfig,
        cwd: Path,
        parent_session_id: str,
        approval_bypass: bool = False,
        approvals_reviewer: str = "user",
        feishu_chat_id: Optional[str] = None,
        config: Optional[Config] = None,
        os_user: Optional[str] = None,
        resume_session_id: Optional[str] = None,
        access_mode: Optional[str] = None,
        on_progress: Optional[Any] = None,
    ) -> None:
        self.child_thread_id = child_thread_id
        self.child_session_id = child_session_id
        self.agent_name = agent_name
        self.agent_cfg = agent_cfg
        self.remote_login: Optional[str] = (
            str(getattr(agent_cfg, "remote_login", None) or "").strip() or None
        )
        # 远程模式下 cwd 是远端机器路径，不能在 daemon 上 resolve（本机可能不存在）。
        self.cwd = cwd if self.remote_login else cwd.resolve()
        self.parent_session_id = parent_session_id
        self.approval_bypass = approval_bypass
        self.approvals_reviewer = (
            approvals_reviewer
            if approvals_reviewer in ("user", "auto_review")
            else "user"
        )
        self.feishu_chat_id = (feishu_chat_id or "").strip() or None
        self.config = config
        self.os_user = (os_user or "").strip() or None
        self.resume_session_id = (resume_session_id or "").strip() or None
        self.access_mode = (access_mode or "").strip() or None
        self._on_progress = on_progress
        self.resumed_session: bool = False

        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None
        self._idle_timer: Optional[asyncio.TimerHandle] = None
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}

        # 远程 ACP（protocol v6，remote worker 托管子进程）
        self._acp_id: str = f"acp-{child_thread_id[-8:]}-{uuid.uuid4().hex[:8]}"
        self._remote_alive: bool = False
        self._remote_conn: Any = None
        self._remote_queue: Optional[asyncio.Queue[tuple[str, Any]]] = None
        self._remote_reader_task: Optional[asyncio.Task[None]] = None
        self._remote_push_handlers: list[tuple[str, Any]] = []

        self.session_id: Optional[str] = None
        self.agent_capabilities: dict[str, Any] = {}
        self.closed: bool = False

        # Per-prompt collectors & review context refreshed on each send_prompt()
        self._review_snapshot: dict[str, Any] = {"user_message": "", "recent_tools": []}
        self._current_prompt: str = ""
        self._turn_seq: int = 0
        self._chunks: list[str] = []
        self._thoughts: list[str] = []
        self._tool_events: list[dict[str, Any]] = []
        self._permission_events: list[dict[str, Any]] = []
        self._plan_entries: list[Any] = []

    def update_turn_context(
        self,
        *,
        approval_bypass: bool,
        approvals_reviewer: str,
        feishu_chat_id: Optional[str],
        review_snapshot: Optional[dict[str, Any]] = None,
        config: Optional[Config] = None,
        access_mode: Optional[str] = None,
        on_progress: Optional[Any] = None,
        turn_seq: Optional[int] = None,
    ) -> None:
        """Refresh parent permission & review context before every turn (including warm reuse)."""
        self.approval_bypass = bool(approval_bypass)
        self.approvals_reviewer = (
            approvals_reviewer
            if approvals_reviewer in ("user", "auto_review")
            else "user"
        )
        if feishu_chat_id is not None:
            self.feishu_chat_id = (feishu_chat_id or "").strip() or None
        if isinstance(review_snapshot, dict):
            self._review_snapshot = review_snapshot
        if config is not None:
            self.config = config
        if access_mode is not None:
            self.access_mode = (access_mode or "").strip() or None
        self._on_progress = on_progress
        if turn_seq is not None and turn_seq > self._turn_seq:
            self._turn_seq = turn_seq - 1

    def _schedule_progress(self, current_tool: str = "", current_status: str = "") -> None:
        cb = self._on_progress
        if cb is None:
            return
        recent = [
            {
                "title": str(e.get("title") or e.get("kind") or e.get("type") or ""),
                "status": str(e.get("status") or ""),
            }
            for e in self._tool_events[-8:]
        ]
        payload: dict[str, Any] = {
            "phase": "running",
            "step_count": len(self._tool_events) + len(self._permission_events),
            "current_tool": current_tool,
            "current_status": current_status,
            "recent_tools": recent,
        }
        if self._plan_entries:
            payload["plan"] = list(self._plan_entries)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._emit_progress_safe(cb, payload))
        except RuntimeError:
            pass

    @staticmethod
    async def _emit_progress_safe(cb: Any, payload: dict[str, Any]) -> None:
        try:
            await cb(payload)
        except Exception:
            pass

    def is_alive(self) -> bool:
        if self.closed:
            return False
        if self.remote_login:
            return self._remote_alive
        return self._proc is not None and self._proc.returncode is None

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def touch_idle_timer(self, on_expire) -> None:
        self._cancel_idle_timer()
        ttl = max(10, int(self.agent_cfg.idle_timeout_seconds or 300))
        loop = asyncio.get_running_loop()
        self._idle_timer = loop.call_later(
            ttl, lambda: asyncio.create_task(on_expire(self.child_thread_id))
        )

    async def start(self) -> None:
        cmd = [str(part) for part in (self.agent_cfg.command or []) if str(part)]
        if not cmd:
            raise ValueError(f"ACP Agent {self.agent_name!r} 未配置 command")
        if self.remote_login:
            await self._start_remote(cmd)
        else:
            await self._start_local(cmd)

        init_res = await self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": True, "writeTextFile": True},
                    "terminal": False,
                },
                "clientInfo": {"name": "macchiatoBot", "version": "0.3.0"},
            },
            timeout=30.0,
        )
        if isinstance(init_res, dict):
            self.agent_capabilities = dict(init_res.get("agentCapabilities") or {})
            if self.agent_cfg.auth_method_id:
                await self.request(
                    "authenticate",
                    {"methodId": self.agent_cfg.auth_method_id},
                    timeout=30.0,
                )

        loaded = False
        if self.resume_session_id:
            caps = self.agent_capabilities or {}
            sess_caps = (
                caps.get("sessionCapabilities")
                or caps.get("session_capabilities")
                or {}
            )
            supports_resume = isinstance(sess_caps, dict) and "resume" in sess_caps
            supports_load = bool(
                caps.get("loadSession")
                or caps.get("load_session")
                or (isinstance(sess_caps, dict) and "load" in sess_caps)
            )
            for method_name, supported in (
                ("session/resume", supports_resume),
                ("session/load", supports_load),
            ):
                if not supported:
                    continue
                try:
                    res = await self.request(
                        method_name,
                        {
                            "sessionId": self.resume_session_id,
                            "cwd": str(self.cwd),
                            "mcpServers": [],
                        },
                        timeout=30.0,
                    )
                    returned_sid = (
                        str(res.get("sessionId") or "").strip()
                        if isinstance(res, dict)
                        else ""
                    )
                    self.session_id = returned_sid or self.resume_session_id
                    self.resumed_session = True
                    loaded = True
                    logger.info(
                        "ACP[%s] resumed session via %s: child=%s session_id=%s",
                        self.agent_name,
                        method_name,
                        self.child_thread_id,
                        self.session_id,
                    )
                    break
                except Exception as exc:
                    logger.info(
                        "ACP[%s] %s failed for session=%s, falling back: %s",
                        self.agent_name,
                        method_name,
                        self.resume_session_id,
                        exc,
                    )

        if not loaded:
            new_res = await self.request(
                "session/new",
                {"cwd": str(self.cwd), "mcpServers": []},
                timeout=30.0,
            )
            if not isinstance(new_res, dict) or not new_res.get("sessionId"):
                raise RuntimeError(f"ACP session/new 返回异常: {new_res!r}")
            self.session_id = str(new_res["sessionId"])
            self.resumed_session = False

    async def _start_local(self, cmd: list[str]) -> None:
        self.cwd.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        cfg_env = dict(self.agent_cfg.env or {})
        if "HOME" not in cfg_env and self.os_user:
            # Daemon runs with HOME=/root while CLI/bash logins for a Principal live in
            # that Principal's OS home (e.g. /home/m_principal_xxx/.claude, .codex, .gemini, agy).
            resolved_home: Optional[str] = None
            try:
                import pwd

                pw_dir = pwd.getpwnam(self.os_user).pw_dir
                if pw_dir and Path(pw_dir).is_dir():
                    resolved_home = pw_dir
            except (ImportError, KeyError, OSError):
                cand = Path(f"/home/{self.os_user}")
                if cand.is_dir():
                    resolved_home = str(cand)
            if resolved_home:
                env["HOME"] = resolved_home
        for k, v in cfg_env.items():
            env[str(k)] = _expand_env_value(str(v))

        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd),
            env=env,
            limit=_STREAM_LIMIT,
        )
        self._reader_task = asyncio.create_task(
            self._read_stdout_loop(),
            name=f"acp-stdout-{self.agent_name}-{self.child_thread_id[:8]}",
        )
        self._stderr_task = asyncio.create_task(
            self._drain_stderr_loop(),
            name=f"acp-stderr-{self.agent_name}-{self.child_thread_id[:8]}",
        )

    async def _start_remote(self, cmd: list[str]) -> None:
        """Spawn the ACP child on a connected macchiato-remote worker (protocol v6)."""
        from agent_core.remote.worker_registry import (
            PUSH_CONNECTION_LOST,
            get_remote_worker_registry,
        )
        from macchiato_remote.protocol import ACP_PUSH_EXIT, ACP_PUSH_FRAME

        login = self.remote_login or ""
        registry = get_remote_worker_registry()
        conn = await registry.get(login)
        if conn is None:
            raise RuntimeError(
                f"远程 ACP 宿主 {login!r} 未连接：请先在目标机器启动 macchiato-remote"
            )
        if not registry.worker_supports_acp(login):
            raise RuntimeError(
                f"远程 worker {login!r} 版本过旧（需要 protocol>=6，含 acp_spawn 能力）"
            )

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        acp_id = self._acp_id

        def _on_frame(payload: dict[str, Any]) -> None:
            if str(payload.get("acp_id") or "") != acp_id:
                return
            msg = payload.get("message")
            if isinstance(msg, dict):
                loop.call_soon_threadsafe(queue.put_nowait, ("frame", msg))

        def _on_exit(payload: dict[str, Any]) -> None:
            if str(payload.get("acp_id") or "") != acp_id:
                return
            loop.call_soon_threadsafe(
                queue.put_nowait, ("exit", payload.get("returncode"))
            )

        def _on_lost(payload: dict[str, Any]) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, ("lost", None))

        handlers = [
            (ACP_PUSH_FRAME, _on_frame),
            (ACP_PUSH_EXIT, _on_exit),
            (PUSH_CONNECTION_LOST, _on_lost),
        ]
        for msg_type, cb in handlers:
            conn.add_push_listener(msg_type, cb)
        self._remote_conn = conn
        self._remote_queue = queue
        self._remote_push_handlers = handlers

        env = {
            str(k): _expand_env_value(str(v))
            for k, v in (self.agent_cfg.env or {}).items()
        }
        try:
            result = await registry.acp_spawn(
                login=login,
                acp_id=acp_id,
                command=cmd,
                cwd=str(self.cwd),
                env=env,
            )
        except Exception:
            self._detach_remote_listeners()
            raise
        if not result.success:
            self._detach_remote_listeners()
            raise RuntimeError(
                f"远程 ACP spawn 失败 ({login}): {result.error or 'unknown'}"
            )
        self._remote_alive = True
        self._remote_reader_task = asyncio.create_task(
            self._read_remote_loop(),
            name=f"acp-remote-{self.agent_name}-{self.child_thread_id[:8]}",
        )

    def _detach_remote_listeners(self) -> None:
        conn = self._remote_conn
        for msg_type, cb in list(self._remote_push_handlers or []):
            try:
                if conn is not None:
                    conn.remove_push_listener(msg_type, cb)
            except Exception:
                pass
        self._remote_push_handlers = []
        self._remote_conn = None

    async def _read_remote_loop(self) -> None:
        queue = self._remote_queue
        if queue is None:
            return
        try:
            while True:
                kind, payload = await queue.get()
                if kind == "frame":
                    if isinstance(payload, dict):
                        await self._dispatch_stdout_message(payload)
                    continue
                if kind == "exit":
                    logger.info(
                        "ACP[%s] remote child exited rc=%s (child=%s)",
                        self.agent_name,
                        payload,
                        self.child_thread_id[:8],
                    )
                    self._remote_alive = False
                    self._detach_remote_listeners()
                    self._fail_pending(
                        RuntimeError(f"ACP 子进程 ({self.agent_name}) 已提前退出")
                    )
                    return
                if kind == "lost":
                    self._remote_alive = False
                    self._fail_pending(RuntimeError("远程 worker 连接断开"))
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "ACP[%s] remote reader crashed: %s",
                self.agent_name,
                exc,
                exc_info=True,
            )
            self._fail_pending(RuntimeError(f"ACP 远程读取失败: {exc}"))

    def _fail_pending(self, exc: BaseException) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)

    async def _send_json(self, payload: dict[str, Any]) -> None:
        if self.closed:
            raise RuntimeError("ACP 子进程未运行")
        if self.remote_login:
            if not self._remote_alive:
                raise RuntimeError("ACP 远程子进程未运行")
            from agent_core.remote.worker_registry import get_remote_worker_registry

            registry = get_remote_worker_registry()
            async with self._write_lock:
                res = await registry.acp_write(
                    login=self.remote_login,
                    acp_id=self._acp_id,
                    message=payload,
                )
            if not res.success:
                raise RuntimeError(f"ACP 远程写入失败: {res.error or 'unknown'}")
            return
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("ACP 子进程未运行")
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()

    async def request(
        self, method: str, params: dict[str, Any], *, timeout: float = 60.0
    ) -> Any:
        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                }
            )
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send_json(
            {"jsonrpc": "2.0", "method": method, "params": params}
        )

    async def send_prompt(
        self, prompt_text: str, *, timeout: float
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        if not self.session_id:
            raise RuntimeError("ACP session 尚未建立")
        self._cancel_idle_timer()
        self._turn_seq += 1
        self._current_prompt = prompt_text
        self._chunks = []
        self._thoughts = []
        self._tool_events = []
        self._permission_events = []
        self._plan_entries = []

        res = await self.request(
            "session/prompt",
            {
                "sessionId": self.session_id,
                "prompt": [{"type": "text", "text": prompt_text}],
            },
            timeout=timeout,
        )
        output = "".join(self._chunks).strip()
        stop_reason = (
            str(res.get("stopReason") or "end_turn")
            if isinstance(res, dict)
            else "end_turn"
        )
        # Some minimal ACP agents return text in prompt result directly
        if not output and isinstance(res, dict):
            fallback = _extract_text_from_content(
                res.get("content") or res.get("text") or res.get("output") or ""
            )
            if fallback:
                output = fallback.strip()
        meta: dict[str, Any] = {"stop_reason": stop_reason}
        if self._thoughts:
            meta["thought_summary"] = "".join(self._thoughts)[:1000]
        if self._plan_entries:
            meta["plan"] = list(self._plan_entries)
        if self._permission_events:
            meta["permission_decisions"] = list(self._permission_events)
        return output, list(self._tool_events), list(self._permission_events), meta

    async def cancel_turn(self) -> None:
        if self.session_id and self.is_alive():
            try:
                await self.notify(
                    "session/cancel", {"sessionId": self.session_id}
                )
            except Exception:
                logger.debug(
                    "ACP session/cancel notify failed for %s",
                    self.child_thread_id,
                    exc_info=True,
                )

    async def _read_stdout_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    logger.debug(
                        "ACP[%s] non-JSON stdout line ignored: %s",
                        self.agent_name,
                        text[:200],
                    )
                    continue
                if not isinstance(msg, dict):
                    continue
                await self._dispatch_stdout_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "ACP[%s] stdout reader crashed: %s", self.agent_name, exc, exc_info=True
            )
        finally:
            # Fail any still-pending RPC futures when subprocess exits
            self._fail_pending(
                RuntimeError(f"ACP 子进程 ({self.agent_name}) 已提前退出")
            )

    async def _dispatch_stdout_message(self, msg: dict[str, Any]) -> None:
        """Route one parsed ACP JSON-RPC message (local stdio or remote push)."""
        # 1. Response to one of our outbound requests
        if "id" in msg and "method" not in msg:
            req_id = msg.get("id")
            fut = self._pending.get(req_id) if isinstance(req_id, int) else None
            if fut is not None and not fut.done():
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    err_msg = (
                        f"ACP RPC error ({err.get('code')}): {err.get('message')}"
                        if isinstance(err, dict)
                        else str(err)
                    )
                    fut.set_exception(RuntimeError(err_msg))
                else:
                    fut.set_result(msg.get("result"))
            return

        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # 2. Agent -> Client notification (no id)
        if "id" not in msg:
            self._handle_notification(method, params)
            return

        # 3. Agent -> Client request (has both id and method)
        req_id = msg.get("id")
        asyncio.create_task(
            self._handle_incoming_request(req_id, method, params)
        )

    async def _drain_stderr_loop(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                raw = await self._proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    logger.debug("ACP[%s] stderr: %s", self.agent_name, line[:400])
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        update = params.get("update") if isinstance(params.get("update"), dict) else params
        kind = str(update.get("sessionUpdate") or update.get("type") or "").strip()
        if kind in ("agent_message_chunk", "agent_message"):
            chunk = _extract_text_from_content(update.get("content"))
            if chunk:
                self._chunks.append(chunk)
        elif kind in ("agent_thought_chunk", "thought"):
            chunk = _extract_text_from_content(update.get("content"))
            if chunk:
                self._thoughts.append(chunk)
        elif kind in ("tool_call", "tool_call_update"):
            ev = {
                "type": kind,
                "toolCallId": update.get("toolCallId"),
                "title": update.get("title") or update.get("name") or "",
                "kind": update.get("kind") or "",
                "status": update.get("status") or "",
            }
            self._tool_events.append(ev)
            self._schedule_progress(
                current_tool=str(ev["title"] or ev["kind"] or kind),
                current_status=str(ev["status"] or kind),
            )
        elif kind == "plan":
            entries = update.get("entries")
            if isinstance(entries, list):
                self._plan_entries = entries
                self._schedule_progress(current_tool="plan", current_status="updated")

    async def _handle_incoming_request(
        self, req_id: Any, method: str, params: dict[str, Any]
    ) -> None:
        try:
            if method == "session/request_permission":
                result = await self._handle_permission_request(params)
                await self._send_json(
                    {"jsonrpc": "2.0", "id": req_id, "result": result}
                )
            elif method == "fs/read_text_file":
                result = await self._handle_fs_read(params)
                await self._send_json(
                    {"jsonrpc": "2.0", "id": req_id, "result": result}
                )
            elif method == "fs/write_text_file":
                result = await self._handle_fs_write(params)
                await self._send_json(
                    {"jsonrpc": "2.0", "id": req_id, "result": result}
                )
            else:
                await self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32601,
                            "message": f"Method not supported by macchiatoBot ACP client: {method}",
                        },
                    }
                )
        except PermissionError as exc:
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32001, "message": str(exc)},
                }
            )
        except Exception as exc:
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                }
            )

    async def _review_permission_with_model(
        self,
        *,
        summary: str,
        kind: str,
        command: Optional[str],
        cwd_str: str,
        path_grants: list[Any],
        compact_details: dict[str, Any],
    ) -> tuple[bool, str]:
        from agent_core.permissions.auto_review import (
            _review_chat,
            bind_review_chat,
            reset_review_chat,
            review_request,
            set_review_chat,
        )
        from agent_core.permissions.broker import PermissionRequest

        cfg = self.config if self.config is not None else get_config()
        snapshot = dict(self._review_snapshot or {})
        existing_user = str(snapshot.get("user_message") or "").strip()
        task_note = (self._current_prompt or "").strip()
        if task_note:
            sub_line = f"用户委托给子 Agent ({self.agent_name}) 的任务: {task_note[:1200]}"
            snapshot["user_message"] = (
                f"{existing_user}\n{sub_line}" if existing_user else sub_line
            )
        if self.access_mode == "read_only":
            ro_line = "[只读模式约束] 当前子任务为 access_mode=read_only：只允许只读查看/查询命令，任何修改文件、写盘、删改状态或影响外部服务的动作必须 deny。"
            cur_u = str(snapshot.get("user_message") or "").strip()
            snapshot["user_message"] = f"{cur_u}\n{ro_line}" if cur_u else ro_line

        req = PermissionRequest(
            tool_name=f"acp:{self.agent_name}:{kind}",
            kind=f"acp_{kind}",
            summary=f"[ACP:{self.agent_name}] {summary}",
            details=compact_details,
            command=command,
            cwd=cwd_str,
            path_grants=path_grants,
            exec_ctx={
                "session_id": self.child_session_id,
                "turn_id": f"{self.child_thread_id}:t{self._turn_seq}",
                "approvals_reviewer": "auto_review",
                "review_snapshot": snapshot,
                "tool_purpose": summary,
            },
        )
        token = None
        if _review_chat.get() is None:
            token = set_review_chat(bind_review_chat(None, cfg))
        try:
            decision = await review_request(req, config=cfg)
            return bool(decision.allowed), str(decision.message or decision.note or "")
        except Exception as exc:
            logger.warning(
                "ACP[%s] auto_review error, denying: %s", self.agent_name, exc
            )
            return False, f"auto_review 异常: {exc}"
        finally:
            if token is not None:
                reset_review_chat(token)

    async def _handle_permission_request(
        self, params: dict[str, Any]
    ) -> dict[str, Any]:
        options = [
            o for o in (params.get("options") or []) if isinstance(o, dict)
        ]
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        title, kind, command, cwd_str, path_grants, compact_details = (
            _extract_acp_tool_call_details(tool_call, self.cwd)
        )
        summary = title or kind or f"ACP({self.agent_name}) 权限请求"
        policy = self.agent_cfg.permission_policy

        def _select(allow: bool, *, source: str, reason: str = "") -> dict[str, Any]:
            self._permission_events.append(
                {
                    "type": "permission_decision",
                    "toolCallId": tool_call.get("toolCallId"),
                    "title": summary,
                    "kind": kind,
                    "command": command or "",
                    "status": "approved" if allow else "denied",
                    "source": source,
                    "reason": reason,
                }
            )
            self._schedule_progress(
                current_tool=summary,
                current_status="approved" if allow else "denied",
            )
            opt_id = _pick_permission_option(options, allow=allow)
            if opt_id:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
            return {"outcome": {"outcome": "cancelled"}}

        if self.access_mode == "read_only":
            if kind in ("edit", "delete", "move", "write"):
                return _select(
                    False,
                    source="access_mode_read_only",
                    reason="只读模式 (access_mode=read_only) 禁止编辑/写入/删除操作",
                )
            if kind == "execute" and _is_mutating_shell_command(command):
                return _select(
                    False,
                    source="access_mode_read_only",
                    reason="只读模式 (access_mode=read_only) 禁止执行修改性命令",
                )

        if policy == "auto_approve":
            return _select(
                True,
                source="policy_auto_approve",
                reason="agent permission_policy=auto_approve",
            )

        if policy == "broker" and self.approval_bypass:
            return _select(
                True,
                source="approval_bypass",
                reason="parent approval_bypass_enabled=True",
            )

        if policy == "deny":
            return _select(
                False,
                source="policy_deny",
                reason="agent permission_policy=deny",
            )

        # policy == "broker": honor parent /auto (auto_review) before human wait_registry
        if self.approvals_reviewer == "auto_review":
            allowed, reason = await self._review_permission_with_model(
                summary=summary,
                kind=kind,
                command=command,
                cwd_str=cwd_str,
                path_grants=path_grants,
                compact_details=compact_details,
            )
            return _select(allowed, source="auto_review", reason=reason)

        # policy == "broker" with approvals_reviewer == "user": bridge into wait_registry
        try:
            from agent_core.permissions.wait_registry import (
                cancel_permission_wait,
                has_permission_notify_channel,
                notify_permission_pending,
                register_permission_wait,
            )

            feishu_cid = (self.feishu_chat_id or "").strip()
            if not has_permission_notify_channel(
                self.parent_session_id,
                feishu_chat_id=feishu_cid,
            ):
                logger.info(
                    "ACP[%s] permission denied fast (no reachable approval channel): parent=%s summary=%s",
                    self.agent_name,
                    self.parent_session_id,
                    summary[:120],
                )
                return _select(
                    False,
                    source="no_approval_channel",
                    reason="无活跃人工审批通道且无 feishu_chat_id（可切到自动审批/完全权限，或用 wait_subagent 保持审批通道在线）",
                )
            pid, fut = register_permission_wait()
            payload: dict[str, Any] = {
                "permission_id": pid,
                "kind": "acp_tool",
                "tool_name": f"acp:{self.agent_name}:{kind}",
                "summary": f"[ACP:{self.agent_name}] {summary}",
                "details": compact_details,
                "session_id": self.parent_session_id,
                "cwd": cwd_str,
                "timeout_seconds": 120.0,
            }
            if command:
                payload["command"] = command
            if path_grants:
                payload["path_grants"] = [g.to_payload() for g in path_grants]
                payload["path_prefix"] = path_grants[0].path_prefix
            if feishu_cid:
                payload["feishu_chat_id"] = feishu_cid
            notify_permission_pending(pid, payload)
            try:
                decision = await asyncio.wait_for(fut, timeout=120.0)
            except asyncio.TimeoutError:
                cancel_permission_wait(pid, reason="timeout")
                return _select(
                    False,
                    source="approval_timeout",
                    reason="等待人工批准超时 (120s)",
                )
            return _select(
                bool(decision.allowed),
                source="human",
                reason=str(
                    getattr(decision, "note", "")
                    or ("已批准" if decision.allowed else "已拒绝")
                ),
            )
        except Exception as exc:
            logger.warning(
                "ACP[%s] permission broker error, denying: %s", self.agent_name, exc
            )
            return _select(False, source="broker_error", reason=str(exc))

    def _resolve_jailed_path(self, raw_path: str) -> Path:
        raw = str(raw_path or "").strip()
        if not raw:
            raise ValueError("path 不能为空")
        cand = Path(raw)
        if not cand.is_absolute():
            cand = self.cwd / cand
        resolved = cand.resolve()
        if not resolved.is_relative_to(self.cwd):
            raise PermissionError(
                f"ACP 路径越界拒绝访问: {resolved} 不在工作区 {self.cwd} 内"
            )
        return resolved

    async def _handle_fs_read(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(params.get("path") or "")
        line = params.get("line")
        limit = params.get("limit")
        if self.remote_login:
            from agent_core.remote.worker_registry import get_remote_worker_registry

            registry = get_remote_worker_registry()
            res = await registry.acp_fs_read(
                login=self.remote_login,
                acp_id=self._acp_id,
                path=raw_path,
                line=int(line) if line is not None else None,
                limit=int(limit) if limit is not None else None,
            )
            if res.error:
                raise (
                    PermissionError(res.error)
                    if "越界" in res.error
                    else RuntimeError(res.error)
                )
            return {"content": res.content}
        target = self._resolve_jailed_path(raw_path)
        content = target.read_text(encoding="utf-8", errors="replace")
        if line is not None or limit is not None:
            lines = content.splitlines(keepends=True)
            start_idx = max(0, int(line) - 1) if line is not None else 0
            end_idx = (
                start_idx + max(0, int(limit))
                if limit is not None
                else len(lines)
            )
            content = "".join(lines[start_idx:end_idx])
        return {"content": content}

    async def _handle_fs_write(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.access_mode == "read_only":
            raise PermissionError("ACP 只读模式 (access_mode=read_only) 禁止写入文件")
        raw_path = str(params.get("path") or "")
        content = str(params.get("content") or "")
        if self.remote_login:
            from agent_core.remote.worker_registry import get_remote_worker_registry

            registry = get_remote_worker_registry()
            res = await registry.acp_fs_write(
                login=self.remote_login,
                acp_id=self._acp_id,
                path=raw_path,
                content=content,
            )
            if not res.success:
                err = res.error or "remote fs write failed"
                raise (
                    PermissionError(err) if "越界" in err else RuntimeError(err)
                )
            return {}
        target = self._resolve_jailed_path(raw_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {}

    async def close(self) -> None:
        self.closed = True
        self._cancel_idle_timer()
        if self.remote_login:
            await self._close_remote()
            return
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    self._proc.kill()
                    await self._proc.wait()
            except ProcessLookupError:
                pass
            except Exception:
                pass
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _close_remote(self) -> None:
        self._remote_alive = False
        task = self._remote_reader_task
        self._remote_reader_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            from agent_core.remote.worker_registry import get_remote_worker_registry

            registry = get_remote_worker_registry()
            if self.remote_login:
                await registry.acp_kill(login=self.remote_login, acp_id=self._acp_id)
        except Exception:
            logger.debug("ACP remote kill failed", exc_info=True)
        self._detach_remote_listeners()


class ACPRunner:
    """SubagentRunner backend delegating child Threads to external Zed ACP agents."""

    kind: RunnerKind = "acp"

    def __init__(self, *, config: Optional[Config] = None) -> None:
        self._config = config
        self._sessions: dict[str, _ACPSession] = {}

    def _cfg(self, ctx: Optional[RunnerContext] = None) -> Config:
        if ctx is not None and ctx.config is not None:
            return ctx.config
        if self._config is not None:
            return self._config
        return get_config()

    def _resolve_cwd(
        self, ctx: RunnerContext, agent_cfg: ACPAgentConfig
    ) -> Path:
        raw = (ctx.spec.cwd or "").strip() or (agent_cfg.default_cwd or "").strip()
        remote_login = str(getattr(agent_cfg, "remote_login", None) or "").strip()
        if remote_login:
            # 远程 ACP：cwd 是远端机器路径，不能在 daemon 上 expanduser/resolve。
            if raw:
                return Path(raw)
            try:
                from agent_core.remote.worker_registry import (
                    get_remote_worker_registry,
                )

                ws = get_remote_worker_registry().default_workspace_for(remote_login)
            except Exception:
                ws = None
            return Path(ws or "/")
        if raw:
            return Path(raw).expanduser().resolve()
        if ctx.caller_memory_dir:
            return Path(ctx.caller_memory_dir).expanduser().resolve().parent
        return Path.cwd().resolve()

    def _resolve_permission_prefs(
        self, ctx: RunnerContext, cfg: Config
    ) -> tuple[str, bool]:
        """Resolve parent session's ``(approvals_reviewer, approval_bypass_enabled)``."""
        prof = None
        if ctx.core_pool is not None:
            entry = ctx.core_pool.get_entry(ctx.parent_session_id)
            prof = getattr(entry, "profile", None) if entry is not None else None

        saved_reviewer: Optional[str] = None
        saved_bypass: Optional[bool] = None
        try:
            saved_reviewer, saved_bypass = ctx.thread_store.get_runtime_prefs(
                ctx.parent_thread_id
            )
        except Exception:
            pass

        bypass = bool(getattr(prof, "approval_bypass_enabled", False)) if prof is not None else False
        if not bypass and saved_bypass is True and prof is None:
            bypass = True

        reviewer = getattr(prof, "approvals_reviewer", None) if prof is not None else None
        if reviewer not in ("user", "auto_review") and saved_reviewer in ("user", "auto_review"):
            reviewer = saved_reviewer
        if reviewer not in ("user", "auto_review"):
            perms = getattr(cfg, "permissions", None)
            cand = str(getattr(perms, "approvals_reviewer", "user") or "user").strip()
            reviewer = cand if cand in ("user", "auto_review") else "user"
        return str(reviewer), bypass

    def _resolve_parent_review_snapshot(self, ctx: RunnerContext) -> dict[str, Any]:
        """Extract recent parent dialogue for LLM auto_review authorization context."""
        from agent_core.permissions.auto_review import build_review_snapshot

        if ctx.core_pool is not None:
            entry = ctx.core_pool.get_entry(ctx.parent_session_id)
            agent = getattr(entry, "agent", None) if entry is not None else None
            context = getattr(agent, "_context", None) if agent is not None else None
            msgs = getattr(context, "messages", None) if context is not None else None
            if isinstance(msgs, list) and msgs:
                return build_review_snapshot(msgs)
        try:
            state = ctx.thread_store.load_state(ctx.parent_thread_id)
            cp = getattr(state, "checkpoint", None)
            recent = getattr(cp, "recent_messages", None) if cp is not None else None
            if isinstance(recent, list) and recent:
                return build_review_snapshot(recent)
        except Exception:
            pass
        return {"user_message": "", "recent_tools": []}

    def _resolve_resume_session_id(self, ctx: RunnerContext) -> Optional[str]:
        raw = str((ctx.extra or {}).get("external_session_id") or "").strip()
        if raw:
            return raw
        try:
            meta = ctx.thread_store.get_thread(ctx.child_thread_id)
            if meta is not None and isinstance(meta.meta, dict):
                saved = str(meta.meta.get("external_session_id") or "").strip()
                if saved:
                    return saved
        except Exception:
            pass
        return None

    async def _expire_session(self, child_thread_id: str) -> None:
        sess = self._sessions.pop(child_thread_id, None)
        if sess is not None:
            await sess.close()

    async def _get_or_start_session(
        self,
        ctx: RunnerContext,
        agent_name: str,
        agent_cfg: ACPAgentConfig,
        *,
        cfg: Config,
        approvals_reviewer: str,
        approval_bypass: bool,
        access_mode: Optional[str] = None,
        resume_session_id: Optional[str] = None,
    ) -> tuple[_ACPSession, bool]:
        existing = self._sessions.get(ctx.child_thread_id)
        if existing is not None and existing.is_alive():
            return existing, True
        if existing is not None:
            self._sessions.pop(ctx.child_thread_id, None)
            await existing.close()

        cwd = self._resolve_cwd(ctx, agent_cfg)
        sess = _ACPSession(
            child_thread_id=ctx.child_thread_id,
            child_session_id=ctx.child_session_id,
            agent_name=agent_name,
            agent_cfg=agent_cfg,
            cwd=cwd,
            parent_session_id=ctx.parent_session_id,
            approval_bypass=approval_bypass,
            approvals_reviewer=approvals_reviewer,
            feishu_chat_id=ctx.feishu_chat_id,
            config=cfg,
            os_user=ctx.caller_os_user,
            resume_session_id=resume_session_id,
            access_mode=access_mode,
            on_progress=ctx.on_progress,
        )
        await sess.start()
        self._sessions[ctx.child_thread_id] = sess
        return sess, False

    async def _execute_prompt(
        self, ctx: RunnerContext, prompt_text: str, *, is_followup: bool = False
    ) -> SubagentOutcome:
        agent_name = (ctx.spec.agent_name or "").strip()
        cfg = self._cfg(ctx)
        agent_cfg = cfg.multi_agent.acp_agents.get(agent_name)
        if agent_cfg is None or not agent_cfg.enabled:
            return SubagentOutcome(
                status="failed",
                error=f"ACP Agent {agent_name!r} 未配置或未启用",
            )

        timeout_s = float(
            ctx.spec.timeout_seconds
            if ctx.spec.timeout_seconds is not None and ctx.spec.timeout_seconds > 0
            else agent_cfg.timeout_seconds
        )
        endpoint_label = f"acp:{agent_name}"
        approvals_reviewer, approval_bypass = self._resolve_permission_prefs(ctx, cfg)
        review_snapshot = self._resolve_parent_review_snapshot(ctx)
        resume_sid = self._resolve_resume_session_id(ctx) if is_followup else None
        effective_access_mode = (
            (ctx.spec.access_mode or "").strip()
            or (getattr(agent_cfg, "default_access_mode", None) or "").strip()
            or None
        )

        sess: Optional[_ACPSession] = None
        try:
            sess, reused_warm = await self._get_or_start_session(
                ctx,
                agent_name,
                agent_cfg,
                cfg=cfg,
                approvals_reviewer=approvals_reviewer,
                approval_bypass=approval_bypass,
                access_mode=effective_access_mode,
                resume_session_id=resume_sid,
            )
            saved_turn_count: Optional[int] = None
            try:
                tmeta = ctx.thread_store.get_thread(ctx.child_thread_id)
                if tmeta is not None and isinstance(tmeta.meta, dict):
                    tc = int(tmeta.meta.get("turn_count") or 0)
                    if tc > 0:
                        saved_turn_count = tc
            except Exception:
                pass
            sess.update_turn_context(
                approval_bypass=approval_bypass,
                approvals_reviewer=approvals_reviewer,
                feishu_chat_id=ctx.feishu_chat_id,
                review_snapshot=review_snapshot,
                config=cfg,
                access_mode=effective_access_mode,
                on_progress=ctx.on_progress,
                turn_seq=saved_turn_count,
            )

            wire_prompt = prompt_text
            if is_followup and not reused_warm and not sess.resumed_session:
                recap = _build_history_recap_from_store(
                    ctx.thread_store, ctx.child_thread_id
                )
                if recap:
                    wire_prompt = (
                        "[此前对话记录（ACP 子进程已重启且不支持原生会话恢复，供续接上下文）]\n"
                        f"{recap}\n\n"
                        f"[本轮追问]\n{prompt_text}"
                    )

            output_text, tool_events, permission_events, meta = await sess.send_prompt(
                wire_prompt, timeout=timeout_s
            )
            sess.touch_idle_timer(self._expire_session)

            if not output_text and permission_events:
                output_text = _format_permission_diagnostic(permission_events)

            # Commit turn transcript into child Thread for unified persistence & search
            events: list[NewEvent] = [
                NewEvent(
                    kind="user_message",
                    role="user",
                    text=prompt_text,
                    payload={"content": prompt_text, "runner": "acp", "agent": agent_name},
                    author_ref=ctx.owner_ref,
                )
            ]
            for te in tool_events:
                events.append(
                    NewEvent(
                        kind="tool_trace",
                        role="tool",
                        text=f"[{te.get('status') or te.get('type')}] {te.get('title') or te.get('kind')}",
                        payload=te,
                        author_ref=endpoint_label,
                    )
                )
            for pe in permission_events:
                reason_tail = f" ({pe.get('source')}: {pe.get('reason')})" if pe.get("reason") else f" ({pe.get('source')})"
                events.append(
                    NewEvent(
                        kind="tool_trace",
                        role="tool",
                        text=f"[permission:{pe.get('status')}] {pe.get('title') or pe.get('kind')}{reason_tail}",
                        payload=pe,
                        author_ref=endpoint_label,
                    )
                )
            events.append(
                NewEvent(
                    kind="assistant_message",
                    role="assistant",
                    text=output_text,
                    payload={"content": output_text, "runner": "acp", "agent": agent_name, **meta},
                    author_ref=endpoint_label,
                )
            )
            prior_recent: list[dict[str, Any]] = []
            try:
                st = ctx.thread_store.load_state(ctx.child_thread_id)
                cp = getattr(st, "checkpoint", None)
                if cp is not None and isinstance(cp.recent_messages, list):
                    prior_recent = list(cp.recent_messages[-18:])
            except Exception:
                prior_recent = []
            prior_recent.extend(
                [
                    {"role": "user", "content": prompt_text},
                    {"role": "assistant", "content": output_text},
                ]
            )
            ctx.thread_store.append_external_turn(
                ctx.child_thread_id,
                input_text=prompt_text,
                events=events,
                checkpoint=ThreadCheckpoint(
                    thread_id=ctx.child_thread_id,
                    recent_messages=prior_recent[-20:],
                ),
                kind="subagent",
                channel_id="acp",
                endpoint_id=agent_name,
                author_ref=ctx.owner_ref,
            )

            stop_reason = str(meta.get("stop_reason") or "end_turn")
            if stop_reason == "cancelled":
                return SubagentOutcome(
                    status="cancelled",
                    output_text=output_text,
                    error="ACP session cancelled",
                    external_session_id=sess.session_id,
                    external_endpoint=endpoint_label,
                    metadata=meta,
                )

            artifacts: list[SubagentArtifact] = []
            if meta.get("plan"):
                artifacts.append(
                    SubagentArtifact(
                        name="acp_plan.json",
                        mime_type="application/json",
                        data=meta["plan"],
                    )
                )
            return SubagentOutcome(
                status="completed",
                output_text=output_text,
                artifacts=artifacts,
                external_session_id=sess.session_id,
                external_endpoint=endpoint_label,
                metadata=meta,
            )
        except (TimeoutError, asyncio.TimeoutError):
            if sess is not None:
                await sess.cancel_turn()
                await self._expire_session(ctx.child_thread_id)
            return SubagentOutcome(
                status="failed",
                error=f"ACP Agent {agent_name!r} 执行超时 ({int(timeout_s)}s)",
                external_session_id=sess.session_id if sess else resume_sid,
                external_endpoint=endpoint_label,
            )
        except asyncio.CancelledError:
            if sess is not None:
                await sess.cancel_turn()
                await self._expire_session(ctx.child_thread_id)
            raise
        except Exception as exc:
            logger.warning(
                "ACPRunner[%s] child=%s failed: %s",
                agent_name,
                ctx.child_thread_id,
                exc,
                exc_info=True,
            )
            await self._expire_session(ctx.child_thread_id)
            return SubagentOutcome(
                status="failed",
                error=str(exc),
                external_session_id=sess.session_id if sess else resume_sid,
                external_endpoint=endpoint_label,
            )

    async def run(self, ctx: RunnerContext) -> SubagentOutcome:
        parts = []
        if ctx.spec.context and ctx.spec.context.strip():
            parts.append(f"Context:\n{ctx.spec.context.strip()}\n")
        parts.append(ctx.spec.task.strip())
        return await self._execute_prompt(ctx, "\n".join(parts), is_followup=False)

    async def send_followup(
        self, ctx: RunnerContext, message: str
    ) -> SubagentOutcome:
        return await self._execute_prompt(ctx, message.strip(), is_followup=True)

    async def cancel(self, child_thread_id: str) -> bool:
        sess = self._sessions.get(child_thread_id)
        if sess is None:
            return False
        await sess.cancel_turn()
        await self._expire_session(child_thread_id)
        return True

    async def describe_agents(
        self, *, caller_role: str = "admin"
    ) -> list[ExternalAgentInfo]:
        role = (caller_role or "user").strip().lower()
        cfg = self._cfg()
        out: list[ExternalAgentInfo] = []
        for name, acp_cfg in sorted(cfg.multi_agent.acp_agents.items()):
            if not acp_cfg.enabled:
                continue
            allowed = [str(r).strip().lower() for r in (acp_cfg.allowed_roles or [])]
            if "*" not in allowed and role not in allowed:
                continue
            cmd_preview = " ".join(acp_cfg.command[:3]) if acp_cfg.command else ""
            out.append(
                ExternalAgentInfo(
                    name=name,
                    runner="acp",
                    description=acp_cfg.description or f"ACP agent ({cmd_preview})",
                    enabled=acp_cfg.enabled,
                    allowed_roles=list(acp_cfg.allowed_roles),
                    endpoint=(
                        f"remote:{acp_cfg.remote_login}:{cmd_preview}"
                        if getattr(acp_cfg, "remote_login", None)
                        else f"stdio:{cmd_preview}"
                    ),
                    capabilities={
                        "protocol": "zed-acp",
                        "permission_policy": acp_cfg.permission_policy,
                        "multi_turn": True,
                        **(
                            {"remote_login": acp_cfg.remote_login}
                            if getattr(acp_cfg, "remote_login", None)
                            else {}
                        ),
                    },
                )
            )
        return out

    async def close(self) -> None:
        for tid in list(self._sessions):
            await self._expire_session(tid)
