"""Ordinary IPC messages use the authenticated AgentEndpoint when available."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.interfaces import AgentRunInput, AgentRunResult
from agent_core.kernel_interface import KernelRequest
from agent_core.thread import NewEvent, ThreadCheckpoint, ThreadStore, TurnInput
from system.automation.auth import AuthStore
from system.automation.ipc import AutomationIPCClient, AutomationIPCServer
from system.automation.thread_coordinator import CommitPayload
from system.kernel.scheduler import KernelScheduler


class _Gateway:
    def __init__(self) -> None:
        self.seen: dict = {}

    async def inject_message(self, command, hooks=None):  # type: ignore[no-untyped-def]
        _ = hooks
        self.seen = dict(command.input.metadata)
        thread_id = str(self.seen["_thread_id"])
        payload = CommitPayload(
            events=[
                NewEvent(
                    kind="assistant_message",
                    role="assistant",
                    text="agent-response",
                    payload={"content": "agent-response"},
                )
            ],
            checkpoint=ThreadCheckpoint(
                thread_id=thread_id,
                recent_messages=[
                    {"role": "assistant", "content": "agent-response"}
                ],
            ),
        )
        sink = self.seen.get("_thread_commit_sink")
        if isinstance(sink, list):
            sink.append(payload)
        return AgentRunResult(output_text="agent-response", metadata={})

    def get_token_usage(self, *, session_id: str) -> dict:
        _ = session_id
        return {}

    def get_turn_count(self, *, session_id: str) -> int:
        _ = session_id
        return 1


@pytest.mark.asyncio
async def test_authenticated_cli_message_commits_agent_output_to_thread(tmp_path, monkeypatch):
    auth_db = tmp_path / "auth.db"
    memory_dir = tmp_path / "memory"
    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="test",
        memory_dir=str(memory_dir),
        role="admin",
        legacy_key="cli:local:0",
    )
    auth.bind_login(
        principal_id=principal.principal_id,
        channel_id="cli",
        external_id=f"local:{os.getuid()}",
    )
    auth.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    gateway = _Gateway()
    server = AutomationIPCServer(
        gateway, owner_id="root", source="cli", socket_path=str(tmp_path / "sock")
    )
    await server.start()
    client = AutomationIPCClient(
        owner_id="root",
        source="cli",
        socket_path=str(tmp_path / "sock"),
        timeout_seconds=5,
    )
    try:
        result = await client.run_turn(AgentRunInput(text="hello"))
        assert result.output_text == "agent-response"
        assert gateway.seen["_thread_id"]
        assert gateway.seen["_thread_store"] is not None
        assert gateway.seen["_memory_owner_dir"] == str(memory_dir)
        assert "_thread_store" not in result.metadata
        store = gateway.seen["_thread_store"]
        state = store.load_state(gateway.seen["_thread_id"])
        assert state.thread.head_seq == 1
        assert store.events_after(gateway.seen["_thread_id"], 0)[0].text == "agent-response"
    finally:
        await client.close()
        await server.stop()


@pytest.mark.asyncio
async def test_cli_thread_list_restores_login_from_binding(tmp_path, monkeypatch):
    """Binding is durable; a fresh CLI client must auto hello+login before thread_list."""
    auth_db = tmp_path / "auth.db"
    memory_dir = tmp_path / "memory"
    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="test",
        memory_dir=str(memory_dir),
        role="admin",
        legacy_key=f"cli:local:{os.getuid()}",
    )
    auth.bind_login(
        principal_id=principal.principal_id,
        channel_id="cli",
        external_id=f"local:{os.getuid()}",
    )
    store = ThreadStore(str(memory_dir / "threads.db"), principal.principal_id)
    main = store.create_thread(title="主对话", kind="chat")
    auth.set_active_thread(principal.principal_id, main.thread_id)
    store.close()
    auth.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    server = AutomationIPCServer(
        _Gateway(),
        owner_id="root",
        source="cli",
        socket_path=str(tmp_path / "sock"),
    )
    await server.start()
    # New process equivalent: fresh client, no prior /login in this object.
    client = AutomationIPCClient(
        owner_id="root",
        source="cli",
        socket_path=str(tmp_path / "sock"),
        timeout_seconds=5,
    )
    try:
        await client.connect()
        assert client._thread_endpoint_ready is True
        payload = await client.thread_list()
        threads = payload.get("threads") or []
        assert any(item.get("thread_id") == main.thread_id for item in threads)

        # Simulate daemon forgetting in-memory auth for this client_id.
        server._auth_contexts.clear()
        server._channel_sessions.clear()
        client._thread_endpoint_ready = True  # stale client flag
        payload2 = await client.thread_list()
        assert any(
            item.get("thread_id") == main.thread_id
            for item in (payload2.get("threads") or [])
        )
    finally:
        await client.close()
        await server.stop()


@pytest.mark.asyncio
async def test_scheduler_binds_thread_turn_and_returns_commit_payload(tmp_path):
    store = ThreadStore(str(tmp_path / "threads.db"), "principal")
    thread = store.create_thread()
    record = store.enqueue_turn(thread.thread_id, TurnInput(text="hello"))
    base_seq = store.start_turn(thread.thread_id, record.turn_id)

    class Agent:
        _source = "cli"
        _user_id = "principal"
        _session_logger = None
        thread_store = store
        thread_id = thread.thread_id

        def __init__(self):
            self.begin_args = None

        def begin_thread_turn(self, **kwargs):
            self.begin_args = kwargs

        async def prepare_turn(self, text, content_items):
            assert text == "hello"
            assert content_items is None
            return record.turn_id

        async def _finalize_turn(self, _result):
            return None

        def build_thread_checkpoint(self):
            return ThreadCheckpoint(
                thread_id=thread.thread_id,
                turn_count=record.turn_id,
                recent_messages=[{"role": "user", "content": "hello"}],
            )

        def drain_thread_events(self):
            return [
                NewEvent(
                    kind="user_input",
                    role="user",
                    text="hello",
                    payload={"text": "hello"},
                )
            ]

    agent = Agent()
    core_pool = SimpleNamespace(
        acquire=AsyncMock(return_value=agent),
        get_live_entry=lambda _session: None,
        touch=lambda _session: None,
    )
    kernel = SimpleNamespace(
        run=AsyncMock(return_value=AgentRunResult(output_text="done", metadata={}))
    )
    scheduler = KernelScheduler(kernel=kernel, core_pool=core_pool)
    seen: list[AgentRunResult] = []
    scheduler._out_bus.subscribe(
        f"thread:principal:{thread.thread_id}",
        lambda _request_id, result: seen.append(result),
    )

    import json

    commit_sink: list[CommitPayload] = []
    request = KernelRequest.create(
        text="hello",
        session_id=f"thread:principal:{thread.thread_id}",
        metadata={
            "source": "cli",
            "user_id": "principal",
            "_thread_store": store,
            "_thread_id": thread.thread_id,
            "_thread_owner_ref": "principal",
            "_thread_turn_id": record.turn_id,
            "_thread_base_seq": base_seq,
            "_thread_profile": None,
            "_thread_commit_sink": commit_sink,
        },
    )
    await scheduler._run_and_route(request)

    assert agent.begin_args == {
        "turn_id": record.turn_id,
        "base_seq": base_seq,
        "author_ref": None,
        "channel_id": None,
        "endpoint_id": None,
        "inbox_wake": False,
    }
    # CommitPayload must travel via the out-of-band sink, NEVER inside run_result.metadata!
    assert len(commit_sink) == 1
    assert commit_sink[0].output_text == "done"
    assert "_thread_commit_payload" not in seen[0].metadata
    json.dumps(seen[0].metadata)  # strictly JSON-serializable for OutputBus / push queues
