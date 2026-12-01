"""
MCP Streamable HTTP / SSE 传输：建立远程 HTTP 会话 + ClientSession（供 MCPClientManager 与共享池复用）。

特性：
- 支持 ``${env:VAR}`` 与 ``${VAR}`` 环境变量占位符展开（不修改原配置对象，避免日志/序列化泄漏密钥）
- 使用独立后台 Task 持有 AsyncExitStack / AnyIO TaskGroup，确保进出在同一 asyncio.Task 内完成，避免跨 Task cancel-scope 异常
- 当远端空闲断流或传输通道关闭时，在下次请求前自动重连恢复
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from agent_core.config import MCPServerConfig

from .stdio_transport import MCPServerRuntime

logger = logging.getLogger(__name__)

_ENV_PLACEHOLDER_RE = re.compile(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}")
_DOTENV_CHECKED = False


def _ensure_dotenv_loaded_once() -> None:
    """兜底加载项目根目录 .env（若尚未经 load_config 加载）。"""
    global _DOTENV_CHECKED
    if _DOTENV_CHECKED:
        return
    _DOTENV_CHECKED = True
    try:
        from dotenv import load_dotenv

        for base in [Path.cwd(), Path(__file__).resolve().parents[3]]:
            env_file = base / ".env"
            if env_file.is_file():
                load_dotenv(env_file, override=False)
                break
    except Exception:
        pass


def expand_mcp_env_str(value: str, *, server_name: str = "") -> str:
    """展开字符串中的 ``${VAR}`` 或 ``${env:VAR}`` 占位符。"""
    if not isinstance(value, str) or "${" not in value:
        return value

    _ensure_dotenv_loaded_once()

    def _sub(match: re.Match[str]) -> str:
        var_name = match.group(1)
        env_val = os.environ.get(var_name)
        if env_val is None:
            if server_name:
                logger.warning(
                    "MCP server %s: environment variable %s is not set",
                    server_name,
                    var_name,
                )
            return match.group(0)
        return env_val

    return _ENV_PLACEHOLDER_RE.sub(_sub, value)


def expand_mcp_env_map(
    mapping: Optional[Mapping[str, Any]], *, server_name: str = ""
) -> Dict[str, str]:
    """展开字典值中的环境变量占位符并转为 str->str。"""
    if not mapping:
        return {}
    out: Dict[str, str] = {}
    for k, v in mapping.items():
        if v is None:
            continue
        out[str(k)] = expand_mcp_env_str(str(v), server_name=server_name)
    return out


class _SingleHttpOwner:
    """在单一 asyncio.Task 内持有 HTTP/SSE transport + ClientSession 生命周期。"""

    def __init__(
        self,
        *,
        session: Any,
        stop_event: asyncio.Event,
        runner_task: "asyncio.Task[None]",
        server_name: str,
    ) -> None:
        self.session = session
        self.stop_event = stop_event
        self.runner_task = runner_task
        self.server_name = server_name

    @property
    def alive(self) -> bool:
        return not self.runner_task.done() and not self.stop_event.is_set()

    async def aclose(self) -> None:
        self.stop_event.set()
        try:
            await asyncio.wait_for(self.runner_task, timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning(
                "MCP HTTP server %s shutdown timed out; cancelling runner task",
                self.server_name,
            )
            self.runner_task.cancel()
            await asyncio.gather(self.runner_task, return_exceptions=True)
        except Exception:
            logger.debug(
                "MCP HTTP server %s runner task closed with exception",
                self.server_name,
                exc_info=True,
            )


async def _spawn_http_owner_once(server: MCPServerConfig) -> _SingleHttpOwner:
    """建立单次 Streamable HTTP 或 SSE MCP 会话并完成 initialize。"""
    try:
        import httpx
        from mcp import ClientSession
    except ImportError as e:
        raise RuntimeError(
            "未安装 mcp / httpx 依赖，请先执行: source init.sh（或 uv sync --all-groups）"
        ) from e

    transport = (server.transport or "streamable_http").strip().lower()
    url = expand_mcp_env_str((server.url or "").strip(), server_name=server.name)
    if not url:
        raise ValueError(f"MCP server {server.name!r}: url 不能为空")
    headers = expand_mcp_env_map(server.headers, server_name=server.name)
    trust_env = bool(getattr(server, "trust_env", True))
    connect_timeout = float(max(server.init_timeout_seconds, 10))
    read_timeout = float(max(server.call_timeout_seconds, 60)) * 2.0

    loop = asyncio.get_running_loop()
    ready: "asyncio.Future[Any]" = loop.create_future()
    stop_event = asyncio.Event()

    async def _lifecycle() -> None:
        try:
            async with AsyncExitStack() as stack:
                if transport == "sse":
                    import inspect
                    from mcp.client.sse import sse_client

                    sse_kwargs: Dict[str, Any] = {
                        "headers": headers or None,
                        "timeout": connect_timeout,
                        "sse_read_timeout": read_timeout,
                    }
                    if "httpx_client_factory" in inspect.signature(sse_client).parameters:
                        sse_kwargs["httpx_client_factory"] = (
                            lambda headers=None, timeout=None, auth=None: httpx.AsyncClient(
                                headers=headers,
                                timeout=timeout,
                                auth=auth,
                                trust_env=trust_env,
                                follow_redirects=True,
                            )
                        )
                    read_stream, write_stream = await stack.enter_async_context(
                        sse_client(url, **sse_kwargs)
                    )
                else:
                    import mcp.client.streamable_http as sh

                    if hasattr(sh, "streamable_http_client"):
                        async def _reject_html_response(resp: httpx.Response) -> None:
                            ct = (resp.headers.get("content-type") or "").lower()
                            if "text/html" in ct:
                                raise _MCPHttpHtmlResponseError(
                                    f"MCP HTTP server returned HTML instead of JSON/SSE (status={resp.status_code})"
                                )

                        http_client = await stack.enter_async_context(
                            httpx.AsyncClient(
                                headers=headers or None,
                                timeout=httpx.Timeout(
                                    connect_timeout, read=read_timeout
                                ),
                                trust_env=trust_env,
                                follow_redirects=True,
                                event_hooks={"response": [_reject_html_response]},
                            )
                        )
                        (
                            read_stream,
                            write_stream,
                            _get_sid,
                        ) = await stack.enter_async_context(
                            sh.streamable_http_client(url, http_client=http_client)
                        )
                    else:
                        (
                            read_stream,
                            write_stream,
                            _get_sid,
                        ) = await stack.enter_async_context(
                            sh.streamablehttp_client(
                                url,
                                headers=headers or None,
                                timeout=connect_timeout,
                                sse_read_timeout=read_timeout,
                            )
                        )

                session = await stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )
                await asyncio.wait_for(
                    session.initialize(),
                    timeout=server.init_timeout_seconds,
                )
                if not ready.done():
                    ready.set_result(session)
                await stop_event.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
                return
            if not isinstance(exc, asyncio.CancelledError) and not stop_event.is_set():
                logger.warning(
                    "MCP HTTP runtime exited unexpectedly (server=%s): %s (%s)",
                    server.name,
                    type(exc).__name__,
                    exc,
                )

    runner_task = asyncio.create_task(
        _lifecycle(), name=f"mcp-http-{server.name}"
    )
    ready_timeout = float(getattr(server, "init_timeout_seconds", 30.0) or 30.0)
    try:
        session = await asyncio.wait_for(ready, timeout=ready_timeout)
    except BaseException:
        stop_event.set()
        runner_task.cancel()
        await asyncio.gather(runner_task, return_exceptions=True)
        raise

    return _SingleHttpOwner(
        session=session,
        stop_event=stop_event,
        runner_task=runner_task,
        server_name=server.name,
    )


class _MCPHttpHtmlResponseError(RuntimeError):
    """上游返回 HTML 拦截/错误页，不属于瞬断，避免无意义重连死循环。"""


def _redact_url_for_log(url: str) -> str:
    """去除 URL 中的 userinfo 与 query string，防止 API Key 泄漏进日志。"""
    from urllib.parse import urlsplit, urlunsplit

    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        netloc = parts.hostname or ""
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except Exception:
        return raw.split("?", 1)[0]


def _is_reconnectable_transport_error(exc: BaseException) -> bool:
    """判断是否为传输断开/会话失效类异常（可安全重连重试一次）。"""
    if isinstance(exc, _MCPHttpHtmlResponseError):
        return False
    cls_name = type(exc).__name__
    if cls_name in {
        "ClosedResourceError",
        "BrokenResourceError",
        "EndOfStream",
        "ConnectError",
        "RemoteProtocolError",
        "PoolTimeout",
    }:
        return True
    msg = str(exc).lower()
    if "session not found" in msg or "closedresourceerror" in msg or "brokenresourceerror" in msg:
        return True
    return False


class ResilientHttpSessionManager:
    """
    管理远程 HTTP MCP 会话生命周期，同时作为 stack 句柄（提供 ``aclose``）与 ``session`` 代理。
    """

    def __init__(self, server: MCPServerConfig, initial_owner: _SingleHttpOwner) -> None:
        self._server = server
        self._owner: Optional[_SingleHttpOwner] = initial_owner
        self._reconnect_lock = asyncio.Lock()
        self._closed = False

    async def _ensure_active_owner(self) -> Tuple[_SingleHttpOwner, Any]:
        if self._closed:
            raise RuntimeError(f"MCP HTTP client for {self._server.name} is closed")
        owner = self._owner
        if owner is not None and owner.alive:
            return owner, owner.session
        return await self._reconnect_owner()

    async def _reconnect_owner(self) -> Tuple[_SingleHttpOwner, Any]:
        async with self._reconnect_lock:
            if self._closed:
                raise RuntimeError(f"MCP HTTP client for {self._server.name} is closed")
            if self._owner is not None and self._owner.alive:
                return self._owner, self._owner.session
            old_owner = self._owner
            self._owner = None
            if old_owner is not None:
                await old_owner.aclose()
            logger.info("Reconnecting MCP HTTP server: %s...", self._server.name)
            new_owner = await _spawn_http_owner_once(self._server)
            self._owner = new_owner
            return new_owner, new_owner.session

    async def _ensure_active_session(self) -> Any:
        _, session = await self._ensure_active_owner()
        return session

    async def _reconnect(self) -> Any:
        _, session = await self._reconnect_owner()
        return session

    async def _drop_owner_if_same(self, failed_owner: Optional[_SingleHttpOwner]) -> None:
        async with self._reconnect_lock:
            if failed_owner is not None and self._owner is not failed_owner:
                return
            owner = self._owner
            self._owner = None
            if owner is not None:
                await owner.aclose()

    async def list_tools(self) -> Any:
        used_owner, session = await self._ensure_active_owner()
        try:
            return await session.list_tools()
        except Exception as exc:
            if not _is_reconnectable_transport_error(exc):
                raise
            await self._drop_owner_if_same(used_owner)
            _, session = await self._reconnect_owner()
            return await session.list_tools()

    async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
        used_owner, session = await self._ensure_active_owner()
        try:
            return await session.call_tool(name, arguments=arguments or {})
        except Exception as exc:
            if not _is_reconnectable_transport_error(exc):
                raise
            logger.warning(
                "MCP HTTP server %s transport dropped during call_tool(%s): %s; 本次不再重放",
                self._server.name,
                name,
                exc,
            )
            await self._drop_owner_if_same(used_owner)
            raise

    async def aclose(self) -> None:
        async with self._reconnect_lock:
            self._closed = True
            owner = self._owner
            self._owner = None
            if owner is not None:
                await owner.aclose()


async def connect_http_mcp_with_retries(
    server: MCPServerConfig,
) -> Optional[Tuple[ResilientHttpSessionManager, MCPServerRuntime]]:
    """
    连接远程 Streamable HTTP / SSE MCP Server 并完成 initialize。

    失败（含重试耗尽）返回 None；成功返回 ``(manager_handle, MCPServerRuntime)``。
    """
    max_attempts = 1 + getattr(server, "init_retries", 0)
    retry_delay = getattr(server, "init_retry_delay_seconds", 2.0)

    for attempt in range(max_attempts):
        if attempt > 0:
            logger.info(
                "MCP HTTP server %s retry %s/%s in %.1fs...",
                server.name,
                attempt + 1,
                max_attempts,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)
        else:
            logger.info(
                "Connecting to MCP HTTP server: %s (transport=%s, url=%s)...",
                server.name,
                server.transport,
                _redact_url_for_log(server.url or ""),
            )

        t_attempt = time.perf_counter()
        try:
            owner = await _spawn_http_owner_once(server)
            logger.info(
                "MCP HTTP server %s: initialize() done in %.2fs (attempt %s/%s)",
                server.name,
                time.perf_counter() - t_attempt,
                attempt + 1,
                max_attempts,
            )
            manager = ResilientHttpSessionManager(server, owner)
            runtime = MCPServerRuntime(config=server, session=manager)
            return manager, runtime
        except _MCPHttpHtmlResponseError as exc:
            logger.warning(
                "MCP HTTP server %s returned HTML response (not retrying): %s",
                server.name,
                exc,
            )
            return None
        except Exception as exc:
            if attempt < max_attempts - 1:
                logger.warning(
                    "MCP HTTP server %s attempt %s failed (will retry): %s (%s)",
                    server.name,
                    attempt + 1,
                    type(exc).__name__,
                    exc,
                )
            else:
                logger.warning(
                    "MCP HTTP server %s failed after %s attempt(s) (skipping): %s (%s)",
                    server.name,
                    max_attempts,
                    type(exc).__name__,
                    exc,
                )
    return None
