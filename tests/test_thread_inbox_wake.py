"""Thread inbox delivery for background notifications."""

from __future__ import annotations

from pathlib import Path

from agent_core.thread.store import ThreadStore
from agent_core.tools.bash_job_notify import (
    clear_all_tracking_for_tests,
    deliver_via_inject,
    set_notify_dependencies,
)
from system.automation.core_gateway import AutomationCoreGateway
from system.automation.thread_session import (
    INBOX_WAKE_CUE,
    deliver_thread_inbox,
    format_inbox_preface,
    make_thread_session_id,
    parse_thread_session_id,
    pending_wake_inbox,
    register_thread_session_channel,
    set_thread_runtime,
    wake_thread_inbox_if_pending,
)
from system.kernel.scheduler import _infer_memory_owner_from_session_id


def test_deliver_thread_inbox_and_preface(tmp_path: Path) -> None:
    owner = "p_test_owner"
    store = ThreadStore(str(tmp_path / "threads.db"), owner)
    thread = store.create_thread(title="inbox", kind="chat")
    set_thread_runtime(store_for=lambda _owner: store)

    sid = make_thread_session_id(owner, thread.thread_id)
    ok = deliver_thread_inbox(
        sid,
        kind="bash_job",
        payload={"job_id": "j1", "status": "finished", "text": "done"},
        wake=True,
        dedupe_key="bash_job:j1:finished",
        text="job finished",
    )
    assert ok is True
    pending = pending_wake_inbox(sid)
    assert len(pending) == 1
    assert pending[0].kind == "bash_job"
    preface = format_inbox_preface(pending)
    assert "[后台事件]" in preface
    assert "job=j1" in preface


def test_deliver_via_inject_uses_inbox_when_inflight(tmp_path: Path) -> None:
    clear_all_tracking_for_tests()
    owner = "p_test_owner2"
    store = ThreadStore(str(tmp_path / "threads.db"), owner)
    thread = store.create_thread(title="job", kind="chat")
    set_thread_runtime(store_for=lambda _owner: store)
    sid = make_thread_session_id(owner, thread.thread_id)

    class _Sched:
        def session_inflight_request_count(self, _sid: str) -> int:
            return 1

        def inject_turn(self, _req) -> None:
            raise AssertionError("should not inject while inflight for thread session")

    set_notify_dependencies(scheduler=_Sched(), core_pool=None)
    try:
        ok = deliver_via_inject(
            sid,
            "后台任务 j9 已完成",
            note={
                "job_id": "j9",
                "status": "finished",
                "remote": False,
                "source": "cli",
                "user_id": owner,
            },
        )
        assert ok is True
        pending = pending_wake_inbox(sid)
        assert len(pending) == 1
        assert pending[0].payload.get("job_id") == "j9"
    finally:
        set_notify_dependencies(scheduler=None, core_pool=None)
        clear_all_tracking_for_tests()


def test_wake_injects_cue_not_preface(tmp_path: Path) -> None:
    owner = "p_wake_cue"
    store = ThreadStore(str(tmp_path / "threads.db"), owner)
    thread = store.create_thread(title="home", kind="chat")
    set_thread_runtime(store_for=lambda _owner: store)
    sid = make_thread_session_id(owner, thread.thread_id)
    body = "后台任务 j-unique 已完成，不要重复渲染这段"
    deliver_thread_inbox(
        sid,
        kind="bash_job",
        payload={"job_id": "j-unique", "status": "finished", "text": body},
        wake=True,
        text=body,
    )

    class _Sched:
        def __init__(self) -> None:
            self.requests = []

        def session_inflight_request_count(self, _sid: str) -> int:
            return 0

        def inject_turn(self, req) -> None:
            self.requests.append(req)

    sched = _Sched()
    assert wake_thread_inbox_if_pending(sid, scheduler=sched) is True
    assert len(sched.requests) == 1
    assert sched.requests[0].text == INBOX_WAKE_CUE
    assert body not in sched.requests[0].text
    assert sched.requests[0].metadata.get("inbox_wake") is True
    preface = format_inbox_preface(pending_wake_inbox(sid))
    rendered = f"{preface}\n\n{sched.requests[0].text}"
    assert rendered.count(body) == 1
    store.close()


def test_deliver_via_inject_idle_wakes_without_body(tmp_path: Path) -> None:
    clear_all_tracking_for_tests()
    owner = "p_idle_wake"
    store = ThreadStore(str(tmp_path / "threads.db"), owner)
    thread = store.create_thread(title="job", kind="chat")
    set_thread_runtime(store_for=lambda _owner: store)
    sid = make_thread_session_id(owner, thread.thread_id)

    class _Sched:
        def __init__(self) -> None:
            self.requests = []

        def session_inflight_request_count(self, _sid: str) -> int:
            return 0

        def inject_turn(self, req) -> None:
            self.requests.append(req)

    sched = _Sched()
    set_notify_dependencies(scheduler=sched, core_pool=None)
    body = "后台任务 j-idle 已完成"
    try:
        ok = deliver_via_inject(
            sid,
            body,
            note={
                "job_id": "j-idle",
                "status": "finished",
                "remote": False,
                "source": "cli",
                "user_id": owner,
            },
        )
        assert ok is True
        assert len(sched.requests) == 1
        assert sched.requests[0].text == INBOX_WAKE_CUE
        assert body not in sched.requests[0].text
        pending = pending_wake_inbox(sid)
        assert len(pending) == 1
        assert pending[0].payload.get("text") == body
    finally:
        set_notify_dependencies(scheduler=None, core_pool=None)
        clear_all_tracking_for_tests()
        store.close()


def test_p2p_to_thread_uses_inbox_not_inject(tmp_path: Path) -> None:
    import asyncio

    from system.tools.subagent_tools import SendMessageToAgentTool

    owner = "p_p2p"
    store = ThreadStore(str(tmp_path / "threads.db"), owner)
    thread = store.create_thread(title="home", kind="chat")
    child = store.create_thread(
        parent_thread_id=thread.thread_id, kind="subagent", title="worker"
    )
    set_thread_runtime(store_for=lambda _owner: store)
    sid = make_thread_session_id(owner, thread.thread_id)
    child_sid = make_thread_session_id(owner, child.thread_id)

    class _Pool:
        def get_entry(self, entry_sid: str):
            if entry_sid == child_sid:
                return type("_E", (), {"parent_session_id": sid, "profile": None})()
            return None

    class _Sched:
        def __init__(self) -> None:
            self.injected = 0
            self._core_pool = _Pool()

        def session_inflight_request_count(self, _sid: str) -> int:
            return 1

        def inject_turn(self, _req) -> None:
            self.injected += 1

    sched = _Sched()
    tool = SendMessageToAgentTool(scheduler=sched)  # type: ignore[arg-type]
    result = asyncio.run(
        tool.execute(
            session_id=sid,
            content="ping",
            require_reply=False,
            __execution_context__={"session_id": child_sid},
        )
    )
    assert result.success is True
    assert sched.injected == 0
    pending = pending_wake_inbox(sid)
    assert pending and pending[0].kind == "p2p"
    preface = format_inbox_preface(pending)
    assert "ping" in preface
    store.close()


def test_thread_persist_does_not_write_chat_history(tmp_path: Path) -> None:
    import asyncio

    from agent_core.agent.agent import AgentCore

    class _Buf:
        def __init__(self) -> None:
            self.roles: list[str] = []

        def add_user_input(self, content: str, content_refs=None) -> None:
            self.roles.append("user")

        def add_assistant(self, content: str) -> None:
            self.roles.append("assistant")

        def add_tool_result(self, **kwargs) -> None:
            self.roles.append("tool")

        def add_state(self, *args, **kwargs) -> None:
            self.roles.append("state")

    core = AgentCore.__new__(AgentCore)
    core._turn_buffer = _Buf()
    core._thread_content_refs = []
    core._session_id = "thread:p_x:t_y"
    core._thread_id = "t_y"
    core._memory_enabled = True
    core._chat_history_db = None
    asyncio.run(core._persist_chat_message(role="user", content="hello"))
    assert core._turn_buffer.roles == ["user"]
    assert not (tmp_path / "chat_history.db").exists()


def test_restore_agent_from_thread_db_rebuilds_messages(tmp_path: Path) -> None:
    from agent_core.thread.models import NewEvent, ThreadCheckpoint, TurnInput
    from agent_core.thread.runtime import restore_agent_from_thread_db

    owner = "p_restore"
    store = ThreadStore(str(tmp_path / "threads.db"), owner)
    thread = store.create_thread(title="home", kind="chat")
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="记得我"))
    base_seq = store.start_turn(thread.thread_id, turn.turn_id)
    store.commit_turn(
        thread.thread_id,
        turn.turn_id,
        base_seq=base_seq,
        events=[NewEvent(kind="user_input", role="user", text="记得我")],
        checkpoint=ThreadCheckpoint(
            thread_id=thread.thread_id,
            recent_messages=[{"role": "user", "content": "记得我"}],
        ),
    )
    store.close()

    class _Agent:
        def __init__(self) -> None:
            self.messages = None
            self.tool_registry = None

        def restore_from_thread_checkpoint(self, checkpoint: ThreadCheckpoint) -> None:
            self.messages = list(checkpoint.recent_messages)

    agent = _Agent()
    ok = restore_agent_from_thread_db(
        agent,
        owner_dir=tmp_path,
        owner_ref=owner,
        session_id=thread.thread_id,
    )
    assert ok is True
    assert any("记得我" in str(item) for item in (agent.messages or []))


def test_injected_thread_turn_passes_thread_id(tmp_path: Path) -> None:
    from system.automation.thread_session import begin_injected_thread_turn

    owner = "p_wake"
    store = ThreadStore(str(tmp_path / "threads.db"), owner)
    thread = store.create_thread(title="home", kind="chat")
    record, base_seq = begin_injected_thread_turn(
        store,
        thread.thread_id,
        "[后台事件]\ncron finished",
        source="feishu",
        frontend_id="thread_inbox",
    )
    assert record.turn_id == 1
    assert base_seq == 0
    state = store.load_state(thread.thread_id)
    assert state.thread.last_turn_id == 1
    store.close()


def test_thread_session_id_routing_helpers() -> None:
    sid = make_thread_session_id("p_abc", "t_def")
    assert parse_thread_session_id(sid) == ("p_abc", "t_def")
    assert _infer_memory_owner_from_session_id(sid) == ("principal", "p_abc")
    register_thread_session_channel(sid, "feishu")
    assert AutomationCoreGateway.frontend_of_session(sid) == "feishu"
