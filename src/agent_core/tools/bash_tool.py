"""
BashTool -- 持久化 bash 会话工具。

绑定到 AgentCore 的 BashRuntime，作为 meta tool 在 AgentCore.__init__ 中自注册
（与 search_tools / call_tool 同模式）。

对 LLM 暴露的核心参数：
  - command (string): 要执行的命令
  - wait_window_ms (number): 同步前台等待窗口（毫秒）
  - wait_for_completion (bool): 是否忽略前台窗口并持续等待到完成
  - hard_timeout_seconds / timeout (number): 任务硬超时（秒，timeout 为兼容参数）
  - restart (bool): 是否重启 bash 会话
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional

from agent_core.permissions.broker import (
    PathGrant,
    PermissionBroker,
    PermissionBrokerResult,
    PermissionRequest,
)
from agent_core.tools.base import BaseTool, ToolDefinition, ToolParameter, ToolResult
from agent_core.tools.bash_job_notify import (
    register_local_job,
    register_remote_job,
    suppress_job_notification,
)
from macchiato_remote.protocol import REMOTE_WORKSPACE_MOUNT

if TYPE_CHECKING:
    from agent_core.bash_runtime import BashRuntime
    from agent_core.bash_security import BashSecurity, SecurityVerdict
    from agent_core.kernel_interface.profile import CoreProfile


class BashTool(BaseTool):
    """
    持久化 bash 会话工具，绑定到当前 AgentCore。

    每个 AgentCore 拥有独立的 BashRuntime 实例，命令在同一 bash
    进程中执行，环境变量、工作目录等在整个会话期间保持。
    """

    def __init__(
        self,
        bash: "BashRuntime",
        security: "BashSecurity",
    ) -> None:
        self._bash = bash
        self._security = security
        self._sleep_timeout_pattern = re.compile(
            r"(?<![\w./-])sleep\s+([0-9]*\.?[0-9]+)\s*([smhd]?)\b",
            re.IGNORECASE,
        )
        self._default_wait_window_ms = 30_000
        self._max_inferred_foreground_wait_seconds = 600.0
        # (session_id, job_id) -> (monotonic_ts, payload) 用于 job_status 5s 节流
        self._job_status_cache: Dict[tuple[str, str], tuple[float, dict]] = {}

    @property
    def name(self) -> str:
        return "bash"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description="""在持久化 bash 会话中执行命令，或管理后台任务。

这是一个持久化的 bash 会话：环境变量、工作目录、命令历史在整个对话期间保持。
前一条命令创建的文件、设置的变量，在后续命令中仍然可用。

当你想要：
- 查看目录/文件信息（ls、pwd、find 等）
- 运行脚本或测试命令（pytest、python script.py 等）
- 查询 Git 状态、构建状态等开发信息
- 执行多步工作流（cd 到目录 → 安装 → 构建 → 测试）

**长任务管理**：
- 使用 background=true 在独立后台进程执行命令，不阻塞当前会话
- 安装依赖、下载大文件、编译、训练等用 background
- 后台任务启动后可使用 job_status/job_tail/job_stop 管理

注意事项：
- 危险操作（rm -rf、chmod -R、sudo 等）或需要写入工作区外路径时，bash 会自动向人类申请权限；
  人类批准后同一次工具调用会继续执行原始命令并返回结果
- 同步 command 会先在前台等待 wait_window_ms；窗口到期不会报错，而是自动后台化并返回 job 信息
- wait_for_completion=true 时忽略 wait_window_ms 自动后台化，持续前台等待到完成或 hard timeout
- 仅当任务超过 hard_timeout_seconds（或兼容参数 timeout）才会记为 timed_out
- 使用 restart=true 可手动重启 bash 会话（清除所有状态；若启用 snapshot_enabled 则 evict 时也可恢复）""",
            parameters=[
                ToolParameter(
                    name="command",
                    type="string",
                    description="要执行的 shell 命令",
                    required=False,
                ),
                ToolParameter(
                    name="await_seconds",
                    type="number",
                    description="显式前台等待（秒）：不启动 shell 进程，阻塞当前工具调用直到时间到。适用于等待日志落盘、服务就绪等短等待；无需写 sleep 命令，也不会触发自动后台化",
                    required=False,
                ),
                ToolParameter(
                    name="background",
                    type="boolean",
                    description="设为 true 时在独立后台进程中执行命令（不阻塞当前会话，不影响 bash shell 状态）。适用于安装、下载、编译、训练等长任务",
                    required=False,
                    default=False,
                ),
                ToolParameter(
                    name="job_status",
                    type="string",
                    description="查询后台任务状态（传入 job_id，返回状态/exit_code/用时）",
                    required=False,
                ),
                ToolParameter(
                    name="job_tail",
                    type="string",
                    description="读取后台任务日志（传入 job_id），配合 lines/offset 控制输出",
                    required=False,
                ),
                ToolParameter(
                    name="job_stop",
                    type="string",
                    description="终止后台任务（传入 job_id），配合 signal 指定信号",
                    required=False,
                ),
                ToolParameter(
                    name="lines",
                    type="number",
                    description="job_tail 时读取的尾部行数（默认 200）",
                    required=False,
                    default=200,
                ),
                ToolParameter(
                    name="offset",
                    type="number",
                    description="job_tail 时从第几行开始读取（默认 0，返回结果中会给出下次续读的 offset）",
                    required=False,
                    default=0,
                ),
                ToolParameter(
                    name="signal",
                    type="string",
                    description="job_stop 时发送的信号（默认 SIGTERM）",
                    required=False,
                    default="SIGTERM",
                ),
                ToolParameter(
                    name="timeout",
                    type="number",
                    description="兼容参数：当未提供 hard_timeout_seconds 时，timeout 作为 hard timeout（秒）使用。wait window 到期不会失败，只会后台化",
                    required=False,
                ),
                ToolParameter(
                    name="wait_window_ms",
                    type="number",
                    description="同步 command 前台等待窗口（毫秒，默认 30000）。窗口到期不会报错，会自动返回后台 job 信息",
                    required=False,
                    default=30000,
                ),
                ToolParameter(
                    name="wait_for_completion",
                    type="boolean",
                    description="设为 true 时忽略 wait_window_ms 的自动后台化行为，持续前台等待直到命令完成或命中 hard_timeout_seconds",
                    required=False,
                    default=False,
                ),
                ToolParameter(
                    name="hard_timeout_seconds",
                    type="number",
                    description="任务硬超时（秒）。仅当真实运行时长超过该值，任务才会以 timed_out 失败",
                    required=False,
                ),
                ToolParameter(
                    name="restart",
                    type="boolean",
                    description="设为 true 时重启 bash 会话（清除所有环境变量和工作目录状态）",
                    required=False,
                    default=False,
                ),
            ],
            examples=[
                {
                    "description": "查看当前目录文件",
                    "params": {"command": "ls -la"},
                },
                {
                    "description": "多步工作流：进入目录并运行测试",
                    "params": {"command": "cd tests && pytest -q"},
                },
                {
                    "description": "设置环境变量（后续命令仍可用）",
                    "params": {"command": "export MY_VAR=hello"},
                },
                {
                    "description": "显式等待 30 秒（不启动 shell，不转后台）",
                    "params": {"await_seconds": 30},
                },
                {
                    "description": "后台安装依赖（不阻塞会话）",
                    "params": {
                        "command": "pip install torch",
                        "background": True,
                        "hard_timeout_seconds": 300,
                    },
                },
                {
                    "description": "同步命令超过前台窗口后自动后台化",
                    "params": {
                        "command": "sleep 60 && echo done",
                        "wait_window_ms": 1000,
                        "hard_timeout_seconds": 120,
                    },
                },
                {
                    "description": "显式等待命令完成（不自动后台化）",
                    "params": {
                        "command": "sleep 3 && echo done",
                        "wait_window_ms": 500,
                        "wait_for_completion": True,
                        "hard_timeout_seconds": 30,
                    },
                },
                {
                    "description": "查询后台任务状态",
                    "params": {"job_status": "job_abc123"},
                },
                {
                    "description": "读取后台任务日志尾部",
                    "params": {"job_tail": "job_abc123", "lines": 100, "offset": 0},
                },
                {
                    "description": "终止后台任务",
                    "params": {"job_stop": "job_abc123"},
                },
                {
                    "description": "重启 bash 会话",
                    "params": {"restart": True},
                },
            ],
            usage_notes=[
                "这是持久化 bash 会话：cd、export 等在后续命令中生效",
                "危险命令和工作区外写入会自动申请人类批准，批准后继续执行同一条命令",
                "同步 command 先在前台等待 wait_window_ms，窗口到期仅会自动转后台，不会返回 COMMAND_TIMEOUT",
                "命令中含 sleep 且未显式指定 wait_window_ms 时，会自动按 sleep 总时长放宽前台等待，避免 sleep 60 在 30s 就被转后台",
                "短等待优先用 await_seconds（秒），无需 sleep 命令或 job_status 轮询",
                "wait_for_completion=true 时会忽略 wait_window_ms 的自动后台化，前台等待到完成或 hard_timeout",
                "仅当任务超过 hard_timeout_seconds 才会被标记为 timed_out（可通过 job_status 查看）",
                "当返回 data.job_id/status/log_path 时，表示任务已后台化；系统会在完成时主动推送通知，勿频繁 job_status 轮询",
                "使用 restart=true 可手动重置会话（清除所有状态）",
                "长任务（安装依赖、下载大文件、编译、训练等）建议用 background=true 走独立后台进程，避免阻塞会话",
                "后台任务日志写入工作区 .macchiato/jobs/ 目录，可用 job_tail 读取",
                "远程工作区与本地一致：同步 command、background、job_* 均走远程 worker，并应用相同的安全校验与工作区边界",
            ],
            tags=["命令", "终端", "bash", "执行", "后台job"],
        )

    async def execute(self, **kwargs) -> ToolResult:
        exec_ctx = dict(kwargs.pop("__execution_context__", None) or {})
        exec_ctx.pop("_operation_read_roots", None)

        param_err = self._validate_params(kwargs)
        if param_err is not None:
            return param_err

        await_seconds_raw = kwargs.get("await_seconds")
        if await_seconds_raw is not None:
            return await self._execute_await_seconds(
                await_seconds_raw,
                has_command=bool(str(kwargs.get("command") or "").strip()),
                has_background=bool(kwargs.get("background")),
                has_job=any(
                    str(kwargs.get(k) or "").strip()
                    for k in ("job_status", "job_tail", "job_stop")
                ),
                restart=bool(kwargs.get("restart")),
            )

        restart = kwargs.get("restart", False)
        if restart:
            session_id = str(exec_ctx.get("session_id") or "").strip()
            if session_id:
                from agent_core.remote.worker_registry import (
                    get_remote_worker_registry,
                )
                from agent_core.remote.workspace_state import (
                    get_remote_workspace_state,
                )

                remote_state = get_remote_workspace_state(session_id)
                if remote_state is not None:
                    try:
                        res = await get_remote_worker_registry().reset_remote_shell(
                            login=remote_state.login,
                            session_id=session_id,
                        )
                    except Exception as exc:
                        return ToolResult(
                            success=False,
                            error="REMOTE_SHELL_RESET_FAILED",
                            message=f"远程 bash 重启失败: {exc}",
                        )
                    if not res.success:
                        return ToolResult(
                            success=False,
                            error="REMOTE_SHELL_RESET_FAILED",
                            message=res.error or res.message or "远程 bash 重启失败",
                        )
                    return ToolResult(
                        success=True,
                        message="远程 bash 会话已重启，环境变量与工作目录已清除",
                    )
            await self._bash.restart()
            return ToolResult(
                success=True,
                message="Bash 会话已重启，所有环境变量和工作目录状态已清除",
            )

        # ── job management：查状态 / 读日志 / 终止 ────────────────
        job_status_id = str(kwargs.get("job_status") or "").strip()
        job_tail_id = str(kwargs.get("job_tail") or "").strip()
        job_stop_id = str(kwargs.get("job_stop") or "").strip()
        if job_status_id or job_tail_id or job_stop_id:
            return await self._handle_job_action(
                job_status_id=job_status_id,
                job_tail_id=job_tail_id,
                job_stop_id=job_stop_id,
                lines=kwargs.get("lines", 200),
                offset=kwargs.get("offset", 0),
                signal_name=kwargs.get("signal", "SIGTERM"),
                exec_ctx=exec_ctx,
            )

        command = str(kwargs.get("command", "")).strip()
        if not command:
            return ToolResult(
                success=False,
                error="MISSING_COMMAND",
                message="缺少必需参数: command（或使用 restart=true / job_* 管理后台任务）",
            )

        controls, controls_err = self._parse_timeout_controls(
            timeout=kwargs.get("timeout"),
            hard_timeout=kwargs.get("hard_timeout_seconds"),
            wait_window_ms=kwargs.get("wait_window_ms"),
            wait_for_completion=kwargs.get("wait_for_completion"),
            command=command,
            explicit_wait_window=kwargs.get("wait_window_ms") is not None,
            explicit_wait_for_completion=kwargs.get("wait_for_completion") is not None,
        )
        if controls_err is not None:
            return controls_err
        hard_timeout = controls["hard_timeout_seconds"]
        wait_window_seconds = (
            controls["wait_window_seconds"] or self._default_wait_window_ms / 1000.0
        )
        wait_for_completion = bool(controls["wait_for_completion"])

        if kwargs.get("background"):
            return await self._execute_background(
                command=command,
                timeout=hard_timeout,
                exec_ctx=exec_ctx,
                kwargs=kwargs,
            )

        remote_state, remote_err = await self._resolve_remote_state_or_error(exec_ctx)
        if remote_err is not None:
            return remote_err
        if remote_state is not None:
            security_result = await self._ensure_command_allowed(
                command=command,
                exec_ctx=exec_ctx,
                kwargs=kwargs,
                remote_state=remote_state,
            )
            if security_result is not None:
                return security_result
            return await self._execute_remote_sync(
                command=command,
                timeout=hard_timeout,
                wait_window_seconds=wait_window_seconds,
                wait_for_completion=wait_for_completion,
                remote_state=remote_state,
                exec_ctx=exec_ctx,
            )

        security_result = await self._ensure_command_allowed(
            command=command,
            exec_ctx=exec_ctx,
            kwargs=kwargs,
        )
        if security_result is not None:
            return security_result

        if self._is_stateful_shell_command(command):
            return await self._execute_stateful_sync(
                command=command, timeout=hard_timeout, exec_ctx=exec_ctx
            )

        return await self._execute_local_sync_via_job(
            command=command,
            hard_timeout_seconds=hard_timeout,
            wait_window_seconds=wait_window_seconds,
            wait_for_completion=wait_for_completion,
            exec_ctx=exec_ctx,
        )

    @staticmethod
    def _read_log_tail_chars(log_path: Path, max_chars: int = 2000) -> str:
        """Read up to ``max_chars`` trailing UTF-8 characters without loading huge logs."""
        try:
            size = log_path.stat().st_size
            read_bytes = min(size, max(4096, max_chars * 4))
            with log_path.open("rb") as fh:
                if size > read_bytes:
                    fh.seek(size - read_bytes)
                raw = fh.read(read_bytes)
            text = raw.decode("utf-8", errors="replace")
            if len(text) > max_chars:
                return "…" + text[-max_chars:]
            return text
        except OSError:
            return ""

    async def _execute_stateful_sync(
        self,
        *,
        command: str,
        timeout: Optional[float],
        exec_ctx: Optional[dict] = None,
    ) -> ToolResult:
        try:
            result = await self._bash.execute(command, timeout=timeout)
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(self._bash._kill_process(), timeout=3.0)
            except Exception:
                pass
            if isinstance(exec_ctx, dict):
                exec_ctx["_interrupt_info"] = {
                    "command": command,
                    "stateful_reset": True,
                }
            raise
        data = {
            "command": result.command,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "return_code": result.exit_code,
            "timed_out": result.timed_out,
            "truncated": result.truncated,
        }
        if result.timed_out:
            return ToolResult(
                success=False,
                data=data,
                error="COMMAND_TIMEOUT",
                message="命令执行超时，进程已终止；bash 会话已重启并尝试恢复工作目录与环境变量",
            )
        if result.exit_code == 0:
            return ToolResult(success=True, data=data, message="命令执行成功")
        return ToolResult(
            success=False,
            data=data,
            error="NON_ZERO_EXIT",
            message=f"命令执行结束，返回码为 {result.exit_code}",
        )

    async def _execute_local_sync_via_job(
        self,
        *,
        command: str,
        hard_timeout_seconds: Optional[float],
        wait_window_seconds: float,
        wait_for_completion: bool,
        exec_ctx: dict,
    ) -> ToolResult:
        import os

        from agent_core.job_manager import JobStatus, get_job_manager

        ws_root = str(Path(self._bash._config.base_dir).resolve())
        if self._bash._config.subprocess_env is not None:
            base_env = dict(self._bash._config.subprocess_env)
        else:
            base_env = dict(os.environ)

        session = await self._bash.capture_session()
        if session is not None:
            job_cwd = session.cwd
            job_env = {**base_env, **session.env}
        else:
            job_cwd = await self._current_cwd() or ws_root
            job_env = base_env

        manager = get_job_manager(workspace_root=ws_root)
        handle = await manager.start_job(
            command,
            cwd=job_cwd,
            env=job_env,
            timeout_seconds=hard_timeout_seconds,
        )
        end_at = asyncio.get_running_loop().time() + max(0.0, wait_window_seconds)
        current = handle
        try:
            while current.status == JobStatus.RUNNING and (
                wait_for_completion or asyncio.get_running_loop().time() < end_at
            ):
                await asyncio.sleep(0.05)
                latest = await manager.job_status(handle.job_id)
                if latest is not None:
                    current = latest
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(
                    manager.stop_job(
                        handle.job_id, signal_name="SIGTERM", grace_seconds=2.0
                    ),
                    timeout=5.0,
                )
            except (asyncio.CancelledError, Exception):
                # Best-effort fallback if cancelled again mid-stop
                proc = handle.process
                if proc is not None and proc.returncode is None:
                    try:
                        import signal as _sig

                        os.killpg(proc.pid, _sig.SIGKILL)
                    except OSError:
                        pass
            tail = self._read_log_tail_chars(handle.log_path, max_chars=2000)
            if isinstance(exec_ctx, dict):
                exec_ctx["_interrupt_info"] = {
                    "command": command,
                    "job_id": handle.job_id,
                    "pid": handle.pid,
                    "log_path": str(handle.log_path),
                    "log_tail": tail,
                    "process_stopped": True,
                }
            raise

        if current.status == JobStatus.RUNNING:
            result = self._background_job_result(
                job_id=current.job_id,
                pid=current.pid,
                log_path=str(current.log_path),
                status=current.status,
                command=current.command,
                cwd=current.cwd,
                remote=False,
            )
            self._track_local_background_job(
                exec_ctx=exec_ctx,
                job_id=current.job_id,
                command=current.command,
                cwd=current.cwd,
                log_path=str(current.log_path),
            )
            return result

        try:
            log_text = current.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_text = ""
        return self._job_completion_result(
            command=command,
            stdout=log_text,
            stderr="",
            return_code=current.exit_code,
            timed_out=bool(current.timed_out or current.status == JobStatus.TIMED_OUT),
            truncated=False,
            remote=False,
        )

    @staticmethod
    def _background_job_result(
        *,
        job_id: str,
        pid: Optional[int],
        log_path: str,
        status: str,
        command: str,
        cwd: str,
        remote: bool,
        remote_login: Optional[str] = None,
    ) -> ToolResult:
        data = {
            "job_id": job_id,
            "pid": pid,
            "log_path": log_path,
            "status": status,
            "command": command,
            "cwd": cwd,
            "auto_backgrounded": True,
            "remote": remote,
        }
        metadata: dict[str, Any] = {}
        if remote_login:
            data["remote_login"] = remote_login
            metadata["workspace_backend"] = "remote"
            metadata["remote_login"] = remote_login
        return ToolResult(
            success=True,
            data=data,
            message=(
                f"前台等待窗口已到，任务已转后台继续执行: {job_id}。"
                "系统会在任务完成时主动推送通知，无需 job_status 轮询；"
                "需要日志时用 job_tail，需要阻塞等待请用 await_seconds 或 wait_for_completion=true"
            ),
            metadata=metadata,
        )

    @staticmethod
    def _job_completion_result(
        *,
        command: str,
        stdout: str,
        stderr: str,
        return_code: Optional[int],
        timed_out: bool,
        truncated: bool,
        remote: bool,
        remote_login: Optional[str] = None,
        remote_cwd: Optional[str] = None,
    ) -> ToolResult:
        rc = int(return_code if return_code is not None else -1)
        data = {
            "command": command,
            "stdout": stdout,
            "stderr": stderr,
            "return_code": rc,
            "timed_out": timed_out,
            "truncated": truncated,
            "remote": remote,
        }
        metadata: dict[str, Any] = {}
        if remote_login:
            data["remote_login"] = remote_login
            data["remote_cwd"] = remote_cwd or REMOTE_WORKSPACE_MOUNT
            metadata["workspace_backend"] = "remote"
            metadata["remote_login"] = remote_login
        if timed_out:
            return ToolResult(
                success=False,
                data=data,
                error="COMMAND_TIMEOUT",
                message="命令执行超时（hard timeout 命中）",
                metadata=metadata,
            )
        if rc == 0:
            return ToolResult(
                success=True,
                data=data,
                message="命令执行成功",
                metadata=metadata,
            )
        return ToolResult(
            success=False,
            data=data,
            error="NON_ZERO_EXIT",
            message=f"命令执行结束，返回码为 {rc}",
            metadata=metadata,
        )

    @staticmethod
    def _is_stateful_shell_command(command: str) -> bool:
        raw = str(command or "").strip()
        if not raw:
            return False
        lowered = raw.lower()
        if lowered.startswith(
            ("cd ", "export ", "unset ", "alias ", "unalias ", "source ", ". ")
        ):
            return True
        return "() {" in raw

    async def _execute_await_seconds(
        self,
        raw_seconds: object,
        *,
        has_command: bool,
        has_background: bool,
        has_job: bool,
        restart: bool,
    ) -> ToolResult:
        if has_command or has_background or has_job or restart:
            return ToolResult(
                success=False,
                error="CONFLICTING_PARAMS",
                message="await_seconds 不能与 command、background、job_* 或 restart 同时使用",
            )
        try:
            seconds = float(raw_seconds)
        except (TypeError, ValueError):
            return ToolResult(
                success=False,
                error="INVALID_AWAIT_SECONDS",
                message="await_seconds 必须是数字（秒）",
            )
        if seconds < 0:
            return ToolResult(
                success=False,
                error="INVALID_AWAIT_SECONDS",
                message="await_seconds 不能为负数",
            )
        if seconds > self._max_inferred_foreground_wait_seconds:
            return ToolResult(
                success=False,
                error="AWAIT_SECONDS_TOO_LONG",
                message=(
                    f"await_seconds 不能超过 {int(self._max_inferred_foreground_wait_seconds)} 秒；"
                    "更长等待请用 background=true 启动任务并依赖完成通知"
                ),
            )
        if seconds > 0:
            await asyncio.sleep(seconds)
        return ToolResult(
            success=True,
            data={"await_seconds": seconds, "waited": True},
            message=f"已等待 {seconds:g} 秒",
        )

    def _parse_timeout_controls(
        self,
        *,
        timeout: object,
        hard_timeout: object,
        wait_window_ms: object,
        wait_for_completion: object,
        command: str,
        explicit_wait_window: bool = False,
        explicit_wait_for_completion: bool = False,
    ) -> tuple[dict[str, Any], Optional[ToolResult]]:
        legacy_timeout, timeout_err = self._parse_timeout(timeout)
        if timeout_err is not None:
            return {}, timeout_err
        hard_timeout_s, hard_timeout_err = self._parse_timeout(hard_timeout)
        if hard_timeout_err is not None:
            return {}, ToolResult(
                success=False,
                error="INVALID_HARD_TIMEOUT",
                message="hard_timeout_seconds 必须是数字（秒）",
            )
        wait_window_seconds: Optional[float] = None
        if wait_window_ms is not None:
            try:
                wait_window_seconds = max(0.0, float(wait_window_ms) / 1000.0)
            except (TypeError, ValueError):
                return {}, ToolResult(
                    success=False,
                    error="INVALID_WAIT_WINDOW",
                    message="wait_window_ms 必须是数字（毫秒）",
                )
        wait_forever = bool(wait_for_completion)
        hard_timeout_seconds = (
            hard_timeout_s if hard_timeout_s is not None else legacy_timeout
        )
        if hard_timeout_seconds is None:
            hard_timeout_seconds = self._infer_timeout_from_command(command)
        if wait_window_seconds is None:
            wait_window_seconds = self._default_wait_window_ms / 1000.0
        inferred_sleep = self._infer_sleep_seconds_from_command(command)
        if inferred_sleep > 0 and not explicit_wait_window:
            buffered = max(3.0, inferred_sleep + 5.0)
            wait_window_seconds = max(wait_window_seconds, buffered)
            wait_window_seconds = min(
                wait_window_seconds,
                self._max_inferred_foreground_wait_seconds,
            )
        if (
            inferred_sleep > 0
            and not explicit_wait_for_completion
            and not explicit_wait_window
            and inferred_sleep <= self._max_inferred_foreground_wait_seconds
        ):
            wait_forever = True
        return (
            {
                "hard_timeout_seconds": hard_timeout_seconds,
                "wait_window_seconds": wait_window_seconds,
                "wait_for_completion": wait_forever,
            },
            None,
        )

    # ── 参数校验与安全（同步 / background 共用）────────────────

    @staticmethod
    def _validate_params(kwargs: dict) -> Optional[ToolResult]:
        restart = bool(kwargs.get("restart"))
        has_command = bool(str(kwargs.get("command") or "").strip())
        background = bool(kwargs.get("background"))
        has_job = any(
            str(kwargs.get(k) or "").strip()
            for k in ("job_status", "job_tail", "job_stop")
        )
        has_await = kwargs.get("await_seconds") is not None

        if restart and (has_command or background or has_job or has_await):
            return ToolResult(
                success=False,
                error="CONFLICTING_PARAMS",
                message="restart 不能与 command、background、job_* 或 await_seconds 同时使用",
            )
        if has_job and (has_command or background or has_await):
            return ToolResult(
                success=False,
                error="CONFLICTING_PARAMS",
                message="job_status/job_tail/job_stop 不能与 command、background 或 await_seconds 同时使用",
            )
        if has_await and (has_command or background):
            return ToolResult(
                success=False,
                error="CONFLICTING_PARAMS",
                message="await_seconds 不能与 command 或 background 同时使用",
            )
        if background and not has_command:
            return ToolResult(
                success=False,
                error="MISSING_COMMAND",
                message="background=true 时必须提供 command",
            )
        return None

    @staticmethod
    def _parse_timeout(raw: object) -> tuple[Optional[float], Optional[ToolResult]]:
        if raw is None:
            return None, None
        try:
            return float(raw), None
        except (TypeError, ValueError):
            return None, ToolResult(
                success=False,
                error="INVALID_TIMEOUT",
                message="timeout 必须是数字（秒）",
            )

    def _infer_sleep_seconds_from_command(self, command: str) -> float:
        total_sleep = 0.0
        unit_scale = {
            "": 1.0,
            "s": 1.0,
            "m": 60.0,
            "h": 3600.0,
            "d": 86400.0,
        }
        for match in self._sleep_timeout_pattern.finditer(command):
            try:
                value = float(match.group(1))
            except (TypeError, ValueError):
                continue
            if value <= 0:
                continue
            unit = (match.group(2) or "").lower()
            total_sleep += value * unit_scale.get(unit, 1.0)
        return total_sleep

    def _infer_timeout_from_command(self, command: str) -> Optional[float]:
        """Best-effort timeout inference for sleep-heavy commands.

        Agent 经常会执行 `sleep N && tail ...` 这类“等待后读取”的模式。
        当用户/模型未显式给 timeout 时，按 sleep 总时长 + 缓冲自动放宽，
        避免将正常等待误判成超时并触发 shell 重启。
        """
        total_sleep = self._infer_sleep_seconds_from_command(command)
        if total_sleep <= 0:
            return None
        # 给 sleep 留安全缓冲，避免边界时间抖动导致误超时。
        return max(3.0, total_sleep + 5.0)

    @staticmethod
    def _get_remote_state(exec_ctx: dict) -> Any:
        session_id = str(exec_ctx.get("session_id") or "").strip()
        if not session_id:
            return None
        from agent_core.remote.workspace_state import get_remote_workspace_state

        return get_remote_workspace_state(session_id)

    @staticmethod
    async def _resolve_remote_state_or_error(
        exec_ctx: dict,
    ) -> tuple[Any, Optional[ToolResult]]:
        session_id = str(exec_ctx.get("session_id") or "").strip()
        if not session_id:
            return None, None
        from agent_core.remote.workspace_state import resolve_remote_workspace_for_tool

        state, err_code, err_msg = await resolve_remote_workspace_for_tool(session_id)
        if err_code is not None:
            return None, ToolResult(
                success=False,
                error=err_code,
                message=err_msg or "远程工作区不可用",
                data={"retryable": True},
                metadata={"workspace_backend": "remote"},
            )
        return state, None

    @staticmethod
    def _remote_jail_root(remote_state: Any) -> Optional[str]:
        raw = remote_state.resolved_path or remote_state.requested_path
        if not raw:
            return None
        try:
            return str(Path(raw).expanduser().resolve())
        except OSError:
            return None

    @staticmethod
    def _remote_read_roots(exec_ctx: dict) -> list[str]:
        """Read ACL roots that should be visible to the remote shell guard.

        Includes both read and write grants: a path approved for writing
        must also be enterable via cd on the remote side.
        """
        from agent_core.agent.path_grants import (
            list_ephemeral_path_prefixes,
            load_user_path_prefixes,
        )
        from agent_core.config import get_config

        source = str(exec_ctx.get("source") or "cli")
        user_id = str(exec_ctx.get("user_id") or "root")
        cfg = get_config()
        roots: list[str] = list(exec_ctx.get("_operation_read_roots") or [])
        for mode in ("read", "write"):
            for raw in (
                *load_user_path_prefixes(
                    cfg.command_tools.acl_base_dir,
                    source,
                    user_id,
                    access_mode=mode,
                ),
                *list_ephemeral_path_prefixes(
                    source,
                    user_id,
                    access_mode=mode,
                ),
            ):
                try:
                    p = Path(raw).expanduser().resolve()
                except OSError:
                    continue
                s = str(p)
                if s not in roots:
                    roots.append(s)
        return roots

    def _normalize_command_for_security(self, command: str, remote_state: Any) -> str:
        jail = self._remote_jail_root(remote_state)
        if jail and REMOTE_WORKSPACE_MOUNT in command:
            return command.replace(REMOTE_WORKSPACE_MOUNT, jail)
        return command

    def _security_for(self, exec_ctx: dict, remote_state: Any = None) -> "BashSecurity":
        from agent_core.config import get_config

        cfg = get_config()
        kw = dict(
            restricted_whitelist=list(
                cfg.command_tools.subagent_command_whitelist or []
            ),
            allow_run_for_restricted=cfg.command_tools.allow_run_for_subagent,
        )
        if remote_state is not None:
            jail = self._remote_jail_root(remote_state)
            if jail:
                kw["workspace_jail_root"] = jail
            return type(self._security)(**kw)
        if self._security and getattr(self._security, "_workspace_jail_root", None):
            self._security.refresh_write_roots_from_config(
                str(exec_ctx.get("source") or "cli"),
                str(exec_ctx.get("user_id") or "root"),
                os_user=str(exec_ctx.get("os_user") or "").strip() or None,
                memory_owner_dir=str(exec_ctx.get("memory_owner_dir") or "").strip() or None,
                owner_ref=str(exec_ctx.get("owner_ref") or "").strip() or None,
            )
        return self._security

    async def _ensure_command_allowed(
        self,
        *,
        command: str,
        exec_ctx: dict,
        kwargs: dict,
        remote_state: Any = None,
    ) -> Optional[ToolResult]:
        """BashSecurity + 人类审批。返回 ToolResult 表示中止；None 表示可执行。"""
        kwargs.pop("confirm", None)

        from agent_core.permissions.bash_danger_approvals import (
            consume_bash_danger_grant,
        )

        check_command = (
            self._normalize_command_for_security(command, remote_state)
            if remote_state is not None
            else command
        )

        perm_id = kwargs.get("permission_id")
        perm_str = str(perm_id).strip() if perm_id is not None else ""
        confirmed = consume_bash_danger_grant(
            perm_str or None,
            check_command,
            session_id=str(exec_ctx.get("session_id") or ""),
        )

        security = self._security_for(exec_ctx, remote_state)
        profile = self._resolve_profile(exec_ctx)
        verdict = security.check(
            check_command,
            profile=profile,
            confirmed=confirmed,
        )

        if verdict.needs_confirmation:
            if remote_state is not None:
                cwd = (
                    self._remote_jail_root(remote_state) or remote_state.workspace_mount
                )
            else:
                cwd = await self._current_cwd()
            broker_result = await self._request_bash_permission(
                command=check_command,
                verdict=verdict,
                exec_ctx=exec_ctx,
                cwd=cwd,
                remote=remote_state is not None,
            )
            if not broker_result.allowed:
                return self._permission_failure_result(
                    broker_result.error, broker_result.message, command, broker_result
                )
            # 审查许可仅供当前命令使用，不能污染缓存的 BashSecurity 或 owner ACL。
            from copy import copy

            security = copy(security)
            security._workspace_extra_write_roots = list(
                security._workspace_extra_write_roots
            )
            for grant in broker_result.applied_grants:
                if grant.access_mode == "write":
                    try:
                        security._workspace_extra_write_roots.append(
                            Path(grant.path_prefix)
                        )
                    except Exception:
                        pass
            exec_ctx["_operation_read_roots"] = [
                grant.path_prefix for grant in broker_result.applied_grants
            ]
            verdict = security.check(
                check_command,
                profile=profile,
                confirmed=True,
            )

        if verdict.denied or verdict.needs_confirmation:
            return ToolResult(
                success=False,
                error=verdict.error_code or "PERMISSION_DENIED",
                message=verdict.reason or "权限检查未通过",
                data={
                    "denied_command": command,
                    "risk_reasons": list(verdict.risk_reasons),
                    "path_grants": list(verdict.path_grants),
                },
            )
        return None

    async def _execute_background(
        self,
        *,
        command: str,
        timeout: Optional[float],
        exec_ctx: dict,
        kwargs: dict,
    ) -> ToolResult:
        import os
        from pathlib import Path

        from agent_core.job_manager import get_job_manager

        remote_state, remote_err = await self._resolve_remote_state_or_error(exec_ctx)
        if remote_err is not None:
            return remote_err
        security_result = await self._ensure_command_allowed(
            command=command,
            exec_ctx=exec_ctx,
            kwargs=kwargs,
            remote_state=remote_state,
        )
        if security_result is not None:
            return security_result

        if remote_state is not None:
            return await self._execute_remote_background(
                command=command,
                timeout=timeout,
                remote_state=remote_state,
                exec_ctx=exec_ctx,
            )

        ws_root = str(Path(self._bash._config.base_dir).resolve())
        if self._bash._config.subprocess_env is not None:
            base_env = dict(self._bash._config.subprocess_env)
        else:
            base_env = dict(os.environ)

        session = await self._bash.capture_session()
        if session is not None:
            job_cwd = session.cwd
            job_env = {**base_env, **session.env}
        else:
            job_cwd = await self._current_cwd() or ws_root
            job_env = base_env

        manager = get_job_manager(workspace_root=ws_root)
        handle = await manager.start_job(
            command,
            cwd=job_cwd,
            env=job_env,
            timeout_seconds=timeout,
        )
        self._track_local_background_job(
            exec_ctx=exec_ctx,
            job_id=handle.job_id,
            command=handle.command,
            cwd=handle.cwd,
            log_path=str(handle.log_path),
        )
        return ToolResult(
            success=True,
            data={
                "job_id": handle.job_id,
                "pid": handle.pid,
                "log_path": str(handle.log_path),
                "status": handle.status,
                "command": handle.command,
                "cwd": handle.cwd,
            },
            message=(
                f"后台任务已启动: {handle.job_id} (pid={handle.pid})。"
                "系统会在任务完成时主动推送通知，无需频繁 job_status 轮询"
            ),
        )

    def _job_status_min_interval_seconds(self) -> float:
        try:
            from agent_core.config import get_config

            cfg = get_config()
            return float(
                getattr(
                    cfg.command_tools,
                    "bash_job_status_min_interval_seconds",
                    5.0,
                )
                or 5.0
            )
        except Exception:
            return 5.0

    def _check_job_status_throttle(
        self, *, exec_ctx: dict, job_id: str
    ) -> Optional[ToolResult]:
        """同一 session 的同一 job 在配置间隔内重复查询返回缓存 payload（running 状态可节流，终态不节流）。"""
        if not job_id:
            return None
        session_id = str(exec_ctx.get("session_id") or "").strip()
        if not session_id:
            # 无 session_id 时不节流（兼容旧测试 / 直接工具调用）
            return None
        key = (session_id, job_id)
        now = asyncio.get_running_loop().time()
        cached = self._job_status_cache.get(key)
        if cached is None:
            return None
        ts, payload = cached
        min_interval = self._job_status_min_interval_seconds()
        if now - ts >= min_interval:
            return None
        status = str(payload.get("status") or "").lower()
        if status not in {"running"}:
            # 终态始终返回最新，不节流
            return None
        data = dict(payload)
        return ToolResult(
            success=True,
            data=data,
            message="任务状态未变，请勿频繁轮询；完成后系统会主动通知",
            metadata={"throttled": True},
        )

    def _cache_job_status(self, exec_ctx: dict, job_id: str, payload: dict) -> None:
        if not job_id:
            return
        session_id = str(exec_ctx.get("session_id") or "").strip()
        if not session_id:
            return
        self._job_status_cache[(session_id, job_id)] = (
            asyncio.get_running_loop().time(),
            dict(payload),
        )

    # ── job management helpers ───────────────────────────────

    def _job_manager(self) -> "JobManager":
        from pathlib import Path

        from agent_core.job_manager import get_job_manager

        ws_root = str(Path(self._bash._config.base_dir).resolve())
        return get_job_manager(workspace_root=ws_root)

    async def _handle_job_action(
        self,
        *,
        job_status_id: str = "",
        job_tail_id: str = "",
        job_stop_id: str = "",
        lines: int = 200,
        offset: int = 0,
        signal_name: str = "SIGTERM",
        exec_ctx: Optional[dict] = None,
    ) -> ToolResult:
        exec_ctx = exec_ctx or {}
        remote_state, remote_err = await self._resolve_remote_state_or_error(exec_ctx)
        if remote_err is not None:
            return remote_err
        if remote_state is not None:
            return await self._handle_remote_job_action(
                remote_state=remote_state,
                exec_ctx=exec_ctx,
                job_status_id=job_status_id,
                job_tail_id=job_tail_id,
                job_stop_id=job_stop_id,
                lines=lines,
                offset=offset,
                signal_name=signal_name,
            )

        manager = self._job_manager()

        if job_status_id:
            throttled = self._check_job_status_throttle(
                exec_ctx=exec_ctx, job_id=job_status_id
            )
            if throttled is not None:
                return throttled

            handle = await manager.job_status(job_status_id)
            if handle is None:
                return ToolResult(
                    success=False,
                    error="JOB_NOT_FOUND",
                    message=f"未找到后台任务: {job_status_id}",
                )
            data = {
                "job_id": handle.job_id,
                "status": handle.status,
                "command": handle.command,
                "pid": handle.pid,
                "exit_code": handle.exit_code,
                "timed_out": handle.timed_out,
                "duration_seconds": round(handle.duration_seconds, 2),
                "log_path": str(handle.log_path),
            }
            self._cache_job_status(exec_ctx, job_status_id, data)
            if handle.status == "running":
                return ToolResult(
                    success=True,
                    data=data,
                    message=f"任务正在运行（已运行 {handle.duration_seconds:.1f}s）",
                )
            elif handle.status == "finished":
                return ToolResult(
                    success=True,
                    data=data,
                    message=f"任务已完成，耗时 {handle.duration_seconds:.1f}s，返回码 {handle.exit_code}",
                )
            elif handle.status == "timed_out":
                return ToolResult(
                    success=False,
                    data=data,
                    error="JOB_TIMED_OUT",
                    message=f"任务已超时（运行了 {handle.duration_seconds:.1f}s）",
                )
            elif handle.status == "cancelled":
                return ToolResult(
                    success=False,
                    data=data,
                    error="JOB_CANCELLED",
                    message="任务已被取消",
                )
            else:
                return ToolResult(
                    success=False,
                    data=data,
                    error="JOB_FAILED",
                    message=f"任务失败，返回码 {handle.exit_code}",
                )

        if job_tail_id:
            result = await manager.job_tail(
                job_tail_id, lines=max(1, int(lines)), offset=max(0, int(offset))
            )
            if result is None:
                return ToolResult(
                    success=False,
                    error="JOB_NOT_FOUND",
                    message=f"未找到后台任务: {job_tail_id}",
                )
            data = {
                "job_id": job_tail_id,
                "status": result.get("status"),
                "total_lines": result.get("total_lines", 0),
                "read_lines": len(result.get("head_lines", []))
                + len(result.get("tail_lines", [])),
                "offset": result.get("offset", 0),
                "log_path": result.get("log_path"),
                "head_lines": result.get("head_lines", []),
                "tail_lines": result.get("tail_lines", []),
            }
            msg = f"日志共 {data['total_lines']} 行"
            remaining = data["total_lines"] - data["offset"]
            if remaining > 0:
                msg += f"，剩余 {remaining} 行未读（offset={data['offset']}）"
            return ToolResult(success=True, data=data, message=msg)

        if job_stop_id:
            ok = await manager.stop_job(job_stop_id, signal_name=signal_name)
            if not ok:
                return ToolResult(
                    success=False,
                    error="STOP_FAILED",
                    message=f"终止任务失败（任务可能不存在或已结束）: {job_stop_id}",
                )
            # Agent 主动停止：已知终态，无需再 inject「后台任务完成」通知。
            suppress_job_notification(
                str(exec_ctx.get("session_id") or "").strip(),
                job_stop_id,
                remote=False,
            )
            return ToolResult(success=True, message=f"后台任务已终止: {job_stop_id}")

        return ToolResult(success=False, error="NO_ACTION", message="未指定 job 操作")

    def _resolve_profile(self, exec_ctx: dict) -> Optional["CoreProfile"]:
        """从 __execution_context__ 推断 profile（用于安全校验）。"""
        from agent_core.kernel_interface.profile import CoreProfile

        profile_mode = (exec_ctx.get("profile_mode") or "full").lower()
        allow_dangerous = bool(exec_ctx.get("allow_dangerous_commands", False))

        return CoreProfile(
            mode=(
                profile_mode
                if profile_mode in {"full", "sub", "background"}
                else "full"
            ),
            allow_dangerous_commands=allow_dangerous,
        )

    async def _current_cwd(self) -> Optional[str]:
        try:
            result = await self._bash.execute("pwd", timeout=2.0, output_limit=2000)
        except Exception:
            return None
        if result.exit_code != 0:
            return None
        return result.stdout.strip() or None

    async def _request_bash_permission(
        self,
        *,
        command: str,
        verdict: "SecurityVerdict",
        exec_ctx: dict,
        cwd: Optional[str],
        remote: bool = False,
    ) -> PermissionBrokerResult:
        grants = [
            grant
            for raw in verdict.path_grants
            if (grant := PathGrant.from_payload(raw)) is not None
        ]
        risks = list(verdict.risk_reasons)
        if not risks and verdict.error_code == "WORKSPACE_WRITE_DENIED":
            risks = ["写入工作区外路径"]
        summary_parts = [
            "执行远程 bash 命令需要批准" if remote else "执行 bash 命令需要批准"
        ]
        if risks:
            summary_parts.append("风险: " + "；".join(risks))
        if grants:
            summary_parts.append("路径: " + ", ".join(g.path_prefix for g in grants))
        broker = PermissionBroker()
        res = await broker.request(
            PermissionRequest(
                tool_name="bash",
                kind=(
                    "bash_dangerous_command"
                    if verdict.risk_reasons
                    else "bash_write_outside_workspace"
                ),
                summary="；".join(summary_parts),
                details={"command": command, "remote": remote},
                command=command,
                cwd=cwd,
                risk_reasons=risks,
                path_grants=grants,
                auto_execute_after_approval=True,
                exec_ctx=dict(exec_ctx),
            )
        )
        return res

    @staticmethod
    def _permission_failure_result(
        error: Optional[str],
        message: str,
        command: str,
        broker_result: object,
    ) -> ToolResult:
        return ToolResult(
            success=False,
            error=error or "PERMISSION_DENIED",
            message=message or "人类未批准该 bash 命令",
            data={
                "command": command,
                "permission_id": getattr(broker_result, "permission_id", None),
                "user_instruction": getattr(broker_result, "user_instruction", ""),
            },
        )

    async def _execute_remote_sync(
        self,
        *,
        command: str,
        timeout: Optional[float],
        wait_window_seconds: float,
        wait_for_completion: bool,
        remote_state: Any,
        exec_ctx: dict,
    ) -> ToolResult:
        from agent_core.config import get_config
        from agent_core.remote.worker_registry import get_remote_worker_registry

        cfg = get_config()
        session_id = str(exec_ctx.get("session_id") or "").strip()
        registry = get_remote_worker_registry()
        try:
            result, metadata = await self._remote_exec_with_reopen(
                registry=registry,
                remote_state=remote_state,
                session_id=session_id,
                command=command,
                timeout=timeout,
                wait_window_seconds=wait_window_seconds,
                wait_for_completion=wait_for_completion,
                output_limit=cfg.command_tools.default_output_limit,
                exec_ctx=exec_ctx,
            )
        except asyncio.CancelledError:
            if isinstance(exec_ctx, dict):
                exec_ctx["_interrupt_info"] = {
                    "remote": True,
                    "remote_login": str(getattr(remote_state, "login", "") or ""),
                    "command": command,
                }
            raise
        except Exception as exc:  # noqa: BLE001 —— 远端断连不该终止整轮
            # 2026-11-12：worker 断线/重连期抛 RuntimeError 曾让整个回合崩掉。
            # 转成可重试的工具错误，agent 可以重试或直接告诉用户。
            login = getattr(remote_state, "login", "") or "?"
            detail = str(exc)[:200]
            return ToolResult(
                success=False,
                error="REMOTE_WORKER_UNAVAILABLE",
                message=(
                    f"远程机器 {login} 当前不可达（连接中断或正在重连）：{detail}。"
                    "这通常是暂时的，可以稍等几秒后重试；如果持续失败，说明那台机器的 "
                    "macchiato-remote worker 没在跑。"
                ),
                data={
                    "remote": True,
                    "remote_login": login,
                    "retryable": True,
                },
                metadata={"workspace_backend": "remote", "remote_login": login},
            )
        tool_result = self._remote_command_tool_result(result, remote_state, metadata)
        data = tool_result.data if isinstance(tool_result.data, dict) else {}
        if (
            bool(data.get("auto_backgrounded"))
            and str(data.get("job_id") or "").strip()
        ):
            self._track_remote_background_job(
                exec_ctx=exec_ctx,
                remote_login=remote_state.login,
                job_id=str(data.get("job_id") or ""),
                command=str(data.get("command") or command),
                cwd=str(data.get("cwd") or ""),
                log_path=str(data.get("log_path") or ""),
            )
        return tool_result

    async def _execute_remote_background(
        self,
        *,
        command: str,
        timeout: Optional[float],
        remote_state: Any,
        exec_ctx: dict,
    ) -> ToolResult:
        from agent_core.remote.worker_registry import get_remote_worker_registry

        session_id = str(exec_ctx.get("session_id") or "").strip()
        registry = get_remote_worker_registry()
        jail = self._remote_jail_root(remote_state)
        cap = await registry.capture_remote_shell(
            login=remote_state.login,
            session_id=session_id,
        )
        job_cwd = jail or REMOTE_WORKSPACE_MOUNT
        job_env: dict = {}
        if cap.error is None and cap.cwd:
            job_cwd = cap.cwd
            job_env = dict(cap.env)
        start = await registry.start_job(
            login=remote_state.login,
            session_id=session_id,
            command=command,
            cwd=job_cwd,
            timeout_seconds=timeout,
            env=job_env,
        )
        if start.error:
            return ToolResult(
                success=False,
                error=start.error,
                message=f"远程后台任务启动失败: {start.error}",
            )
        self._track_remote_background_job(
            exec_ctx=exec_ctx,
            remote_login=remote_state.login,
            job_id=start.job_id,
            command=command,
            cwd=job_cwd,
            log_path=start.log_path,
        )
        return ToolResult(
            success=True,
            data={
                "job_id": start.job_id,
                "pid": start.pid,
                "log_path": start.log_path,
                "status": start.status,
                "command": command,
                "cwd": job_cwd,
                "remote": True,
            },
            message=(
                f"远程后台任务已启动: {start.job_id}。"
                "系统会在任务完成时主动推送通知，无需频繁 job_status 轮询"
            ),
            metadata={
                "workspace_backend": "remote",
                "remote_login": remote_state.login,
            },
        )

    async def _handle_remote_job_action(
        self,
        *,
        remote_state: Any,
        exec_ctx: dict,
        job_status_id: str,
        job_tail_id: str,
        job_stop_id: str,
        lines: int,
        offset: int,
        signal_name: str,
    ) -> ToolResult:
        from agent_core.remote.worker_registry import get_remote_worker_registry

        session_id = str(exec_ctx.get("session_id") or "").strip()
        registry = get_remote_worker_registry()

        if job_status_id:
            throttled = self._check_job_status_throttle(
                exec_ctx=exec_ctx, job_id=job_status_id
            )
            if throttled is not None:
                return throttled

            res = await registry.job_status(
                login=remote_state.login,
                session_id=session_id,
                job_id=job_status_id,
            )
            if res.error == "JOB_NOT_FOUND":
                return ToolResult(
                    success=False,
                    error="JOB_NOT_FOUND",
                    message=f"未找到远程后台任务: {job_status_id}",
                )
            data = {
                "job_id": res.job_id,
                "status": res.status,
                "command": res.command,
                "pid": res.pid,
                "exit_code": res.exit_code,
                "timed_out": res.timed_out,
                "duration_seconds": res.duration_seconds,
                "log_path": res.log_path,
                "remote": True,
            }
            self._cache_job_status(exec_ctx, job_status_id, data)
            if res.status == "running":
                return ToolResult(
                    success=True,
                    data=data,
                    message=f"远程任务正在运行（{res.duration_seconds:.1f}s）",
                )
            if res.status == "finished":
                return ToolResult(
                    success=True,
                    data=data,
                    message=f"远程任务已完成，返回码 {res.exit_code}",
                )
            if res.status == "timed_out":
                return ToolResult(
                    success=False,
                    data=data,
                    error="JOB_TIMED_OUT",
                    message="远程任务已超时",
                )
            if res.status == "cancelled":
                return ToolResult(
                    success=False,
                    data=data,
                    error="JOB_CANCELLED",
                    message="远程任务已取消",
                )
            return ToolResult(
                success=False,
                data=data,
                error="JOB_FAILED",
                message=f"远程任务失败，返回码 {res.exit_code}",
            )

        if job_tail_id:
            res = await registry.job_tail(
                login=remote_state.login,
                session_id=session_id,
                job_id=job_tail_id,
                lines=max(1, int(lines)),
                offset=max(0, int(offset)),
            )
            if res.error == "JOB_NOT_FOUND":
                return ToolResult(
                    success=False,
                    error="JOB_NOT_FOUND",
                    message=f"未找到远程后台任务: {job_tail_id}",
                )
            data = {
                "job_id": job_tail_id,
                "status": res.status,
                "total_lines": res.total_lines,
                "read_lines": res.read_lines,
                "offset": res.offset,
                "log_path": res.log_path,
                "head_lines": res.head_lines,
                "tail_lines": res.tail_lines,
                "remote": True,
            }
            msg = f"远程日志共 {res.total_lines} 行"
            remaining = res.total_lines - res.offset
            if remaining > 0:
                msg += f"，剩余 {remaining} 行（offset={res.offset}）"
            return ToolResult(success=True, data=data, message=msg)

        if job_stop_id:
            res = await registry.stop_job(
                login=remote_state.login,
                session_id=session_id,
                job_id=job_stop_id,
                signal=signal_name,
            )
            if not res.success:
                return ToolResult(
                    success=False,
                    error="STOP_FAILED",
                    message=f"终止远程任务失败: {job_stop_id}",
                )
            # Agent 主动停止：已知终态，无需再 inject「后台任务完成」通知。
            suppress_job_notification(session_id, job_stop_id, remote=True)
            return ToolResult(
                success=True, message=f"远程后台任务已终止: {job_stop_id}"
            )

        return ToolResult(success=False, error="NO_ACTION", message="未指定 job 操作")

    async def _remote_exec_with_reopen(
        self,
        *,
        registry: Any,
        remote_state: Any,
        session_id: str,
        command: str,
        timeout: Optional[float],
        wait_window_seconds: float,
        wait_for_completion: bool,
        output_limit: int,
        exec_ctx: dict,
    ) -> tuple[Any, dict]:
        reopen_attempted = False
        reopen_succeeded = False
        try:
            result = await registry.execute_command(
                login=remote_state.login,
                session_id=session_id,
                command=command,
                timeout_seconds=timeout,
                wait_window_ms=max(0, int(wait_window_seconds * 1000)),
                wait_for_completion=wait_for_completion,
                output_limit=output_limit,
                extra_read_roots=self._remote_read_roots(exec_ctx),
            )
        except Exception as exc:
            raise RuntimeError(f"远程 worker 执行失败: {exc}") from exc
        if self._is_remote_session_not_open_result(result):
            reopen_attempted = True
            try:
                open_result = await registry.open_workspace(
                    login=remote_state.login,
                    session_id=session_id,
                    requested_path=(
                        remote_state.requested_path or remote_state.resolved_path or "~"
                    ),
                    profile=remote_state.profile,
                )
                reopen_succeeded = bool(open_result.success)
            except Exception:
                reopen_succeeded = False
            if reopen_succeeded:
                result = await registry.execute_command(
                    login=remote_state.login,
                    session_id=session_id,
                    command=command,
                    timeout_seconds=timeout,
                    wait_window_ms=max(0, int(wait_window_seconds * 1000)),
                    wait_for_completion=wait_for_completion,
                    output_limit=output_limit,
                    extra_read_roots=self._remote_read_roots(exec_ctx),
                )
        metadata = {
            "workspace_backend": "remote",
            "remote_login": remote_state.login,
        }
        if reopen_attempted:
            metadata["remote_reopen_attempted"] = True
            metadata["remote_reopen_succeeded"] = reopen_succeeded
        return result, metadata

    @staticmethod
    def _remote_command_tool_result(
        result: Any, remote_state: Any, metadata: dict
    ) -> ToolResult:
        if bool(getattr(result, "backgrounded", False)):
            return ToolResult(
                success=True,
                data={
                    "job_id": getattr(result, "job_id", ""),
                    "pid": getattr(result, "job_pid", None),
                    "log_path": getattr(result, "job_log_path", ""),
                    "status": getattr(result, "job_status", "running"),
                    "command": result.command,
                    "cwd": result.cwd,
                    "auto_backgrounded": True,
                    "remote": True,
                    "remote_login": remote_state.login,
                },
                message=f"前台等待窗口已到，远程任务已转后台继续执行: {getattr(result, 'job_id', '')}",
                metadata=metadata,
            )
        data = {
            "command": result.command,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "return_code": result.exit_code,
            "timed_out": result.timed_out,
            "truncated": result.truncated,
            "remote": True,
            "remote_login": remote_state.login,
            "remote_cwd": result.cwd,
        }
        if result.timed_out:
            return ToolResult(
                success=False,
                data=data,
                error="COMMAND_TIMEOUT",
                message="远程命令执行超时，远程 shell 已重启并尝试恢复会话状态",
                metadata=metadata,
            )
        if result.exit_code == 0:
            return ToolResult(
                success=True,
                data=data,
                message="远程命令执行成功",
                metadata=metadata,
            )
        return ToolResult(
            success=False,
            data=data,
            error="NON_ZERO_EXIT",
            message=f"远程命令执行结束，返回码为 {result.exit_code}",
            metadata=metadata,
        )

    def _track_local_background_job(
        self,
        *,
        exec_ctx: dict,
        job_id: str,
        command: str,
        cwd: str,
        log_path: str,
    ) -> None:
        session_id = str(exec_ctx.get("session_id") or "").strip()
        if not session_id:
            return
        ws_root = str(Path(self._bash._config.base_dir).resolve())
        register_local_job(
            session_id=session_id,
            job_id=job_id,
            command=command,
            cwd=cwd,
            log_path=log_path,
            workspace_root=ws_root,
            frontend_id=str(exec_ctx.get("frontend_id") or "cli").strip() or "cli",
            source=str(exec_ctx.get("source") or "cli").strip() or "cli",
            user_id=str(exec_ctx.get("user_id") or "root").strip() or "root",
            metadata=self._job_notify_metadata(exec_ctx),
        )

    @staticmethod
    def _track_remote_background_job(
        *,
        exec_ctx: dict,
        remote_login: str,
        job_id: str,
        command: str,
        cwd: str,
        log_path: str,
    ) -> None:
        session_id = str(exec_ctx.get("session_id") or "").strip()
        if not session_id:
            return
        register_remote_job(
            session_id=session_id,
            remote_login=remote_login,
            job_id=job_id,
            command=command,
            cwd=cwd,
            log_path=log_path,
            frontend_id=str(exec_ctx.get("frontend_id") or "cli").strip() or "cli",
            source=str(exec_ctx.get("source") or "cli").strip() or "cli",
            user_id=str(exec_ctx.get("user_id") or "root").strip() or "root",
            metadata=BashTool._job_notify_metadata(exec_ctx),
        )

    @staticmethod
    def _job_notify_metadata(exec_ctx: dict) -> dict:
        """保留可能用于 inject_turn 推送的元数据（如飞书 chat_id）。"""
        md: dict = {}
        for key in ("feishu_chat_id",):
            value = exec_ctx.get(key)
            if value:
                md[key] = str(value).strip()
        return md

    @staticmethod
    def _is_remote_session_not_open_result(result: object) -> bool:
        if str(getattr(result, "error", "") or "") == "SESSION_NOT_OPEN":
            return True
        err = str(getattr(result, "stderr", "") or "").lower()
        return "remote session is not open" in err
