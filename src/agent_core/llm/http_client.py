"""LLM HTTP 客户端：长流式连接的 keepalive，以及按 provider 指定的出站代理。"""

from __future__ import annotations

import socket
from typing import Any, Dict, Optional

import httpx


def keepalive_socket_options() -> list[tuple[int, int, int]]:
    """缩短 TCP keepalive，避免静默思考期间被中间设备掐掉。

    Linux 默认 ``tcp_keepalive_time`` 是 7200 秒，长于常见 NAT / 网关空闲切断。
    """
    opts: list[tuple[int, int, int]] = [
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
    ]
    if hasattr(socket, "TCP_KEEPIDLE"):
        opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30))
    if hasattr(socket, "TCP_KEEPINTVL"):
        opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10))
    if hasattr(socket, "TCP_KEEPCNT"):
        opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3))
    return opts


def normalize_proxy(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.lower() in {"none", "null", "direct", "off", "false"}:
        return None
    return text


def build_async_client(
    *,
    timeout: float,
    headers: Optional[Dict[str, str]] = None,
    trust_env: bool = True,
    proxy: Any = None,
) -> httpx.AsyncClient:
    """构造 LLM 用的 httpx 客户端。

    ``proxy`` 优先于环境变量。未指定代理且 ``trust_env`` 为真时，仍交给 httpx
    处理 ``HTTPS_PROXY`` / ``NO_PROXY``，只给直连连接池补上 keepalive。
    """
    proxy_url = normalize_proxy(proxy)
    opts = keepalive_socket_options()
    if proxy_url:
        # 长流式请求结束后，到本地代理的连接池里往往还留着一条已经坏掉的隧道。
        # 下次复用会在 TLS 层报 bad record mac。每次请求单独建连。
        transport = httpx.AsyncHTTPTransport(
            proxy=proxy_url,
            trust_env=False,
            socket_options=opts,
            limits=httpx.Limits(max_keepalive_connections=0, max_connections=20),
        )
        return httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            trust_env=False,
            transport=transport,
        )
    if not trust_env:
        transport = httpx.AsyncHTTPTransport(trust_env=False, socket_options=opts)
        return httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            trust_env=False,
            transport=transport,
        )

    client = httpx.AsyncClient(headers=headers, timeout=timeout, trust_env=True)
    transports = [client._transport, *getattr(client, "_mounts", {}).values()]
    for tr in transports:
        pool = getattr(tr, "_pool", None)
        if pool is not None:
            pool._socket_options = opts
            # 环境变量代理 mount 的隧道同样关闭 keepalive 复用，避免 bad record mac
            if "Proxy" in type(pool).__name__ and hasattr(pool, "_max_keepalive_connections"):
                pool._max_keepalive_connections = 0
    return client
