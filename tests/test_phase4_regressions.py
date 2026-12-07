"""Phase 4 regression tests: 15:18 live incident fixes & Coordinator/Kernel/CorePool seams."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.agent.agent import AgentCore
from agent_core.config import AgentConfig, CommandToolsConfig, Config, LLMConfig, MemoryConfig, ProviderEntry
from agent_core.interfaces import AgentRunInput, AgentRunResult
from agent_core.kernel_interface import CoreProfile
from agent_core.llm import LLMResponse, ToolCall
from agent_core.thread import NewEvent, ThreadCheckpoint, ThreadStore, TurnInput
from agent_core.tools.base import BaseTool, ToolDefinition, ToolResult
from agent_core.tools.call_tool_tool import CallToolTool
from agent_core.tools.versioned_registry import VersionedToolRegistry
from system.automation.auth import AuthError, AuthStore, ChannelHello, ExternalIdentity
from system.automation.core_gateway import AutomationCoreGateway, sanitize_push_metadata
from system.automation.endpoint import AgentEndpoint, AgentRequest
from system.automation.ipc import AutomationIPCClient, AutomationIPCServer
from system.automation.thread_coordinator import CommitPayload, ThreadCoordinator
from system.automation.thread_session import (
    deliver_thread_inbox,
    make_thread_session_id,
    register_thread_session_channel,
    set_thread_runtime,
    wake_thread_inbox_if_pending,
)
from system.automation.turn_profile import TurnProfile
from system.kernel.core_pool import CoreEntry, CorePool
from system.kernel.kernel import AgentKernel


def _test_config(tmp_path: Path) -> Config:
    return Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="test", model="test-model")}, active="default"),
        agent=AgentConfig(max_iterations=3),
        command_tools=CommandToolsConfig(
            enabled=False,
            workspace_isolation_enabled=True,
            workspace_base_dir=str(tmp_path / "ws"),
            bash_os_user_enabled=False,
        ),
        memory=MemoryConfig(
            enabled=True,
            memory_base_dir=str(tmp_path / "memory"),
            qmd_enabled=False,
        ),
    )


# ---------------------------------------------------------------------------
# 15:18 Live Incident Fix #1: Single-Writer Post-Commit Inbox Wake (No 422/460 Race)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1518_incident_inbox_wake_waits_for_user_turn_commit_no_head_conflict(
    tmp_path: Path,
) -> None:
    """Reproduce the 15:18 race: inbox arrives during user turn; wake MUST run AFTER
    commit_turn() using the newly committed head_seq — NEVER stale base_seq."""
    store = ThreadStore(str(tmp_path / "threads.db"), "p_owner")
    thread = store.create_thread(title="密码学")
    sid = make_thread_session_id("p_owner", thread.thread_id)

    wake_seen_bases: list[int] = []
    wake_done = asyncio.Event()

    def wake_factory(s: ThreadStore, tid: str):
        async def _wake(record, base_seq: int) -> CommitPayload:
            wake_seen_bases.append(base_seq)
            state = s.load_state(tid)
            consumed = [item.inbox_id for item in state.pending_inbox]
            wake_done.set()
            return CommitPayload(
                events=[
                    NewEvent(
                        kind="assistant_message",
                        role="assistant",
                        text="密码学也加上了",
                        payload={"content": "密码学也加上了"},
                    )
                ],
                checkpoint=ThreadCheckpoint(
                    thread_id=tid,
                    recent_messages=[{"role": "assistant", "content": "密码学也加上了"}],
                ),
                consumed_inbox_ids=consumed,
                output_text="密码学也加上了",
            )

        return _wake

    coord = ThreadCoordinator(idle_seconds=0.1, wake_runner_factory=wake_factory)
    set_thread_runtime(coordinator=coord, store_for=lambda _o: store)

    async def user_runner(record, base_seq: int) -> CommitPayload:
        assert base_seq == 0
        # Background wake arrives WHILE the user turn is running.
        assert deliver_thread_inbox(
            sid,
            kind="agent_wake",
            payload={"text": "15:10 定时唤醒"},
            wake=True,
            dedupe_key="wake:1510",
        )
        # Calling wake_thread_inbox_if_pending while user turn is running must NOT
        # start a parallel turn with stale base_seq=0!
        assert wake_thread_inbox_if_pending(sid) is True
        await asyncio.sleep(0.02)
        return CommitPayload(
            events=[
                NewEvent(kind="user_input", role="user", text="要加吗"),
                NewEvent(kind="assistant_message", role="assistant", text="好的"),
            ],
            checkpoint=ThreadCheckpoint(thread_id=thread.thread_id),
            output_text="好的",
        )

    try:
        head_after_user = await coord.submit(
            store, thread.thread_id, TurnInput(text="要加吗"), user_runner
        )
        assert head_after_user == 2

        await asyncio.wait_for(wake_done.wait(), timeout=2.0)
        # Allow _worker to finish committing the wake turn.
        await asyncio.sleep(0.05)

        # Wake turn MUST have started AFTER user turn committed head_seq=2!
        assert wake_seen_bases == [2]
        state = store.load_state(thread.thread_id)
        assert state.thread.head_seq == 3
        assert state.pending_inbox == []
        events = store.events_after(thread.thread_id, 0)
        assert [e.text for e in events] == ["要加吗", "好的", "密码学也加上了"]
    finally:
        from system.automation.thread_session import clear_thread_runtime

        clear_thread_runtime(coordinator=coord)
        store.close()


# ---------------------------------------------------------------------------
# 15:18 Live Incident Fix #3: submit() Timeout Cancels Runner Cleanly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1518_incident_submit_timeout_cancels_running_turn_no_stale_commit(
    tmp_path: Path,
) -> None:
    store = ThreadStore(str(tmp_path / "threads.db"), "p_timeout")
    thread = store.create_thread(title="timeout")
    coord = ThreadCoordinator(idle_seconds=0.1, submit_timeout_seconds=0.05)

    cancelled_flag = asyncio.Event()
    finished_after_cancel = False

    async def slow_runner(_record, _base: int) -> CommitPayload:
        nonlocal finished_after_cancel
        try:
            await asyncio.sleep(5.0)
            finished_after_cancel = True
            return CommitPayload(
                events=[NewEvent(kind="assistant_message", role="assistant", text="late")],
                checkpoint=ThreadCheckpoint(thread_id=thread.thread_id),
            )
        except asyncio.CancelledError:
            cancelled_flag.set()
            raise

    with pytest.raises(asyncio.TimeoutError):
        await coord.submit(store, thread.thread_id, TurnInput(text="slow"), slow_runner)

    # Runner MUST actually be cancelled before submit() returns!
    assert cancelled_flag.is_set()
    assert finished_after_cancel is False
    state = store.load_state(thread.thread_id)
    assert state.thread.head_seq == 0
    # Exactly ONE failure inbox item (wake=False), never duplicated.
    assert len(state.pending_inbox) == 1
    assert state.pending_inbox[0].wake is False
    assert "turn timeout" in str(state.pending_inbox[0].payload.get("text"))

    # Next turn on the same Thread succeeds cleanly with base_seq=0!
    async def next_runner(_record, base_seq: int) -> CommitPayload:
        assert base_seq == 0
        return CommitPayload(
            events=[NewEvent(kind="assistant_message", role="assistant", text="recovered")],
            checkpoint=ThreadCheckpoint(thread_id=thread.thread_id),
        )

    head = await coord.submit(
        store, thread.thread_id, TurnInput(text="next"), next_runner
    )
    assert head == 1
    store.close()


# ---------------------------------------------------------------------------
# 15:18 Live Incident Fix #2: poll_frontend_push Strictly JSON-Serializable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1518_incident_poll_frontend_push_strips_commit_payload_and_non_json(
    tmp_path: Path, monkeypatch
) -> None:
    auth_db = tmp_path / "auth.db"
    auth = AuthStore(str(auth_db))
    auth.set_channel_token("feishu", "tok-secret")
    auth.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    # Build real gateway push buffer and inject an intentionally poisoned metadata dict.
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
    sid = "thread:p_user:t_1"
    register_thread_session_channel(sid, "feishu")
    poisoned = AgentRunResult(
        output_text="密码学也加上了",
        metadata={
            "feishu_chat_id": "oc_chat1",
            "_thread_commit_payload": CommitPayload(
                events=[], checkpoint=ThreadCheckpoint(thread_id="t_1")
            ),
            "_internal_obj": object(),
            "nested": {"ok": 1, "_hidden": object()},
        },
    )
    gateway.enqueue_push_result(sid, "req-1518", poisoned)

    sock = str(tmp_path / "push.sock")
    server = AutomationIPCServer(gateway, socket_path=sock)
    await server.start()
    client = AutomationIPCClient(source="feishu", socket_path=sock, timeout_seconds=5)
    try:
        # Channel-authenticated Feishu push forwarder can poll AND ack_push cleanly.
        await client._request(
            "hello",
            {"channel_id": "feishu", "channel_token": "tok-secret"},
        )
        items = await client.poll_frontend_push()
        assert len(items) == 1
        assert items[0]["output_text"] == "密码学也加上了"
        assert items[0]["metadata"] == {
            "feishu_chat_id": "oc_chat1",
            "nested": {"ok": 1},
        }
        # Must not crash json.dumps
        json.dumps(items)
        # ack_push works for channel-authenticated push forwarder!
        ack = await client._request(
            "ack_push", {"session_id": sid, "request_ids": ["req-1518"]}
        )
        assert ack["removed"] == 1
    finally:
        await client.close()
        await server.stop()


# ---------------------------------------------------------------------------
# Security Fix: block_side_effects enforced on get_definition() AND call_tool
# ---------------------------------------------------------------------------


class _MutatingTool(BaseTool):
    @property
    def name(self) -> str:
        return "custom_mutate"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description="Mutate state",
            parameters=[],
            side_effect=True,
        )

    async def execute(self, **kwargs):
        return ToolResult(success=True, message="mutated")


@pytest.mark.asyncio
async def test_call_tool_and_kernel_enforce_block_side_effects_via_get_definition() -> None:
    registry = VersionedToolRegistry()
    registry.register(_MutatingTool())
    call_tool = CallToolTool(registry=registry)

    turn_profile = TurnProfile(
        core_profile_key="s_group:chat",
        deny_tools_extra=frozenset({"forbidden_tool"}),
        block_side_effects=True,
        ask_user_route="oc_group",
        channel_id="feishu",
    )

    # 1. Direct call_tool cannot bypass block_side_effects on a tool whose get_definition().side_effect=True!
    res = await call_tool.execute(
        name="custom_mutate",
        arguments={},
        __execution_context__={"_turn_profile": turn_profile},
    )
    assert res.success is False
    assert res.error == "SIDE_EFFECTS_BLOCKED"

    # 2. AgentKernel also inspects tool_impl.get_definition() (not dead .definition attr)!
    kernel = AgentKernel(tool_registry=registry)

    class _FakeAgent:
        _tool_registry = registry
        _turn_profile = turn_profile
        _core_profile = None
        _config = None
        _source = "feishu"
        _user_id = "s_group"
        _session_id = "thread:s_group:t_1"

        async def run_loop(self, turn_id=0, hooks=None):
            from agent_core.kernel_interface.action import ReturnAction, ToolCallAction

            evt = yield ToolCallAction(
                tool_call_id="tc_1", tool_name="custom_mutate", arguments="{}"
            )
            yield ReturnAction(message=evt.result.error or "")

    out = await kernel.run(_FakeAgent(), turn_id=1)  # type: ignore[arg-type]
    assert out.output_text == "SIDE_EFFECTS_BLOCKED"


# ---------------------------------------------------------------------------
# CorePool + AgentCore Seams: _load preserves Thread context, _hot_update_profile
# keeps ThreadChat*Tool, TurnBuffer records assistant tool_calls & real tool_result
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core_pool_load_preserves_restored_thread_context_and_hot_update_skips_rebuild(
    tmp_path: Path,
) -> None:
    cfg = _test_config(tmp_path)
    owner_dir = tmp_path / "memory" / "p_demo"
    owner_dir.mkdir(parents=True)
    store = ThreadStore(str(owner_dir / "threads.db"), "p_demo")
    th = store.create_thread(title="restore-test")
    t = store.enqueue_turn(th.thread_id, TurnInput(text="第一句记住我"))
    base = store.start_turn(th.thread_id, t.turn_id)
    store.commit_turn(
        th.thread_id,
        t.turn_id,
        base_seq=base,
        events=[
            NewEvent(kind="user_input", role="user", text="第一句记住我"),
            NewEvent(kind="assistant_message", role="assistant", text="我记住了"),
        ],
        checkpoint=ThreadCheckpoint(
            thread_id=th.thread_id,
            turn_count=1,
            recent_messages=[
                {"role": "user", "content": "第一句记住我"},
                {"role": "assistant", "content": "我记住了"},
            ],
        ),
    )
    store.close()

    kernel = AgentKernel(tool_registry=VersionedToolRegistry())
    pool = CorePool(config=cfg, kernel=kernel)
    sid = make_thread_session_id("p_demo", th.thread_id)
    prof_cli = CoreProfile.full_from_config(cfg, frontend_id="cli", dialog_window_id="p_demo")

    agent = await pool.acquire(
        sid,
        source="cli",
        user_id="p_demo",
        profile=prof_cli,
        memory_owner_dir=str(owner_dir),
    )
    try:
        # Context restored from threads.db MUST NOT be wiped by activate_session()!
        msgs = agent.context.get_messages()
        assert any("第一句记住我" in str(m.get("content", "")) for m in msgs)
        assert agent._session_id == sid
        # Thread core MUST NOT open legacy ChatHistoryDB / checkpoint.json
        assert not hasattr(agent, "_chat_history_db")
        assert not hasattr(agent, "_checkpoint_manager")

        # Switching CLI -> Feishu frontend_id or toggling /auto MUST NOT rebuild tool_registry!
        reg_before = agent._tool_registry
        prof_feishu = CoreProfile.full_from_config(
            cfg, frontend_id="feishu", dialog_window_id="p_demo"
        )
        prof_feishu.approvals_reviewer = "auto_review"
        await pool.acquire(
            sid,
            source="feishu",
            user_id="p_demo",
            profile=prof_feishu,
            memory_owner_dir=str(owner_dir),
        )
        assert agent._tool_registry is reg_before
        assert agent._core_profile.approvals_reviewer == "auto_review"
    finally:
        await pool.evict(sid, shutdown=True)


@pytest.mark.asyncio
async def test_agent_turn_buffer_records_tool_calls_and_real_tool_result(
    tmp_path: Path,
) -> None:
    cfg = _test_config(tmp_path)
    store = ThreadStore(str(tmp_path / "threads.db"), "p_buf")
    th = store.create_thread(title="tools")
    agent = AgentCore(
        config=cfg,
        tools=[],
        memory_enabled=False,
        thread_store=store,
        thread_id=th.thread_id,
        owner_ref="p_buf",
    )
    agent.begin_thread_turn(turn_id=1, base_seq=0, channel_id="cli")

    resp = LLMResponse(
        content="先读一下",
        tool_calls=[ToolCall(id="call_real_1", name="read_file", arguments={"path": "a.txt"})],
    )
    agent._add_assistant_message_with_tool_calls(resp)
    failed = ToolResult(success=False, error="NOT_FOUND", message="文件不存在")
    await agent._persist_chat_message(
        role="tool",
        content=failed.to_json(),
        tool_name="read_file",
        tool_call_id="call_real_1",
        tool_result=failed,
    )

    events = agent.drain_thread_events()
    assert len(events) == 2
    assert events[0].kind == "assistant_message"
    assert events[0].payload["tool_calls"][0]["id"] == "call_real_1"
    assert events[1].kind == "tool_result"
    assert events[1].payload["tool_call_id"] == "call_real_1"
    assert events[1].payload["success"] is False
    assert events[1].payload["error"] == "NOT_FOUND"
    store.close()


# ---------------------------------------------------------------------------
# Endpoint Space Overrides & Untrusted UID Channel Hello
# ---------------------------------------------------------------------------


def test_endpoint_space_shares_override_across_speakers_and_rejects_untrusted_uid(
    tmp_path: Path,
) -> None:
    auth = AuthStore(str(tmp_path / "auth.db"))
    stores: dict[str, ThreadStore] = {}

    def store_for(owner_ref: str) -> ThreadStore:
        if owner_ref not in stores:
            stores[owner_ref] = ThreadStore(str(tmp_path / f"{owner_ref}.db"), owner_ref)
        return stores[owner_ref]

    async def dummy_runner(*_a, **_k):
        raise NotImplementedError

    endpoint = AgentEndpoint(auth, ThreadCoordinator(), store_for, dummy_runner)

    # Untrusted peer_uid without configured channel token MUST be rejected.
    untrusted_uid = os.getuid() + 12345
    with pytest.raises(AuthError):
        endpoint.hello(
            ChannelHello(channel_id="feishu", channel_token=None, peer_uid=untrusted_uid)
        )

    # Trusted same-uid Feishu gateway succeeds and two speakers in the same group chat
    # share the group Space's active Thread override!
    session = endpoint.hello(
        ChannelHello(channel_id="feishu", channel_token=None, peer_uid=os.getuid())
    )
    speaker_a = endpoint.authenticate(
        session,
        ExternalIdentity(
            channel_id="feishu",
            external_id="ou_speaker_a",
            chat_id="oc_group_shared",
            chat_type="group",
        ),
    )
    speaker_b = endpoint.authenticate(
        session,
        ExternalIdentity(
            channel_id="feishu",
            external_id="ou_speaker_b",
            chat_id="oc_group_shared",
            chat_type="group",
        ),
    )
    assert speaker_a.owner_ref == speaker_b.owner_ref
    tid = endpoint.new_thread(speaker_a, "群聊话题")
    assert endpoint.active_thread(speaker_b) == tid

    # Archiving another thread updates active_threads if it pointed there
    tid2 = endpoint.new_thread(speaker_a, "群聊话题2")
    auth.set_active_thread(speaker_a.owner_ref, tid)
    assert endpoint.delete_thread(speaker_a, tid) is True
    assert auth.get_active_thread(speaker_a.owner_ref) == tid2
    assert endpoint.follow_default(speaker_b) == tid2
    for s in stores.values():
        s.close()
    auth.close()


# ---------------------------------------------------------------------------
# IPC Pending Turn Replay (was crashing with 6-arg vs 2-arg mismatch!)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ipc_pending_turn_replay_uses_2arg_adapter_and_commits(
    tmp_path: Path, monkeypatch
) -> None:
    auth_db = tmp_path / "auth.db"
    mem_dir = tmp_path / "mem_replay"
    mem_dir.mkdir(parents=True)
    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="replay",
        memory_dir=str(mem_dir),
        role="user",
        legacy_key="cli:local:999",
    )
    auth.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    store = ThreadStore(str(mem_dir / "threads.db"), principal.principal_id)
    th = store.create_thread(title="pending")
    turn = store.enqueue_turn(
        th.thread_id,
        TurnInput(text="未完成的请求"),
        channel_id="cli",
        endpoint_id="local:999",
        author_ref=principal.principal_id,
    )
    store.close()

    replayed = asyncio.Event()

    class _ReplayGateway:
        async def inject_message(self, command, hooks=None):
            _ = hooks
            sink = command.input.metadata.get("_thread_commit_sink")
            if isinstance(sink, list):
                sink.append(
                    CommitPayload(
                        events=[
                            NewEvent(
                                kind="assistant_message",
                                role="assistant",
                                text="已重放完成",
                            )
                        ],
                        checkpoint=ThreadCheckpoint(thread_id=th.thread_id),
                    )
                )
            replayed.set()
            return AgentRunResult(output_text="已重放完成", metadata={})

    server = AutomationIPCServer(
        _ReplayGateway(),  # type: ignore[arg-type]
        socket_path=str(tmp_path / "replay.sock"),
    )
    try:
        server.init_thread_runtime()
        await asyncio.wait_for(replayed.wait(), timeout=3.0)
        await asyncio.sleep(0.05)

        verify_store = ThreadStore(str(mem_dir / "threads.db"), principal.principal_id)
        try:
            assert verify_store.pending_turns() == []
            events = verify_store.events_after(th.thread_id, 0)
            assert any(e.text == "已重放完成" for e in events)
        finally:
            verify_store.close()
    finally:
        await server.stop()
