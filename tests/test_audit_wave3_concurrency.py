"""Regression tests for Wave 3 concurrency, state machine, storage, and memory fixes."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.interfaces import AgentRunInput
from agent_core.memory.long_term import LongTermMemory
from agent_core.memory.write_lock import memory_write_lock, owner_lock_path
from agent_core.thread.models import (
    NewEvent,
    ThreadCheckpoint,
    ThreadConflict,
    TurnInput,
)
from agent_core.thread.store import ThreadStore
from agent_core.thread.turn_buffer import TurnBuffer
from system.automation.auth.store import AuthStore
from system.automation.core_gateway import AutomationCoreGateway
from system.automation.thread_coordinator import CommitPayload, ThreadCoordinator
from system.kernel.kernel import AgentKernel


def test_wave3_memory_write_lock_reentrant_no_deadlock_and_last_marker(
    tmp_path: Path,
) -> None:
    # Nested memory_write_lock on same thread must NOT self-deadlock on POSIX flock
    target = tmp_path / "content" / "data" / "memory" / "u1" / "long_term" / "entries.jsonl"
    target.parent.mkdir(parents=True)
    lock_p = owner_lock_path(target)
    assert lock_p == (tmp_path / "content" / "data" / "memory" / "u1" / ".memory.lock").resolve()

    entered = 0
    with memory_write_lock(target):
        entered += 1
        with memory_write_lock(target):
            entered += 1
            with memory_write_lock(target):
                entered += 1
    assert entered == 3


def test_wave3_long_term_memory_no_duplicate_chapter_merge_across_instances(
    tmp_path: Path,
) -> None:
    lt_dir = tmp_path / "long_term"
    ltm1 = LongTermMemory(storage_dir=str(lt_dir))
    ltm2 = LongTermMemory(storage_dir=str(lt_dir))

    # Populate 6 chapters on ltm1 (visible on disk)
    for i in range(6):
        ltm1.add_recent_topic(
            summary=f"chapter {i}",
            session_id="thread:p_1:t_1",
            tags=["chapter"],
            defer_qmd=True,
        )
    # ltm2 loads stale snapshot before ltm1 merges
    _ = ltm2.entries
    assert len(ltm2._entries) == 6

    # ltm1 adds 7th and merges oldest 4 -> disk now has [merged_1, c4, c5, c6] (4 chapters)
    ltm1.add_recent_topic(
        summary="chapter 6",
        session_id="thread:p_1:t_1",
        tags=["chapter"],
        defer_qmd=True,
    )
    m1 = ltm1.merge_oldest_chapters("thread:p_1:t_1", max_chapters=6, merge_batch=4)
    assert m1 is not None

    # ltm2 adds 8th chapter and calls merge_oldest_chapters(max_chapters=6)
    # Disk only has 5 chapters now, so ltm2 MUST reload and NOT re-merge c0..c3!
    ltm2.add_recent_topic(
        summary="chapter 7",
        session_id="thread:p_1:t_1",
        tags=["chapter"],
        defer_qmd=True,
    )
    m2 = ltm2.merge_oldest_chapters("thread:p_1:t_1", max_chapters=6, merge_batch=4)
    assert m2 is None
    fresh = LongTermMemory(storage_dir=str(lt_dir))
    merged_entries = [e for e in fresh.entries if "merged" in (e.tags or [])]
    assert len(merged_entries) == 1
    assert len(fresh.entries) == 5


def test_wave3_thread_store_search_lease_mark_turn_and_archived_pending(
    tmp_path: Path,
) -> None:
    db = str(tmp_path / "threads.db")
    s1 = ThreadStore(db, "p_owner1")
    s2 = ThreadStore(db, "p_owner2")
    try:
        th = s1.create_thread(title="t")
        turn = s1.enqueue_turn(th.thread_id, TurnInput(text="hello"))
        base = s1.start_turn(th.thread_id, turn.turn_id)
        s1.claim_lease(th.thread_id, turn.turn_id, "worker-A", ttl_seconds=60)

        # Wrong owner cannot renew lease
        with pytest.raises(KeyError):
            s2.renew_lease(th.thread_id, turn.turn_id, "worker-A", ttl_seconds=60)

        # Unleased caller (lease_owner=None) cannot commit a leased turn
        with pytest.raises(ThreadConflict, match="lease"):
            s1.commit_turn(
                th.thread_id,
                turn.turn_id,
                base_seq=base,
                events=[NewEvent(kind="user_input", role="user", text="hello")],
                checkpoint=ThreadCheckpoint(thread_id=th.thread_id),
                lease_owner=None,
            )

        # Correct lease_owner commits
        head = s1.commit_turn(
            th.thread_id,
            turn.turn_id,
            base_seq=base,
            events=[NewEvent(kind="user_input", role="user", text="hello world")],
            checkpoint=ThreadCheckpoint(thread_id=th.thread_id),
            lease_owner="worker-A",
        )
        assert head == 1

        # Late mark_turn("failed") MUST NOT overwrite 'committed'
        s1.mark_turn(th.thread_id, turn.turn_id, "failed", error="late timeout")
        row = s1._get_conn().execute(
            "SELECT status FROM turns WHERE thread_id=? AND turn_id=?",
            (th.thread_id, turn.turn_id),
        ).fetchone()
        assert row["status"] == "committed"

        # FTS5 null byte and huge token queries do not crash
        assert isinstance(s1.search("hello\x00world"), list)
        huge_query = " ".join(f"tok{i}" for i in range(1200))
        assert isinstance(s1.search(huge_query), list)

        # Archived thread pending turns excluded from pending_turns()
        th_arch = s1.create_thread(title="arch")
        s1.enqueue_turn(th_arch.thread_id, TurnInput(text="pending"))
        s1.archive_thread(th_arch.thread_id)
        assert all(p.thread_id != th_arch.thread_id for p in s1.pending_turns())
    finally:
        s1.close()
        s2.close()


def test_wave3_auth_store_concurrent_reads_and_writes(tmp_path: Path) -> None:
    auth = AuthStore(str(tmp_path / "auth.db"))
    errors: list[Exception] = []

    def writer() -> None:
        try:
            for i in range(30):
                p = auth.ensure_principal(
                    display_name=f"u{i}",
                    memory_dir=str(tmp_path / f"m{i}"),
                    legacy_key=f"feishu:ou_{i}",
                )
                auth.set_active_thread(p.principal_id, f"t_{i}")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def reader() -> None:
        try:
            for i in range(60):
                auth.list_active_owners()
                auth.get_principal_by_legacy(f"feishu:ou_{i % 30}")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    try:
        threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
    finally:
        auth.close()


@pytest.mark.asyncio
async def test_wave3_gateway_cancel_cancels_kernel_session_tasks_and_coordinator_merges_conflict(
    tmp_path: Path,
) -> None:
    cancel_mock = AsyncMock()
    blocked: asyncio.Future = asyncio.get_running_loop().create_future()

    async def _wait_blocked(_h):
        return await blocked

    fake_sched = SimpleNamespace(
        core_pool=SimpleNamespace(),
        subscribe_out=lambda _sid, _cb: "sub",
        unsubscribe_out=lambda _sid, _sub: None,
        submit=AsyncMock(return_value="h1"),
        wait_result=_wait_blocked,
        cancel_session_tasks=cancel_mock,
    )
    gw = AutomationCoreGateway(
        core_session=SimpleNamespace(),  # type: ignore[arg-type]
        kernel_scheduler=fake_sched,  # type: ignore[arg-type]
        session_id="thread:p_1:t_1",
    )
    task = asyncio.create_task(
        gw._run_turn_via_scheduler("thread:p_1:t_1", AgentRunInput(text="slow"))
    )
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    cancel_mock.assert_awaited_once_with("thread:p_1:t_1")

    # Coordinator _commit_with_retry preserves competing committed messages in checkpoint
    store = ThreadStore(str(tmp_path / "conflict.db"), "p_1")
    try:
        th = store.create_thread(title="c")
        t1 = store.enqueue_turn(th.thread_id, TurnInput(text="u1"))
        base1 = store.start_turn(th.thread_id, t1.turn_id)

        # Competing writer commits t2 before t1 commits
        t2 = store.enqueue_turn(th.thread_id, TurnInput(text="u2"))
        base2 = store.start_turn(th.thread_id, t2.turn_id)
        store.commit_turn(
            th.thread_id,
            t2.turn_id,
            base_seq=base2,
            events=[NewEvent(kind="user_input", role="user", text="competing msg")],
            checkpoint=ThreadCheckpoint(
                thread_id=th.thread_id,
                recent_messages=[{"role": "user", "content": "competing msg"}],
            ),
        )

        coord = ThreadCoordinator()
        coord._commit_with_retry(
            store,
            th.thread_id,
            t1.turn_id,
            base1,
            CommitPayload(
                events=[NewEvent(kind="user_input", role="user", text="u1")],
                checkpoint=ThreadCheckpoint(
                    thread_id=th.thread_id,
                    recent_messages=[{"role": "user", "content": "u1"}],
                ),
            ),
        )
        state = store.load_state(th.thread_id)
        contents = [m.get("content") for m in state.checkpoint.recent_messages]
        assert "u1" in contents and "competing msg" in contents
    finally:
        store.close()


def test_wave3_record_thread_fold_skips_early_save_checkpoint_when_turn_buffer_open(
    tmp_path: Path,
) -> None:
    store = ThreadStore(str(tmp_path / "fold.db"), "p_1")
    try:
        th = store.create_thread(title="f")
        saved_calls: list[int] = []
        orig_save = store.save_checkpoint

        def spy_save(tid, ck):
            saved_calls.append(1)
            return orig_save(tid, ck)

        store.save_checkpoint = spy_save  # type: ignore[method-assign]
        buf = TurnBuffer(th.thread_id, 1, 0)
        agent = SimpleNamespace(
            _turn_buffer=buf,
            thread_store=store,
            thread_id=th.thread_id,
            build_thread_checkpoint=lambda: ThreadCheckpoint(thread_id=th.thread_id),
        )
        AgentKernel._record_thread_fold(agent, "sum", 1)  # type: ignore[arg-type]
        assert saved_calls == []
        assert len(buf.snapshot()) == 1
        assert buf.snapshot()[0].kind == "summary_fold"
    finally:
        store.close()
