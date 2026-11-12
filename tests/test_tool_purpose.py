"""工具调用 purpose 字段。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_core.kernel_interface import ReturnAction, ToolCallAction
from agent_core.tools.base import BaseTool, ToolDefinition, ToolParameter, ToolResult
from agent_core.tools.registry import ToolRegistry
from agent_core.tools.versioned_registry import VersionedToolRegistry
from system.kernel.kernel import AgentKernel


class EchoTool(BaseTool):
    def __init__(self) -> None:
        self.kwargs = None

    @property
    def name(self) -> str:
        return "echo_tool"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description="回显参数",
            parameters=[
                ToolParameter(
                    name="text",
                    type="string",
                    description="文本",
                    required=True,
                )
            ],
        )

    async def execute(self, **kwargs) -> ToolResult:
        self.kwargs = kwargs
        return ToolResult(success=True, message="ok", data={"text": kwargs.get("text")})


def test_openai_schema_requires_purpose() -> None:
    tool = EchoTool().to_openai_tool()
    params = tool["function"]["parameters"]
    assert "purpose" in params["properties"]
    assert "purpose" in params["required"]
    assert "text" in params["required"]


def test_search_metadata_includes_purpose() -> None:
    registry = VersionedToolRegistry()
    registry.register(EchoTool())
    found = registry.search("回显", limit=1)
    names = [item["name"] for item in found[0]["parameters"]]
    assert "purpose" in names


@pytest.mark.asyncio
async def test_registry_rejects_missing_or_generic_purpose() -> None:
    registry = VersionedToolRegistry()
    tool = EchoTool()
    registry.register(tool)

    missing = await registry.execute("echo_tool", text="hi", __require_purpose__=True)
    assert missing.error == "MISSING_PURPOSE"
    assert tool.kwargs is None

    generic = await registry.execute(
        "echo_tool",
        text="hi",
        purpose="调用工具",
        __require_purpose__=True,
    )
    assert generic.error == "MISSING_PURPOSE"
    assert tool.kwargs is None


@pytest.mark.asyncio
async def test_registry_strips_purpose_before_execute() -> None:
    registry = ToolRegistry()
    tool = EchoTool()
    registry.register(tool)
    result = await registry.execute(
        "echo_tool",
        text="hi",
        purpose="回显测试文本以确认参数被拆出",
        __require_purpose__=True,
    )
    assert result.success is True
    assert result.metadata["purpose"] == "回显测试文本以确认参数被拆出"
    assert "purpose" not in tool.kwargs
    assert tool.kwargs["text"] == "hi"


@pytest.mark.asyncio
async def test_internal_execute_does_not_require_purpose() -> None:
    registry = VersionedToolRegistry()
    tool = EchoTool()
    registry.register(tool)
    result = await registry.execute("echo_tool", text="hi")
    assert result.success is True
    assert tool.kwargs == {"text": "hi"}


@pytest.mark.asyncio
async def test_kernel_rejects_tool_call_without_purpose() -> None:
    tool = EchoTool()
    registry = VersionedToolRegistry()
    registry.register(tool)

    async def fake_run_loop(turn_id: int = 0, hooks=None):
        event = yield ToolCallAction(
            tool_call_id="t1",
            tool_name="echo_tool",
            arguments="{}",
        )
        assert event.result.error == "MISSING_PURPOSE"
        yield ReturnAction(message="stopped")

    agent = SimpleNamespace(
        run_loop=fake_run_loop,
        _tool_registry=registry,
        _session_id="cli:test",
        _core_profile=None,
        _config=None,
    )
    result = await AgentKernel(tool_registry=registry).run(agent, turn_id=1)
    assert result.output_text == "stopped"
    assert tool.kwargs is None


@pytest.mark.asyncio
async def test_kernel_passes_purpose_into_review_context_not_tool() -> None:
    tool = EchoTool()
    registry = VersionedToolRegistry()
    registry.register(tool)
    seen = {}

    async def fake_run_loop(turn_id: int = 0, hooks=None):
        event = yield ToolCallAction(
            tool_call_id="t1",
            tool_name="echo_tool",
            arguments=json.dumps(
                {"text": "hi", "purpose": "回显 hi 以确认内核拆出目的"},
                ensure_ascii=False,
            ),
        )
        seen["ctx"] = tool.kwargs["__execution_context__"]
        assert event.result.success is True
        yield ReturnAction(message="done")

    agent = SimpleNamespace(
        run_loop=fake_run_loop,
        _tool_registry=registry,
        _session_id="cli:test",
        _core_profile=None,
        _config=None,
        _context=SimpleNamespace(
            messages=[
                {"role": "user", "content": "请回显 hi"},
                {
                    "role": "assistant",
                    "reasoning_content": "这是不该进入审查包的推理",
                    "content": "好",
                },
            ]
        ),
    )
    result = await AgentKernel(tool_registry=registry).run(agent, turn_id=3)
    assert result.output_text == "done"
    assert "purpose" not in tool.kwargs
    assert seen["ctx"]["tool_purpose"] == "回显 hi 以确认内核拆出目的"
    assert seen["ctx"]["require_tool_purpose"] is True
    assert seen["ctx"]["turn_id"] == 3
    assert seen["ctx"]["review_snapshot"]["user_message"] == "用户: 请回显 hi\n助手: 好"
    assert "不该进入审查包的推理" not in json.dumps(
        seen["ctx"]["review_snapshot"], ensure_ascii=False
    )
