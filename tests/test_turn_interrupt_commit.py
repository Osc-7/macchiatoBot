"""Tests for partial-commit turn interruption (/stop, disconnect, timeout, mid-turn error) and bash cleanup."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.agent.agent import AgentCore
from agent_core.context import ConversationContext
from agent_core.thread import (
    ContextBuilder,
    NewEvent,
    ThreadCheckpoint,
    ThreadStore,
    TurnBuffer,
    TurnInput,
)
from agent_core.tools.base import ToolResult
from agent_core.tools.bash_tool import BashTool
from system.automation.auth.models import AuthContext
from system.automation.auth.store import AuthStore
from system.automation.endpoint import AgentEndpoint
from system.automation.ipc import AutomationIPCClient, AutomationIPCServer
from system.automation.thread_coordinator import CommitPayload, ThreadCoordinator


def _bare_core(thread_id: str = "t_1", turn_id: int = 1) -> AgentCore:
    core = object.__new__(AgentCore)
    core._context = ConversationContext()
    core._turn_buffer = TurnBuffer(thread_id, turn_id, 0, channel_id="dsh")
    core._session_logger = None
    core._timezone = "Asia/Shanghai"
    core._session_id = f"thread:p_1:{thread_id}"
    core._thread_id = thread_id
    core._current_turn_id = turn_id
    core._last_prompt_tokens = 999
    core._reset_turn_interrupt_tracking()
    return core


def test_store_commit_turn_supports_interrupted_status(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "threads.db", owner_ref="p_1")
    try:
        thread = store.create_thread(title="主对话", kind="chat")
        inbox_id = store.append_inbox(thread.thread_id, "topic_digest", {"title": "旧话题", "summary": "结论"}, wake=False)
        turn = store.enqueue_turn(thread.thread_id, TurnInput(text="帮我查日志"))
        base_seq = store.start_turn(thread.thread_id, turn.turn_id)

        with pytest.raises(ValueError):
            store.commit_turn(
                thread.thread_id,
                turn.turn_id,
                base_seq=base_seq,
                events=[],
                checkpoint=ThreadCheckpoint(thread_id=thread.thread_id, recent_messages=[]),
                turn_status="failed",  # type: ignore[arg-type]
            )

        head = store.commit_turn(
            thread.thread_id,
            turn.turn_id,
            base_seq=base_seq,
            events=[
                NewEvent(kind="user_input", role="user", text="帮我查日志", payload={"text": "帮我查日志"}),
                NewEvent(kind="turn_interrupted", role="system", text="本轮已被用户中断", payload={"turn_id": turn.turn_id}),
            ],
            checkpoint=ThreadCheckpoint(
                thread_id=thread.thread_id,
                recent_messages=[
                    {"role": "user", "content": "帮我查日志"},
                    {"role": "assistant", "content": "[系统提示] 本轮已被用户中断"},
                ],
            ),
            consumed_inbox_ids=[inbox_id],
            turn_status="interrupted",
            error="turn cancelled",
        )
        assert head == 2
        row = store._conn.execute(
            "SELECT status, error, finished_at FROM turns WHERE thread_id=? AND turn_id=?",
            (thread.thread_id, turn.turn_id),
        ).fetchone()
        assert row["status"] == "interrupted"
        assert row["error"] == "turn cancelled"
        assert row["finished_at"] is not None
        assert store.pop_pending_inbox(thread.thread_id) is None
    finally:
        store.close()


def test_finalize_interrupted_turn_partial_stream_and_context_builder_match(tmp_path: Path) -> None:
    core = _bare_core()
    core._context.add_user_message("总结一下 autocanvas 架构")
    core._turn_buffer.add_user_input("总结一下 autocanvas 架构")
    core._active_stream_chunks = ["它主要分为 ", "采集与转写两层"]

    assert core.finalize_interrupted_turn("turn cancelled", include_user_only=True) is True
    # Idempotent repeat call must not double events
    snap_count = len(core._turn_buffer.snapshot())
    assert core.finalize_interrupted_turn("turn cancelled", include_user_only=True) is True
    assert len(core._turn_buffer.snapshot()) == snap_count

    # No consecutive assistant messages in hot context
    roles = [m["role"] for m in core._context.messages]
    assert roles == ["user", "assistant"]
    assert "采集与转写两层" in core._context.messages[-1]["content"]
    assert "[系统提示]" in core._context.messages[-1]["content"]

    # Rebuilding from committed tail events via ContextBuilder yields the exact same alternation
    store = ThreadStore(tmp_path / "threads.db", owner_ref="p_1")
    try:
        t = store.create_thread(title="主对话", kind="chat")
        turn = store.enqueue_turn(t.thread_id, TurnInput(text="总结一下 autocanvas 架构"))
        base = store.start_turn(t.thread_id, turn.turn_id)
        events = core.drain_thread_events()
        assert [e.kind for e in events] == ["user_input", "assistant_message", "turn_interrupted"]
        assert events[1].payload.get("interrupted") is True
        store.commit_turn(
            t.thread_id,
            turn.turn_id,
            base_seq=base,
            events=events,
            checkpoint=ThreadCheckpoint(thread_id=t.thread_id, recent_messages=[]),
            turn_status="interrupted",
            error="turn cancelled",
        )
        # Simulate rebuilding from events when checkpoint.recent_messages is behind
        state = store.load_state(t.thread_id)
        state = SimpleNamespace(
            checkpoint=ThreadCheckpoint(thread_id=t.thread_id, recent_messages=[]),
            tail_events=store.events_after(t.thread_id, 0),
        )
        rebuilt = ContextBuilder().build(state)  # type: ignore[arg-type]
        assert [m["role"] for m in rebuilt] == ["user", "assistant"]
        assert "采集与转写两层" in rebuilt[-1]["content"]
        assert "[系统提示]" in rebuilt[-1]["content"]
    finally:
        store.close()


def test_finalize_interrupted_turn_multi_tool_batch_isomorphic() -> None:
    core = _bare_core()
    core._context.add_user_message("查三个文件并跑脚本")
    core._turn_buffer.add_user_input("查三个文件并跑脚本")

    tool_calls = [
        {"id": "tc_1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        {"id": "tc_2", "type": "function", "function": {"name": "bash", "arguments": '{"command":"sleep 240"}'}},
        {"id": "tc_3", "type": "function", "function": {"name": "write_file", "arguments": "{}"}},
    ]
    core._context.add_assistant_message(content="", tool_calls=tool_calls)
    core._turn_buffer.add_assistant("", tool_calls=tool_calls)
    core._active_tool_batch = [("tc_1", "read_file"), ("tc_2", "bash"), ("tc_3", "write_file")]

    r1 = ToolResult(success=True, data={"ok": 1}, message="已读取")
    core._context.add_tool_result("tc_1", r1)
    core._turn_buffer.add_tool_result("tc_1", "read_file", r1)
    core._completed_tool_ids.add("tc_1")

    core._active_tool_call = ("tc_2", "bash")
    core.record_tool_interrupt_info(
        {
            "command": "sleep 240",
            "job_id": "job_abc",
            "pid": 4242,
            "log_path": "/tmp/job_abc.log",
            "log_tail": "partial output line",
            "process_stopped": True,
        }
    )

    assert core.finalize_interrupted_turn("turn cancelled", include_user_only=True) is True

    ctx_tools = [m for m in core._context.messages if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in ctx_tools] == ["tc_1", "tc_2", "tc_3"]
    tc2_body = json.loads(ctx_tools[1]["content"])
    assert tc2_body["error"] == "CANCELLED"
    assert tc2_body["data"]["stdout"] == "partial output line"
    assert tc2_body["data"]["process_stopped"] is True
    tc3_body = json.loads(ctx_tools[2]["content"])
    assert tc3_body["error"] == "CANCELLED_SKIPPED"

    buf_events = core.drain_thread_events()
    buf_tools = [e for e in buf_events if e.kind == "tool_result"]
    assert [e.payload["tool_call_id"] for e in buf_tools] == ["tc_1", "tc_2", "tc_3"]
    assert buf_tools[1].payload["error"] == "CANCELLED"
    assert buf_tools[2].payload["error"] == "CANCELLED_SKIPPED"
    assert buf_events[-1].kind == "turn_interrupted"
    assert buf_events[-1].payload["interrupted_tool"] == "bash"


def test_finalize_interrupted_turn_skips_step1_hard_error_but_keeps_after_tool() -> None:
    # Step 1 LLM 401/500 with 0 tools & 0 streamed text -> keep failed, do not pollute history
    core1 = _bare_core()
    core1._context.add_user_message("hello")
    core1._turn_buffer.add_user_input("hello")
    assert core1.finalize_interrupted_turn("HTTP 401", include_user_only=False) is False

    # Step 2 LLM 502 after tool completed -> preserve completed tool
    core2 = _bare_core()
    core2._context.add_user_message("查一下")
    core2._turn_buffer.add_user_input("查一下")
    tc = [{"id": "tc_a", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]
    core2._context.add_assistant_message(content="", tool_calls=tc)
    core2._turn_buffer.add_assistant("", tool_calls=tc)
    ok = ToolResult(success=True, data="hi", message="ok")
    core2._context.add_tool_result("tc_a", ok)
    core2._turn_buffer.add_tool_result("tc_a", "bash", ok)
    assert core2.finalize_interrupted_turn("HTTP 502", include_user_only=False) is True
    assert core2.drain_thread_events()[-1].kind == "turn_interrupted"


@pytest.mark.asyncio
async def test_coordinator_cancel_waits_for_partial_commit_and_avoids_inbox_spam(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "threads.db", owner_ref="p_1")
    coord = ThreadCoordinator()
    started = asyncio.Event()
    try:
        thread = store.create_thread(title="主对话", kind="chat")

        async def runner(record, base_seq):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                return CommitPayload(
                    events=[
                        NewEvent(kind="user_input", role="user", text="跑一个耗时任务", payload={"text": "跑一个耗时任务"}),
                        NewEvent(kind="assistant_message", role="assistant", text="已完成前半段", payload={"content": "已完成前半段", "interrupted": True}),
                        NewEvent(kind="turn_interrupted", role="system", text="本轮已被用户中断", payload={"turn_id": record.turn_id, "partial_assistant": True}),
                    ],
                    checkpoint=ThreadCheckpoint(
                        thread_id=thread.thread_id,
                        recent_messages=[
                            {"role": "user", "content": "跑一个耗时任务"},
                            {"role": "assistant", "content": "已完成前半段\n\n[系统提示] 本轮已被用户中断"},
                        ],
                    ),
                    status="interrupted",
                    error="turn cancelled",
                )
            raise AssertionError("unreachable")

        submit_task = asyncio.create_task(
            coord.submit(store, thread.thread_id, TurnInput(text="跑一个耗时任务"), runner)
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)

        assert await coord.cancel_running_turn(thread.thread_id) is True
        # Strictly AFTER cancel_running_turn returns, partial commit must already be visible in SQLite
        assert store.get_thread(thread.thread_id).head_seq == 3
        with pytest.raises(asyncio.CancelledError):
            await submit_task
        # No noisy "上一轮执行失败: turn cancelled" inbox entry
        assert store.pop_pending_inbox(thread.thread_id) is None

        row = store._conn.execute(
            "SELECT status, error FROM turns WHERE thread_id=? ORDER BY turn_id DESC LIMIT 1",
            (thread.thread_id,),
        ).fetchone()
        assert row["status"] == "interrupted"
        assert row["error"] == "turn cancelled"

        # Mid-turn exception with original_error commits partial progress AND propagates error
        async def failing_runner(record, base_seq):
            return CommitPayload(
                events=[
                    NewEvent(kind="user_input", role="user", text="第二步报错", payload={"text": "第二步报错"}),
                    NewEvent(kind="turn_interrupted", role="system", text="异常中断", payload={"turn_id": record.turn_id}),
                ],
                checkpoint=ThreadCheckpoint(thread_id=thread.thread_id, recent_messages=[]),
                status="interrupted",
                error="upstream 502",
                original_error=RuntimeError("upstream 502"),
            )

        with pytest.raises(RuntimeError, match="upstream 502"):
            await coord.submit(store, thread.thread_id, TurnInput(text="第二步报错"), failing_runner)
        assert store.get_thread(thread.thread_id).head_seq == 5
    finally:
        await coord.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_ipc_thread_cancel_returns_head_seq_and_list_messages_stays_clean(
    tmp_path: Path, monkeypatch
) -> None:
    auth_db = tmp_path / "principals.db"
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    auth_store = AuthStore(auth_db)
    principal = auth_store.ensure_principal(display_name="u1", role="admin", memory_dir=str(mem_dir))
    auth_store.set_channel_token("dsh", "tok-1")
    auth_store.bind_login(principal_id=principal.principal_id, channel_id="dsh", external_id="dsh-u1")
    store = ThreadStore(mem_dir / "threads.db", owner_ref=principal.principal_id)
    coord = ThreadCoordinator()
    started = asyncio.Event()

    async def runner(auth, thread_id, request, record, base_seq, profile):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            return CommitPayload(
                events=[
                    NewEvent(kind="user_input", role="user", text=request.text, payload={"text": request.text}, channel_id="dsh"),
                    NewEvent(kind="turn_interrupted", role="system", text="本轮已被用户中断", payload={"turn_id": record.turn_id}),
                ],
                checkpoint=ThreadCheckpoint(thread_id=thread_id, recent_messages=[]),
                status="interrupted",
                error="turn cancelled",
            )
        raise AssertionError("unreachable")

    ep = AgentEndpoint(
        auth_store=auth_store,
        coordinator=coord,
        store_for=lambda _o: store,
        runner=runner,
    )
    sock = tmp_path / "ipc.sock"
    server = AutomationIPCServer(SimpleNamespace(), socket_path=str(sock))
    server._auth_store = auth_store
    server._agent_endpoint = ep
    await server.start()
    try:
        c1 = AutomationIPCClient(socket_path=str(sock))
        await c1._request("hello", {"client_id": "d1", "channel_id": "dsh", "channel_token": "tok-1"})
        login = await c1._request("thread_login", {"client_id": "d1", "external_id": "dsh-u1", "endpoint_id": "d1"})
        created = await c1._request("thread_new", {"client_id": "d1", "title": "测试中断"})
        tid = created["thread_id"]
        assert login["principal_id"] == principal.principal_id

        bg = asyncio.create_task(
            c1._request("thread_input", {"client_id": "d1", "thread_id": tid, "text": "用阿里云 ASR"})
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)

        c2 = AutomationIPCClient(socket_path=str(sock))
        await c2._request("hello", {"client_id": "d1:cancel", "channel_id": "dsh", "channel_token": "tok-1"})
        await c2._request("thread_login", {"client_id": "d1:cancel", "external_id": "dsh-u1", "endpoint_id": "d1:cancel"})
        res = await c2._request("thread_cancel", {"client_id": "d1:cancel", "thread_id": tid})
        assert res["cancelled"] is True
        assert res["status"] == "interrupted"
        assert res["head_seq"] == 2
        with pytest.raises(Exception):
            await bg

        # Decision 2A: list_messages omits turn_interrupted, keeping chat history clean
        dsh_auth = AuthContext(
            principal_id=principal.principal_id,
            binding_id="b1",
            owner_ref=principal.principal_id,
            author_ref=principal.principal_id,
            role="admin",
            channel_id="dsh",
            endpoint_id="d1",
            memory_dir=str(mem_dir),
        )
        msgs = ep.list_messages(dsh_auth, thread_id=tid, limit=20)
        assert [m["role"] for m in msgs] == ["user"]
        assert msgs[0]["content"] == "用阿里云 ASR"
    finally:
        await server.stop()
        await coord.shutdown()
        store.close()
        auth_store.close()


@pytest.mark.asyncio
async def test_bash_tool_foreground_cancel_kills_process_and_captures_tail(tmp_path: Path) -> None:
    fake_bash = SimpleNamespace(
        _config=SimpleNamespace(base_dir=str(tmp_path), subprocess_env=None),
        capture_session=AsyncMock(return_value=None),
        _kill_process=AsyncMock(),
    )
    tool = BashTool(bash=fake_bash, security=SimpleNamespace())
    exec_ctx: dict = {}

    task = asyncio.create_task(
        tool._execute_local_sync_via_job(
            command="echo hello-before-stop; sleep 30",
            hard_timeout_seconds=60.0,
            wait_window_seconds=30.0,
            wait_for_completion=True,
            exec_ctx=exec_ctx,
        )
    )
    await asyncio.sleep(0.35)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    info = exec_ctx.get("_interrupt_info")
    assert isinstance(info, dict)
    assert info["process_stopped"] is True
    assert "hello-before-stop" in info["log_tail"]
    pid = int(info["pid"])
    # Process group must be terminated (no orphan sleep 30)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)

    # Explicit background job started earlier stays alive after a later foreground cancel
    from agent_core.job_manager import get_job_manager

    mgr = get_job_manager(workspace_root=str(tmp_path.resolve()))
    bg_handle = await mgr.start_job("sleep 20", cwd=str(tmp_path), timeout_seconds=30.0)
    try:
        fg_task = asyncio.create_task(
            tool._execute_local_sync_via_job(
                command="sleep 20",
                hard_timeout_seconds=30.0,
                wait_window_seconds=20.0,
                wait_for_completion=True,
                exec_ctx={},
            )
        )
        await asyncio.sleep(0.25)
        fg_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await fg_task
        bg_status = await mgr.job_status(bg_handle.job_id)
        assert bg_status is not None and bg_status.is_alive is True
    finally:
        await mgr.stop_job(bg_handle.job_id, grace_seconds=0.5)


def test_scheduler_capture_interrupted_thread_commit_helper(tmp_path: Path) -> None:
    from system.kernel.scheduler import KernelScheduler

    store = ThreadStore(tmp_path / "threads.db", owner_ref="p_1")
    try:
        t = store.create_thread(title="主对话", kind="chat")
        core = _bare_core(thread_id=t.thread_id, turn_id=1)
        core._working_memory = SimpleNamespace(compression_round=0, running_summary="")
        core._goal_store = SimpleNamespace(to_checkpoint_data=lambda: [])
        core._token_usage = {}
        core._checkpoint_preferred_llm_provider = lambda: ""
        core._consumed_inbox_ids = [77]
        core._context.add_user_message("执行中断测试")
        core._turn_buffer.add_user_input("执行中断测试")
        sink: list[CommitPayload] = []

        ok = KernelScheduler._capture_interrupted_thread_commit(
            agent=core,
            thread_store=store,
            thread_id=t.thread_id,
            thread_turn_id=1,
            thread_base_seq=0,
            thread_commit_sink=sink,
            auto_thread_fence=False,
            session_id=f"thread:p_1:{t.thread_id}",
            reason="turn cancelled",
            include_user_only=True,
        )
        assert ok is True
        assert len(sink) == 1
        assert sink[0].status == "interrupted"
        assert sink[0].consumed_inbox_ids == [77]
        assert core._consumed_inbox_ids == []
    finally:
        store.close()


@pytest.mark.asyncio
async def test_kernel_run_propagates_cancelled_error_during_tool_execute() -> None:
    from agent_core.kernel_interface import ReturnAction, ToolCallAction
    from system.kernel.kernel import AgentKernel

    started = asyncio.Event()
    release_forever = asyncio.Event()
    recorded: list[dict] = []
    resumed_with_tool_result: list[object] = []

    class _FakeRegistry:
        def get(self, _name: str):
            return None

        async def execute(self, _name: str, **kwargs):
            started.set()
            try:
                await release_forever.wait()
            except asyncio.CancelledError:
                kwargs["__execution_context__"]["_interrupt_info"] = {
                    "command": "sleep 30",
                    "process_stopped": True,
                }
                raise

    class _FakeAgent:
        _session_id = "thread:p_1:t_1"
        _parent_session_id = ""
        _source = "dsh"
        _user_id = "p_1"
        _owner_ref = "p_1"
        _os_user = ""
        _memory_owner_dir = ""
        _core_profile = None
        _turn_profile = None
        _config = None
        _context = None
        _current_visible_tools: set[str] = set()

        def record_tool_interrupt_info(self, info: dict) -> None:
            recorded.append(info)

        async def run_loop(self, turn_id: int = 0, hooks=None):
            ev = yield ToolCallAction(
                tool_call_id="tc_1",
                tool_name="sleep_probe",
                arguments={"purpose": "test cancel"},
            )
            resumed_with_tool_result.append(ev)
            yield ReturnAction(message="should not reach", status="completed")

    kernel = AgentKernel(_FakeRegistry())  # type: ignore[arg-type]
    task = asyncio.create_task(kernel.run(_FakeAgent(), turn_id=1))  # type: ignore[arg-type]
    await asyncio.wait_for(started.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert recorded == [{"command": "sleep 30", "process_stopped": True}]
    assert resumed_with_tool_result == []


@pytest.mark.asyncio
async def test_coordinator_concurrent_double_cancel_does_not_interrupt_cleanup(
    tmp_path: Path,
) -> None:
    store = ThreadStore(tmp_path / "threads.db", owner_ref="p_1")
    coord = ThreadCoordinator()
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleanup_completed = 0
    cleanup_interrupted = False
    try:
        thread = store.create_thread(title="主对话", kind="chat")

        async def runner(record, _base_seq):
            nonlocal cleanup_completed, cleanup_interrupted
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cleanup_started.set()
                try:
                    await cleanup_release.wait()
                except asyncio.CancelledError:
                    cleanup_interrupted = True
                    raise
                cleanup_completed += 1
                return CommitPayload(
                    events=[
                        NewEvent(
                            kind="user_input",
                            role="user",
                            text="长时间任务",
                            payload={"text": "长时间任务"},
                        ),
                        NewEvent(
                            kind="turn_interrupted",
                            role="system",
                            text="本轮已被用户中断",
                            payload={"turn_id": record.turn_id},
                        ),
                    ],
                    checkpoint=ThreadCheckpoint(
                        thread_id=thread.thread_id,
                        recent_messages=[{"role": "user", "content": "长时间任务"}],
                    ),
                    status="interrupted",
                    error="turn cancelled",
                )
            raise AssertionError("unreachable")

        submit_task = asyncio.create_task(
            coord.submit(store, thread.thread_id, TurnInput(text="长时间任务"), runner)
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)

        c1 = asyncio.create_task(coord.cancel_running_turn(thread.thread_id))
        await asyncio.wait_for(cleanup_started.wait(), timeout=5.0)
        c2 = asyncio.create_task(coord.cancel_running_turn(thread.thread_id))

        await asyncio.sleep(0.05)
        assert cleanup_interrupted is False
        assert not c1.done()
        assert not c2.done()

        cleanup_release.set()
        assert await c1 is True
        assert await c2 is True
        assert cleanup_completed == 1
        assert cleanup_interrupted is False
        with pytest.raises(asyncio.CancelledError):
            await submit_task

        assert store.get_thread(thread.thread_id).head_seq == 2
        row = store._conn.execute(
            "SELECT status, error FROM turns WHERE thread_id=? ORDER BY turn_id DESC LIMIT 1",
            (thread.thread_id,),
        ).fetchone()
        assert row["status"] == "interrupted"
        assert row["error"] == "turn cancelled"
    finally:
        await coord.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_core_gateway_cancel_shields_cancel_session_tasks_from_double_cancel() -> None:
    from agent_core.interfaces import AgentRunInput
    from system.automation.core_gateway import AutomationCoreGateway

    wait_started = asyncio.Event()
    cancel_started = asyncio.Event()
    cancel_release = asyncio.Event()
    cancel_finished = False
    cancel_calls = 0

    class _FakeScheduler:
        async def submit(self, req):
            return req.request_id

        async def wait_result(self, _handle):
            wait_started.set()
            await asyncio.Event().wait()

        async def cancel_session_tasks(self, _sid: str) -> bool:
            nonlocal cancel_finished, cancel_calls
            cancel_calls += 1
            cancel_started.set()
            await cancel_release.wait()
            cancel_finished = True
            return True

    gw = object.__new__(AutomationCoreGateway)
    gw._source = "dsh"
    gw._owner_id = "p_1"
    gw._active_session_id = "thread:p_1:t_1"
    gw._pending_submits = set()
    gw._ensure_subscribed = lambda _sid: None
    gw.mark_activity = AsyncMock()
    gw._kernel_scheduler = _FakeScheduler()

    task = asyncio.create_task(
        gw._run_turn_via_scheduler(
            "thread:p_1:t_1",
            AgentRunInput(text="hi", metadata={"_principal_os_user": "ubuntu"}),
        )
    )
    await asyncio.wait_for(wait_started.wait(), timeout=5.0)

    task.cancel()
    await asyncio.wait_for(cancel_started.wait(), timeout=5.0)
    task.cancel()
    await asyncio.sleep(0.05)

    assert not task.done()
    assert cancel_finished is False

    cancel_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancel_finished is True
    assert cancel_calls == 1
