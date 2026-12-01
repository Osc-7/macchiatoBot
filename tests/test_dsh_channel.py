"""DSH work items are child threads whose results return through the parent inbox."""

from frontend.dsh import claim_worker_lease, open_work_item, post_work_item_result
from agent_core.thread import ThreadStore, TurnInput


def test_work_item_opens_child_thread_and_wakes_parent(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "p_me")
    parent = store.create_thread(title="parent")
    child = open_work_item(
        store, parent_thread_id=parent.thread_id, work_item_id="wi-1", title="fix bug"
    )
    assert child.kind == "job"
    assert child.parent_thread_id == parent.thread_id
    assert open_work_item(
        store, parent_thread_id=parent.thread_id, work_item_id="wi-1"
    ).thread_id == child.thread_id

    inbox_id = post_work_item_result(
        store,
        parent_thread_id=parent.thread_id,
        work_item_id="wi-1",
        status="finished",
        text="patched",
    )
    pending = store.load_state(parent.thread_id).pending_inbox
    assert pending[0].inbox_id == inbox_id
    assert pending[0].kind == "job_finished"
    assert pending[0].wake is True
    assert pending[0].payload["text"] == "patched"


def test_worker_lease_uses_turn_fencing_token(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "p_me")
    thread = store.create_thread(kind="job")
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="run"))
    store.start_turn(thread.thread_id, turn.turn_id)
    token = claim_worker_lease(store, thread.thread_id, turn.turn_id, "worker-a", 15)
    assert token == f"{turn.turn_id}:0"
    renewed = store.renew_lease(thread.thread_id, turn.turn_id, "worker-a", 15)
    assert renewed == token
