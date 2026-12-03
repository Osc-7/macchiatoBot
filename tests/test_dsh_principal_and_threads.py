"""End-to-end tests for DSH Principal login, multi-Thread workspace isolation, tool_exec, and stream cancel."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_core.thread.store import ThreadStore
from system.automation.auth.store import AuthStore
from system.automation.core_gateway import (
    _persist_thread_remote_workspace,
    _saved_thread_remote_workspace,
)
from system.automation.endpoint import AgentEndpoint
from system.automation.ipc import AutomationIPCClient, AutomationIPCServer
from system.automation.thread_coordinator import ThreadCoordinator


@pytest.mark.asyncio
async def test_dsh_bind_code_issue_redeem_and_whoami(tmp_path: Path, monkeypatch) -> None:
    auth_db = tmp_path / "principals.db"
    mem_dir = tmp_path / "mem_p1"
    mem_dir.mkdir(parents=True)
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    auth_store = AuthStore(auth_db)
    principal = auth_store.ensure_principal(
        display_name="admin", role="admin", memory_dir=str(mem_dir)
    )
    auth_store.bind_login(
        principal_id=principal.principal_id,
        channel_id="cli",
        external_id=f"local:{os.getuid()}",
    )
    dsh_token = "dsh-test-secret"
    auth_store.set_channel_token("dsh", dsh_token)

    coord = ThreadCoordinator()
    endpoint = AgentEndpoint(
        auth_store=auth_store,
        coordinator=coord,
        store_for=lambda owner: ThreadStore(mem_dir / "threads.db", owner_ref=owner),
        runner=AsyncMock(),
    )

    gateway = MagicMock()
    gateway.get_token_usage.return_value = {"total_tokens": 0}
    gateway.get_turn_count.return_value = 0
    gateway.remote_workspace_status.return_value = {
        "active": False,
        "worker_online": None,
        "state": None,
        "connected_workers": [],
    }

    sock_path = tmp_path / "ipc.sock"
    server = AutomationIPCServer(gateway, socket_path=str(sock_path))
    server._auth_store = auth_store
    server._agent_endpoint = endpoint
    await server.start()
    writer = None
    try:
        # 1. Local CLI client issues a 6-digit DSH bind code
        cli_client = AutomationIPCClient(socket_path=str(sock_path))
        try:
            await cli_client._ensure_thread_endpoint({})
            issued = await cli_client._thread_request(
                "thread_bind_issue", {"channel_id": "dsh"}
            )
            code = issued["code"]
            assert len(code) == 6 and code.isdigit()
        finally:
            await cli_client.close()

        # 2. DSH client redeems the bind code with a new external_id and logs in
        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        try:

            async def call(req_id: int, method: str, params: dict) -> dict:
                writer.write(
                    (
                        json.dumps({"id": req_id, "method": method, "params": params})
                        + "\n"
                    ).encode()
                )
                await writer.drain()
                line = await reader.readline()
                return json.loads(line.decode())

            r1 = await call(
                1,
                "hello",
                {
                    "client_id": "dsh:s1",
                    "channel_id": "dsh",
                    "channel_token": dsh_token,
                    "host_id": "local",
                    "endpoint_id": "dsh:s1",
                },
            )
            assert r1["ok"] is True

            r2 = await call(
                2,
                "thread_bind_redeem",
                {
                    "client_id": "dsh:s1",
                    "code": code,
                    "external_id": "dsh:web:alice",
                },
            )
            assert r2["ok"] is True
            assert r2["result"]["principal_id"] == principal.principal_id

            r3 = await call(
                3,
                "thread_login",
                {
                    "client_id": "dsh:s1",
                    "external_id": "dsh:web:alice",
                    "endpoint_id": "dsh:s1",
                },
            )
            assert r3["ok"] is True
            assert r3["result"]["owner_ref"] == principal.principal_id

            r4 = await call(4, "thread_whoami", {"client_id": "dsh:s1"})
            assert r4["ok"] is True
            channels = {
                b["channel_id"]: b["external_id"] for b in r4["result"]["bindings"]
            }
            assert channels["dsh"] == "dsh:web:alice"
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        await server.stop()


def test_per_thread_remote_workspace_isolation(tmp_path: Path, monkeypatch) -> None:
    """Thread A binding a remote workspace must NOT leak onto a newly created Thread B."""
    auth_db = tmp_path / "principals.db"
    mem_dir = tmp_path / "mem_p1"
    mem_dir.mkdir(parents=True)
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    auth_store = AuthStore(auth_db)
    principal = auth_store.ensure_principal(
        display_name="admin", role="admin", memory_dir=str(mem_dir)
    )
    pid = principal.principal_id

    t_store = ThreadStore(mem_dir / "threads.db", owner_ref=pid)
    t_a = t_store.create_thread(title="Experiment A", kind="chat")
    t_b = t_store.create_thread(title="General Chat B", kind="chat")
    t_store.close()

    sid_a = f"thread:{pid}:{t_a.thread_id}"
    sid_b = f"thread:{pid}:{t_b.thread_id}"

    snap_a = {
        "login": "sii2",
        "requested_path": "/root/exp",
        "resolved_path": "/root/exp",
    }
    _persist_thread_remote_workspace(sid_a, snap_a)

    has_a, got_a = _saved_thread_remote_workspace(sid_a)
    has_b, got_b = _saved_thread_remote_workspace(sid_b)
    assert has_a is True and got_a == snap_a
    assert has_b is False and got_b is None

    # Release on Thread A stores explicit None without affecting other threads
    _persist_thread_remote_workspace(sid_a, None)
    has_a2, got_a2 = _saved_thread_remote_workspace(sid_a)
    assert has_a2 is True and got_a2 is None
    auth_store.close()


@pytest.mark.asyncio
async def test_dsh_tool_exec_and_stream_disconnect_cancel(
    tmp_path: Path, monkeypatch
) -> None:
    auth_db = tmp_path / "principals.db"
    mem_dir = tmp_path / "mem_p1"
    mem_dir.mkdir(parents=True)
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    auth_store = AuthStore(auth_db)
    principal = auth_store.ensure_principal(
        display_name="admin", role="admin", memory_dir=str(mem_dir)
    )
    auth_store.bind_login(
        principal_id=principal.principal_id,
        channel_id="dsh",
        external_id="dsh:test-user",
    )
    dsh_token = "dsh-test-secret"
    auth_store.set_channel_token("dsh", dsh_token)

    started_event = asyncio.Event()
    cancelled_event = asyncio.Event()

    async def slow_runner(*_args, **_kwargs):
        started_event.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled_event.set()
            raise
        return SimpleNamespace(text="done", metadata={}, attachments=[])

    coord = ThreadCoordinator()
    endpoint = AgentEndpoint(
        auth_store=auth_store,
        coordinator=coord,
        store_for=lambda owner: ThreadStore(mem_dir / "threads.db", owner_ref=owner),
        runner=slow_runner,
    )

    gateway = MagicMock()
    gateway.execute_tool_for_session = AsyncMock(
        return_value={
            "success": True,
            "data": {"stdout": "file1.py\n"},
            "message": "ok",
            "error": None,
        }
    )
    terminal = MagicMock()
    terminal.cancel = AsyncMock(return_value=True)

    sock_path = tmp_path / "ipc.sock"
    server = AutomationIPCServer(
        gateway, socket_path=str(sock_path), terminal=terminal
    )
    server._auth_store = auth_store
    server._agent_endpoint = endpoint
    server._thread_coordinator = coord
    await server.start()
    writer = None
    try:
        reader, writer = await asyncio.open_unix_connection(str(sock_path))

        async def call(req_id: int, method: str, params: dict) -> dict:
            writer.write(
                (
                    json.dumps({"id": req_id, "method": method, "params": params})
                    + "\n"
                ).encode()
            )
            await writer.drain()
            line = await reader.readline()
            return json.loads(line.decode())

        await call(
            1,
            "hello",
            {
                "client_id": "dsh:win1",
                "channel_id": "dsh",
                "channel_token": dsh_token,
                "host_id": "local",
                "endpoint_id": "dsh:win1",
            },
        )
        await call(
            2,
            "thread_login",
            {
                "client_id": "dsh:win1",
                "external_id": "dsh:test-user",
                "endpoint_id": "dsh:win1",
            },
        )
        t_res = await call(
            3, "thread_new", {"client_id": "dsh:win1", "title": "DSH Window 1"}
        )
        tid = t_res["result"]["thread_id"]

        # Verify tool_exec routes to the exact owned Thread session
        exec_res = await call(
            4,
            "tool_exec",
            {
                "client_id": "dsh:win1",
                "tool": "bash",
                "args": {"command": "ls"},
            },
        )
        assert exec_res["ok"] is True
        assert exec_res["result"]["data"]["stdout"] == "file1.py\n"
        gateway.execute_tool_for_session.assert_awaited_once_with(
            f"thread:{principal.principal_id}:{tid}",
            "bash",
            {"command": "ls"},
        )

        # Start a slow streaming turn, then disconnect socket (simulating DSH Stop button)
        writer.write(
            (
                json.dumps(
                    {
                        "id": 5,
                        "method": "run_turn_stream",
                        "params": {
                            "client_id": "dsh:win1",
                            "thread_id": tid,
                            "text": "run long task",
                            "cancel_on_disconnect": True,
                        },
                    }
                )
                + "\n"
            ).encode()
        )
        await writer.drain()
        await asyncio.wait_for(started_event.wait(), timeout=3.0)

        writer.close()
        await writer.wait_closed()

        await asyncio.wait_for(cancelled_event.wait(), timeout=3.0)
        assert cancelled_event.is_set()
        terminal.cancel.assert_awaited_once_with(
            f"thread:{principal.principal_id}:{tid}"
        )
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        await server.stop()


@pytest.mark.asyncio
async def test_gateway_execute_tool_for_session_injects_os_user_context() -> None:
    from agent_core.tools.base import ToolResult
    from system.automation.core_gateway import AutomationCoreGateway

    captured_kwargs: dict = {}

    class _DummyTool:
        async def execute(self, **kwargs):
            captured_kwargs.update(kwargs)
            return ToolResult(success=True, data={"stdout": "hi"}, message="ok")

    dummy_tool = _DummyTool()
    mock_registry = MagicMock()
    mock_registry.get.side_effect = lambda name: dummy_tool if name == "bash" else None

    fake_agent = SimpleNamespace(
        _core_profile=None,
        _config=None,
        _source="dsh",
        _user_id="p_1",
        _owner_ref="p_1",
        _os_user="m_principal_demo",
        _memory_owner_dir="/tmp/mem",
        _session_id="thread:p_1:t_1",
        _parent_session_id="",
    )
    mock_scheduler = MagicMock()
    mock_scheduler._kernel = SimpleNamespace(_tool_registry=mock_registry)

    gw = AutomationCoreGateway(kernel_scheduler=mock_scheduler)
    gw._acquire_keeping_owner = AsyncMock(return_value=fake_agent)  # type: ignore[method-assign]
    gw.mark_activity = AsyncMock()  # type: ignore[method-assign]

    res = await gw.execute_tool_for_session(
        "thread:p_1:t_1", "bash", {"command": "pwd"}
    )
    assert res["success"] is True
    assert res["data"] == {"stdout": "hi"}
    assert captured_kwargs["__execution_context__"]["os_user"] == "m_principal_demo"
    assert captured_kwargs["__execution_context__"]["session_id"] == "thread:p_1:t_1"


@pytest.mark.asyncio
async def test_thread_fork_and_archive_ipc(tmp_path: Path, monkeypatch) -> None:
    from agent_core.thread.models import NewEvent, ThreadCheckpoint, TurnInput

    auth_db = tmp_path / "principals.db"
    mem_dir = tmp_path / "mem_fork"
    mem_dir.mkdir(parents=True)
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    auth_store = AuthStore(auth_db)
    principal = auth_store.ensure_principal(
        display_name="admin", role="admin", memory_dir=str(mem_dir)
    )
    auth_store.bind_login(
        principal_id=principal.principal_id,
        channel_id="dsh",
        external_id="dsh:fork-user",
    )
    dsh_token = "dsh-fork-secret"
    auth_store.set_channel_token("dsh", dsh_token)

    store = ThreadStore(mem_dir / "threads.db", owner_ref=principal.principal_id)
    parent = store.create_thread(
        title="Original Deck",
        meta={"remote_workspace": {"login": "macbook", "requested_path": "~/slides"}},
    )
    turn = store.enqueue_turn(parent.thread_id, TurnInput(text="请帮我整理 slides"))
    store.start_turn(parent.thread_id, turn.turn_id)
    store.commit_turn(
        parent.thread_id,
        turn.turn_id,
        base_seq=0,
        events=[
            NewEvent(kind="user_message", role="user", text="请帮我整理 slides", payload={"content": "请帮我整理 slides"}),
            NewEvent(kind="assistant_message", role="assistant", text="好的，我来看一下", payload={"content": "好的，我来看一下"}),
        ],
        checkpoint=ThreadCheckpoint(
            thread_id=parent.thread_id,
            upto_seq=2,
            turn_count=1,
            recent_messages=[
                {"role": "user", "content": "请帮我整理 slides"},
                {"role": "assistant", "content": "好的，我来看一下"},
            ],
        ),
    )

    coord = ThreadCoordinator()
    endpoint = AgentEndpoint(
        auth_store=auth_store,
        coordinator=coord,
        store_for=lambda owner: ThreadStore(mem_dir / "threads.db", owner_ref=owner),
        runner=AsyncMock(),
    )
    gateway = MagicMock()
    gateway.expire_session = AsyncMock()
    sock_path = tmp_path / "ipc_fork.sock"
    server = AutomationIPCServer(gateway, socket_path=str(sock_path))
    server._auth_store = auth_store
    server._agent_endpoint = endpoint
    server._thread_coordinator = coord
    await server.start()
    writer = None
    try:
        reader, writer = await asyncio.open_unix_connection(str(sock_path))

        async def call(req_id: int, method: str, params: dict) -> dict:
            writer.write((json.dumps({"id": req_id, "method": method, "params": params}) + "\n").encode())
            await writer.drain()
            line = await reader.readline()
            return json.loads(line.decode())

        await call(1, "hello", {"client_id": "dsh:fork1", "channel_id": "dsh", "channel_token": dsh_token, "host_id": "local", "endpoint_id": "dsh:fork1"})
        await call(2, "thread_login", {"client_id": "dsh:fork1", "external_id": "dsh:fork-user", "endpoint_id": "dsh:fork1"})

        fork_res = await call(
            3,
            "thread_fork",
            {
                "client_id": "dsh:fork1",
                "source_thread_id": parent.thread_id,
                "title": "Deck Variant B",
            },
        )
        assert fork_res["ok"] is True
        child_tid = fork_res["result"]["thread_id"]
        assert child_tid != parent.thread_id
        assert fork_res["result"]["parent_thread_id"] == parent.thread_id
        assert fork_res["result"]["head_seq"] == 2

        child_meta = store.get_thread(child_tid)
        assert child_meta is not None
        assert child_meta.title == "Deck Variant B"
        assert child_meta.meta.get("remote_workspace", {}).get("login") == "macbook"
        child_events = store.events_after(child_tid, 0)
        assert [e.text for e in child_events] == ["请帮我整理 slides", "好的，我来看一下"]

        # Archive child via thread_archive
        arch_res = await call(
            4,
            "thread_archive",
            {"client_id": "dsh:fork1", "thread_id": child_tid},
        )
        assert arch_res["ok"] is True
        assert arch_res["result"]["archived"] is True
        listed = await call(5, "thread_list", {"client_id": "dsh:fork1", "limit": 50})
        tids = [t["thread_id"] for t in listed["result"]["threads"]]
        assert parent.thread_id in tids
        assert child_tid not in tids
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        await server.stop()


def test_stage_content_items_to_workspace(tmp_path: Path, monkeypatch) -> None:
    from system.automation.core_gateway import _stage_content_items_to_workspace

    owner_dir = tmp_path / "owner_ws"
    owner_dir.mkdir(parents=True)
    src_html = tmp_path / "src_slides.html"
    src_html.write_text("<html><title>WF Slides</title><body>Hello</body></html>", encoding="utf-8")
    src_png = tmp_path / "src_shot.png"
    src_png.write_bytes(b"\x89PNG\r\n\x1a\n1234")

    monkeypatch.setattr(
        "agent_core.agent.workspace_paths.ensure_workspace_owner_layout",
        lambda *_a, **_kw: {"owner_dir": str(owner_dir)},
    )

    items = [
        {
            "type": "user_file",
            "path": str(src_html),
            "name": "slides.html",
            "mime_type": "text/html",
            "stage_to_workspace": True,
        },
        {
            "type": "media_ref",
            "media_type": "image",
            "path": str(src_png),
            "name": "shot.png",
            "mime_type": "image/png",
            "stage_to_workspace": True,
        },
    ]
    staged = _stage_content_items_to_workspace(items, source="dsh", user_id="p_demo")
    assert len(staged) == 2
    assert "stage_to_workspace" not in staged[0]
    assert staged[0]["path"].startswith(str(owner_dir / "uploads" / "dsh"))
    assert Path(staged[0]["path"]).read_text(encoding="utf-8").startswith("<html>")
    assert "WF Slides" in staged[0]["preview_text"]
    assert staged[1]["path"].startswith(str(owner_dir / "uploads" / "dsh"))
    assert Path(staged[1]["path"]).read_bytes() == b"\x89PNG\r\n\x1a\n1234"
