"""Turn recovery and tool-journal idempotency."""

from agent_core.thread import JournalKey, ThreadStore, TurnInput


def test_pending_turn_is_requeued_without_writing_events(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="still pending"))

    report = store.recover_on_startup()

    assert [item.turn_id for item in report.requeued_turns] == [turn.turn_id]
    assert store.events_after(thread.thread_id, 0) == []
    assert store.start_turn(thread.thread_id, turn.turn_id) == 0


def test_interrupted_turn_records_journal_and_drops_uncommitted_reply(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="do the write"))
    store.start_turn(thread.thread_id, turn.turn_id)
    finished = JournalKey(thread.thread_id, turn.turn_id, 0)
    unknown = JournalKey(thread.thread_id, turn.turn_id, 1)
    store.journal_begin(finished, tool_name="write_file", args_hash="a", side_effect=True)
    store.journal_finish(finished, status="finished", summary="wrote")
    store.journal_begin(unknown, tool_name="bash", args_hash="b", side_effect=True)

    report = store.recover_on_startup()

    assert report.interrupted_turns[0].status == "interrupted"
    events = store.events_after(thread.thread_id, 0)
    assert [event.kind for event in events] == ["user_input", "turn_interrupted"]
    assert events[1].payload["finished_tools"] == ["write_file"]
    assert events[1].payload["unknown_tools"] == ["bash"]
    assert store.journal_begin(
        finished, tool_name="write_file", args_hash="a", side_effect=True
    ).status == "finished"


def test_expired_worker_lease_interrupts_turn(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="worker"))
    store.start_turn(thread.thread_id, turn.turn_id)
    token = store.claim_lease(thread.thread_id, turn.turn_id, "worker-1", 30)
    assert token.startswith(f"{turn.turn_id}:")

    expired = store.expire_due_leases(now="2999-01-01T00:00:00+00:00")

    assert [item.turn_id for item in expired] == [turn.turn_id]
    assert store.events_after(thread.thread_id, 0)[-1].payload["reason"] == "lease_expired"


def test_journal_replay_restores_tool_result_and_blocks_side_effect(tmp_path):
    from agent_core.thread.journal import finish_tool_journal, replay_finished_tool
    from agent_core.thread.turn_buffer import TurnBuffer
    from agent_core.tools.base import ToolResult

    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="write"))
    store.start_turn(thread.thread_id, turn.turn_id)

    class _Agent:
        def __init__(self) -> None:
            self.thread_store = store
            self._turn_buffer = TurnBuffer(thread.thread_id, turn.turn_id, 0)
            self.thread_id = thread.thread_id
            self._thread_tool_seq = 0
            self.tool_registry = None

    agent = _Agent()
    assert replay_finished_tool(agent, "write_file", {"path": "a"}) is None
    finish_tool_journal(
        agent,
        ToolResult(success=True, message="wrote", data={"path": "a", "bytes": 3}),
    )
    agent._thread_tool_seq = 0
    replayed = replay_finished_tool(agent, "write_file", {"path": "a"})
    assert replayed is not None
    assert replayed.success is True
    assert replayed.data["path"] == "a"
    assert replayed.data["bytes"] == 3

    other = store.enqueue_turn(thread.thread_id, TurnInput(text="bash"))
    store.start_turn(thread.thread_id, other.turn_id)
    started = _Agent()
    started._turn_buffer = TurnBuffer(thread.thread_id, other.turn_id, 0)
    assert replay_finished_tool(started, "bash", {"command": "rm"}) is None
    started._thread_tool_seq = 0
    blocked = replay_finished_tool(started, "bash", {"command": "rm"})
    assert blocked is not None
    assert blocked.success is False
    assert blocked.error == "JOURNAL_INCOMPLETE"


def test_archived_thread_rejects_inbox_and_turns(tmp_path):
    from agent_core.thread.models import ThreadConflict

    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    assert store.archive_thread(thread.thread_id) is True
    try:
        store.append_inbox(thread.thread_id, "cron_job", {"text": "nope"})
        raise AssertionError("archived inbox write should fail")
    except ThreadConflict:
        pass
    try:
        store.enqueue_turn(thread.thread_id, TurnInput(text="nope"))
        raise AssertionError("archived turn should fail")
    except ThreadConflict:
        pass


def test_summary_fold_renders_as_user_summary(tmp_path):
    from agent_core.thread.context_builder import ContextBuilder
    from agent_core.thread.models import NewEvent, ThreadCheckpoint
    from agent_core.thread.turn_buffer import TurnBuffer

    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    buffer = TurnBuffer(thread.thread_id, 1, 0)
    buffer.add_fold("已经讨论过部署", 1)
    event = buffer.drain()[0]
    assert event.kind == "summary_fold"
    assert event.role == "user"
    assert event.text.startswith("[会话进行中摘要]")
    state_messages = ContextBuilder().build(
        type(
            "S",
            (),
            {
                "checkpoint": ThreadCheckpoint(
                    thread_id=thread.thread_id, recent_messages=[]
                ),
                "tail_events": [
                    NewEvent(
                        kind="summary_fold",
                        role="user",
                        text=event.text,
                        payload={"summary": event.text},
                    )
                ],
            },
        )()
    )
    assert state_messages[0]["role"] == "user"
    assert "已经讨论过部署" in state_messages[0]["content"]
    saved = store.save_checkpoint(
        thread.thread_id,
        ThreadCheckpoint(
            thread_id=thread.thread_id,
            recent_messages=[{"role": "user", "content": event.text}],
        ),
    )
    assert saved == 0
    assert store.load_state(thread.thread_id).checkpoint.recent_messages[0]["content"].startswith(
        "[会话进行中摘要]"
    )
