"""回归测试：远程工作区默认不过期、fail-closed 不静默回退本地、自动 reopen、Linux 顶级目录护栏与 auto_review 执行环境。"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.config import Config, FileToolsConfig, LLMConfig, ProviderEntry
from agent_core.permissions.auto_review import REVIEW_POLICY, build_review_messages
from agent_core.permissions.broker import PathGrant, PermissionRequest
from agent_core.remote.worker_registry import (
    get_remote_worker_registry,
    reset_remote_worker_registry_for_tests,
)
from agent_core.remote.workspace_state import (
    activate_remote_workspace,
    clear_remote_workspace_state,
    get_expired_remote_workspace_state,
    get_remote_workspace_state,
    resolve_remote_workspace_for_tool,
)
from agent_core.remote.workspace_switch import _release_to_daemon, perform_workspace_switch
from system.tools.file_tools import ModifyFileTool, ReadFileTool, WriteFileTool


@pytest.fixture(autouse=True)
def _reset_remote():
    clear_remote_workspace_state()
    reset_remote_worker_registry_for_tests()
    yield
    clear_remote_workspace_state()
    reset_remote_worker_registry_for_tests()


def _make_config(tmp_path: Path, *, isolated: bool = True) -> Config:
    return Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="test-key", model="test-model")}, active="default"),
        file_tools=FileToolsConfig(
            enabled=True,
            allow_read=True,
            allow_write=True,
            allow_modify=True,
            base_dir=str(tmp_path),
        ),
        command_tools={
            "base_dir": str(tmp_path),
            "workspace_base_dir": str(tmp_path),
            "workspace_isolation_enabled": isolated,
        },
    )


def test_activate_remote_workspace_defaults_to_no_expiry():
    state = activate_remote_workspace(
        session_id="thread:p_1:t_1",
        login="macbook",
        requested_path="/Users/osc7",
    )
    assert state.expires_at is None
    assert not state.is_expired()

    bounded = activate_remote_workspace(
        session_id="thread:p_1:t_2",
        login="macbook",
        requested_path="/Users/osc7",
        ttl_seconds=120,
    )
    assert bounded.expires_at is not None
    assert bounded.expires_at > time.time()


@pytest.mark.asyncio
async def test_switch_workspace_without_ttl_sets_no_expiry(monkeypatch):
    sid = "thread:p_1:t_main"
    monkeypatch.setattr(
        "system.automation.remote_worker_server.remote_server_token_map",
        lambda: {"macbook": "tok"},
    )
    reg = get_remote_worker_registry()
    reg._connections["macbook"] = SimpleNamespace(login="macbook", hello_meta={})
    monkeypatch.setattr(
        reg,
        "open_workspace",
        AsyncMock(
            return_value=SimpleNamespace(
                success=True,
                resolved_path="/Users/osc7",
                device_label="MacBook-Air.local",
            )
        ),
    )
    monkeypatch.setattr(
        "system.automation.core_gateway._persist_thread_remote_workspace",
        lambda _sid, _snap: None,
    )
    monkeypatch.setattr(
        "agent_core.remote.workspace_switch._refresh_remote_side",
        AsyncMock(return_value=(None, 0)),
    )
    monkeypatch.setattr(
        "agent_core.remote.workspace_notice.notify_workspace_switch_frontend",
        AsyncMock(),
    )

    res = await perform_workspace_switch(
        session_id=sid,
        target="macbook",
        path="/Users/osc7",
        profile="dev",
        ttl_seconds=None,
        agent=None,
    )
    assert res.success is True
    state = get_remote_workspace_state(sid)
    assert state is not None
    assert state.expires_at is None


@pytest.mark.asyncio
async def test_persisted_thread_binding_auto_reopens_when_online(
    monkeypatch, tmp_path: Path
):
    sid = "thread:p_1:t_main"
    saved_snap = {
        "session_id": sid,
        "login": "macbook",
        "requested_path": "/Users/osc7",
        "resolved_path": "/Users/osc7",
        "profile": "dev",
        "expires_at": time.time() - 60,
    }
    persisted: list[tuple[str, object]] = []
    monkeypatch.setattr(
        "system.automation.core_gateway._saved_thread_remote_workspace",
        lambda s: (True, dict(saved_snap)) if s == sid else (False, None),
    )
    monkeypatch.setattr(
        "system.automation.core_gateway._persist_thread_remote_workspace",
        lambda s, snap: persisted.append((s, snap)),
    )
    reg = get_remote_worker_registry()
    monkeypatch.setattr(reg, "is_connected", lambda login: login == "macbook")
    open_mock = AsyncMock(
        return_value=SimpleNamespace(
            success=True,
            resolved_path="/Users/osc7",
            device_label="MacBook-Air.local",
        )
    )
    write_mock = AsyncMock(return_value=SimpleNamespace(error=None))
    monkeypatch.setattr(reg, "open_workspace", open_mock)
    monkeypatch.setattr(reg, "file_write", write_mock)

    tool = WriteFileTool(config=_make_config(tmp_path))
    target = str(tmp_path / "should_not_touch_local.md")
    res = await tool.execute(
        path="/Users/osc7/.macchiato/scratch/draft.md",
        content="hello mac",
        __execution_context__={"session_id": sid},
    )

    assert res.success is True
    assert res.metadata["workspace_backend"] == "remote"
    assert res.metadata["remote_login"] == "macbook"
    assert not Path(target).exists()
    open_mock.assert_awaited_once()
    write_mock.assert_awaited_once()
    assert persisted and persisted[-1][1]["expires_at"] is None


@pytest.mark.asyncio
async def test_persisted_thread_binding_fails_closed_when_worker_offline(
    monkeypatch, tmp_path: Path
):
    sid = "thread:p_1:t_offline"
    saved_snap = {
        "session_id": sid,
        "login": "macbook",
        "requested_path": "/Users/osc7",
        "profile": "dev",
        "expires_at": time.time() - 10,
    }
    monkeypatch.setattr(
        "system.automation.core_gateway._saved_thread_remote_workspace",
        lambda s: (True, dict(saved_snap)) if s == sid else (False, None),
    )
    reg = get_remote_worker_registry()
    monkeypatch.setattr(reg, "is_connected", lambda _login: False)

    cfg = _make_config(tmp_path, isolated=False)
    local_file = tmp_path / "must_not_write.md"

    w_res = await WriteFileTool(config=cfg).execute(
        path=str(local_file),
        content="nope",
        __execution_context__={"session_id": sid},
    )
    assert w_res.success is False
    assert w_res.error == "REMOTE_WORKSPACE_UNAVAILABLE"
    assert not local_file.exists()

    local_file.write_text("existing", encoding="utf-8")
    r_res = await ReadFileTool(config=cfg).execute(
        path=str(local_file),
        __execution_context__={"session_id": sid},
    )
    assert r_res.success is False
    assert r_res.error == "REMOTE_WORKSPACE_UNAVAILABLE"

    m_res = await ModifyFileTool(config=cfg).execute(
        path=str(local_file),
        mode="overwrite",
        content="corrupt",
        __execution_context__={"session_id": sid},
    )
    assert m_res.success is False
    assert m_res.error == "REMOTE_WORKSPACE_UNAVAILABLE"
    assert local_file.read_text(encoding="utf-8") == "existing"


@pytest.mark.asyncio
async def test_expired_non_thread_lease_fails_closed_until_explicit_release(
    monkeypatch, tmp_path: Path
):
    sid = "cli:temp_ttl"
    state = activate_remote_workspace(
        session_id=sid,
        login="macbook",
        requested_path="/Users/osc7",
        ttl_seconds=1,
    )
    # 模拟租约过期
    from agent_core.remote import workspace_state as ws_mod

    ws_mod._STATE_BY_SESSION[sid] = state.model_copy(
        update={"expires_at": time.time() - 5}
    )
    assert get_remote_workspace_state(sid) is None
    assert get_expired_remote_workspace_state(sid) is not None

    cfg = _make_config(tmp_path, isolated=False)
    local_file = tmp_path / "draft.md"
    blocked = await WriteFileTool(config=cfg).execute(
        path=str(local_file),
        content="should block",
        __execution_context__={"session_id": sid},
    )
    assert blocked.success is False
    assert blocked.error == "REMOTE_WORKSPACE_EXPIRED"
    assert not local_file.exists()

    # 显式 switch_workspace(target="daemon") 后解除拦截
    monkeypatch.setattr(
        "system.automation.core_gateway._persist_thread_remote_workspace",
        lambda _s, _v: None,
    )
    await _release_to_daemon(sid, agent=None)
    assert get_expired_remote_workspace_state(sid) is None
    resolved, err_code, _ = await resolve_remote_workspace_for_tool(sid)
    assert resolved is None and err_code is None

    ok = await WriteFileTool(config=cfg).execute(
        path=str(local_file),
        content="allowed now",
        __execution_context__={"session_id": sid},
    )
    assert ok.success is True
    assert local_file.read_text(encoding="utf-8") == "allowed now"


@pytest.mark.asyncio
async def test_remote_file_write_retries_once_on_session_not_open(
    monkeypatch, tmp_path: Path
):
    sid = "thread:p_1:t_reopen"
    activate_remote_workspace(
        session_id=sid,
        login="macbook",
        requested_path="/Users/osc7",
        resolved_path="/Users/osc7",
    )
    reg = get_remote_worker_registry()
    write_mock = AsyncMock(
        side_effect=[
            SimpleNamespace(error="SESSION_NOT_OPEN"),
            SimpleNamespace(error=None),
        ]
    )
    open_mock = AsyncMock(
        return_value=SimpleNamespace(
            success=True,
            resolved_path="/Users/osc7",
            device_label="MacBook-Air.local",
        )
    )
    monkeypatch.setattr(reg, "file_write", write_mock)
    monkeypatch.setattr(reg, "open_workspace", open_mock)

    res = await WriteFileTool(config=_make_config(tmp_path)).execute(
        path="/Users/osc7/note.md",
        content="ok",
        __execution_context__={"session_id": sid},
    )
    assert res.success is True
    assert open_mock.await_count == 1
    assert write_mock.await_count == 2


@pytest.mark.asyncio
async def test_linux_local_write_blocks_creating_nonexistent_root_top_dir(
    monkeypatch, tmp_path: Path
):
    if sys.platform != "linux":
        pytest.skip("Linux-only root top-level directory guardrail")

    broker_called = False

    async def _fail_if_broker(*_args, **_kwargs):
        nonlocal broker_called
        broker_called = True
        raise AssertionError("PermissionBroker/auto_review must not be invoked")

    monkeypatch.setattr(
        "system.tools.file_tools._request_file_path_permission",
        _fail_if_broker,
    )
    cfg = _make_config(tmp_path, isolated=True)
    res = await WriteFileTool(config=cfg).execute(
        path="/_mbot_nonexistent_macos_users/osc7/draft.md",
        content="nope",
        __execution_context__={"session_id": "cli:local_only"},
    )
    assert res.success is False
    assert res.error == "FORBIDDEN_PATH"
    assert "顶级目录" in res.message
    assert broker_called is False


def test_auto_review_includes_execution_environment_and_policy_limit():
    assert len(REVIEW_POLICY) <= 800
    assert "/Users" in REVIEW_POLICY

    req_local = PermissionRequest(
        tool_name="write_file",
        kind="file_write",
        summary="写入草稿",
        details={"path": "/Users/osc7/a.md"},
        path_grants=[PathGrant(path_prefix="/Users/osc7", access_mode="write")],
        exec_ctx={"session_id": "cli:local"},
    )
    _, user_local = build_review_messages(
        req_local, {"user_message": "写草稿", "recent_tools": []}, "写草稿"
    )
    assert "执行环境: local daemon (" in user_local

    activate_remote_workspace(
        session_id="cli:remote",
        login="macbook",
        requested_path="/Users/osc7",
        resolved_path="/Users/osc7",
    )
    req_remote = PermissionRequest(
        tool_name="write_file",
        kind="file_write",
        summary="写入草稿",
        details={"path": "/Users/osc7/a.md"},
        path_grants=[PathGrant(path_prefix="/Users/osc7", access_mode="write")],
        exec_ctx={"session_id": "cli:remote"},
    )
    _, user_remote = build_review_messages(
        req_remote, {"user_message": "写草稿", "recent_tools": []}, "写草稿"
    )
    assert "执行环境: remote (login=macbook, root=/Users/osc7)" in user_remote


@pytest.mark.asyncio
async def test_bash_tool_fails_closed_when_persisted_remote_worker_offline(monkeypatch):
    from agent_core.tools.bash_tool import BashTool

    sid = "thread:p_1:t_bash_offline"
    saved_snap = {
        "session_id": sid,
        "login": "macbook",
        "requested_path": "/Users/osc7",
        "profile": "dev",
        "expires_at": time.time() - 30,
    }
    monkeypatch.setattr(
        "system.automation.core_gateway._saved_thread_remote_workspace",
        lambda s: (True, dict(saved_snap)) if s == sid else (False, None),
    )
    reg = get_remote_worker_registry()
    monkeypatch.setattr(reg, "is_connected", lambda _login: False)

    tool = object.__new__(BashTool)
    state, err_res = await tool._resolve_remote_state_or_error({"session_id": sid})
    assert state is None
    assert err_res is not None
    assert err_res.success is False
    assert err_res.error == "REMOTE_WORKSPACE_UNAVAILABLE"
    assert err_res.data.get("retryable") is True
    assert err_res.metadata.get("workspace_backend") == "remote"


@pytest.mark.asyncio
async def test_kernel_fails_closed_before_auto_review_or_tool_exec(monkeypatch):
    from agent_core.kernel_interface.action import ReturnAction, ToolCallAction
    from system.kernel.kernel import AgentKernel

    sid = "thread:p_1:t_kernel_offline"
    saved_snap = {
        "session_id": sid,
        "login": "macbook",
        "requested_path": "/Users/osc7",
        "profile": "dev",
    }
    monkeypatch.setattr(
        "system.automation.core_gateway._saved_thread_remote_workspace",
        lambda s: (True, dict(saved_snap)) if s == sid else (False, None),
    )
    reg = get_remote_worker_registry()
    monkeypatch.setattr(reg, "is_connected", lambda _login: False)

    executed = False

    class _FakeRegistry:
        def get_all_definitions(self):
            return []

        def get(self, _name):
            return None

        async def execute(self, *_a, **_kw):
            nonlocal executed
            executed = True
            raise AssertionError("tool must not execute when remote worker is offline")

    captured = []

    class _FakeAgent:
        _session_id = sid
        _parent_session_id = ""
        _source = "principal"
        _user_id = "p_1"
        _owner_ref = "p_1"
        _os_user = ""
        _memory_owner_dir = ""
        _config = None
        _tool_registry = _FakeRegistry()
        _context = SimpleNamespace(messages=[])

        async def run_loop(self, turn_id=0, hooks=None):
            ev = yield ToolCallAction(
                tool_call_id="tc_1",
                tool_name="write_file",
                arguments='{"path": "/Users/osc7/draft.md", "content": "hi", "purpose": "draft"}',
            )
            captured.append(ev.result)
            yield ReturnAction(message="done")

    agent = _FakeAgent()
    kernel = AgentKernel(agent._tool_registry)
    await kernel.run(agent)
    assert executed is False
    assert len(captured) == 1
    assert captured[0].success is False
    assert captured[0].error == "REMOTE_WORKSPACE_UNAVAILABLE"
