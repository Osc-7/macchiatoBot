"""Multi-Agent / Subagent runtime unit tests (Thread-native architecture).

Covers:
- AgentMessage & OutputBus / KernelScheduler.inject_turn
- P2P messaging tools (SendMessageToAgentTool, ReplyToMessageTool)
- Mode-based tool registration (full vs sub anti-recursion, no retired reap_subagent)
- ThreadStore-backed ListAgentsTool & GetSubagentStatusTool parent ownership guard
- NativeRunner tool whitelist merging and parent permission / deny_tools inheritance

Full end-to-end Native / Zed ACP / Linux Foundation A2A tests live in
``tests/test_subagent_acp_a2a.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_core.config import Config, LLMConfig, ProviderEntry
from agent_core.kernel_interface import CoreProfile
from agent_core.thread.store import ThreadStore
from system.automation.thread_session import make_thread_session_id, set_thread_runtime
from system.kernel.core_pool import CoreEntry, CorePool
from system.multi_agent.models import SubagentSpec
from system.multi_agent.runners.base import RunnerContext
from system.multi_agent.runners.native_runner import (
    _build_subagent_profile,
    _merge_allowed_tools,
)


def _make_pool():
    pool = CorePool(config=Config(llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default")))
    scheduler = MagicMock()
    scheduler.inject_turn = MagicMock()
    scheduler.cancel_session_tasks = MagicMock(return_value=True)
    scheduler.session_inflight_request_count = MagicMock(return_value=0)
    scheduler.submit = AsyncMock()
    scheduler.wait_result = AsyncMock()
    pool.set_scheduler(scheduler)
    return pool, scheduler


def _registry_config(tmp_path: Path):
    from agent_core.config import (
        CommandToolsConfig,
        FileToolsConfig,
        MCPConfig,
        MemoryConfig,
        ShuiyuanConfig,
        SkillsConfig,
        TimeConfig,
    )

    return Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="test", model="test-model")}, active="default"),
        time=TimeConfig(timezone="Asia/Shanghai"),
        memory=MemoryConfig(
            enabled=False,
            memory_base_dir=str(tmp_path / "mem"),
        ),
        file_tools=FileToolsConfig(enabled=False),
        command_tools=CommandToolsConfig(enabled=False),
        skills=SkillsConfig(enabled=[]),
        shuiyuan=ShuiyuanConfig(enabled=False),
        mcp=MCPConfig(enabled=False),
    )


class TestAgentMessage:
    def test_basic_fields(self):
        from agent_core.kernel_interface.action import AgentMessage

        msg = AgentMessage(
            message_id="id-001",
            sender_session="thread:p_admin:t_parent",
            receiver_session="thread:p_admin:t_child",
            message_type="task",
            subagent_id="t_child",
        )
        assert msg.message_id == "id-001"
        assert msg.sender_session == "thread:p_admin:t_parent"
        assert msg.receiver_session == "thread:p_admin:t_child"
        assert msg.message_type == "task"
        assert msg.subagent_id == "t_child"


class TestInjectTurn:
    def test_has_waiter_returns_false_for_unregistered_request(self):
        from system.kernel.scheduler import OutputBus

        bus = OutputBus()
        assert bus.has_waiter("some-random-id") is False

    @pytest.mark.asyncio
    async def test_has_waiter_returns_true_after_register(self):
        from system.kernel.scheduler import OutputBus

        bus = OutputBus()
        bus.register_waiter("req-001")
        assert bus.has_waiter("req-001") is True
        assert bus.has_waiter("req-002") is False

    @pytest.mark.asyncio
    async def test_inject_turn_puts_request_in_queue_without_waiter(self):
        from agent_core.kernel_interface import KernelRequest
        from system.kernel.scheduler import KernelScheduler

        scheduler = KernelScheduler(kernel=MagicMock(), core_pool=MagicMock())
        request = KernelRequest.create(
            text="hello from subagent",
            session_id="thread:p_admin:t_parent",
            frontend_id="subagent",
            priority=-1,
        )
        scheduler.inject_turn(request)
        assert scheduler.queue_size == 1
        assert not scheduler._out_bus.has_waiter(request.request_id)


class TestSendMessageToAgentTool:
    @pytest.mark.asyncio
    async def test_send_message_success(self):
        from system.tools.subagent_tools import SendMessageToAgentTool

        mock_scheduler = MagicMock()
        mock_scheduler.inject_turn = MagicMock()
        mock_scheduler.register_p2p_reply_waiter = MagicMock()
        tool = SendMessageToAgentTool(scheduler=mock_scheduler)
        result = await tool.execute(
            session_id="shuiyuan:alice",
            content="Hello from test",
            require_reply=False,
            __execution_context__={"session_id": "cli:root"},
        )
        assert result.success is True
        assert result.data["target_session"] == "shuiyuan:alice"
        mock_scheduler.inject_turn.assert_called_once()
        mock_scheduler.register_p2p_reply_waiter.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_message_require_reply_blocks_until_complete(self):
        from system.kernel.scheduler import KernelScheduler
        from system.tools.subagent_tools import SendMessageToAgentTool

        core_pool = MagicMock()
        core_pool.set_scheduler = MagicMock()
        sched = KernelScheduler(kernel=MagicMock(), core_pool=core_pool)
        mids: list[str] = []

        def fake_inject(req: object) -> None:
            from agent_core.kernel_interface.action import AgentMessage

            meta = getattr(req, "metadata", None) or {}
            am = meta.get("_agent_message")
            if isinstance(am, AgentMessage):
                mids.append(am.message_id)

        sched.inject_turn = fake_inject  # type: ignore[method-assign]
        tool = SendMessageToAgentTool(scheduler=sched)

        task = asyncio.create_task(
            tool.execute(
                session_id="cli:b",
                content="question",
                require_reply=True,
                __execution_context__={"session_id": "cli:a"},
            )
        )
        await asyncio.sleep(0)
        assert len(mids) == 1
        assert sched.complete_p2p_reply(mids[0], "answer body") is True
        result = await task
        assert result.success is True
        assert result.data["reply_content"] == "answer body"


class TestReplyToMessageTool:
    @pytest.mark.asyncio
    async def test_reply_success(self):
        from agent_core.kernel_interface.action import AgentMessage
        from system.tools.subagent_tools import ReplyToMessageTool

        captured = []
        mock_scheduler = MagicMock()
        mock_scheduler.inject_turn = lambda req: captured.append(req)
        mock_scheduler.complete_p2p_reply = MagicMock(return_value=True)
        mock_scheduler.has_p2p_reply_waiter = MagicMock(return_value=False)
        tool = ReplyToMessageTool(scheduler=mock_scheduler)
        result = await tool.execute(
            correlation_id="msg-001",
            sender_session_id="cli:root",
            content="回复内容",
            __execution_context__={"session_id": "shuiyuan:alice"},
        )
        assert result.success is True
        req = captured[0]
        agent_msg: AgentMessage = req.metadata["_agent_message"]
        assert agent_msg.message_type == "reply"
        assert agent_msg.correlation_id == "msg-001"
        mock_scheduler.complete_p2p_reply.assert_called_once_with("msg-001", "回复内容")

    @pytest.mark.asyncio
    async def test_reply_skips_inject_when_blocking_waiter(self):
        from system.tools.subagent_tools import ReplyToMessageTool

        mock_scheduler = MagicMock()
        mock_scheduler.inject_turn = MagicMock()
        mock_scheduler.has_p2p_reply_waiter = MagicMock(return_value=True)
        mock_scheduler.complete_p2p_reply = MagicMock(return_value=True)
        tool = ReplyToMessageTool(scheduler=mock_scheduler)
        result = await tool.execute(
            correlation_id="msg-wait",
            sender_session_id="thread:p_a:t_parent",
            content="仅唤醒",
            __execution_context__={"session_id": "thread:p_a:t_child"},
        )
        assert result.success is True
        mock_scheduler.inject_turn.assert_not_called()
        mock_scheduler.complete_p2p_reply.assert_called_once_with("msg-wait", "仅唤醒")


class TestToolRegistration:
    def test_no_core_pool_no_subagent_tools(self, tmp_path):
        from system.tools import build_tool_registry

        reg = build_tool_registry(
            profile=CoreProfile(mode="full"), config=_registry_config(tmp_path)
        )
        for tool_name in [
            "create_subagent",
            "create_parallel_subagents",
            "send_message_to_agent",
            "reply_to_message",
            "get_subagent_status",
            "wait_subagent",
            "cancel_subagent",
            "list_agents",
            "reap_subagent",
        ]:
            assert not reg.has(tool_name)

    def test_full_mode_with_core_pool(self, tmp_path):
        from system.tools import build_tool_registry

        pool, _ = _make_pool()
        reg = build_tool_registry(
            profile=CoreProfile(mode="full"),
            core_pool=pool,
            config=_registry_config(tmp_path),
        )
        assert reg.has("create_subagent")
        assert reg.has("create_parallel_subagents")
        assert reg.has("send_message_to_agent")
        assert reg.has("reply_to_message")
        assert reg.has("get_subagent_status")
        assert reg.has("wait_subagent")
        assert reg.has("cancel_subagent")
        assert reg.has("list_agents")
        assert reg.has("wait_for_agent_message")
        # Legacy zombie reaper is permanently retired
        assert not reg.has("reap_subagent")

    def test_sub_mode_only_has_communication_tools(self, tmp_path):
        from system.tools import build_tool_registry

        pool, _ = _make_pool()
        reg = build_tool_registry(
            profile=CoreProfile(mode="sub"),
            core_pool=pool,
            config=_registry_config(tmp_path),
        )
        assert reg.has("send_message_to_agent")
        assert reg.has("reply_to_message")
        assert reg.has("list_agents")
        assert reg.has("wait_for_agent_message")
        assert not reg.has("create_subagent")
        assert not reg.has("create_parallel_subagents")
        assert not reg.has("get_subagent_status")
        assert not reg.has("wait_subagent")
        assert not reg.has("cancel_subagent")
        assert not reg.has("reap_subagent")


class TestThreadChildVisibilityAndParentGuard:
    @pytest.mark.asyncio
    async def test_my_children_filter_and_foreign_parent_denied(self, tmp_path):
        from system.tools.subagent_tools import GetSubagentStatusTool, ListAgentsTool

        owner = "p_guard"
        store = ThreadStore(str(tmp_path / "threads.db"), owner)
        try:
            set_thread_runtime(store_for=lambda ref: store if ref == owner else None)
            p1 = store.create_thread(title="parent-1", kind="chat")
            p2 = store.create_thread(title="parent-2", kind="chat")
            c1 = store.create_thread(
                parent_thread_id=p1.thread_id,
                kind="subagent",
                title="child-1",
                meta={"runner": "native", "run_status": "completed", "result_text": "ok1"},
            )
            c2 = store.create_thread(
                parent_thread_id=p2.thread_id,
                kind="subagent",
                title="child-2",
                meta={"runner": "native", "run_status": "running"},
            )
            pool, _ = _make_pool()
            p1_sid = make_thread_session_id(owner, p1.thread_id)
            p2_sid = make_thread_session_id(owner, p2.thread_id)

            list_tool = ListAgentsTool(core_pool=pool)
            res = await list_tool.execute(
                scope="my_children", __execution_context__={"session_id": p1_sid}
            )
            assert res.success is True
            assert res.data["count"] == 1
            assert res.data["agents"][0]["thread_id"] == c1.thread_id

            # Parent 2 cannot inspect Parent 1's child thread
            status_tool = GetSubagentStatusTool(core_pool=pool)
            denied = await status_tool.execute(
                thread_id=c1.thread_id, __execution_context__={"session_id": p2_sid}
            )
            assert denied.success is False
            assert denied.error == "FORBIDDEN_NOT_YOUR_SUB"

            # Cross-principal caller cannot inspect at all
            denied_cross = await status_tool.execute(
                thread_id=c2.thread_id,
                __execution_context__={"session_id": "thread:p_intruder:t_other"},
            )
            assert denied_cross.success is False
        finally:
            set_thread_runtime(store_for=None)
            store.close()


class TestMergeAllowedTools:
    def test_merge_adds_communication_tools(self):
        merged = _merge_allowed_tools(["read_file", "search_tools"])
        assert merged is not None
        assert "send_message_to_agent" in merged
        assert "reply_to_message" in merged
        assert "list_agents" in merged
        assert "wait_for_agent_message" in merged

    def test_merge_preserves_none_as_unrestricted(self):
        assert _merge_allowed_tools(None) is None


class TestSubagentInheritParentPermissions:
    def test_inherit_parent_permission_fields_and_deny_tools(self, tmp_path):
        owner = "p_perm"
        store = ThreadStore(str(tmp_path / "threads.db"), owner)
        try:
            parent = store.create_thread(title="main", kind="chat")
            child = store.create_thread(
                parent_thread_id=parent.thread_id, kind="subagent", title="sub"
            )
            parent_sid = make_thread_session_id(owner, parent.thread_id)
            child_sid = make_thread_session_id(owner, child.thread_id)

            pool, scheduler = _make_pool()
            parent_prof = CoreProfile.default_full(
                frontend_id="principal",
                dialog_window_id=owner,
            )
            parent_prof.approval_bypass_enabled = True
            parent_prof.bash_workspace_admin = True
            parent_prof.allow_dangerous_commands = True
            parent_prof.allow_workspace_switch = True
            parent_prof.deny_tools = ["write_file"]
            pool._pool[parent_sid] = CoreEntry(agent=None, profile=parent_prof)

            ctx = RunnerContext(
                owner_ref=owner,
                parent_thread_id=parent.thread_id,
                parent_session_id=parent_sid,
                child_thread_id=child.thread_id,
                child_session_id=child_sid,
                spec=SubagentSpec(
                    task="check perms",
                    allowed_tools=["read_file", "write_file"],
                ),
                thread_store=store,
                core_pool=pool,
                scheduler=scheduler,
                config=pool._config,
            )
            sub_prof = _build_subagent_profile(ctx)
            assert sub_prof.mode == "sub"
            assert sub_prof.approval_bypass_enabled is True
            assert sub_prof.bash_workspace_admin is True
            assert sub_prof.allow_dangerous_commands is True
            assert sub_prof.allow_workspace_switch is True
            assert sub_prof.effective_permission_mode() == "full"
            assert "write_file" in sub_prof.deny_tools
            assert sub_prof.is_tool_allowed("write_file") is False
            assert sub_prof.is_tool_allowed("read_file") is True
        finally:
            store.close()
