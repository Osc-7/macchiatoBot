"""Resume commands use the same delivery path as regular chat turns."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.interfaces import AgentHooks, AgentRunResult
from frontend.feishu import ipc_bridge
from frontend.feishu.slash_commands import CONTINUE_AFTER_PAUSE_TEXT


def client_for(session_id, *, running=False):
    return SimpleNamespace(
        active_session_id=session_id,
        ping=AsyncMock(return_value=True),
        _ensure_thread_endpoint=AsyncMock(return_value=True),
        switch_session=AsyncMock(),
        close=AsyncMock(),
        terminal_queue=AsyncMock(
            return_value={"inflight_sessions": {session_id: 1} if running else {}}
        ),
        get_token_usage=AsyncMock(return_value={}),
        get_turn_count=AsyncMock(return_value=2),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/retry", "/continue"])
async def test_feishu_resume_preserves_hooks_metadata_and_attachments(
    monkeypatch, command
):
    client = client_for("feishu:user:alice")
    result = AgentRunResult(output_text="done", attachments=[{"path": "report.txt"}])
    notifications = []

    async def permission(pid, payload):
        notifications.append((pid, payload))

    async def question(bid, payload):
        notifications.append((bid, payload))

    hooks = AgentHooks(
        on_feishu_permission_notify=permission, on_feishu_ask_user_notify=question
    )
    controller = SimpleNamespace(
        hooks=hooks, finalize_after_run=AsyncMock(return_value=result)
    )

    async def run_turn(agent_input, hooks=None):
        assert agent_input.text == CONTINUE_AFTER_PAUSE_TEXT
        assert agent_input.metadata == metadata
        assert hooks is controller.hooks
        await hooks.on_feishu_permission_notify("permission", {"summary": "approve"})
        await hooks.on_feishu_ask_user_notify("question", {"questions": []})
        return result

    client.run_turn = AsyncMock(side_effect=run_turn)
    monkeypatch.setattr(ipc_bridge, "AutomationIPCClient", lambda **kw: client)
    monkeypatch.setattr(
        ipc_bridge, "FeishuTurnHooksController", lambda **kw: controller
    )
    metadata = {
        "feishu_chat_id": "chat",
        "feishu_open_id": "alice",
        "feishu_message_id": "message",
    }
    bridge = ipc_bridge.FeishuIPCBridge(ipc_timeout_seconds=30)
    returned = await bridge.send_message(
        session_id=client.active_session_id, text=command, metadata=metadata
    )
    assert returned is result
    assert returned.attachments == [{"path": "report.txt"}]
    assert [row[0] for row in notifications] == ["permission", "question"]
    controller.finalize_after_run.assert_awaited_once_with(result)


@pytest.mark.asyncio
async def test_resume_does_not_start_another_turn_while_running(monkeypatch):
    client = client_for("test-session", running=True)
    client.run_turn = AsyncMock()
    monkeypatch.setattr(ipc_bridge, "AutomationIPCClient", lambda **kw: client)
    result = await ipc_bridge.FeishuIPCBridge(ipc_timeout_seconds=30).send_message(
        session_id=client.active_session_id,
        text="/retry",
        metadata={"feishu_chat_id": "chat"},
    )
    assert "/stop" in result.output_text
    client.run_turn.assert_not_called()
