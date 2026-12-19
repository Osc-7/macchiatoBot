"""Tests for remote ACP hosting over the macchiato-remote worker (protocol v6).

Covers:
1. Worker-side ``RemoteAcpHost`` spawning a stdio ACP child, bridging JSON-RPC
   frames as unsolicited push events, and killing it.
2. Daemon-side ``RemoteWorkerConnection`` push-listener dispatch.
3. End-to-end remote ACP via ``ACPRunner`` with a fake worker connection that
   bridges requests to a real ``RemoteAcpHost`` instance.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from macchiato_remote.protocol import (
    REMOTE_WORKER_CAPABILITIES,
    RemoteAcpFsReadRequest,
    RemoteAcpFsWriteRequest,
    RemoteAcpKillRequest,
    RemoteAcpSpawnRequest,
    RemoteAcpWriteRequest,
)
from macchiato_remote.runtime.acp_host import RemoteAcpHost


REMOTE_MOCK_ACP = r'''
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def recv_response(rid):
    while True:
        line = sys.stdin.readline()
        if not line:
            return None
        m = json.loads(line)
        if m.get("id") == rid:
            return m

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "remote_sess_1"}})
    elif method == "session/prompt":
        text = "".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                    "content": {"text": "remote-echo:" + text}}}})
        if "FS_REMOTE" in text:
            send({"jsonrpc": "2.0", "id": 9001, "method": "fs/read_text_file",
                  "params": {"path": "hello.txt"}})
            m = recv_response(9001) or {}
            content = ((m.get("result") or {}).get("content") or "")
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"text": "|fs=" + content}}}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''


class _FakeRemoteWorker:
    """Emulates the worker side of protocol v6 on top of a real RemoteAcpHost."""

    def __init__(self) -> None:
        self.conn: Any = None
        self.host = RemoteAcpHost(emit=self._emit)
        self.seen_types: list[str] = []

    async def _emit(self, msg_type: str, payload: dict[str, Any]) -> None:
        if self.conn is not None:
            self.conn.handle_message({"type": msg_type, "result": payload})

    async def send_json(self, message: dict[str, Any]) -> None:
        msg_type = str(message.get("type") or "")
        payload = message.get("request") or {}
        self.seen_types.append(msg_type)
        if msg_type == "acp_spawn":
            res = await self.host.spawn(RemoteAcpSpawnRequest.model_validate(payload))
            self.conn.handle_message({"type": "acp_spawn_result", "result": res.model_dump()})
        elif msg_type == "acp_write":
            res = await self.host.write(RemoteAcpWriteRequest.model_validate(payload))
            self.conn.handle_message({"type": "acp_write_result", "result": res.model_dump()})
        elif msg_type == "acp_kill":
            res = await self.host.kill(RemoteAcpKillRequest.model_validate(payload))
            self.conn.handle_message({"type": "acp_kill_result", "result": res.model_dump()})
        elif msg_type == "acp_fs_read":
            res = await self.host.fs_read(RemoteAcpFsReadRequest.model_validate(payload))
            self.conn.handle_message({"type": "acp_fs_read_result", "result": res.model_dump()})
        elif msg_type == "acp_fs_write":
            res = await self.host.fs_write(RemoteAcpFsWriteRequest.model_validate(payload))
            self.conn.handle_message({"type": "acp_fs_write_result", "result": res.model_dump()})


async def _wait_for(predicate, *, timeout: float = 5.0, interval: float = 0.02):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        if predicate():
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for predicate")
        await asyncio.sleep(interval)


@pytest.mark.asyncio
async def test_remote_acp_host_spawn_write_frames_kill(tmp_path: Path):
    script = tmp_path / "mock_acp.py"
    script.write_text(REMOTE_MOCK_ACP, encoding="utf-8")

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(msg_type: str, payload: dict[str, Any]) -> None:
        events.append((msg_type, payload))

    host = RemoteAcpHost(emit=emit)
    spawn = await host.spawn(
        RemoteAcpSpawnRequest(
            request_id="r1",
            acp_id="a1",
            command=[sys.executable, "-u", str(script)],
            cwd=str(tmp_path),
        )
    )
    assert spawn.success, spawn.error
    assert spawn.pid

    res = await host.write(
        RemoteAcpWriteRequest(
            request_id="r2",
            acp_id="a1",
            message={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
    )
    assert res.success

    def _got_init_response() -> bool:
        for typ, payload in events:
            if typ != "acp_frame" or payload.get("acp_id") != "a1":
                continue
            msg = payload.get("message") or {}
            if msg.get("id") == 1:
                return True
        return False

    await _wait_for(_got_init_response)

    # fs helpers live on the worker host too.
    (tmp_path / "hello.txt").write_text("hi-worker", encoding="utf-8")
    fs = await host.fs_read(
        RemoteAcpFsReadRequest(request_id="r3", acp_id="a1", path="hello.txt")
    )
    assert fs.error is None and fs.content == "hi-worker"

    kill = await host.kill(RemoteAcpKillRequest(request_id="r4", acp_id="a1"))
    assert kill.success
    assert len(host) == 0


@pytest.mark.asyncio
async def test_worker_connection_dispatch_push_listeners():
    from agent_core.remote.worker_registry import (
        PUSH_CONNECTION_LOST,
        RemoteWorkerConnection,
    )

    async def _noop_send(_msg: dict[str, Any]) -> None:
        return None

    conn = RemoteWorkerConnection(login="fakebox", send_json=_noop_send)
    frames: list[dict[str, Any]] = []
    lost: list[dict[str, Any]] = []
    conn.add_push_listener("acp_frame", frames.append)
    conn.add_push_listener(PUSH_CONNECTION_LOST, lost.append)

    conn.handle_message(
        {
            "type": "acp_frame",
            "result": {"acp_id": "a1", "message": {"jsonrpc": "2.0", "id": 7}},
        }
    )
    assert len(frames) == 1 and frames[0]["acp_id"] == "a1"

    conn.fail_pending(RuntimeError("remote worker disconnected"))
    assert lost and lost[0]["login"] == "fakebox"

    conn.remove_push_listener("acp_frame", frames.append)
    conn.handle_message({"type": "acp_frame", "result": {"acp_id": "a1"}})
    assert len(frames) == 1


@pytest.fixture
def thread_env(tmp_path: Path):
    from agent_core.thread.store import ThreadStore
    from system.automation.thread_session import (
        clear_thread_runtime,
        make_thread_session_id,
        remember_thread_store,
        set_thread_runtime,
    )

    owner_ref = "p_test_admin"
    store = ThreadStore(str(tmp_path / "threads.db"), owner_ref)
    parent = store.create_thread(title="main-chat", kind="chat")
    parent_sid = make_thread_session_id(owner_ref, parent.thread_id)
    set_thread_runtime(
        coordinator=None,
        store_for=lambda ref: store if ref == owner_ref else None,
    )
    remember_thread_store(owner_ref, store)
    try:
        yield owner_ref, store, parent.thread_id, parent_sid
    finally:
        clear_thread_runtime()
        store.close()


@pytest.mark.asyncio
async def test_remote_acp_runner_end_to_end(thread_env, tmp_path: Path):
    from agent_core.config import (
        ACPAgentConfig,
        Config,
        LLMConfig,
        MultiAgentConfig,
        ProviderEntry,
    )
    from agent_core.remote.worker_registry import (
        RemoteWorkerConnection,
        get_remote_worker_registry,
        reset_remote_worker_registry_for_tests,
    )
    from system.kernel.core_pool import CorePool
    from system.multi_agent import SubagentManager, SubagentSpec

    owner_ref, store, parent_tid, parent_sid = thread_env
    script = tmp_path / "remote_acp_agent.py"
    script.write_text(REMOTE_MOCK_ACP, encoding="utf-8")
    work_dir = tmp_path / "remote_work"
    work_dir.mkdir()
    (work_dir / "hello.txt").write_text("from-remote-fs", encoding="utf-8")

    reset_remote_worker_registry_for_tests()
    registry = get_remote_worker_registry()
    worker = _FakeRemoteWorker()
    conn = RemoteWorkerConnection(login="fakebox", send_json=worker.send_json)
    conn.hello_meta = {
        "protocol_version": 6,
        "capabilities": list(REMOTE_WORKER_CAPABILITIES),
        "default_workspace": str(work_dir),
    }
    worker.conn = conn
    await registry.register(conn)

    cfg = Config(
        llm=LLMConfig(
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1", api_key="k", model="m"
                )
            },
            active="default",
        ),
        multi_agent=MultiAgentConfig(
            acp_agents={
                "remote-coder": ACPAgentConfig(
                    command=[sys.executable, "-u", str(script)],
                    description="Remote mock ACP agent",
                    default_cwd=str(work_dir),
                    remote_login="fakebox",
                    allowed_roles=["admin"],
                    idle_timeout_seconds=60,
                    timeout_seconds=30,
                )
            }
        ),
    )
    pool = CorePool(config=cfg)
    mgr = SubagentManager(core_pool=pool, config=cfg)

    try:
        h = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="do stuff", agent_name="remote-coder", runner="acp"),
            caller_role="admin",
            thread_store=store,
        )
        assert h.runner == "acp"
        w1 = await mgr.wait(
            owner_ref, parent_tid, [h.thread_id], timeout_seconds=15.0, thread_store=store
        )
        p1 = w1["primary"]
        assert p1["status"] == "completed", p1
        assert "remote-echo:do stuff" in p1["result"]
        assert p1.get("external_session_id") == "remote_sess_1"

        # Second turn exercises the remote fs/read_text_file path via worker host.
        f2 = await mgr.send_followup(
            parent_sid,
            h.thread_id,
            "FS_REMOTE please",
            require_reply=True,
            timeout_seconds=15.0,
            caller_role="admin",
            thread_store=store,
        )
        assert f2["status"] == "completed", f2
        assert "|fs=from-remote-fs" in f2["result"]

        assert "acp_spawn" in worker.seen_types
        assert "acp_write" in worker.seen_types
        assert "acp_fs_read" in worker.seen_types
    finally:
        await mgr.close()
        reset_remote_worker_registry_for_tests()


@pytest.mark.asyncio
async def test_remote_acp_missing_worker_reports_error(thread_env, tmp_path: Path):
    from agent_core.config import (
        ACPAgentConfig,
        Config,
        LLMConfig,
        MultiAgentConfig,
        ProviderEntry,
    )
    from agent_core.remote.worker_registry import reset_remote_worker_registry_for_tests
    from system.kernel.core_pool import CorePool
    from system.multi_agent import SubagentManager, SubagentSpec

    owner_ref, store, parent_tid, parent_sid = thread_env
    reset_remote_worker_registry_for_tests()
    cfg = Config(
        llm=LLMConfig(
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1", api_key="k", model="m"
                )
            },
            active="default",
        ),
        multi_agent=MultiAgentConfig(
            acp_agents={
                "remote-coder": ACPAgentConfig(
                    command=[sys.executable, "-c", "print('never')"],
                    default_cwd="/tmp",
                    remote_login="offline-box",
                    allowed_roles=["admin"],
                    timeout_seconds=10,
                )
            }
        ),
    )
    pool = CorePool(config=cfg)
    mgr = SubagentManager(core_pool=pool, config=cfg)
    try:
        h = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="hi", agent_name="remote-coder", runner="acp"),
            caller_role="admin",
            thread_store=store,
        )
        w = await mgr.wait(
            owner_ref, parent_tid, [h.thread_id], timeout_seconds=15.0, thread_store=store
        )
        p = w["primary"]
        assert p["status"] == "failed"
        assert "未连接" in str(p.get("error") or p.get("result") or "")
    finally:
        await mgr.close()
        reset_remote_worker_registry_for_tests()
