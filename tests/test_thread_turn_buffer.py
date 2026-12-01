from __future__ import annotations

from agent_core.thread import (
    ContextBuilder,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadState,
    TurnBuffer,
)
from agent_core.thread.models import ThreadMeta
from agent_core.tools.base import ToolResult


def test_turn_buffer_drains_structured_events():
    buffer = TurnBuffer(
        "t_1", 3, 4, author_ref="p_1", channel_id="cli", endpoint_id="e_1"
    )
    buffer.add_user_input("hello", [{"type": "image", "ref": "a"}])
    buffer.add_assistant(
        "working", [{"id": "call_1", "function": {"name": "read_file"}}]
    )
    buffer.add_tool_result(
        "call_1",
        "read_file",
        ToolResult(success=True, data={"ok": True}, message="done"),
    )

    events = buffer.drain()
    assert [event.kind for event in events] == [
        "user_input",
        "assistant_message",
        "tool_result",
    ]
    assert events[0].payload["content_refs"][0]["ref"] == "a"
    assert events[1].payload["tool_calls"][0]["id"] == "call_1"
    assert events[2].payload["success"] is True
    assert buffer.drain() == []


def test_context_builder_replays_checkpoint_and_tail():
    meta = ThreadMeta(thread_id="t_1", owner_ref="p_1")
    state = ThreadState(
        thread=meta,
        checkpoint=ThreadCheckpoint(
            thread_id="t_1",
            upto_seq=1,
            recent_messages=[{"role": "user", "content": "before"}],
        ),
        tail_events=[
            ThreadEvent(
                "t_1",
                2,
                2,
                "assistant_message",
                "assistant",
                "after",
                {"content": "after"},
                None,
                None,
                None,
                "now",
            ),
            ThreadEvent(
                "t_1",
                3,
                2,
                "tool_result",
                "tool",
                "ok",
                {"tool_call_id": "c", "message": "ok"},
                None,
                None,
                None,
                "now",
            ),
        ],
    )

    assert ContextBuilder().build(state) == [
        {"role": "user", "content": "before"},
        {"role": "assistant", "content": "after"},
        {"role": "tool", "tool_call_id": "c", "content": "ok"},
    ]
