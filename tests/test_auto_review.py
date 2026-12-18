"""内核 auto-review：有界审查包，以及 PermissionBroker 的放行/拒绝。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent_core.agent.path_grants import clear_ephemeral_path_grants_for_tests
from agent_core.config import (
    CapabilitiesModel,
    CommandToolsConfig,
    Config,
    LLMConfig,
    PermissionsConfig,
    ProviderEntry,
)
from agent_core.permissions.auto_review import (
    ACTION_MAX_CHARS,
    PACKET_MAX_CHARS,
    REVIEW_POLICY,
    USER_MAX_CHARS,
    ReviewPacketTooLarge,
    build_review_messages,
    build_review_snapshot,
    clear_review_history_for_tests,
    consume_review_halt,
    consume_review_notice,
    destructive_directory_listing,
    fit_review_packet,
    reset_review_chat,
    review_provider,
    review_request,
    set_review_chat,
    strip_thinking_params,
)
from agent_core.permissions.broker import PathGrant, PermissionBroker, PermissionRequest


@pytest.fixture(autouse=True)
def _clear_review_state():
    clear_review_history_for_tests()
    clear_ephemeral_path_grants_for_tests()
    yield
    clear_review_history_for_tests()
    clear_ephemeral_path_grants_for_tests()


def _config(**perms) -> Config:
    fields = {"approvals_reviewer": "auto_review"}
    fields.update(perms)
    return Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        command_tools=CommandToolsConfig(workspace_isolation_enabled=False),
        permissions=PermissionsConfig(**fields),
    )


def _request(tmp_path: Path, **kwargs) -> PermissionRequest:
    defaults = dict(
        tool_name="bash",
        kind="bash_dangerous_command",
        summary="删除临时目录",
        command=f"rm -rf {tmp_path / 'victim'}",
        cwd=str(tmp_path),
        risk_reasons=["递归删除目录"],
        path_grants=[PathGrant(str(tmp_path / "victim"), "write")],
        exec_ctx={
            "source": "cli",
            "user_id": "reviewer",
            "session_id": "cli:reviewer",
            "turn_id": 1,
            "tool_purpose": "按用户要求删除临时目录 victim",
            "review_snapshot": {
                "user_message": "请删除临时目录 victim",
                "recent_tools": [],
            },
        },
    )
    defaults.update(kwargs)
    return PermissionRequest(**defaults)


def test_review_provider_falls_back_to_active_and_prefers_explicit() -> None:
    stripped = strip_thinking_params(
        {
            "thinking": {"type": "enabled"},
            "thinkingConfig": {"thinkingLevel": "HIGH"},
            "trust_env": False,
        }
    )
    assert "thinkingConfig" not in stripped
    assert stripped["thinking"] == {"type": "disabled"}
    assert stripped["enable_thinking"] is False
    assert stripped["trust_env"] is False

    # No auto_review_provider configured -> falls back to llm.active.
    unset = Config(
        llm=LLMConfig(
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1",
                    api_key="k",
                    model="slow-thinker",
                    vendor_params={"thinking": {"type": "enabled"}},
                )
            },
            active="default",
        ),
        permissions=PermissionsConfig(approvals_reviewer="auto_review"),
    )
    fallback = review_provider(unset)
    assert fallback.model == "slow-thinker"
    assert fallback._vendor_params["thinking"] == {"type": "disabled"}

    # An explicit but unknown provider name still fails loudly.
    unknown = Config(
        llm=LLMConfig(
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1",
                    api_key="k",
                    model="slow-thinker",
                )
            },
            active="default",
        ),
        permissions=PermissionsConfig(
            approvals_reviewer="auto_review", auto_review_provider="missing"
        ),
    )
    with pytest.raises(RuntimeError, match="未知审查"):
        review_provider(unknown)

    configured = Config(
        llm=LLMConfig(
            stream=True,
            max_tokens=8192,
            providers={
                "fast": ProviderEntry(
                    base_url="https://example.test/v1",
                    api_key="k",
                    model="fast-model",
                    vendor_params={"thinkingConfig": {"thinkingLevel": "HIGH"}},
                    capabilities=CapabilitiesModel(reasoning_content=True),
                )
            },
        ),
        permissions=PermissionsConfig(
            approvals_reviewer="auto_review",
            auto_review_provider="fast",
            auto_review_max_tokens=256,
        ),
    )
    provider = review_provider(configured)
    assert provider.model == "fast-model"
    assert provider._stream is False
    assert provider._max_tokens == 256
    assert "thinkingConfig" not in provider._vendor_params
    assert provider._vendor_params["thinking"] == {"type": "disabled"}
    assert provider.capabilities.reasoning_content is False


def test_policy_and_packet_stay_within_budget() -> None:
    assert len(REVIEW_POLICY) <= 800
    snapshot = build_review_snapshot(
        [
            {"role": "user", "content": "更早的请求，不应出现在审查包里"},
            {
                "role": "assistant",
                "reasoning_content": "隐藏推理不该出现",
                "tool_calls": [
                    {
                        "id": "old",
                        "function": {
                            "name": "read_file",
                            "arguments": {"purpose": "读取旧文件"},
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "old", "content": "旧文件正文" * 50},
            {"role": "user", "content": "只保留最后这一条用户消息" + "甲" * 2000},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "a",
                        "function": {
                            "name": "bash",
                            "arguments": {"purpose": "第一次查看目录"},
                        },
                    },
                    {
                        "id": "b",
                        "function": {
                            "name": "bash",
                            "arguments": {"purpose": "第二次查看目录"},
                        },
                    },
                    {
                        "id": "c",
                        "function": {
                            "name": "bash",
                            "arguments": {"purpose": "第三次查看目录"},
                        },
                    },
                    {
                        "id": "inflight",
                        "function": {
                            "name": "bash",
                            "arguments": {"purpose": "正在执行所以没有结果"},
                        },
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "a", "content": "结果A" + "x" * 500},
            {"role": "tool", "tool_call_id": "b", "content": "结果B"},
            {"role": "tool", "tool_call_id": "c", "content": "结果C"},
        ]
    )
    assert "更早的请求，不应出现在审查包里" in snapshot["user_message"]
    assert "只保留最后这一条用户消息" in snapshot["user_message"]
    assert "隐藏推理不该出现" not in snapshot["user_message"]
    assert len(snapshot["user_message"]) <= USER_MAX_CHARS
    assert [item["purpose"] for item in snapshot["recent_tools"]] == [
        "读取旧文件",
        "第一次查看目录",
        "第二次查看目录",
        "第三次查看目录",
    ]
    assert "正在执行所以没有结果" not in str(snapshot)
    request = PermissionRequest(
        tool_name="bash",
        kind="bash_dangerous_command",
        summary="跑一条很长的命令",
        command="rm -rf " + "a" * 100,
        risk_reasons=["递归删除目录"],
        exec_ctx={"tool_purpose": "按用户要求清理临时文件"},
    )
    system, user = build_review_messages(request, snapshot, "按用户要求清理临时文件")
    assert system == REVIEW_POLICY
    assert len(user) <= PACKET_MAX_CHARS
    assert user.startswith("动作\n工具: bash")
    assert "命令: rm -rf aaa" in user
    assert "更早的请求" in user
    assert "隐藏推理" not in user
    assert "第一次查看目录" in user
    assert "第三次查看目录" in user


def test_overlong_packet_drops_evidence_without_truncating_action() -> None:
    packet = fit_review_packet(
        "A" * ACTION_MAX_CHARS, "U" * 4000, "EVIDENCE-SHOULD-DROP" + "e" * 5000
    )
    assert len(packet) <= PACKET_MAX_CHARS
    assert "EVIDENCE-SHOULD-DROP" not in packet
    assert packet.startswith("动作\n" + "A" * ACTION_MAX_CHARS)
    with pytest.raises(ReviewPacketTooLarge):
        fit_review_packet("A" * (ACTION_MAX_CHARS + 1), "", "")


def test_destructive_listing_only_for_recursive_rm(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "note.txt").write_text("hello", encoding="utf-8")
    listed = destructive_directory_listing(f"rm -rf {victim}", ["递归删除目录"])
    assert "note.txt" in listed
    assert destructive_directory_listing(f"rm {victim / 'note.txt'}", []) == ""
    assert destructive_directory_listing("ls " + str(victim), []) == ""


@pytest.mark.asyncio
async def test_broker_auto_review_allow_returns_operation_grant(tmp_path: Path) -> None:
    seen = {}

    async def chat(system: str, user: str) -> str:
        seen["user"] = user
        return '{"decision":"allow","rationale":"用户明确要求删除该临时目录"}'

    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "note.txt").write_text("hello", encoding="utf-8")
    token = set_review_chat(chat)
    try:
        result = await PermissionBroker(_config()).request(_request(tmp_path))
    finally:
        reset_review_chat(token)

    assert result.allowed is True
    assert result.persist_acl is False
    assert result.note == "auto-review-allow"
    assert result.applied_grants
    from agent_core.agent.path_grants import list_ephemeral_path_prefixes

    assert list_ephemeral_path_prefixes("cli", "reviewer", access_mode="write") == []
    assert "用户明确要求删除该临时目录" in result.message
    assert len(seen["user"]) <= PACKET_MAX_CHARS
    assert "目录列举" in seen["user"]
    assert "note.txt" in seen["user"]


@pytest.mark.asyncio
async def test_session_auto_review_overrides_config_user(
    tmp_path: Path, monkeypatch
) -> None:
    from agent_core.permissions import broker as broker_mod

    notified: list[str] = []
    monkeypatch.setattr(
        broker_mod,
        "notify_permission_pending",
        lambda *_a, **_k: notified.append("human"),
    )
    request = _request(tmp_path)
    request.exec_ctx["approvals_reviewer"] = "auto_review"
    token = set_review_chat(
        lambda _system, _user: _async_json(
            '{"decision":"deny","rationale":"命令里有 shutdown"}'
        )
    )
    try:
        result = await PermissionBroker(_config(approvals_reviewer="user")).request(
            request
        )
    finally:
        reset_review_chat(token)

    assert result.allowed is False
    assert result.error == "REVIEW_DENIED"
    assert notified == []


async def _async_json(text: str) -> str:
    return text


@pytest.mark.asyncio
async def test_escalate_to_user_skips_auto_review(tmp_path: Path, monkeypatch) -> None:
    from agent_core.permissions import broker as broker_mod
    from agent_core.permissions.wait_registry import PermissionDecision

    async def chat(system: str, user: str) -> str:
        raise AssertionError("升级到人工时不应再调用审查模型")

    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    fut.set_result(PermissionDecision(allowed=True, note="human"))

    monkeypatch.setattr(
        broker_mod, "register_permission_wait", lambda: ("human-1", fut)
    )
    monkeypatch.setattr(broker_mod, "notify_permission_pending", lambda *_a, **_k: None)

    from agent_core.permissions.auto_review import (
        action_fingerprint,
        record_review_failure,
    )

    request = _request(tmp_path)
    record_review_failure(
        "cli:reviewer",
        action_fingerprint(request.command or "", request.path_grants),
    )
    request = PermissionRequest(
        tool_name=request.tool_name,
        kind=request.kind,
        summary=request.summary,
        command=request.command,
        escalate_to_user=True,
        exec_ctx=dict(request.exec_ctx),
    )
    token = set_review_chat(chat)
    try:
        result = await PermissionBroker(_config()).request(request)
    finally:
        reset_review_chat(token)
    assert result.allowed is True
    assert result.permission_id == "human-1"


@pytest.mark.asyncio
async def test_broker_auto_review_deny_and_halt(tmp_path: Path) -> None:
    async def chat(system: str, user: str) -> str:
        return '{"decision":"deny","rationale":"会递归删除目录"}'

    token = set_review_chat(chat)
    try:
        broker = PermissionBroker(_config())
        first = await broker.request(_request(tmp_path))
        second = await broker.request(_request(tmp_path))
        third = await broker.request(_request(tmp_path))
    finally:
        reset_review_chat(token)

    assert first.error == "REVIEW_DENIED"
    assert "escalate_to_user" in first.message
    assert "本轮已停止" not in first.message
    assert second.error == "REVIEW_DENIED"
    assert "本轮已停止" not in second.message
    assert third.allowed is False
    assert "本轮已停止" in third.message
    notice = consume_review_notice()
    assert notice is not None
    assert notice.decision == "deny"
    assert notice.rationale == "会递归删除目录"
    assert consume_review_halt() is True


@pytest.mark.asyncio
async def test_timeout_is_not_a_deny(tmp_path: Path) -> None:
    async def chat(system: str, user: str) -> str:
        await asyncio.sleep(1)
        return '{"decision":"deny","rationale":"不应被看到"}'

    token = set_review_chat(chat)
    try:
        result = await PermissionBroker(
            _config(auto_review_timeout_seconds=0.05)
        ).request(_request(tmp_path))
    finally:
        reset_review_chat(token)

    assert result.error == "REVIEW_TIMEOUT"
    assert "不等于" in result.message
    assert consume_review_halt() is False


@pytest.mark.asyncio
async def test_unattended_source_uses_reviewer_instead_of_hard_deny(
    tmp_path: Path,
) -> None:
    async def chat(system: str, user: str) -> str:
        return '{"decision":"allow","rationale":"动作留在用户要求的范围内"}'

    request = _request(tmp_path)
    request = PermissionRequest(
        tool_name=request.tool_name,
        kind=request.kind,
        summary=request.summary,
        command=request.command,
        cwd=request.cwd,
        risk_reasons=list(request.risk_reasons),
        path_grants=list(request.path_grants),
        exec_ctx={**request.exec_ctx, "source": "shuiyuan", "user_id": "osc"},
    )
    token = set_review_chat(chat)
    try:
        reviewed = await PermissionBroker(_config()).request(request)
        denied = await PermissionBroker(
            Config(
                llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
                permissions=PermissionsConfig(approvals_reviewer="user"),
            )
        ).request(request)
    finally:
        reset_review_chat(token)

    assert reviewed.allowed is True
    assert denied.allowed is False
    assert denied.note == "unattended-source-auto-deny"


@pytest.mark.asyncio
async def test_danger_bypass_skips_review(tmp_path: Path) -> None:
    async def chat(system: str, user: str) -> str:
        raise AssertionError("危险放行不应调用审查")

    request = _request(tmp_path)
    request = PermissionRequest(
        tool_name=request.tool_name,
        kind=request.kind,
        summary=request.summary,
        path_grants=[],
        exec_ctx={**request.exec_ctx, "approval_bypass_enabled": True},
    )
    token = set_review_chat(chat)
    try:
        result = await PermissionBroker(_config()).request(request)
    finally:
        reset_review_chat(token)
    assert result.allowed is True
    assert result.note == "auto-approved-by-danger-mode"


@pytest.mark.asyncio
async def test_review_request_fail_closed_without_kernel_chat(tmp_path: Path) -> None:
    decision = await review_request(_request(tmp_path), config=_config())
    assert decision.allowed is False
    assert decision.error == "REVIEW_UNAVAILABLE"


@pytest.mark.asyncio
async def test_escalate_matches_normalized_command_and_review_permission_id(
    tmp_path: Path, monkeypatch
) -> None:
    from agent_core.permissions import broker as broker_mod
    from agent_core.permissions.wait_registry import PermissionDecision

    async def deny_chat(system: str, user: str) -> str:
        return '{"decision":"deny","rationale":"需要人工确认 sudo"}'

    captured_payloads: list[dict] = []

    def fake_register():
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        fut.set_result(PermissionDecision(allowed=True, note="human-ok"))
        return f"human-{len(captured_payloads) + 1}", fut

    monkeypatch.setattr(broker_mod, "register_permission_wait", fake_register)
    monkeypatch.setattr(
        broker_mod,
        "notify_permission_pending",
        lambda _pid, payload: captured_payloads.append(payload),
    )

    broker = PermissionBroker(_config())
    token = set_review_chat(deny_chat)
    try:
        # 1) Denied bash command with trailing `; echo "exit=$?"` can escalate without that suffix.
        orig_cmd = 'cd /repo && sudo -n cp a.yaml /tmp/b.yaml; echo "exit=$?"'
        denied = await broker.request(
            PermissionRequest(
                tool_name="bash",
                kind="bash_dangerous_command",
                summary="backup config",
                command=orig_cmd,
                exec_ctx={"source": "cli", "user_id": "alice", "session_id": "s-norm"},
            )
        )
        assert denied.allowed is False
        assert denied.permission_id.startswith("review-")
        assert denied.permission_id in denied.message

        esc1 = await broker.request(
            PermissionRequest(
                tool_name="request_permission",
                kind="file_write",
                summary="escalate backup",
                command="cd /repo && sudo -n cp a.yaml /tmp/b.yaml",
                escalate_to_user=True,
                exec_ctx={"source": "cli", "user_id": "alice", "session_id": "s-norm"},
            )
        )
        assert esc1.allowed is True
        assert esc1.approved_command == "cd /repo && sudo -n cp a.yaml /tmp/b.yaml"

        # 2) Denied command can also escalate by citing review_permission_id in details
        #    even if command was omitted; broker inherits the denied command for human display.
        denied2 = await broker.request(
            PermissionRequest(
                tool_name="bash",
                kind="bash_dangerous_command",
                summary="backup config 2",
                command="sudo -n cp a.yaml /tmp/c.yaml",
                exec_ctx={"source": "cli", "user_id": "alice", "session_id": "s-pid"},
            )
        )
        assert denied2.allowed is False

        # Swapping in an unrelated command with the same review_permission_id MUST be rejected!
        swapped = await broker.request(
            PermissionRequest(
                tool_name="request_permission",
                kind="bash_dangerous_command",
                summary="hijack",
                command="sudo -n rm -rf /var/important",
                review_permission_id=denied2.permission_id,
                escalate_to_user=True,
                exec_ctx={"source": "cli", "user_id": "alice", "session_id": "s-pid"},
            )
        )
        assert swapped.allowed is False
        assert swapped.error == "ESCALATE_WITHOUT_REVIEW"

        esc2 = await broker.request(
            PermissionRequest(
                tool_name="request_permission",
                kind="file_write",
                summary="escalate by id",
                details=f'{{"reason": "see {denied2.permission_id}"}}',
                escalate_to_user=True,
                exec_ctx={"source": "cli", "user_id": "alice", "session_id": "s-pid"},
            )
        )
        assert esc2.allowed is True
        assert esc2.approved_command == "sudo -n cp a.yaml /tmp/c.yaml"
        assert captured_payloads[-1]["command"] == "sudo -n cp a.yaml /tmp/c.yaml"
    finally:
        reset_review_chat(token)
