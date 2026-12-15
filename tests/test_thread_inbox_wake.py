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


def test_inbox_wake_user_input_hidden_from_user_views_but_preserved_for_llm(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    from agent_core.thread.context_builder import ContextBuilder
    from agent_core.thread.models import (
        NewEvent,
        ThreadCheckpoint,
        ThreadState,
        TurnInput,
    )
    from agent_core.thread.turn_buffer import TurnBuffer
    from system.automation.auth.models import AuthContext
    from system.automation.auth.store import AuthStore
    from system.automation.endpoint import AgentEndpoint
    from system.automation.thread_coordinator import ThreadCoordinator
    from system.automation.thread_session import is_internal_inbox_wake_event
    from system.automation.thread_titler import collect_title_messages
    from system.automation.topic_digest_worker import collect_unsynced_topic_dialogue

    auth_store = AuthStore(str(tmp_path / "principals.db"))
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    principal = auth_store.ensure_principal(
        display_name="tester",
        memory_dir=str(mem_dir),
        role="admin",
    )
    store = ThreadStore(str(mem_dir / "threads.db"), owner_ref=principal.principal_id)
    ep = AgentEndpoint(
        auth_store=auth_store,
        coordinator=ThreadCoordinator(),
        store_for=lambda _owner: store,
        runner=AsyncMock(),
    )
    auth = AuthContext(
        principal_id=principal.principal_id,
        binding_id="b1",
        owner_ref=principal.principal_id,
        author_ref=principal.principal_id,
        role="admin",
        channel_id="dsh",
        endpoint_id="d1",
        memory_dir=str(mem_dir),
    )
    th = store.create_thread(title="主对话", kind="chat")

    # Turn 1: normal user turn
    t1 = store.enqueue_turn(th.thread_id, TurnInput(text="查看状态"), channel_id="dsh")
    b1 = store.start_turn(th.thread_id, t1.turn_id)
    buf1 = TurnBuffer(th.thread_id, t1.turn_id, b1, channel_id="dsh")
    buf1.add_user_input("查看状态")
    buf1.add_assistant("一切正常")
    seq1 = store.commit_turn(
        th.thread_id,
        t1.turn_id,
        base_seq=b1,
        events=buf1.drain(),
        checkpoint=ThreadCheckpoint(thread_id=th.thread_id, upto_seq=b1 + 2),
    )

    # Turn 2: new structured inbox_wake turn with multi-step assistant replies
    t2 = store.enqueue_turn(
        th.thread_id,
        TurnInput(text=INBOX_WAKE_CUE, metadata={"inbox_wake": True}),
        kind="system",
        channel_id="system",
    )
    b2 = store.start_turn(th.thread_id, t2.turn_id)
    buf2 = TurnBuffer(th.thread_id, t2.turn_id, b2, channel_id="dsh")
    buf2.add_user_input(INBOX_WAKE_CUE, inbox_wake=True)
    buf2.add_assistant("先跑一次状态检查。")
    buf2.add_assistant("17:36 检查结果：没有新码。")
    seq2 = store.commit_turn(
        th.thread_id,
        t2.turn_id,
        base_seq=b2,
        events=buf2.drain(),
        checkpoint=ThreadCheckpoint(thread_id=th.thread_id, upto_seq=b2 + 3),
    )

    # Turn 3: historical inbox_wake row without payload["inbox_wake"]
    t3 = store.enqueue_turn(
        th.thread_id, TurnInput(text=INBOX_WAKE_CUE), kind="system", channel_id="dsh"
    )
    b3 = store.start_turn(th.thread_id, t3.turn_id)
    store.commit_turn(
        th.thread_id,
        t3.turn_id,
        base_seq=b3,
        events=[
            NewEvent(
                kind="user_input",
                role="user",
                text=INBOX_WAKE_CUE,
                payload={"text": INBOX_WAKE_CUE, "content_refs": []},
                channel_id="dsh",
            ),
            NewEvent(
                kind="assistant_message",
                role="assistant",
                text="17:47 收尾确认完成。",
                payload={"content": "17:47 收尾确认完成。"},
                channel_id="dsh",
            ),
        ],
        checkpoint=ThreadCheckpoint(thread_id=th.thread_id, upto_seq=b3 + 2),
    )
    assert seq2 > seq1

    # 1. ContextBuilder still reconstructs user/assistant alternation from committed events for the LLM
    loaded = store.load_state(th.thread_id)
    replay_state = ThreadState(
        thread=loaded.thread,
        checkpoint=ThreadCheckpoint(thread_id=th.thread_id, upto_seq=0),
        tail_events=store.events_after(th.thread_id, 0),
        pending_inbox=[],
    )
    llm_msgs = ContextBuilder().build(replay_state)
    user_llm_texts = [m["content"] for m in llm_msgs if m["role"] == "user"]
    assert user_llm_texts == ["查看状态", INBOX_WAKE_CUE, INBOX_WAKE_CUE]

    # 2. list_messages omits synthetic wake user prompts and exposes turn_id
    visible = ep.list_messages(auth, thread_id=th.thread_id, limit=20)
    assert [(m["role"], m["content"], m.get("turn_id")) for m in visible] == [
        ("user", "查看状态", t1.turn_id),
        ("assistant", "一切正常", t1.turn_id),
        ("assistant", "先跑一次状态检查。", t2.turn_id),
        ("assistant", "17:36 检查结果：没有新码。", t2.turn_id),
        ("assistant", "17:47 收尾确认完成。", t3.turn_id),
    ]
    assert all(m["content"] != INBOX_WAKE_CUE for m in visible)

    # 3. Title & digest collectors also omit synthetic wake prompts
    title_msgs = collect_title_messages(store, th.thread_id)
    assert all(text != INBOX_WAKE_CUE for _, text in title_msgs)
    digest_pairs, _, user_cnt, assistant_cnt = collect_unsynced_topic_dialogue(
        store, th.thread_id
    )
    assert user_cnt == 1
    assert assistant_cnt == 4
    assert all(text != INBOX_WAKE_CUE for _, text in digest_pairs)

    # 4. recover_on_startup marks interrupted system wake turns with inbox_wake=True
    t4 = store.enqueue_turn(
        th.thread_id,
        TurnInput(text="自定义唤醒语", metadata={"inbox_wake": True}),
        kind="system",
        channel_id="system",
    )
    store.start_turn(th.thread_id, t4.turn_id)
    report = store.recover_on_startup()
    assert len(report.interrupted_turns) == 1
    tail_events = store.events_after(th.thread_id, 0)
    recovered_user = [ev for ev in tail_events if ev.turn_id == t4.turn_id and ev.kind == "user_input"]
    assert len(recovered_user) == 1
    assert recovered_user[0].payload.get("inbox_wake") is True
    assert is_internal_inbox_wake_event(recovered_user[0]) is True
    assert all(
        m["content"] != "自定义唤醒语"
        for m in ep.list_messages(auth, thread_id=th.thread_id, limit=20)
    )
    store.close()


def test_agent_core_begin_thread_turn_propagates_inbox_wake_flag(
    tmp_path: Path,
) -> None:
    import asyncio

    from agent_core.agent.agent import AgentCore

    owner = "p_wake_flag"
    store = ThreadStore(str(tmp_path / "threads.db"), owner)
    th = store.create_thread(title="home", kind="chat")

    core = AgentCore.__new__(AgentCore)
    core._thread_store = store
    core._thread_id = th.thread_id
    core._owner_ref = owner
    core._thread_content_refs = []
    core._thread_inbox_wake = False

    core.begin_thread_turn(turn_id=1, base_seq=0, channel_id="dsh", inbox_wake=True)
    asyncio.run(core._persist_chat_message(role="user", content=INBOX_WAKE_CUE))
    ev1 = core._turn_buffer.drain()
    assert len(ev1) == 1
    assert ev1[0].payload.get("inbox_wake") is True

    core.begin_thread_turn(turn_id=2, base_seq=1, channel_id="dsh")
    asyncio.run(core._persist_chat_message(role="user", content="普通消息"))
    ev2 = core._turn_buffer.drain()
    assert len(ev2) == 1
    assert "inbox_wake" not in ev2[0].payload
    store.close()


def test_inbox_wake_digest_cards_and_persisted_reply_attachments(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent_core.agent.agent import AgentCore
    from agent_core.agent.media_helpers import mark_attachment_delivered
    from agent_core.thread.context_builder import ContextBuilder
    from agent_core.thread.models import ThreadCheckpoint, ThreadState, TurnInput
    from agent_core.thread.turn_buffer import TurnBuffer
    from agent_core.tools.base import ToolResult
    from system.automation.auth.models import AuthContext
    from system.automation.auth.store import AuthStore
    from system.automation.endpoint import AgentEndpoint
    from system.automation.thread_coordinator import ThreadCoordinator
    from system.automation.thread_session import summarize_inbox_items_for_display
    from system.automation.thread_titler import collect_title_messages
    from system.automation.topic_digest_worker import collect_unsynced_topic_dialogue

    # 1. summarize_inbox_items_for_display formats bash_job / agent_wake / subagent and skips topic_digest
    cards = summarize_inbox_items_for_display(
        [
            SimpleNamespace(
                kind="bash_job",
                payload={
                    "job_id": "job_d2c267182090",
                    "status": "finished",
                    "remote": True,
                    "remote_login": "macbook",
                    "exit_code": 0,
                    "duration_seconds": 12.4,
                    "command": "fc-list : family | grep -i pingfang",
                    "log_path": "/tmp/job.log",
                },
            ),
            SimpleNamespace(
                kind="agent_wake",
                payload={
                    "wake_id": "wake-123",
                    "label": "autocanvas-下课查签",
                    "text": "[定时唤醒] autocanvas-下课查签\n检查 autocanvas status\n(wake_id=wake-123)",
                },
            ),
            SimpleNamespace(
                kind="topic_digest",
                payload={"title": "应跳过", "summary": "非唤醒摘要"},
            ),
        ]
    )
    assert [c["category"] for c in cards] == ["job", "wake"]
    assert cards[0]["title"] == "fc-list : family | grep -i pingfang"
    assert "远程(macbook)" in cards[0]["summary"]
    assert "exit=0" in cards[0]["summary"]
    assert cards[1]["title"] == "autocanvas-下课查签"
    assert cards[1]["summary"] == "检查 autocanvas status"
    assert "[定时唤醒]" not in cards[1]["summary"]

    # 2. Persist wake inbox_items + reply_attachment (even when already inline-delivered by Feishu!)
    auth_store = AuthStore(str(tmp_path / "principals.db"))
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    principal = auth_store.ensure_principal(
        display_name="tester2",
        memory_dir=str(mem_dir),
        role="admin",
    )
    store = ThreadStore(str(mem_dir / "threads.db"), owner_ref=principal.principal_id)
    ep = AgentEndpoint(
        auth_store=auth_store,
        coordinator=ThreadCoordinator(),
        store_for=lambda _owner: store,
        runner=AsyncMock(),
    )
    auth = AuthContext(
        principal_id=principal.principal_id,
        binding_id="b2",
        owner_ref=principal.principal_id,
        author_ref=principal.principal_id,
        role="admin",
        channel_id="dsh",
        endpoint_id="d2",
        memory_dir=str(mem_dir),
    )
    th = store.create_thread(title="主对话", kind="chat")

    t1 = store.enqueue_turn(
        th.thread_id,
        TurnInput(text=INBOX_WAKE_CUE, metadata={"inbox_wake": True}),
        kind="system",
        channel_id="system",
    )
    b1 = store.start_turn(th.thread_id, t1.turn_id)

    core = AgentCore.__new__(AgentCore)
    core._thread_store = store
    core._thread_id = th.thread_id
    core._owner_ref = principal.principal_id
    core._thread_content_refs = []
    core._outgoing_attachments = []
    core.begin_thread_turn(turn_id=t1.turn_id, base_seq=b1, channel_id="dsh", inbox_wake=True)
    core._thread_inbox_display_items = cards
    core._turn_buffer.add_user_input(
        INBOX_WAKE_CUE,
        inbox_wake=True,
        inbox_items=cards,
    )
    # Simulate Feishu already inline-delivering a remote PPTX attachment (marked delivered + content_base64)
    feishu_att = {
        "type": "file",
        "path": "/tmp/macchiato_remote_media_0/slides-abcdef1234.pptx",
        "workspace_path": "/Users/alice/Desktop/quarterly-report.pptx",
        "file_name": "quarterly-report.pptx",
        "content_base64": "AAAA",
    }
    mark_attachment_delivered(feishu_att)
    core._collect_outgoing_attachment(
        ToolResult(
            success=True,
            message="ok",
            metadata={"outgoing_attachment": feishu_att},
        )
    )
    # Feishu inline-delivered attachment should NOT duplicate into _outgoing_attachments,
    # yet MUST still persist cleanly into TurnBuffer without content_base64!
    assert core._outgoing_attachments == []
    core._turn_buffer.add_assistant("查完字体，已重新生成 PPT。")
    events_to_commit = core._turn_buffer.drain()
    att_evs = [ev for ev in events_to_commit if ev.kind == "reply_attachment"]
    assert len(att_evs) == 1
    assert "content_base64" not in att_evs[0].payload
    assert att_evs[0].payload["workspace_path"] == "/Users/alice/Desktop/quarterly-report.pptx"

    store.commit_turn(
        th.thread_id,
        t1.turn_id,
        base_seq=b1,
        events=events_to_commit,
        checkpoint=ThreadCheckpoint(thread_id=th.thread_id, upto_seq=b1 + len(events_to_commit)),
    )

    # ContextBuilder ignores reply_attachment and keeps alternating user/assistant messages for LLM
    loaded = store.load_state(th.thread_id)
    llm_msgs = ContextBuilder().build(
        ThreadState(
            thread=loaded.thread,
            checkpoint=ThreadCheckpoint(thread_id=th.thread_id, upto_seq=0),
            tail_events=store.events_after(th.thread_id, 0),
            pending_inbox=[],
        )
    )
    assert [m["role"] for m in llm_msgs] == ["user", "assistant"]

    # list_messages emits digest_card rows (job + wake), reply_attachment with workspace_path, and assistant reply
    visible = ep.list_messages(auth, thread_id=th.thread_id, limit=20)
    assert [(m["role"], m.get("kind"), m.get("category")) for m in visible] == [
        ("assistant", "digest_card", "job"),
        ("assistant", "digest_card", "wake"),
        ("assistant", "reply_attachment", None),
        ("assistant", None, None),
    ]
    assert visible[0]["title"] == "fc-list : family | grep -i pingfang"
    assert visible[1]["title"] == "autocanvas-下课查签"
    assert visible[2]["path"] == "/Users/alice/Desktop/quarterly-report.pptx"
    assert visible[2]["turn_id"] == t1.turn_id
    assert visible[3]["content"] == "查完字体，已重新生成 PPT。"

    # Title & digest collectors skip both internal wake prompts and reply_attachment rows
    assert collect_title_messages(store, th.thread_id) == [("assistant", "查完字体，已重新生成 PPT。")]
    pairs, _, u_cnt, a_cnt = collect_unsynced_topic_dialogue(store, th.thread_id)
    assert u_cnt == 0 and a_cnt == 1
    assert pairs == [("assistant", "查完字体，已重新生成 PPT。")]
    store.close()
