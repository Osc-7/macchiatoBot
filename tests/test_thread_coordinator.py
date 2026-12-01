"""Single-writer coordination for one Thread."""

import asyncio

import pytest

from agent_core.thread import NewEvent, ThreadCheckpoint, ThreadStore, TurnInput
from system.automation.thread_coordinator import CommitPayload, ThreadCoordinator


def _payload(thread_id: str, text: str) -> CommitPayload:
    return CommitPayload(
        events=[
            NewEvent(kind="user_input", role="user", text=text, payload={"text": text})
        ],
        checkpoint=ThreadCheckpoint(
            thread_id=thread_id, recent_messages=[{"role": "user", "content": text}]
        ),
    )


@pytest.mark.asyncio
async def test_two_writers_on_one_thread_stay_ordered(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    coord = ThreadCoordinator(idle_seconds=0.05)
    order: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def first(_record, _base):
        order.append("first-start")
        started.set()
        await release.wait()
        order.append("first-end")
        return _payload(thread.thread_id, "one")

    async def second(_record, _base):
        order.append("second")
        return _payload(thread.thread_id, "two")

    task = asyncio.create_task(
        coord.submit(store, thread.thread_id, TurnInput(text="one"), first, endpoint_id="a")
    )
    await started.wait()
    queued = asyncio.create_task(
        coord.submit(store, thread.thread_id, TurnInput(text="two"), second, endpoint_id="b")
    )
    await asyncio.sleep(0.05)
    assert coord.queued_count(thread.thread_id) >= 1
    release.set()
    await task
    await queued
    assert order == ["first-start", "first-end", "second"]
    await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_inbox_during_turn_does_not_conflict_and_wakes_idle_thread(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    coord = ThreadCoordinator(idle_seconds=0.05)
    seen: list[str] = []

    async def running(_record, _base):
        store.append_inbox(thread.thread_id, "job_finished", {"job_id": "j"}, wake=True)
        return _payload(thread.thread_id, "user")

    async def wake(record, _base):
        seen.append(record.kind)
        state = store.load_state(thread.thread_id)
        return CommitPayload(
            events=[
                NewEvent(
                    kind="job_finished",
                    role="system",
                    text="done",
                    payload={"job_id": "j"},
                )
            ],
            checkpoint=ThreadCheckpoint(thread_id=thread.thread_id),
            consumed_inbox_ids=[item.inbox_id for item in state.pending_inbox],
        )

    await coord.submit(store, thread.thread_id, TurnInput(text="user"), running)
    await coord.post_event(
        store,
        thread.thread_id,
        "job_finished",
        {"job_id": "j2"},
        wake=True,
        dedupe_key="job:j2",
        wake_runner=wake,
    )
    assert seen == ["system"]
    assert store.load_state(thread.thread_id).pending_inbox == []
    await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_different_threads_run_concurrently(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    first = store.create_thread()
    second = store.create_thread()
    coord = ThreadCoordinator(idle_seconds=0.05)
    started = [asyncio.Event(), asyncio.Event()]

    def make_runner(index: int, thread_id: str):
        async def runner(_record, _base):
            started[index].set()
            await started[1 - index].wait()
            return _payload(thread_id, f"t{index}")

        return runner

    await asyncio.gather(
        coord.submit(store, first.thread_id, TurnInput(text="a"), make_runner(0, first.thread_id)),
        coord.submit(store, second.thread_id, TurnInput(text="b"), make_runner(1, second.thread_id)),
    )
    await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_ask_user_is_routed_to_the_turn_endpoint(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "owner-a")
    thread = store.create_thread()
    coord = ThreadCoordinator(idle_seconds=0.05)

    async def runner(_record, _base):
        coord.note_ask_user(thread.thread_id, "endpoint-cli")
        assert coord.ask_user_route(thread.thread_id) == "endpoint-cli"
        return _payload(thread.thread_id, "ask")

    await coord.submit(
        store, thread.thread_id, TurnInput(text="ask"), runner, endpoint_id="endpoint-cli"
    )
    await asyncio.sleep(0.1)
