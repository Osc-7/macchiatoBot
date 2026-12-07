"""Automatic review must not lose actions or widen authority beyond a call."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from agent_core.agent.path_grants import (
    clear_ephemeral_path_grants_for_tests,
    list_ephemeral_path_prefixes,
)
from agent_core.config import (
    ProviderEntry,
    CommandToolsConfig,
    Config,
    FileToolsConfig,
    LLMConfig,
    MemoryConfig,
    PermissionsConfig,
)
from agent_core.permissions.auto_review import (
    ACTION_MAX_CHARS,
    COMMAND_MAX_CHARS,
    build_review_messages,
    clear_review_history_for_tests,
    consume_review_halt,
    reset_review_chat,
    set_review_chat,
)
from agent_core.permissions.broker import PermissionBroker, PermissionRequest
from agent_core.permissions.wait_registry import (
    PermissionDecision,
    resolve_permission,
    set_permission_notify_hook,
)
from system.tools.file_tools import ModifyFileTool, ReadFileTool, WriteFileTool


@pytest.fixture(autouse=True)
def clean_permissions():
    clear_review_history_for_tests()
    clear_ephemeral_path_grants_for_tests()
    yield
    set_permission_notify_hook(None)
    clear_review_history_for_tests()
    clear_ephemeral_path_grants_for_tests()


def config(tmp_path):
    return Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="test", model="test")}, active="default"),
        permissions=PermissionsConfig(approvals_reviewer="auto_review"),
        memory=MemoryConfig(memory_base_dir=str(tmp_path / "memory")),
        command_tools=CommandToolsConfig(
            workspace_isolation_enabled=True,
            workspace_base_dir=str(tmp_path / "workspaces"),
            acl_base_dir=str(tmp_path / "acl"),
        ),
        file_tools=FileToolsConfig(
            allow_read=True, allow_write=True, allow_modify=True
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_type,arguments,mode",
    [
        (ReadFileTool, {}, "read"),
        (WriteFileTool, {"content": "updated"}, "write"),
        (ModifyFileTool, {"mode": "append", "content": "updated"}, "write"),
    ],
)
async def test_auto_file_grant_is_limited_to_current_call(
    tmp_path, tool_type, arguments, mode
):
    cfg = config(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    approved, sibling = outside / "approved.txt", outside / "sibling.txt"
    approved.write_text("original")
    sibling.write_text("sibling")
    chat = AsyncMock(
        side_effect=[
            '{"decision":"allow","rationale":"批准这一次操作"}',
            '{"decision":"deny","rationale":"重复操作需要重新批准"}',
            '{"decision":"deny","rationale":"没有批准另一个文件"}',
        ]
    )
    ctx = {"source": "feishu", "user_id": "alice", "session_id": "session-one"}
    token = set_review_chat(chat)
    try:
        tool = tool_type(config=cfg)
        first = await tool.execute(
            path=str(approved), **arguments, __execution_context__=ctx
        )
        repeat = await tool.execute(
            path=str(approved), **arguments, __execution_context__=ctx
        )
        other = await tool.execute(
            path=str(sibling),
            **arguments,
            __execution_context__={**ctx, "session_id": "session-two"},
        )
    finally:
        reset_review_chat(token)
    assert first.success
    assert repeat.error == other.error == "REVIEW_DENIED"
    assert sibling.read_text() == "sibling"
    assert chat.await_count == 3
    assert list_ephemeral_path_prefixes("feishu", "alice", access_mode=mode) == []
    assert not (tmp_path / "acl").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected",
    [
        ("deny", "REVIEW_DENIED"),
        ("invalid", "REVIEW_UNPARSEABLE"),
        ("timeout", "REVIEW_TIMEOUT"),
        ("exception", "REVIEW_ERROR"),
        ("unavailable", "REVIEW_UNAVAILABLE"),
        ("command", "REVIEW_ACTION_TOO_LARGE"),
        ("details", "REVIEW_ACTION_TOO_LARGE"),
    ],
)
async def test_failed_review_can_escalate_only_matching_action(
    tmp_path, failure, expected
):
    command = "echo approved"
    details = None
    if failure == "command":
        command += "x" * COMMAND_MAX_CHARS + "; echo TAIL_MUST_NOT_BE_LOST"
    if failure == "details":
        details = {"content": "x" * ACTION_MAX_CHARS + "TAIL_MUST_NOT_BE_LOST"}
    request = PermissionRequest(
        tool_name="bash",
        kind="bash_dangerous_command",
        summary="Review test",
        command=command,
        details=details,
        exec_ctx={"session_id": "cli:alice", "source": "cli", "user_id": "alice"},
    )

    async def answer(*args):
        if failure == "timeout":
            raise asyncio.TimeoutError()
        if failure == "exception":
            raise RuntimeError("provider unavailable")
        if failure == "deny":
            return '{"decision":"deny","rationale":"需要用户确认"}'
        if failure in {"command", "details"}:
            return '{"decision":"allow","rationale":"不应被调用"}'
        return "invalid JSON"

    chat = AsyncMock(side_effect=answer)
    token = set_review_chat(None if failure == "unavailable" else chat)
    notifications = []

    def approve(pid, payload):
        notifications.append(payload)
        resolve_permission(pid, PermissionDecision(allowed=True))

    set_permission_notify_hook(approve)
    try:
        broker = PermissionBroker(config(tmp_path))
        no_attempt = await broker.request(replace(request, escalate_to_user=True))
        assert no_attempt.error == "ESCALATE_WITHOUT_REVIEW"
        first = await broker.request(request)
        assert first.error == expected
        assert "escalate_to_user=true" in first.message
        assert not consume_review_halt()
        wrong = await broker.request(
            replace(request, command="echo unrelated", escalate_to_user=True)
        )
        assert wrong.error == "ESCALATE_WITHOUT_REVIEW"
        foreign = await broker.request(
            replace(
                request,
                exec_ctx={**request.exec_ctx, "session_id": "cli:bob"},
                escalate_to_user=True,
            )
        )
        assert foreign.error == "ESCALATE_WITHOUT_REVIEW"
        human = await broker.request(replace(request, escalate_to_user=True))
        assert human.allowed
        assert notifications[0]["command"] == command
        assert notifications[0]["details"] == details
        consumed = await broker.request(replace(request, escalate_to_user=True))
        assert consumed.error == "ESCALATE_WITHOUT_REVIEW"
    finally:
        reset_review_chat(token)
    assert len(notifications) == 1
    assert chat.await_count == (
        0 if failure in {"command", "details", "unavailable"} else 1
    )


def test_full_command_tail_is_preserved_within_budget():
    command = "echo " + "x" * 400 + "; echo EXACT_TAIL"
    request = PermissionRequest(
        tool_name="bash",
        kind="bash_dangerous_command",
        summary="test",
        command=command,
        details={"command": command},
    )
    _, packet = build_review_messages(request, {}, "查看命令")
    assert command in packet
    assert "EXACT_TAIL" in packet


@pytest.mark.asyncio
async def test_auto_bash_grant_does_not_mutate_cached_security(tmp_path, monkeypatch):
    from agent_core.bash_security import BashSecurity
    from agent_core.permissions import broker as broker_mod
    from agent_core.tools.bash_tool import BashTool

    cfg = config(tmp_path)
    monkeypatch.setattr(broker_mod, "get_config", lambda: cfg)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    security = BashSecurity(workspace_jail_root=str(workspace))
    tool = BashTool(bash=AsyncMock(), security=security)
    monkeypatch.setattr(tool, "_security_for", lambda *args: security)
    monkeypatch.setattr(tool, "_current_cwd", AsyncMock(return_value=str(workspace)))
    chat = AsyncMock(
        side_effect=[
            '{"decision":"allow","rationale":"只批准当前命令"}',
            '{"decision":"deny","rationale":"下一条命令需要重新批准"}',
        ]
    )
    ctx = {"source": "cli", "user_id": "alice", "session_id": "cli:alice"}
    cmd = f"echo first > {tmp_path / 'first.txt'}"
    assert security.check(cmd).needs_confirmation
    original_roots = list(security._workspace_extra_write_roots)
    token = set_review_chat(chat)
    try:
        first = await tool._ensure_command_allowed(
            command=cmd, exec_ctx=dict(ctx), kwargs={}
        )
        second = await tool._ensure_command_allowed(
            command=f"echo second > {tmp_path / 'second.txt'}",
            exec_ctx=dict(ctx),
            kwargs={},
        )
    finally:
        reset_review_chat(token)
    assert first is None
    assert second.error == "REVIEW_DENIED"
    assert security._workspace_extra_write_roots == original_roots
    assert security.check(cmd).needs_confirmation
    assert list_ephemeral_path_prefixes("cli", "alice", access_mode="write") == []
