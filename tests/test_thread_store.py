from __future__ import annotations

import pytest

from agent_core.thread import (
    JournalKey,
    NewEvent,
    ThreadCheckpoint,
    ThreadConflict,
    ThreadStore,
    TurnInput,
)


def _commit(store: ThreadStore, thread_id: str, text: str) -> int:
    turn = store.enqueue_turn(thread_id, TurnInput(text=text))
    base_seq = store.start_turn(thread_id, turn.turn_id)
    return store.commit_turn(
        thread_id,
        turn.turn_id,
        base_seq=base_seq,
        events=[
            NewEvent(kind="user_input", role="user", text=text, payload={"text": text})
        ],
        checkpoint=ThreadCheckpoint(
            thread_id=thread_id, recent_messages=[{"role": "user", "content": text}]
        ),
    )


def test_thread_store_assigns_contiguous_event_sequences_and_checkpoint_head(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), owner_ref="owner-a")
    thread = store.create_thread(title="first")

    assert _commit(store, thread.thread_id, "hello") == 1
    assert _commit(store, thread.thread_id, "world") == 2

    state = store.load_state(thread.thread_id)
    assert state.thread.head_seq == 2
    assert state.checkpoint.upto_seq == 2
    assert [event.seq for event in store.events_after(thread.thread_id, 0)] == [1, 2]


def test_thread_store_rejects_stale_commit(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), owner_ref="owner-a")
    thread = store.create_thread()
    first = store.enqueue_turn(thread.thread_id, TurnInput(text="one"))
    first_base = store.start_turn(thread.thread_id, first.turn_id)
    second = store.enqueue_turn(thread.thread_id, TurnInput(text="two"))
    second_base = store.start_turn(thread.thread_id, second.turn_id)

    store.commit_turn(
        thread.thread_id,
        first.turn_id,
        base_seq=first_base,
        events=[
            NewEvent(
                kind="user_input", role="user", text="one", payload={"text": "one"}
            )
        ],
        checkpoint=ThreadCheckpoint(thread_id=thread.thread_id),
    )
    with pytest.raises(ThreadConflict):
        store.commit_turn(
            thread.thread_id,
            second.turn_id,
            base_seq=second_base,
            events=[
                NewEvent(
                    kind="user_input", role="user", text="two", payload={"text": "two"}
                )
            ],
            checkpoint=ThreadCheckpoint(thread_id=thread.thread_id),
        )


def test_thread_store_fts_returns_thread_metadata(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), owner_ref="owner-a")
    thread = store.create_thread()
    _commit(store, thread.thread_id, "SQLite event search")

    hits = store.search("SQLite")
    assert len(hits) == 1
    assert hits[0].thread_id == thread.thread_id
    assert hits[0].event_seq == 1
    assert hits[0].kind == "user_input"


def test_multiple_threads_restore_independently(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), owner_ref="owner-a")
    first = store.create_thread(title="first")
    second = store.create_thread(title="second")
    _commit(store, first.thread_id, "first message")
    _commit(store, second.thread_id, "second message")

    assert store.load_state(first.thread_id).checkpoint.recent_messages == [
        {"role": "user", "content": "first message"}
    ]
    assert store.load_state(second.thread_id).checkpoint.recent_messages == [
        {"role": "user", "content": "second message"}
    ]


def test_recovery_interrupted_running_turn_preserves_user_input(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), owner_ref="owner-a")
    thread = store.create_thread()
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="keep this input"))
    store.start_turn(thread.thread_id, turn.turn_id)

    report = store.recover_on_startup()
    assert [item.turn_id for item in report.interrupted_turns] == [turn.turn_id]
    events = store.events_after(thread.thread_id, 0)
    assert [event.kind for event in events] == ["user_input", "turn_interrupted"]
    assert events[0].payload["text"] == "keep this input"


def test_journal_returns_finished_result_for_same_call_key(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), owner_ref="owner-a")
    thread = store.create_thread()
    key = JournalKey(thread.thread_id, 1, 0)

    assert (
        store.journal_begin(
            key, tool_name="write_file", args_hash="hash", side_effect=True
        )
        is None
    )
    store.journal_finish(
        key, status="finished", summary="written", result_ref="artifact-1"
    )
    entry = store.journal_begin(
        key, tool_name="write_file", args_hash="hash", side_effect=True
    )
    assert entry is not None
    assert entry.result_ref == "artifact-1"


def test_inbox_is_deduplicated_and_consumed_atomically(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), owner_ref="owner-a")
    thread = store.create_thread()
    inbox_id = store.append_inbox(
        thread.thread_id,
        "job_finished",
        {"job_id": "j1"},
        wake=True,
        dedupe_key="job:j1",
    )
    assert (
        store.append_inbox(
            thread.thread_id,
            "job_finished",
            {"job_id": "j1"},
            wake=True,
            dedupe_key="job:j1",
        )
        == inbox_id
    )

    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="consume"))
    base_seq = store.start_turn(thread.thread_id, turn.turn_id)
    store.commit_turn(
        thread.thread_id,
        turn.turn_id,
        base_seq=base_seq,
        events=[],
        checkpoint=ThreadCheckpoint(thread_id=thread.thread_id),
        consumed_inbox_ids=[inbox_id],
    )
    assert store.load_state(thread.thread_id).pending_inbox == []


def test_commit_keeps_only_two_checkpoints(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    for text in ("one", "two", "three"):
        _commit(store, thread.thread_id, text)
    rows = store._get_conn().execute(
        "SELECT upto_seq FROM checkpoints WHERE thread_id=? ORDER BY upto_seq",
        (thread.thread_id,),
    ).fetchall()
    assert len(rows) == 2
    assert [int(row["upto_seq"]) for row in rows] == [2, 3]


def test_runtime_prefs_roundtrip_and_conflict_refresh(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    assert store.get_runtime_prefs(thread.thread_id) == (None, None)
    store.set_runtime_prefs(
        thread.thread_id,
        approvals_reviewer="auto_review",
        update_reviewer=True,
        approval_bypass=True,
        update_bypass=True,
    )
    assert store.get_runtime_prefs(thread.thread_id) == ("auto_review", True)

    _commit(store, thread.thread_id, "first")
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="second"))
    base_seq = store.start_turn(thread.thread_id, turn.turn_id)
    store._get_conn().execute(
        "UPDATE threads SET head_seq=? WHERE thread_id=?",
        (base_seq + 5, thread.thread_id),
    )
    store._get_conn().commit()
    refreshed = store.refresh_running_base_seq(thread.thread_id, turn.turn_id)
    assert refreshed == base_seq + 5
    head = store.commit_turn(
        thread.thread_id,
        turn.turn_id,
        base_seq=refreshed,
        events=[NewEvent(kind="user_input", role="user", text="second")],
        checkpoint=ThreadCheckpoint(thread_id=thread.thread_id),
    )
    assert head == refreshed + 1


def test_search_matches_chinese_substring(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    _commit(store, thread.thread_id, "今天天气不错，下午飞书开会")
    hits = store.search("今天天")
    assert hits
    assert "天气" in hits[0].snippet
    # 1-2 字中文短词也必须可命中（LIKE 兜底）
    short_hits = store.search("飞书")
    assert short_hits
    assert "飞书" in short_hits[0].snippet
    store.close()


def test_thread_store_concurrent_reads_and_writes(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    _commit(store, thread.thread_id, "seed message")

    def _reader(idx: int) -> int:
        for _ in range(10):
            assert store.get_thread(thread.thread_id) is not None
            store.get_runtime_prefs(thread.thread_id)
            store.pending_turns()
            store.search("seed")
        return idx

    def _writer(idx: int) -> int:
        store.append_inbox(thread.thread_id, "job", {"i": idx}, wake=False)
        return idx

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_reader, i) for i in range(4)] + [
            pool.submit(_writer, i) for i in range(4)
        ]
        for fut in futs:
            fut.result()
    store.close()


def test_journal_large_result_offloads_to_blob_and_replays(tmp_path):
    from types import SimpleNamespace

    from agent_core.thread.journal import finish_tool_journal, replay_finished_tool
    from agent_core.tools.base import ToolResult

    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    big_text = "X" * 30_000
    agent = SimpleNamespace(
        thread_store=store,
        _turn_buffer=SimpleNamespace(turn_id=1),
        thread_id=thread.thread_id,
        _thread_tool_seq=0,
        tool_registry=None,
    )
    assert replay_finished_tool(agent, "read_file", {"path": "a.txt"}) is None
    finish_tool_journal(
        agent,
        ToolResult(success=True, message="done", data={"content": big_text}),
    )
    entries = store.list_journal(thread.thread_id, 1)
    assert len(entries) == 1
    assert str(entries[0].result_ref or "").startswith("file:journal_blobs/")

    # 重放同一个 call_index=0 应完整还原大结果
    agent._thread_tool_seq = 0
    replayed = replay_finished_tool(agent, "read_file", {"path": "a.txt"})
    assert replayed is not None
    assert replayed.success is True
    assert replayed.data["content"] == big_text
    assert replayed.metadata.get("journal_replay") is True
    store.close()


def test_commit_rejects_expired_lease(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="work"))
    base_seq = store.start_turn(thread.thread_id, turn.turn_id)
    store.claim_lease(thread.thread_id, turn.turn_id, "worker-1", ttl_seconds=-10)
    with pytest.raises(ThreadConflict, match="lease"):
        store.commit_turn(
            thread.thread_id,
            turn.turn_id,
            base_seq=base_seq,
            events=[NewEvent(kind="user_input", role="user", text="work")],
            checkpoint=ThreadCheckpoint(thread_id=thread.thread_id),
            lease_owner="worker-1",
        )
    expired = store.expire_due_leases()
    assert len(expired) == 1
    tail = store.events_after(thread.thread_id, 0)
    assert [e.kind for e in tail] == ["user_input", "turn_interrupted"]
    store.close()


def test_context_builder_preserves_tool_calls_and_skips_orphan_tool(tmp_path):
    from agent_core.thread.context_builder import ContextBuilder
    from agent_core.thread.turn_buffer import TurnBuffer

    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="run"))
    base_seq = store.start_turn(thread.thread_id, turn.turn_id)
    buf = TurnBuffer(thread.thread_id, turn.turn_id, base_seq)
    buf.add_user_input("run")
    buf.add_assistant(
        "",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "bash", "arguments": '{"command":"ls"}'},
            }
        ],
    )
    from agent_core.tools.base import ToolResult

    buf.add_tool_result("call_1", "bash", ToolResult(success=True, message="ok"))
    buf.add_tool_result("", "bash", ToolResult(success=True, message="orphan"))
    store.commit_turn(
        thread.thread_id,
        turn.turn_id,
        base_seq=base_seq,
        events=buf.drain(),
        checkpoint=ThreadCheckpoint(thread_id=thread.thread_id, upto_seq=0),
    )
    # Build from seq=0 (as if checkpoint had no messages)
    state = store.load_state(thread.thread_id)
    state_from_zero = type(state)(
        thread=state.thread,
        checkpoint=ThreadCheckpoint(thread_id=thread.thread_id, upto_seq=0),
        tail_events=store.events_after(thread.thread_id, 0),
        pending_inbox=[],
    )
    msgs = ContextBuilder().build(state_from_zero)
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool"]
    assert msgs[1]["tool_calls"][0]["id"] == "call_1"
    assert msgs[2]["tool_call_id"] == "call_1"
    store.close()
