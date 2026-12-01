"""Regression tests for Wave 1 live-critical audit fixes."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from agent_core.interfaces import AgentRunResult
from agent_core.thread.context_builder import ContextBuilder
from agent_core.thread.models import NewEvent, ThreadCheckpoint, TurnInput
from agent_core.thread.store import ThreadStore
from agent_core.thread.turn_buffer import TurnBuffer
from agent_core.tools.base import ToolResult
from system.automation.auth.store import AuthStore, local_channel_ipc_token_path
from system.automation.core_gateway import AutomationCoreGateway
from system.automation.cron_thread_notify import (
    notify_thread_of_cron_result,
    resolve_principal_for_memory_owner,
)
from system.automation.ipc import AutomationIPCClient, AutomationIPCServer
from system.automation.thread_coordinator import CommitPayload
from system.automation.thread_session import (
    register_thread_session_channel,
    set_thread_runtime,
)


class _DummyEvent(BaseModel):
    event_id: str
    title: str
    when: datetime


class _RecordingGateway:
    def __init__(self) -> None:
        self.injected: list[tuple[str, dict]] = []
        self.cleared: list[str] = []
        self.token_usage_calls: list[str] = []

    async def inject_message(self, command, hooks=None):  # type: ignore[no-untyped-def]
        meta = dict(command.input.metadata or {})
        self.injected.append((command.session_id, meta))
        sink = meta.get("_thread_commit_sink")
        tid = command.session_id.rsplit(":", 1)[-1]
        if isinstance(sink, list):
            sink.append(
                CommitPayload(
                    events=[
                        NewEvent(
                            kind="user_input",
                            role="user",
                            text=command.input.text,
                            payload={"text": command.input.text},
                        ),
                        NewEvent(
                            kind="assistant_message",
                            role="assistant",
                            text="已生成图片",
                            payload={"content": "已生成图片"},
                        ),
                    ],
                    checkpoint=ThreadCheckpoint(
                        thread_id=tid,
                        recent_messages=[
                            {"role": "user", "content": command.input.text},
                            {"role": "assistant", "content": "已生成图片"},
                        ],
                    ),
                )
            )
        return AgentRunResult(
            output_text="已生成图片",
            metadata={
                "feishu_skip_final_reply": False,
                "_error_info": {"kind": "rate_limit", "summary": "slow down"},
                "_secret_internal": object(),
            },
            attachments=[{"type": "image", "path": "/tmp/chart.png"}],
        )

    async def clear_context_for_session(self, session_id=None):
        self.cleared.append(str(session_id or ""))

    async def clear_context(self, session_id=None):
        self.cleared.append(str(session_id or ""))

    def get_token_usage(self, session_id=None):
        self.token_usage_calls.append(str(session_id or ""))
        return {"total_tokens": 0}

    def get_turn_count(self, session_id=None):
        return 1


@pytest.mark.asyncio
async def test_wave1_feishu_local_ipc_token_poll_auth_and_leased_frontend_ack(
    tmp_path: Path, monkeypatch
) -> None:
    auth_db = tmp_path / "auth" / "principals.db"
    auth = AuthStore(str(auth_db))
    auth.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    monkeypatch.delenv("FEISHU_VERIFICATION_TOKEN", raising=False)

    fake_scheduler = SimpleNamespace(
        core_pool=SimpleNamespace(),
        subscribe_out=lambda _sid, _cb: "sub1",
        unsubscribe_out=lambda _sid, _sub: None,
    )
    gateway = AutomationCoreGateway(
        core_session=SimpleNamespace(),  # type: ignore[arg-type]
        kernel_scheduler=fake_scheduler,  # type: ignore[arg-type]
        session_id="cli:root",
    )
    sid = "thread:p_u1:t_1"
    register_thread_session_channel(sid, "feishu")
    gateway.enqueue_push_result(
        sid, "req-1", AgentRunResult(output_text="hello feishu", metadata={"feishu_chat_id": "oc_1"})
    )

    sock = str(tmp_path / "automation.sock")
    server = AutomationIPCServer(gateway, socket_path=sock)
    await server.start()
    server.init_thread_runtime()
    try:
        # Local token file should be auto-provisioned with 0600 permissions
        tok_path = local_channel_ipc_token_path("feishu", str(auth_db))
        assert tok_path.is_file()
        assert (tok_path.stat().st_mode & 0o777) == 0o600

        # Unauthenticated poll_frontend_push MUST be rejected
        unauth = AutomationIPCClient(source="feishu", socket_path=sock, timeout_seconds=5)
        with pytest.raises(RuntimeError, match="未登录"):
            await unauth.poll_frontend_push()

        # Authenticated via auto-discovered local IPC token succeeds
        authed = AutomationIPCClient(source="feishu", socket_path=sock, timeout_seconds=5)
        await authed.hello_channel()
        items = await authed.poll_frontend_push()
        assert len(items) == 1
        assert items[0]["output_text"] == "hello feishu"

        # Even if user switches channel to cli mid-delivery, leased_frontend still authorizes ack_push!
        register_thread_session_channel(sid, "cli")
        removed = await authed.ack_push(sid, ["req-1"])
        assert removed == 1

        # Cross-client Feishu stream recovery (FeishuIPCBridge -> FeishuPushForwarder)
        bridge_client = AutomationIPCClient(source="feishu", socket_path=sock, timeout_seconds=5)
        await bridge_client.hello_channel()
        bridge_key = f"uid:{os.getuid()}:{bridge_client._client_id}"
        server._buffer_stream_recovery(
            sid,
            "req-rec-1",
            {"source": "feishu", "feishu_chat_id": "oc_rec"},
            AgentRunResult(output_text="recovered reply", metadata={"feishu_chat_id": "oc_rec"}),
            client_id=bridge_key,
        )
        poller = AutomationIPCClient(source="feishu", socket_path=sock, timeout_seconds=5)
        await poller.hello_channel()
        rec = await poller.poll_stream_recoveries()
        assert len(rec) == 1 and rec[0]["output_text"] == "recovered reply"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_wave1_thread_turn_preserves_attachments_metadata_permission_sid_and_no_cli_root_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    auth_db = tmp_path / "auth.db"
    auth = AuthStore(str(auth_db))
    p = auth.ensure_principal(
        display_name="bob", memory_dir=str(tmp_path / "mem"), role="user"
    )
    auth.bind_login(principal_id=p.principal_id, channel_id="feishu", external_id="ou_bob")
    auth.set_channel_token("feishu", "sec")
    auth.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    monkeypatch.setenv("FEISHU_VERIFICATION_TOKEN", "sec")

    gw = _RecordingGateway()
    sock = str(tmp_path / "ipc.sock")
    server = AutomationIPCServer(gw, owner_id="root", source="cli", socket_path=sock)
    await server.start()
    client = AutomationIPCClient(source="feishu", socket_path=sock, timeout_seconds=5)
    try:
        ready = await client._ensure_thread_endpoint(
            {"feishu_open_id": "ou_bob", "feishu_chat_type": "p2p"}
        )
        assert ready is True

        # Before any turn exists, slash RPC MUST NOT hit cli:root!
        await client._request("get_token_usage", {})
        assert "cli:root" not in gw.token_usage_calls
        await client._request("clear_context", {})
        assert gw.cleared and gw.cleared[-1].startswith(f"thread:{p.principal_id}:")

        # Interactive Thread turn preserves attachments & sanitized metadata (including _error_info)
        res = await client.run_turn(
            SimpleNamespace(text="画个图", metadata={"feishu_open_id": "ou_bob"})  # type: ignore[arg-type]
        )
        assert res.output_text == "已生成图片"
        assert res.attachments == [{"type": "image", "path": "/tmp/chart.png"}]
        assert res.metadata.get("_error_info") == {"kind": "rate_limit", "summary": "slow down"}
        assert "_secret_internal" not in res.metadata
        assert client.active_session_id == res.metadata["thread_id"]
        # Permission session id must be bound to real thread:{owner}:{tid}, NOT cli:root!
        last_sid, last_meta = gw.injected[-1]
        assert last_meta.get("_ipc_permission_session_id") == last_sid
        assert last_sid.startswith(f"thread:{p.principal_id}:")
    finally:
        await client.close()
        await server.stop()


def test_wave1_turn_buffer_pydantic_commit_and_context_builder_replay(tmp_path: Path) -> None:
    store = ThreadStore(str(tmp_path / "threads.db"), "p_test")
    try:
        th = store.create_thread(title="schedule")
        turn = store.enqueue_turn(th.thread_id, TurnInput(text="add meeting"))
        base_seq = store.start_turn(th.thread_id, turn.turn_id)
        buf = TurnBuffer(th.thread_id, turn.turn_id, base_seq)
        buf.add_user_input("add meeting")
        buf.add_assistant(
            "",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "add_event", "arguments": "{}"},
                }
            ],
        )
        ev = _DummyEvent(
            event_id="e1",
            title="Sync",
            when=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
        )
        res = ToolResult(
            success=True,
            data={"event": ev, "path": Path("/tmp/a.txt")},
            message="已创建日程",
        )
        buf.add_tool_result("call_1", "add_event", res)
        buf.add_assistant("日程已添加")
        head = store.commit_turn(
            th.thread_id,
            turn.turn_id,
            base_seq=base_seq,
            events=buf.drain(),
            checkpoint=ThreadCheckpoint(
                thread_id=th.thread_id, upto_seq=0, recent_messages=[]
            ),
        )
        assert head == 4

        # Replay from seq 0 must retain full tool_result JSON data
        import dataclasses

        state = store.load_state(th.thread_id)
        # Simulate checkpoint behind tail events
        state = dataclasses.replace(
            state,
            checkpoint=ThreadCheckpoint(
                thread_id=th.thread_id, upto_seq=0, recent_messages=[]
            ),
            tail_events=store.events_after(th.thread_id, 0),
        )
        msgs = ContextBuilder().build(state)
        tool_msg = next(m for m in msgs if m["role"] == "tool")
        parsed = json.loads(tool_msg["content"])
        assert parsed["success"] is True
        assert parsed["data"]["event"]["title"] == "Sync"
        assert parsed["data"]["path"] == "/tmp/a.txt"
    finally:
        store.close()


def test_wave1_cron_owner_resolution_and_subagent_child_thread(
    tmp_path: Path, monkeypatch
) -> None:
    from system.tools.subagent_tools import _open_subagent_thread

    auth_db = tmp_path / "auth.db"
    mem_p = tmp_path / "mem_p"
    mem_s = tmp_path / "mem_s"
    mem_p.mkdir()
    mem_s.mkdir()
    auth = AuthStore(str(auth_db))
    p = auth.ensure_principal(display_name="u", memory_dir=str(mem_p), legacy_key="feishu:ou_u")
    s = auth.ensure_space(channel_id="feishu", external_id="oc_grp9", memory_dir=str(mem_s))
    auth.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    assert resolve_principal_for_memory_owner(f"feishu:{p.principal_id}").principal_id == p.principal_id
    assert resolve_principal_for_memory_owner(f"cli:{p.principal_id}").principal_id == p.principal_id
    assert resolve_principal_for_memory_owner(f"principal:{p.principal_id}").principal_id == p.principal_id
    assert resolve_principal_for_memory_owner(s.space_id).space_id == s.space_id
    assert resolve_principal_for_memory_owner("feishu:oc_grp9").space_id == s.space_id

    # Real ThreadStore child thread creation for subagent (legacy_key bug fix)
    p_store = ThreadStore(str(mem_p / "threads.db"), p.principal_id)
    try:
        parent = p_store.create_thread(title="main")
        set_thread_runtime(store_for=lambda ref: p_store if ref == p.principal_id else None)
        child_tid = _open_subagent_thread(
            f"thread:{p.principal_id}:{parent.thread_id}", "sub-123", "run analysis"
        )
        assert child_tid is not None
        child_meta = p_store.get_thread(child_tid)
        assert child_meta is not None and child_meta.parent_thread_id == parent.thread_id
        # Space cron notification also works
        s_store = ThreadStore(str(mem_s / "threads.db"), s.space_id)
        try:
            s_chat = s_store.create_thread(title="group")
            ok = notify_thread_of_cron_result(
                memory_owner=s.space_id,
                job_name="daily",
                result_text="done",
                task_id="t1",
                wake=False,
                notify_thread_id=s_chat.thread_id,
            )
            assert ok is True
        finally:
            s_store.close()
    finally:
        set_thread_runtime(store_for=None)
        p_store.close()


@pytest.mark.asyncio
async def test_wave1_deliver_feishu_error_card_and_cli_single_command_slash(monkeypatch) -> None:
    from frontend.feishu.reply_dispatch import deliver_feishu_agent_result
    from macchiato_bot_cli.main import run_single_command

    client = SimpleNamespace(
        send_interactive_card=AsyncMock(),
        send_text_message=AsyncMock(),
        send_reply_attachments=AsyncMock(),
    )
    res = AgentRunResult(
        output_text="raw error",
        metadata={
            "feishu_skip_final_reply": True,
            "_error_info": {"kind": "rate_limit", "summary": "too fast"},
        },
        attachments=[{"type": "image", "path": "/tmp/x.png"}],
    )
    await deliver_feishu_agent_result(client=client, chat_id="oc_1", result=res)
    client.send_interactive_card.assert_awaited_once()
    client.send_reply_attachments.assert_awaited_once()

    # Single-command CLI slash command must NOT call run_turn!
    fake_agent = SimpleNamespace(
        _thread_endpoint_ready=True,
        thread_list=AsyncMock(return_value={"threads": [{"thread_id": "t_1", "title": "CLI", "current": True}]}),
        run_turn=AsyncMock(side_effect=AssertionError("must not invoke LLM for slash command")),
    )
    out = await run_single_command(fake_agent, "/thread list")
    assert "t_1" in out and "CLI" in out
    fake_agent.run_turn.assert_not_called()
