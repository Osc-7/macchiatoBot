"""自动审查拒绝 → 人工升级 → 同一条命令执行一次的完整链路。"""

from __future__ import annotations

import json

import pytest

from agent_core.bash_runtime import BashRuntime, BashRuntimeConfig
from agent_core.bash_security import BashSecurity
from agent_core.config import (
    ProviderEntry,
    CommandToolsConfig,
    Config,
    LLMConfig,
    PermissionsConfig,
)
from agent_core.permissions.auto_review import (
    clear_review_history_for_tests,
    reset_review_chat,
    set_review_chat,
)
from agent_core.permissions.bash_danger_approvals import clear_bash_danger_grant_for_tests
from agent_core.permissions.wait_registry import (
    PermissionDecision,
    resolve_permission,
    set_permission_notify_hook,
)
from agent_core.tools.bash_tool import BashTool
from agent_core.tools.request_permission_tool import RequestPermissionTool

pytestmark = pytest.mark.asyncio


def _config(tmp_path) -> Config:
    return Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        command_tools=CommandToolsConfig(acl_base_dir=str(tmp_path / "acl")),
        permissions=PermissionsConfig(
            approvals_reviewer="auto_review",
            auto_review_provider="deepseek_flash",
        ),
    )


def _tool() -> tuple[BashTool, BashRuntime]:
    runtime = BashRuntime(
        config=BashRuntimeConfig(
            shell_path="/bin/bash",
            base_dir="/tmp",
            default_timeout_seconds=10,
            max_timeout_seconds=30,
            default_output_limit=50_000,
            max_output_limit=200_000,
        )
    )
    return BashTool(bash=runtime, security=BashSecurity()), runtime


async def test_auto_review_deny_escalates_to_human_then_runs_once(
    monkeypatch, tmp_path
):
    cfg = _config(tmp_path)
    import agent_core.config as cfg_mod
    import agent_core.permissions.broker as broker_mod

    monkeypatch.setattr(cfg_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(broker_mod, "get_config", lambda: cfg)
    clear_review_history_for_tests()
    clear_bash_danger_grant_for_tests()

    reviews: list[str] = []

    async def deny_sudo(system: str, user: str) -> str:
        reviews.append(user)
        return '{"decision":"deny","rationale":"sudo 需要人确认"}'

    ctx = {"source": "cli", "user_id": "alice", "session_id": "cli:alice"}
    cmd = "echo 'sudo chain'"
    tool, runtime = _tool()
    await runtime.start()
    token = set_review_chat(deny_sudo)
    try:
        first = await tool.execute(command=cmd, __execution_context__=ctx)
        assert not first.success
        assert first.error == "REVIEW_DENIED"
        assert "escalate_to_user" in (first.message or "")
        assert len(reviews) == 1

        plain = await tool.execute(command="echo plain", __execution_context__=ctx)
        assert plain.success
        assert "plain" in plain.data["stdout"]
        assert len(reviews) == 1

        approved: list[str] = []

        def _approve(pid: str, _payload: object) -> None:
            approved.append(pid)
            resolve_permission(pid, PermissionDecision(allowed=True, persist_acl=False))

        set_permission_notify_hook(_approve)
        granted = await RequestPermissionTool().execute(
            summary="需要跑这一条带 sudo 字样的 echo",
            kind="bash_dangerous_command",
            details=json.dumps({"command": cmd}),
            escalate_to_user=True,
            timeout_seconds=5,
            __execution_context__=ctx,
        )
        assert granted.success
        assert approved
        assert len(reviews) == 1

        ran = await tool.execute(command=cmd, __execution_context__=ctx)
        assert ran.success
        assert "sudo chain" in ran.data["stdout"]
        assert len(reviews) == 1

        again = await tool.execute(command=cmd, __execution_context__=ctx)
        assert not again.success
        assert again.error == "REVIEW_DENIED"
        assert len(reviews) == 2
    finally:
        reset_review_chat(token)
        set_permission_notify_hook(None)
        clear_bash_danger_grant_for_tests()
        clear_review_history_for_tests()
        await runtime.close()
