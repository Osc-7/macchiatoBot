"""ACP (Zed Agent Client Protocol) stdio host for the remote worker.

The daemon spawns ACP child processes through ``acp_spawn`` and feeds them
JSON-RPC lines via ``acp_write``; this host reads the child's stdout and pushes
every parsed JSON-RPC message back as an unsolicited ``acp_frame`` event, plus
an ``acp_exit`` event when the child terminates.

Keep this module free of ``agent_core`` imports: it ships in the standalone
``macchiato-remote`` package.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional

from macchiato_remote.protocol import (
    ACP_PUSH_EXIT,
    ACP_PUSH_FRAME,
    RemoteAcpFsReadRequest,
    RemoteAcpFsReadResult,
    RemoteAcpFsWriteRequest,
    RemoteAcpFsWriteResult,
    RemoteAcpKillRequest,
    RemoteAcpKillResult,
    RemoteAcpSpawnRequest,
    RemoteAcpSpawnResult,
    RemoteAcpWriteRequest,
    RemoteAcpWriteResult,
)

logger = logging.getLogger(__name__)

# 与 daemon 侧 acp_runner._STREAM_LIMIT 保持一致：单行 JSON-RPC 最大 16 MiB。
_ACP_STREAM_LIMIT = 16 * 1024 * 1024
_ACP_KILL_GRACE_SECONDS = 3.0

EmitPush = Callable[[str, Dict[str, Any]], Awaitable[None]]


@dataclass
class _AcpChild:
    acp_id: str
    proc: asyncio.subprocess.Process
    cwd: Optional[str] = None
    reader_task: Optional[asyncio.Task[None]] = None
    stderr_task: Optional[asyncio.Task[None]] = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def alive(self) -> bool:
        return self.proc.returncode is None


class RemoteAcpHost:
    """Host ACP stdio child processes and bridge their JSON-RPC lines."""

    def __init__(self, emit: Optional[EmitPush] = None) -> None:
        self._emit = emit
        self._children: Dict[str, _AcpChild] = {}

    def set_emit(self, emit: Optional[EmitPush]) -> None:
        self._emit = emit

    def __len__(self) -> int:
        return len(self._children)

    async def _push(self, msg_type: str, payload: Dict[str, Any]) -> None:
        cb = self._emit
        if cb is None:
            return
        try:
            await cb(msg_type, payload)
        except Exception:
            logger.debug("acp push failed type=%s", msg_type, exc_info=True)

    async def spawn(self, req: RemoteAcpSpawnRequest) -> RemoteAcpSpawnResult:
        acp_id = (req.acp_id or "").strip()
        if not acp_id:
            return RemoteAcpSpawnResult(
                request_id=req.request_id, error="MISSING_ACP_ID"
            )
        command = [str(part) for part in (req.command or []) if str(part)]
        if not command:
            return RemoteAcpSpawnResult(
                request_id=req.request_id, acp_id=acp_id, error="EMPTY_COMMAND"
            )

        old = self._children.pop(acp_id, None)
        if old is not None:
            await self._terminate(old)

        env = dict(os.environ)
        for key, value in (req.env or {}).items():
            env[str(key)] = str(value)
        cwd = (req.cwd or "").strip() or None
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
                limit=_ACP_STREAM_LIMIT,
            )
        except Exception as exc:
            logger.warning("acp spawn failed acp_id=%s: %s", acp_id, exc)
            return RemoteAcpSpawnResult(
                request_id=req.request_id,
                acp_id=acp_id,
                error=f"SPAWN_FAILED: {exc}",
            )

        child = _AcpChild(acp_id=acp_id, proc=proc, cwd=cwd)
        child.reader_task = asyncio.create_task(
            self._read_stdout_loop(child), name=f"acp-stdout-{acp_id}"
        )
        child.stderr_task = asyncio.create_task(
            self._drain_stderr_loop(child), name=f"acp-stderr-{acp_id}"
        )
        self._children[acp_id] = child
        logger.info(
            "acp spawned acp_id=%s pid=%s cwd=%s cmd=%s",
            acp_id,
            proc.pid,
            cwd,
            command[:3],
        )
        return RemoteAcpSpawnResult(
            request_id=req.request_id,
            acp_id=acp_id,
            success=True,
            pid=proc.pid,
        )

    async def write(self, req: RemoteAcpWriteRequest) -> RemoteAcpWriteResult:
        acp_id = (req.acp_id or "").strip()
        child = self._children.get(acp_id)
        if child is None:
            return RemoteAcpWriteResult(
                request_id=req.request_id, acp_id=acp_id, error="ACP_NOT_FOUND"
            )
        if child.proc.stdin is None or not child.alive():
            return RemoteAcpWriteResult(
                request_id=req.request_id, acp_id=acp_id, error="ACP_NOT_RUNNING"
            )
        message = req.message if isinstance(req.message, dict) else {}
        try:
            line = json.dumps(message, ensure_ascii=False) + "\n"
            async with child.write_lock:
                child.proc.stdin.write(line.encode("utf-8"))
                await child.proc.stdin.drain()
        except Exception as exc:
            return RemoteAcpWriteResult(
                request_id=req.request_id,
                acp_id=acp_id,
                error=f"WRITE_FAILED: {exc}",
            )
        return RemoteAcpWriteResult(
            request_id=req.request_id, acp_id=acp_id, success=True
        )

    async def kill(self, req: RemoteAcpKillRequest) -> RemoteAcpKillResult:
        acp_id = (req.acp_id or "").strip()
        child = self._children.pop(acp_id, None)
        if child is not None:
            await self._terminate(child)
        return RemoteAcpKillResult(
            request_id=req.request_id, acp_id=acp_id, success=True
        )

    def _resolve_in_workspace(self, child: _AcpChild, raw_path: str) -> str:
        path = (raw_path or "").strip()
        if not path:
            raise ValueError("path 不能为空")
        base = child.cwd or ""
        if not os.path.isabs(path):
            path = os.path.join(base or os.getcwd(), path)
        real = os.path.realpath(path)
        if base:
            base_real = os.path.realpath(base)
            if not (real == base_real or real.startswith(base_real + os.sep)):
                raise PermissionError(
                    f"ACP 路径越界拒绝访问: {real} 不在工作区 {base_real} 内"
                )
        return real

    async def fs_read(self, req: RemoteAcpFsReadRequest) -> RemoteAcpFsReadResult:
        child = self._children.get((req.acp_id or "").strip())
        if child is None:
            return RemoteAcpFsReadResult(
                request_id=req.request_id, error="ACP_NOT_FOUND"
            )
        try:
            target = self._resolve_in_workspace(child, req.path)
            with open(target, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
            if req.line is not None or req.limit is not None:
                lines = content.splitlines(keepends=True)
                start_idx = max(0, int(req.line) - 1) if req.line is not None else 0
                end_idx = (
                    start_idx + max(0, int(req.limit))
                    if req.limit is not None
                    else len(lines)
                )
                content = "".join(lines[start_idx:end_idx])
        except Exception as exc:
            return RemoteAcpFsReadResult(request_id=req.request_id, error=str(exc))
        return RemoteAcpFsReadResult(request_id=req.request_id, content=content)

    async def fs_write(self, req: RemoteAcpFsWriteRequest) -> RemoteAcpFsWriteResult:
        child = self._children.get((req.acp_id or "").strip())
        if child is None:
            return RemoteAcpFsWriteResult(
                request_id=req.request_id, error="ACP_NOT_FOUND"
            )
        try:
            target = self._resolve_in_workspace(child, req.path)
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(req.content or "")
        except Exception as exc:
            return RemoteAcpFsWriteResult(
                request_id=req.request_id, error=str(exc)
            )
        return RemoteAcpFsWriteResult(request_id=req.request_id, success=True)

    async def shutdown_all(self) -> None:
        children = list(self._children.values())
        self._children.clear()
        for child in children:
            try:
                await self._terminate(child)
            except Exception:
                logger.debug("acp terminate failed", exc_info=True)

    async def _read_stdout_loop(self, child: _AcpChild) -> None:
        proc = child.proc
        assert proc.stdout is not None
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except json.JSONDecodeError:
                    logger.debug(
                        "acp[%s] non-JSON stdout line ignored: %s",
                        child.acp_id,
                        text[:200],
                    )
                    continue
                if not isinstance(message, dict):
                    continue
                await self._push(
                    ACP_PUSH_FRAME, {"acp_id": child.acp_id, "message": message}
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(
                "acp[%s] stdout reader crashed: %s", child.acp_id, exc, exc_info=True
            )

        try:
            returncode = await proc.wait()
        except Exception:
            returncode = None
        if self._children.get(child.acp_id) is child:
            self._children.pop(child.acp_id, None)
        await self._push(
            ACP_PUSH_EXIT, {"acp_id": child.acp_id, "returncode": returncode}
        )

    async def _drain_stderr_loop(self, child: _AcpChild) -> None:
        proc = child.proc
        assert proc.stderr is not None
        try:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    logger.debug("acp[%s] stderr: %s", child.acp_id, line[:400])
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _terminate(self, child: _AcpChild) -> None:
        proc = child.proc
        try:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(
                        proc.wait(), timeout=_ACP_KILL_GRACE_SECONDS
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
        except ProcessLookupError:
            pass
        except Exception:
            pass
        tasks = [t for t in (child.reader_task, child.stderr_task) if t is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
