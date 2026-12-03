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


class _ACPSession:
    """Live JSON-RPC 2.0 over stdio session with one ACP subprocess."""

    def __init__(
        self,
        *,
        child_thread_id: str,
        agent_name: str,
        agent_cfg: ACPAgentConfig,
        cwd: Path,
        parent_session_id: str,
        approval_bypass: bool = False,
        os_user: Optional[str] = None,
    ) -> None:
        self.child_thread_id = child_thread_id
        self.agent_name = agent_name
        self.agent_cfg = agent_cfg
        self.cwd = cwd.resolve()
        self.parent_session_id = parent_session_id
        self.approval_bypass = approval_bypass
        self.os_user = (os_user or "").strip() or None

        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None
        self._idle_timer: Optional[asyncio.TimerHandle] = None
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}

        self.session_id: Optional[str] = None
        self.agent_capabilities: dict[str, Any] = {}
        self.closed: bool = False

        # Per-prompt collectors reset on each send_prompt()
        self._chunks: list[str] = []
        self._thoughts: list[str] = []
        self._tool_events: list[dict[str, Any]] = []
        self._plan_entries: list[Any] = []

    def is_alive(self) -> bool:
        return (
            not self.closed
            and self._proc is not None
            and self._proc.returncode is None
        )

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

        new_res = await self.request(
            "session/new",
            {"cwd": str(self.cwd), "mcpServers": []},
            timeout=30.0,
        )
        if not isinstance(new_res, dict) or not new_res.get("sessionId"):
            raise RuntimeError(f"ACP session/new 返回异常: {new_res!r}")
        self.session_id = str(new_res["sessionId"])

    async def _send_json(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self.closed:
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
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
        if not self.session_id:
            raise RuntimeError("ACP session 尚未建立")
        self._cancel_idle_timer()
        self._chunks = []
        self._thoughts = []
        self._tool_events = []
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
        return output, list(self._tool_events), meta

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
                    continue

                method = str(msg.get("method") or "")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

                # 2. Agent -> Client notification (no id)
                if "id" not in msg:
                    self._handle_notification(method, params)
                    continue

                # 3. Agent -> Client request (has both id and method)
                req_id = msg.get("id")
                asyncio.create_task(
                    self._handle_incoming_request(req_id, method, params)
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "ACP[%s] stdout reader crashed: %s", self.agent_name, exc, exc_info=True
            )
        finally:
            # Fail any still-pending RPC futures when subprocess exits
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(
                        RuntimeError(f"ACP 子进程 ({self.agent_name}) 已提前退出")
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
            self._tool_events.append(
                {
                    "type": kind,
                    "toolCallId": update.get("toolCallId"),
                    "title": update.get("title") or update.get("name") or "",
                    "kind": update.get("kind") or "",
                    "status": update.get("status") or "",
                }
            )
        elif kind == "plan":
            entries = update.get("entries")
            if isinstance(entries, list):
                self._plan_entries = entries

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
                result = self._handle_fs_read(params)
                await self._send_json(
                    {"jsonrpc": "2.0", "id": req_id, "result": result}
                )
            elif method == "fs/write_text_file":
                result = self._handle_fs_write(params)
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

    async def _handle_permission_request(
        self, params: dict[str, Any]
    ) -> dict[str, Any]:
        options = [
            o for o in (params.get("options") or []) if isinstance(o, dict)
        ]
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        summary = str(
            tool_call.get("title")
            or tool_call.get("kind")
            or f"ACP({self.agent_name}) 权限请求"
        )
        policy = self.agent_cfg.permission_policy

        if policy == "auto_approve" or (policy == "broker" and self.approval_bypass):
            opt_id = _pick_permission_option(options, allow=True)
            if opt_id:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
            return {"outcome": {"outcome": "cancelled"}}

        if policy == "deny":
            opt_id = _pick_permission_option(options, allow=False)
            if opt_id:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
            return {"outcome": {"outcome": "cancelled"}}

        # policy == "broker": bridge into macchiatoBot's wait_registry
        try:
            from agent_core.permissions.wait_registry import (
                cancel_permission_wait,
                has_permission_notify_channel,
                notify_permission_pending,
                register_permission_wait,
            )

            if not has_permission_notify_channel(self.parent_session_id):
                opt_id = _pick_permission_option(options, allow=False)
                return (
                    {"outcome": {"outcome": "selected", "optionId": opt_id}}
                    if opt_id
                    else {"outcome": {"outcome": "cancelled"}}
                )
            pid, fut = register_permission_wait()
            payload = {
                "permission_id": pid,
                "kind": "acp_tool",
                "summary": f"[ACP:{self.agent_name}] {summary}",
                "details": tool_call,
                "session_id": self.parent_session_id,
                "timeout_seconds": 120.0,
            }
            notify_permission_pending(pid, payload)
            try:
                decision = await asyncio.wait_for(fut, timeout=120.0)
            except asyncio.TimeoutError:
                cancel_permission_wait(pid, reason="timeout")
                opt_id = _pick_permission_option(options, allow=False)
                return (
                    {"outcome": {"outcome": "selected", "optionId": opt_id}}
                    if opt_id
                    else {"outcome": {"outcome": "cancelled"}}
                )
            opt_id = _pick_permission_option(options, allow=bool(decision.allowed))
            if opt_id:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
            return {"outcome": {"outcome": "cancelled"}}
        except Exception as exc:
            logger.warning(
                "ACP[%s] permission broker error, denying: %s", self.agent_name, exc
            )
            opt_id = _pick_permission_option(options, allow=False)
            if opt_id:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
            return {"outcome": {"outcome": "cancelled"}}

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

    def _handle_fs_read(self, params: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_jailed_path(str(params.get("path") or ""))
        content = target.read_text(encoding="utf-8", errors="replace")
        line = params.get("line")
        limit = params.get("limit")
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

    def _handle_fs_write(self, params: dict[str, Any]) -> dict[str, Any]:
        target = self._resolve_jailed_path(str(params.get("path") or ""))
        content = str(params.get("content") or "")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {}

    async def close(self) -> None:
        self.closed = True
        self._cancel_idle_timer()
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
        if raw:
            return Path(raw).expanduser().resolve()
        if ctx.caller_memory_dir:
            return Path(ctx.caller_memory_dir).expanduser().resolve().parent
        return Path.cwd().resolve()

    def _resolve_approval_bypass(self, ctx: RunnerContext) -> bool:
        if ctx.core_pool is None:
            return False
        entry = ctx.core_pool.get_entry(ctx.parent_session_id)
        prof = getattr(entry, "profile", None) if entry is not None else None
        return bool(getattr(prof, "approval_bypass_enabled", False))

    async def _expire_session(self, child_thread_id: str) -> None:
        sess = self._sessions.pop(child_thread_id, None)
        if sess is not None:
            await sess.close()

    async def _get_or_start_session(
        self, ctx: RunnerContext, agent_name: str, agent_cfg: ACPAgentConfig
    ) -> _ACPSession:
        existing = self._sessions.get(ctx.child_thread_id)
        if existing is not None and existing.is_alive():
            return existing
        if existing is not None:
            self._sessions.pop(ctx.child_thread_id, None)
            await existing.close()

        cwd = self._resolve_cwd(ctx, agent_cfg)
        sess = _ACPSession(
            child_thread_id=ctx.child_thread_id,
            agent_name=agent_name,
            agent_cfg=agent_cfg,
            cwd=cwd,
            parent_session_id=ctx.parent_session_id,
            approval_bypass=self._resolve_approval_bypass(ctx),
            os_user=ctx.caller_os_user,
        )
        await sess.start()
        self._sessions[ctx.child_thread_id] = sess
        return sess

    async def _execute_prompt(
        self, ctx: RunnerContext, prompt_text: str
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
        sess: Optional[_ACPSession] = None
        try:
            sess = await self._get_or_start_session(ctx, agent_name, agent_cfg)
            output_text, tool_events, meta = await sess.send_prompt(
                prompt_text, timeout=timeout_s
            )
            sess.touch_idle_timer(self._expire_session)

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
            events.append(
                NewEvent(
                    kind="assistant_message",
                    role="assistant",
                    text=output_text,
                    payload={"content": output_text, "runner": "acp", "agent": agent_name, **meta},
                    author_ref=endpoint_label,
                )
            )
            ctx.thread_store.append_external_turn(
                ctx.child_thread_id,
                input_text=prompt_text,
                events=events,
                checkpoint=ThreadCheckpoint(
                    thread_id=ctx.child_thread_id,
                    recent_messages=[
                        {"role": "user", "content": prompt_text},
                        {"role": "assistant", "content": output_text},
                    ],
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
                external_session_id=sess.session_id if sess else None,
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
                external_session_id=sess.session_id if sess else None,
                external_endpoint=endpoint_label,
            )

    async def run(self, ctx: RunnerContext) -> SubagentOutcome:
        parts = []
        if ctx.spec.context and ctx.spec.context.strip():
            parts.append(f"Context:\n{ctx.spec.context.strip()}\n")
        parts.append(ctx.spec.task.strip())
        return await self._execute_prompt(ctx, "\n".join(parts))

    async def send_followup(
        self, ctx: RunnerContext, message: str
    ) -> SubagentOutcome:
        return await self._execute_prompt(ctx, message.strip())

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
                    endpoint=f"stdio:{cmd_preview}",
                    capabilities={
                        "protocol": "zed-acp",
                        "permission_policy": acp_cfg.permission_policy,
                        "multi_turn": True,
                    },
                )
            )
        return out

    async def close(self) -> None:
        for tid in list(self._sessions):
            await self._expire_session(tid)
