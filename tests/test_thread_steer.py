"""Tests for mid-turn user steering (DSH 插话发送) routed into the running AgentCore turn."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.agent.agent import AgentCore
from agent_core.context import ConversationContext
from agent_core.kernel_interface import ReturnAction
from agent_core.thread import ThreadStore, TurnBuffer
from system.automation.auth.models import AuthContext, AuthError
from system.automation.endpoint import AgentEndpoint
from system.kernel.kernel import AgentKernel


def _bare_core() -> AgentCore:
    core = object.__new__(AgentCore)
    core._steer_queue = []
    core._steer_open = False
    core._context = ConversationContext()
    core._turn_buffer = TurnBuffer("t_1", 1, 0, channel_id="dsh")
    core._session_logger = None
    core._timezone = "Asia/Shanghai"
    core._session_id = "thread:p_1:t_1"
    core._last_prompt_tokens = 123
    return core


@pytest.mark.asyncio
async def test_core_steer_queue_only_open_while_driven_and_drains_into_context() -> None:
    core = _bare_core()
    assert core.enqueue_steer("还没开始") is False

    core.open_steer()
    assert core.accepts_steer is True
    assert core.enqueue_steer("   ") is False
    assert core.enqueue_steer("不是，你回忆一下，之前不都是在 daemon 上跑的吗") is True

    traces: list[dict] = []
    hooks = SimpleNamespace(on_trace_event=lambda evt: traces.append(evt))
    merged = await core._drain_steer(7, hooks)
    assert merged == 1
    assert core._steer_queue == []
    last = core._context.get_messages()[-1]
    assert last["role"] == "user"
    assert "daemon 上跑的吗" in str(last["content"])
    events = core._turn_buffer.snapshot()
    assert [e.kind for e in events] == ["user_input"]
    assert events[0].text == "不是，你回忆一下，之前不都是在 daemon 上跑的吗"
    assert events[0].payload["content_refs"] == []
    assert traces == [
        {"type": "user_steer", "turn_id": 7, "text": "不是，你回忆一下，之前不都是在 daemon 上跑的吗"}
    ]
    assert core._last_prompt_tokens is None

    # Leftovers at close are dropped, never leaked into the next turn
    core.enqueue_steer("收尾时才到")
    assert core.close_steer() == 1
    assert core.enqueue_steer("回合已结束") is False
    assert await core._drain_steer(8) == 0


@pytest.mark.asyncio
async def test_kernel_opens_steer_for_run_and_closes_on_return_and_error() -> None:
    kernel = AgentKernel(tool_registry=SimpleNamespace())
    seen: list[bool] = []

    class FakeAgent:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail
            self.opened = 0
            self.closed = 0
            self.accepting = False

        def open_steer(self) -> None:
            self.opened += 1
            self.accepting = True

        def close_steer(self) -> int:
            self.closed += 1
            self.accepting = False
            return 0

        async def run_loop(self, turn_id: int = 0, hooks=None):
            seen.append(self.accepting)
            if self.fail:
                raise RuntimeError("llm down")
            yield ReturnAction(message="ok", status="completed")

    ok_agent = FakeAgent()
    result = await kernel.run(ok_agent, turn_id=1)
    assert result.output_text == "ok"
    assert (ok_agent.opened, ok_agent.closed, ok_agent.accepting) == (1, 1, False)

    bad_agent = FakeAgent(fail=True)
    with pytest.raises(RuntimeError):
        await kernel.run(bad_agent, turn_id=2)
    assert (bad_agent.opened, bad_agent.closed, bad_agent.accepting) == (1, 1, False)
    assert seen == [True, True]


def test_endpoint_steer_thread_routes_to_running_core_only(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "threads.db", owner_ref="p_1")
    try:
        thread = store.create_thread(title="主对话", kind="chat")
        running: set[str] = set()
        coordinator = SimpleNamespace(is_running=lambda tid: tid in running)
        auth_store = SimpleNamespace(get_endpoint_override=lambda *a, **k: None)
        ep = AgentEndpoint(
            auth_store=auth_store,
            coordinator=coordinator,
            store_for=lambda owner: store,
            runner=AsyncMock(),
        )
        auth = AuthContext(
            principal_id="p_1",
            binding_id="b_1",
            owner_ref="p_1",
            author_ref="p_1",
            role="admin",
            channel_id="dsh",
            endpoint_id="dsh:1",
            memory_dir=str(tmp_path),
        )
        core = _bare_core()
        pool = SimpleNamespace(
            get_live_entry=lambda sid: SimpleNamespace(agent=core)
            if sid == f"thread:p_1:{thread.thread_id}"
            else None
        )

        with pytest.raises(ValueError):
            ep.steer_thread(auth, thread.thread_id, "  ", core_pool=pool)

        res = ep.steer_thread(auth, thread.thread_id, "补充一句", core_pool=pool)
        assert res == {"accepted": False, "thread_id": thread.thread_id, "reason": "not_running"}

        running.add(thread.thread_id)
        res = ep.steer_thread(auth, thread.thread_id, "补充一句", core_pool=pool)
        assert res["accepted"] is False and res["reason"] == "closing"

        core.open_steer()
        res = ep.steer_thread(auth, thread.thread_id, "补充一句", core_pool=pool)
        assert res == {"accepted": True, "thread_id": thread.thread_id, "reason": ""}
        assert core._steer_queue == ["补充一句"]

        empty_pool = SimpleNamespace(get_live_entry=lambda sid: None)
        res = ep.steer_thread(auth, thread.thread_id, "补充", core_pool=empty_pool)
        assert res["accepted"] is False and res["reason"] == "no_core"

        with pytest.raises(AuthError):
            ep.steer_thread(auth, "t_not_mine", "补充", core_pool=pool)
    finally:
        store.close()
