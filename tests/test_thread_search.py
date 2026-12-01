"""History search stays inside the current principal or space."""

import pytest

from agent_core.thread import NewEvent, ThreadCheckpoint, ThreadStore, TurnInput
from system.tools.thread_chat_tools import ThreadChatSearchTool


def _commit(store: ThreadStore, thread_id: str, text: str, channel: str) -> None:
    turn = store.enqueue_turn(thread_id, TurnInput(text=text), channel_id=channel)
    base = store.start_turn(thread_id, turn.turn_id)
    store.commit_turn(
        thread_id,
        turn.turn_id,
        base_seq=base,
        events=[
            NewEvent(
                kind="user_input",
                role="user",
                text=text,
                payload={"text": text},
                channel_id=channel,
            )
        ],
        checkpoint=ThreadCheckpoint(thread_id=thread_id),
    )


def test_search_includes_other_threads_but_not_other_principals(tmp_path):
    mine = ThreadStore(str(tmp_path / "mine.db"), "p_me")
    other = ThreadStore(str(tmp_path / "other.db"), "p_other")
    first = mine.create_thread(title="one")
    second = mine.create_thread(title="two")
    foreign = other.create_thread(title="foreign")
    _commit(mine, first.thread_id, "alpha plan", "cli")
    _commit(mine, second.thread_id, "alpha follow up", "feishu")
    _commit(other, foreign.thread_id, "alpha secret", "cli")

    hits = mine.search("alpha")
    assert {hit.thread_id for hit in hits} == {first.thread_id, second.thread_id}
    assert all(hit.event_seq == 1 and hit.channel_id in {"cli", "feishu"} for hit in hits)
    assert other.search("alpha")[0].thread_id == foreign.thread_id
    assert mine.search("secret") == []


@pytest.mark.asyncio
async def test_chat_search_tool_returns_thread_fields(tmp_path):
    store = ThreadStore(str(tmp_path / "mine.db"), "p_me")
    thread = store.create_thread()
    _commit(store, thread.thread_id, "deploy notes", "cli")
    result = await ThreadChatSearchTool(store).execute(query="deploy")
    assert result.success
    assert result.data[0]["thread_id"] == thread.thread_id
    assert result.data[0]["event_seq"] == 1
    assert result.data[0]["channel_id"] == "cli"
    assert result.data[0]["created_at"]
