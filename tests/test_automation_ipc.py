"""Automation IPC tests (strict Principal/Channel auth + Thread streaming)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_core.interfaces import AgentHooks, AgentRunInput, AgentRunResult
from agent_core.thread.models import NewEvent, ThreadCheckpoint
from system.automation import (
    AutomationCoreGateway,
    AutomationIPCClient,
    AutomationIPCServer,
)
from system.automation.auth import AuthStore
from system.automation.auth.models import AuthError, AuthRequired
from system.automation.thread_coordinator import CommitPayload
from system.kernel import CorePool


def _append_commit(metadata: dict, output_text: str, user_text: str = "") -> None:
    """Populate _thread_commit_sink just like AgentCore does on a real Thread turn."""
    sink = metadata.get("_thread_commit_sink")
    if not isinstance(sink, list):
        return
    tid = str(metadata.get("_thread_id") or "")
    base_seq = int(metadata.get("_thread_base_seq") or 0)
    events: list[NewEvent] = []
    if user_text:
        events.append(
            NewEvent(kind="user_message", text=user_text, payload={"role": "user"})
        )
    events.append(
        NewEvent(
            kind="assistant_message",
            text=output_text,
            payload={"role": "assistant"},
        )
    )
    sink.append(
        CommitPayload(
            events=events,
            checkpoint=ThreadCheckpoint(thread_id=tid, upto_seq=base_seq),
            output_text=output_text,
        )
    )


def _isolate_ipc_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    bind_uids: tuple[int, ...] | None = None,
) -> Path:
    data_dir = tmp_path / "data"
    auth_dir = data_dir / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    auth_db = auth_dir / "principals.db"
    monkeypatch.setenv("SCHEDULE_AGENT_TEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    monkeypatch.setenv("MACCHIATO_FEISHU_CHANNEL_TOKEN", "tok-feishu-test")
    monkeypatch.setenv("MACCHIATO_DSH_CHANNEL_TOKEN", "tok-dsh-test")
    monkeypatch.setenv("MACCHIATO_WEB_CHANNEL_TOKEN", "tok-web-test")
    monkeypatch.setenv("MACCHIATO_SHUIYUAN_CHANNEL_TOKEN", "tok-shuiyuan-test")

    uids = bind_uids if bind_uids is not None else (os.getuid(),)
    store = AuthStore(str(auth_db))
    try:
        for idx, uid in enumerate(uids):
            mem_dir = data_dir / "memory" / "cli" / f"u_{uid}"
            mem_dir.mkdir(parents=True, exist_ok=True)
            p = store.ensure_principal(
                display_name=f"cli-{uid}",
                memory_dir=str(mem_dir),
                role="admin" if idx == 0 else "user",
                legacy_key=f"cli:local:{uid}",
            )
            store.bind_login(
                principal_id=p.principal_id,
                channel_id="cli",
                external_id=f"local:{uid}",
            )
        store.set_channel_token("feishu", "tok-feishu-test")
        store.set_channel_token("dsh", "tok-dsh-test")
        store.set_channel_token("web", "tok-web-test")
        store.set_channel_token("shuiyuan", "tok-shuiyuan-test")
    finally:
        store.close()
    return data_dir


def _make_ipc_mock_scheduler(work_result: AgentRunResult, work_usage: dict):
    """创建支持 hooks 与 Thread commit_sink 的 mock scheduler，用于 IPC 测试。"""
    last_request = []

    async def _submit(request):
        last_request.append(request)
        sid = getattr(request, "session_id", "thread:p_test:t_main")

        class Handle:
            request_id = getattr(request, "request_id", "mock-req-id")
            session_id = sid

            def __await__(self):
                return _wait_result(self).__await__()

        return Handle()

    async def _wait_result(handle):
        req = last_request[-1] if last_request else None
        metadata = getattr(req, "metadata", {}) or {}
        hooks = metadata.get("_hooks")
        if hooks:
            if hooks.on_trace_event:
                await hooks.on_trace_event(
                    {"type": "llm_request", "iteration": 1, "tool_count": 3}
                )
            if hooks.on_reasoning_delta:
                await hooks.on_reasoning_delta("thinking...")
            if hooks.on_assistant_delta:
                await hooks.on_assistant_delta("hello ")
                await hooks.on_assistant_delta("world")
        _append_commit(metadata, work_result.output_text, getattr(req, "text", ""))
        return work_result

    work_agent = MagicMock()
    work_agent.get_token_usage = MagicMock(return_value=work_usage)
    work_agent.get_turn_count = MagicMock(return_value=1)
    work_agent.clear_context = MagicMock()
    work_entry = MagicMock()
    work_entry.agent = work_agent

    mock_pool = MagicMock(spec=CorePool)
    mock_pool.list_sessions = MagicMock(return_value=[])
    mock_pool.has_session = MagicMock(return_value=False)
    mock_pool.evict = AsyncMock()
    mock_pool.get_entry = MagicMock(return_value=work_entry)

    mock_scheduler = MagicMock()
    mock_scheduler.submit = AsyncMock(side_effect=_submit)
    mock_scheduler.wait_result = AsyncMock(side_effect=_wait_result)
    mock_scheduler.core_pool = mock_pool
    mock_scheduler.subscribe_out = MagicMock(return_value="mock-sub-id")
    mock_scheduler.unsubscribe_out = MagicMock()

    return mock_scheduler, work_agent


from contextlib import contextmanager


@contextmanager
def _with_peer_uid(uid: int):
    from system.automation.ipc import _IPC_PEER_UID

    tok = _IPC_PEER_UID.set(uid)
    try:
        yield
    finally:
        _IPC_PEER_UID.reset(tok)


async def _login_cli_client(
    server: AutomationIPCServer, client_id: str, *, peer_uid: int | None = None
) -> dict:
    uid = os.getuid() if peer_uid is None else peer_uid
    with _with_peer_uid(uid):
        await server._dispatch(
            "hello",
            {"client_id": client_id, "channel_id": "cli"},
        )
        return await server._dispatch(
            "thread_login",
            {"client_id": client_id, "endpoint_id": f"ep-{client_id}"},
        )


async def _login_feishu_user(
    server: AutomationIPCServer,
    client_id: str,
    external_id: str,
    *,
    role: str = "user",
) -> dict:
    server._endpoint()
    binding = server._auth_store.find_binding("feishu", external_id)
    if binding is None:
        mem_dir = Path(os.environ["SCHEDULE_AGENT_TEST_DATA_DIR"]) / "memory" / "feishu" / external_id
        mem_dir.mkdir(parents=True, exist_ok=True)
        p = server._auth_store.ensure_principal(
            display_name=f"feishu:{external_id}",
            memory_dir=str(mem_dir),
            role=role,
            legacy_key=f"feishu:{external_id}",
        )
        server._auth_store.bind_login(
            principal_id=p.principal_id,
            channel_id="feishu",
            external_id=external_id,
        )
    await server._dispatch(
        "hello",
        {
            "client_id": client_id,
            "channel_id": "feishu",
            "channel_token": "tok-feishu-test",
        },
    )
    return await server._dispatch(
        "thread_login",
        {
            "client_id": client_id,
            "external_id": external_id,
            "chat_type": "p2p",
            "endpoint_id": external_id,
        },
    )


@pytest.mark.asyncio
async def test_run_turn_stream_client_disconnect_does_not_abort_gateway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _isolate_ipc_env(monkeypatch, tmp_path)

    class DisconnectingWriter:
        def write(self, _data: bytes) -> None:
            pass

        async def drain(self) -> None:
            raise ConnectionResetError("Connection lost")

    class Gateway:
        completed = False

        async def inject_message(self, command, hooks=None):  # type: ignore[no-untyped-def]
            assert command.session_id.startswith("thread:p_")
            if hooks and hooks.on_trace_event:
                await hooks.on_trace_event({"type": "tool_result", "name": "bash"})
            _append_commit(command.input.metadata, "done", command.input.text)
            self.completed = True
            return AgentRunResult(output_text="done")

        def get_token_usage(self, *, session_id: str) -> dict:
            assert session_id.startswith("thread:p_")
            return {}

        def get_turn_count(self, *, session_id: str) -> int:
            assert session_id.startswith("thread:p_")
            return 1

    gateway = Gateway()
    server = AutomationIPCServer(
        gateway,  # type: ignore[arg-type]
        socket_path=str(tmp_path / "automation.sock"),
    )
    try:
        with _with_peer_uid(os.getuid()):
            await _login_cli_client(server, "client-a")
            await server._handle_run_turn_stream(
                "req-1",
                {"client_id": "client-a", "text": "hello", "metadata": {}},
                DisconnectingWriter(),  # type: ignore[arg-type]
            )
        assert gateway.completed is True
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_run_turn_stream_client_disconnect_buffers_recoverable_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _isolate_ipc_env(monkeypatch, tmp_path)

    class DisconnectingWriter:
        def write(self, _data: bytes) -> None:
            pass

        async def drain(self) -> None:
            raise ConnectionResetError("Connection lost")

    class Gateway:
        async def inject_message(self, command, hooks=None):  # type: ignore[no-untyped-def]
            if hooks and hooks.on_trace_event:
                await hooks.on_trace_event({"type": "tool_result", "name": "bash"})
            _append_commit(command.input.metadata, "done", command.input.text)
            return AgentRunResult(
                output_text="done",
                metadata={"custom": "value"},
                attachments=[{"type": "file", "path": "/tmp/a.pdf"}],
            )

        def get_token_usage(self, *, session_id: str) -> dict:
            return {}

        def get_turn_count(self, *, session_id: str) -> int:
            return 1

    server = AutomationIPCServer(
        Gateway(),  # type: ignore[arg-type]
        socket_path=str(tmp_path / "automation.sock"),
    )
    try:
        with _with_peer_uid(os.getuid()):
            info = await _login_cli_client(server, "client-a")
            await _login_cli_client(server, "client-b")

            await server._handle_run_turn_stream(
                "req-1",
                {
                    "client_id": "client-a",
                    "text": "hello",
                    "metadata": {"feishu_chat_id": "oc_test"},
                },
                DisconnectingWriter(),  # type: ignore[arg-type]
            )

            data = await server._dispatch(
                "poll_stream_recoveries", {"client_id": "client-a"}
            )
            assert len(data["results"]) == 1
            rec = data["results"][0]
            assert rec["request_id"] == "req-1"
            assert rec["session_id"].startswith(f"thread:{info['principal_id']}:")
            assert rec["output_text"] == "done"
            assert rec["metadata"]["feishu_chat_id"] == "oc_test"
            assert rec["metadata"]["custom"] == "value"
            assert rec["metadata"]["_stream_recovery"] is True
            assert rec["attachments"] == [{"type": "file", "path": "/tmp/a.pdf"}]

            assert await server._dispatch(
                "poll_stream_recoveries", {"client_id": "client-a"}
            ) == {"results": []}
            assert await server._dispatch(
                "poll_stream_recoveries", {"client_id": "client-b"}
            ) == {"results": []}
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_stream_recoveries_isolated_per_client_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _isolate_ipc_env(monkeypatch, tmp_path, bind_uids=(1001, 1002))

    class DisconnectingWriter:
        def write(self, _data: bytes) -> None:
            pass

        async def drain(self) -> None:
            raise ConnectionResetError("Connection lost")

    class Gateway:
        async def inject_message(self, command, hooks=None):  # type: ignore[no-untyped-def]
            _ = hooks
            sid = command.session_id
            out = f"secret-{sid}"
            _append_commit(command.input.metadata, out, command.input.text)
            return AgentRunResult(output_text=out)

        def get_token_usage(self, *, session_id: str) -> dict:
            return {}

        def get_turn_count(self, *, session_id: str) -> int:
            return 0

    server = AutomationIPCServer(
        Gateway(),  # type: ignore[arg-type]
        socket_path=str(tmp_path / "automation.sock"),
    )
    try:
        with _with_peer_uid(1001):
            info_a = await _login_cli_client(server, "client-a", peer_uid=1001)
            await server._handle_run_turn_stream(
                "req-a",
                {"client_id": "client-a", "text": "hello", "metadata": {}},
                DisconnectingWriter(),  # type: ignore[arg-type]
            )
        with _with_peer_uid(1002):
            info_b = await _login_cli_client(server, "client-b", peer_uid=1002)
            await server._handle_run_turn_stream(
                "req-b",
                {"client_id": "client-b", "text": "hello", "metadata": {}},
                DisconnectingWriter(),  # type: ignore[arg-type]
            )

        with _with_peer_uid(1001):
            alice = await server._dispatch(
                "poll_stream_recoveries", {"client_id": "client-a"}
            )
            assert len(alice["results"]) == 1
            assert alice["results"][0]["request_id"] == "req-a"
            assert info_a["principal_id"] in alice["results"][0]["output_text"]
            assert await server._dispatch(
                "poll_stream_recoveries", {"client_id": "client-a"}
            ) == {"results": []}

        with _with_peer_uid(1002):
            bob = await server._dispatch(
                "poll_stream_recoveries", {"client_id": "client-b"}
            )
            assert len(bob["results"]) == 1
            assert bob["results"][0]["request_id"] == "req-b"
            assert info_b["principal_id"] in bob["results"][0]["output_text"]
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_run_turn_stream_keepalive_survives_idle_gap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """无 delta 的长等待应靠 keepalive 撑过客户端 readline 空闲超时。"""
    import system.automation.ipc as ipc_mod

    _isolate_ipc_env(monkeypatch, tmp_path)
    monkeypatch.setattr(ipc_mod, "_STREAM_KEEPALIVE_INTERVAL_SECONDS", 0.05)

    class Gateway:
        async def inject_message(self, command, hooks=None):  # type: ignore[no-untyped-def]
            _ = hooks
            await asyncio.sleep(0.4)
            _append_commit(command.input.metadata, "slow-ok", command.input.text)
            return AgentRunResult(output_text="slow-ok")

        def get_token_usage(self, *, session_id: str) -> dict:
            _ = session_id
            return {}

        def get_turn_count(self, *, session_id: str) -> int:
            _ = session_id
            return 1

    socket_path = str(tmp_path / "automation.sock")
    server = AutomationIPCServer(Gateway(), socket_path=socket_path)  # type: ignore[arg-type]
    await server.start()
    client = AutomationIPCClient(
        owner_id="root",
        source="cli",
        socket_path=socket_path,
        timeout_seconds=0.15,
    )
    try:
        await client.connect()
        result = await client.run_turn(AgentRunInput(text="hello"))
        assert result.output_text == "slow-ok"
    finally:
        await client.close()
        await server.stop()


@pytest.mark.asyncio
async def test_run_turn_stream_error_keeps_non_empty_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _isolate_ipc_env(monkeypatch, tmp_path)

    class SilentReadTimeout(Exception):
        def __str__(self) -> str:
            return ""

    class Gateway:
        async def inject_message(self, command, hooks=None):  # type: ignore[no-untyped-def]
            _ = command
            _ = hooks
            raise SilentReadTimeout()

        def get_token_usage(self, *, session_id: str) -> dict:
            _ = session_id
            return {}

        def get_turn_count(self, *, session_id: str) -> int:
            _ = session_id
            return 0

    socket_path = str(tmp_path / "automation.sock")
    server = AutomationIPCServer(Gateway(), socket_path=socket_path)  # type: ignore[arg-type]
    await server.start()
    client = AutomationIPCClient(owner_id="root", source="cli", socket_path=socket_path)
    try:
        await client.connect()
        with pytest.raises(RuntimeError) as exc_info:
            await client.run_turn(AgentRunInput(text="hello"))
        assert "automation ipc error" not in str(exc_info.value)
        assert "SilentReadTimeout" in str(exc_info.value)
    finally:
        await client.close()
        await server.stop()


@pytest.mark.asyncio
async def test_ipc_server_client_run_turn_and_thread_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _isolate_ipc_env(monkeypatch, tmp_path)

    work_result = AgentRunResult(output_text="work-ok")
    work_usage = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "call_count": 1,
        "cost_yuan": 0.0,
    }
    scheduler, work_agent = _make_ipc_mock_scheduler(work_result, work_usage)

    gateway = AutomationCoreGateway(
        kernel_scheduler=scheduler,
        session_id="",
    )

    socket_path = str(tmp_path / "automation.sock")
    server = AutomationIPCServer(gateway, socket_path=socket_path)
    await server.start()
    client = AutomationIPCClient(owner_id="root", source="cli", socket_path=socket_path)
    try:
        assert await client.ping() is True
        await client.connect()

        new_res = await client.thread_new(title="Work Thread")
        new_tid = new_res["thread_id"]
        assert new_tid.startswith("t_")

        listed = await client.thread_list()
        threads = listed["threads"] if isinstance(listed, dict) else listed
        assert any(t["thread_id"] == new_tid for t in threads)

        switched = await client.thread_switch(new_tid)
        assert switched["thread_id"] == new_tid

        trace_events: list[dict] = []
        assistant_deltas: list[str] = []
        reasoning_deltas: list[str] = []

        async def _on_trace_event(evt: dict) -> None:
            trace_events.append(evt)

        async def _on_assistant_delta(delta: str) -> None:
            assistant_deltas.append(delta)

        async def _on_reasoning_delta(delta: str) -> None:
            reasoning_deltas.append(delta)

        result = await client.run_turn(
            AgentRunInput(text="hello"),
            hooks=AgentHooks(
                on_trace_event=_on_trace_event,
                on_assistant_delta=_on_assistant_delta,
                on_reasoning_delta=_on_reasoning_delta,
            ),
        )
        assert result.output_text == "work-ok"
        assert isinstance(trace_events, list)
        assert "".join(assistant_deltas) == "hello world"
        assert reasoning_deltas == ["thinking..."]

        hist_res = await client.thread_history(thread_id=new_tid, limit=10)
        history = hist_res["messages"] if isinstance(hist_res, dict) else hist_res
        assert any(m["content"] == "hello" for m in history)
        assert any(m["content"] == "work-ok" for m in history)

        usage = await client.get_token_usage()
        assert usage["total_tokens"] == 15

        await client.clear_context()
        work_agent.clear_context.assert_called_once()
    finally:
        await client.close()
        await server.stop()
        await gateway.close()


@pytest.mark.asyncio
async def test_ipc_strict_auth_rejects_unauthenticated_and_non_admin_rpcs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """未登录调用被拒；非管理员 Principal 无法调用管理员级 RPC；渠道令牌不可越界。"""
    _isolate_ipc_env(monkeypatch, tmp_path)

    scheduler, _ = _make_ipc_mock_scheduler(
        AgentRunResult(output_text="ok"), {"total_tokens": 0}
    )
    gateway = AutomationCoreGateway(kernel_scheduler=scheduler)
    gateway.model_add = MagicMock(return_value={"registered": [], "persisted": False})
    gateway.reload_models = MagicMock(return_value={"generation": 1})

    server = AutomationIPCServer(gateway, socket_path=str(tmp_path / "unused.sock"))
    try:
        # 1. Unauthenticated calls must ALL fail with AuthRequired
        for method, params in (
            ("run_turn", {"client_id": "anon", "text": "hi"}),
            ("thread_list", {"client_id": "anon"}),
            ("session_list", {"client_id": "anon"}),
            ("session_switch", {"client_id": "anon", "session_id": "t_1"}),
            ("clear_context", {"client_id": "anon"}),
            ("model_list", {"client_id": "anon"}),
            ("model_add", {"client_id": "anon", "args": "add x"}),
            ("remote_workspace_use", {"client_id": "anon", "login": "m", "path": "/tmp"}),
            ("terminal_ps", {"client_id": "anon"}),
            ("poll_frontend_push", {"client_id": "anon", "frontend": "feishu"}),
            ("resolve_remote_login_feishu", {"client_id": "anon", "request_id": "r1"}),
        ):
            with pytest.raises(AuthRequired):
                await server._dispatch(method, params)

        # 2. Non-admin Feishu Principal blocked from admin-only RPCs
        await _login_feishu_user(server, "feishu-user", "ou_normal_user", role="user")
        for admin_method, extra in (
            ("model_add", {"args": "add x"}),
            ("model_reload", {}),
            ("remote_workspace_use", {"login": "m", "path": "/tmp"}),
            ("session_set_dangerous_mode", {"enabled": True}),
            ("terminal_queue", {}),
            ("terminal_spawn", {"session_id": "thread:x:t1"}),
            ("terminal_create_user", {"user_id": "u2"}),
        ):
            with pytest.raises(AuthError):
                await server._dispatch(
                    admin_method, {"client_id": "feishu-user", **extra}
                )

        # 3. Channel-authenticated feishu client can poll feishu push, NOT dsh push or run_turn
        await server._dispatch(
            "hello",
            {
                "client_id": "feishu-gw",
                "channel_id": "feishu",
                "channel_token": "tok-feishu-test",
            },
        )
        res_ok = await server._dispatch(
            "poll_frontend_push", {"client_id": "feishu-gw", "frontend": "feishu"}
        )
        assert res_ok == {"frontend": "feishu", "results": []}
        with pytest.raises(AuthError):
            await server._dispatch(
                "poll_frontend_push", {"client_id": "feishu-gw", "frontend": "dsh"}
            )
        with pytest.raises(AuthRequired):
            await server._dispatch("run_turn", {"client_id": "feishu-gw", "text": "hi"})
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_ipc_dispatch_resolve_remote_login_feishu_with_channel_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """网关进程通过 feishu channel hello 鉴权后，可转发 resolve_remote_login_feishu。"""
    from system.automation import remote_worker_server as rws

    _isolate_ipc_env(monkeypatch, tmp_path)
    captured: dict[str, object] = {}

    def fake_resolve(**kwargs):
        captured.update(kwargs)
        return "success", "已批准该远程登录请求", {"schema": "2.0", "stub": True}

    monkeypatch.setattr(rws, "resolve_remote_login_request_from_feishu", fake_resolve)

    gateway = MagicMock()
    server = AutomationIPCServer(
        gateway,  # type: ignore[arg-type]
        socket_path=str(tmp_path / "unused.sock"),
    )
    try:
        await server._dispatch(
            "hello",
            {
                "client_id": "feishu:test",
                "channel_id": "feishu",
                "channel_token": "tok-feishu-test",
            },
        )
        result = await server._dispatch(
            "resolve_remote_login_feishu",
            {
                "client_id": "feishu:test",
                "request_id": "dc-001",
                "approve": True,
                "approver_open_id": "ou_x",
                "approver_user_id": "",
            },
        )

        assert result["kind"] == "success"
        assert result["message"] == "已批准该远程登录请求"
        assert result["card"] == {"schema": "2.0", "stub": True}
        assert captured["request_id"] == "dc-001"
        assert captured["approve"] is True
        assert captured["approver_open_id"] == "ou_x"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_ipc_dispatch_model_add_and_reload_for_admin_principal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """管理员 Principal 可调用 model_add / model_reload，session_id 落在当前 Thread。"""
    _isolate_ipc_env(monkeypatch, tmp_path)

    gateway = MagicMock()
    gateway.model_add = MagicMock(
        return_value={"registered": [{"name": "glm52"}], "persisted": True}
    )
    gateway.reload_models = MagicMock(
        return_value={"generation": 2, "added": ["glm52"], "removed": [], "changed": []}
    )
    server = AutomationIPCServer(
        gateway,  # type: ignore[arg-type]
        socket_path=str(tmp_path / "unused.sock"),
    )
    try:
        with _with_peer_uid(os.getuid()):
            info = await _login_cli_client(server, "c1")
            assert info["role"] == "admin"

            res = await server._dispatch(
                "model_add",
                {"client_id": "c1", "args": "add glm52 -u https://g/v1 -m glm-5.2"},
            )
            assert res["ok"] is True
            assert res["result"]["registered"][0]["name"] == "glm52"
            call_args = gateway.model_add.call_args
            assert call_args.args == ("add glm52 -u https://g/v1 -m glm-5.2",)
            assert call_args.kwargs["session_id"].startswith(
                f"thread:{info['principal_id']}:"
            )

            res2 = await server._dispatch("model_reload", {"client_id": "c1"})
            assert res2["ok"] is True
            assert res2["result"]["generation"] == 2
            gateway.reload_models.assert_called_once_with()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_ipc_dsh_and_web_channel_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """dsh 与 web 渠道分别凭本机令牌 hello 后可登录对应 Principal 并列出/历史 Thread。"""
    _isolate_ipc_env(monkeypatch, tmp_path, bind_uids=(1000,))

    scheduler, _ = _make_ipc_mock_scheduler(
        AgentRunResult(output_text="ok"), {"total_tokens": 0}
    )
    gateway = AutomationCoreGateway(kernel_scheduler=scheduler)
    server = AutomationIPCServer(gateway, socket_path=str(tmp_path / "unused.sock"))
    try:
        cli_info = await _login_cli_client(server, "cli-1", peer_uid=1000)

        # DSH inherits CLI Principal via peer_uid fallback
        from system.automation.ipc import _IPC_PEER_UID

        tok = _IPC_PEER_UID.set(1000)
        try:
            await server._dispatch(
                "hello",
                {
                    "client_id": "dsh-1",
                    "channel_id": "dsh",
                    "channel_token": "tok-dsh-test",
                },
            )
            dsh_info = await server._dispatch(
                "thread_login", {"client_id": "dsh-1", "endpoint_id": "dsh:term1"}
            )
        finally:
            _IPC_PEER_UID.reset(tok)
        assert dsh_info["principal_id"] == cli_info["principal_id"]
        assert dsh_info["role"] == "admin"

        # Web channel logs in as independent web Principal when unmapped
        await server._dispatch(
            "hello",
            {
                "client_id": "web-1",
                "channel_id": "web",
                "channel_token": "tok-web-test",
            },
        )
        web_info = await server._dispatch(
            "thread_login",
            {"client_id": "web-1", "external_id": "alice_web", "endpoint_id": "web:alice"},
        )
        assert web_info["principal_id"] != cli_info["principal_id"]
        assert web_info["role"] == "user"
        hist = await server._dispatch("thread_history", {"client_id": "web-1", "limit": 10})
        assert hist == {"messages": []}
    finally:
        await server.stop()
