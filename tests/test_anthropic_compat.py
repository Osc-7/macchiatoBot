"""AnthropicCompatProvider：响应解析（扩展思考 / 多 text 块兼容）。"""

from __future__ import annotations

import pytest

from agent_core.llm.capabilities import Capabilities
from agent_core.llm.providers import AnthropicCompatProvider


def _provider(*, caps: Capabilities) -> AnthropicCompatProvider:
    return AnthropicCompatProvider(
        name="t",
        base_url="https://example.com/v1",
        api_key="sk-x",
        model="kimi-for-coding",
        capabilities=caps,
        temperature=0.7,
        max_tokens=4096,
        request_timeout_seconds=30.0,
        stream=False,
        vendor_params={},
    )


def test_convert_video_url_ms_to_anthropic_video_block():
    from agent_core.llm.providers.anthropic_compat import (
        _convert_openai_user_content_part_to_anthropic,
    )

    block = _convert_openai_user_content_part_to_anthropic(
        {
            "type": "video_url",
            "video_url": {"url": "ms://file_video_1"},
        }
    )
    assert block == {
        "type": "video",
        "source": {"type": "url", "url": "ms://file_video_1"},
    }


def test_parse_extended_thinking_blocks_split_reasoning_and_content():
    p = _provider(
        caps=Capabilities(reasoning_content=True),
    )
    raw = {
        "stop_reason": "end_turn",
        "content": [
            {
                "type": "thinking",
                "thinking": "internal chain",
                "signature": "sig",
            },
            {"type": "text", "text": "Hello user."},
        ],
        "usage": {"input_tokens": 1, "output_tokens": 2},
    }
    r = p._parse_response(raw)
    assert r.reasoning_content == "internal chain"
    assert r.content == "Hello user."


def test_parse_multiple_text_blocks_last_is_reply_when_reasoning_cap():
    """部分兼容端点把「分析」放在前几个 text 块、最后一块才是对用户回复。"""
    p = _provider(caps=Capabilities(reasoning_content=True))
    raw = {
        "stop_reason": "end_turn",
        "content": [
            {"type": "text", "text": "用户意思是先确认配置。"},
            {"type": "text", "text": "好的，已切换成功。"},
        ],
        "usage": {},
    }
    r = p._parse_response(raw)
    assert "用户意思是" in (r.reasoning_content or "")
    assert r.content == "好的，已切换成功。"


def test_parse_multiple_text_joined_when_no_reasoning_cap():
    p = _provider(caps=Capabilities(reasoning_content=False))
    raw = {
        "stop_reason": "end_turn",
        "content": [
            {"type": "text", "text": "Part one."},
            {"type": "text", "text": "Part two."},
        ],
        "usage": {},
    }
    r = p._parse_response(raw)
    assert r.reasoning_content is None
    assert r.content == "Part one.\nPart two."


def test_convert_prefers_anthropic_message_content_for_assistant():
    """有 anthropic_message_content 时应用 API 原样块（含 thinking），并按块内 tool_use id 收集 tool_result。"""
    p = _provider(caps=Capabilities())
    amc = [
        {"type": "thinking", "thinking": "x", "signature": "sig"},
        {"type": "text", "text": "查一下"},
        {
            "type": "tool_use",
            "id": "tu_a",
            "name": "call_tool",
            "input": {"name": "get_events"},
        },
        {
            "type": "tool_use",
            "id": "tu_b",
            "name": "call_tool",
            "input": {"name": "get_tasks"},
        },
    ]
    _, msgs = p._convert_messages(
        [
            {
                "role": "assistant",
                "content": "查一下",
                "tool_calls": [],
                "anthropic_message_content": amc,
            },
            {"role": "tool", "tool_call_id": "tu_a", "content": "{}"},
            {"role": "tool", "tool_call_id": "tu_b", "content": "{}"},
        ]
    )
    assert msgs[0]["role"] == "assistant"
    assert msgs[0]["content"] == amc
    assert len(msgs[1]["content"]) == 2
    assert msgs[1]["content"][0]["tool_use_id"] == "tu_a"


def test_gather_tool_results_across_interleaved_user_message():
    """两条 role=tool 之间夹了普通 user 时，仍应合并为一条 user + 两个 tool_result。"""
    p = _provider(caps=Capabilities())
    _, msgs = p._convert_messages(
        [
            {
                "role": "assistant",
                "content": "并行查",
                "tool_calls": [
                    {
                        "id": "tool_a",
                        "type": "function",
                        "function": {"name": "get_events", "arguments": "{}"},
                    },
                    {
                        "id": "tool_b",
                        "type": "function",
                        "function": {"name": "get_tasks", "arguments": "{}"},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "tool_a", "content": "{}"},
            {"role": "user", "content": "中间插一句"},
            {"role": "tool", "tool_call_id": "tool_b", "content": "{}"},
        ]
    )
    assert len(msgs) == 2
    assert msgs[0]["role"] == "assistant"
    assert msgs[1]["role"] == "user"
    assert len(msgs[1]["content"]) == 3
    assert msgs[1]["content"][0]["type"] == "tool_result"
    assert msgs[1]["content"][0]["tool_use_id"] == "tool_a"
    assert msgs[1]["content"][1]["type"] == "tool_result"
    assert msgs[1]["content"][1]["tool_use_id"] == "tool_b"
    assert msgs[1]["content"][2] == {"type": "text", "text": "中间插一句"}


def test_merge_two_consecutive_tool_results_into_one_user_message():
    """并行工具：两条 role=tool 应对应为一条 user，内含两个 tool_result 块。"""
    p = _provider(caps=Capabilities())
    _, msgs = p._convert_messages(
        [
            {
                "role": "assistant",
                "content": "调用中",
                "tool_calls": [
                    {
                        "id": "tool_a",
                        "type": "function",
                        "function": {
                            "name": "get_events",
                            "arguments": "{}",
                        },
                    },
                    {
                        "id": "tool_b",
                        "type": "function",
                        "function": {
                            "name": "get_tasks",
                            "arguments": "{}",
                        },
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "tool_a", "content": "{}"},
            {"role": "tool", "tool_call_id": "tool_b", "content": "{}"},
        ]
    )
    user_msgs = [m for m in msgs if m.get("role") == "user"]
    assert len(user_msgs) == 1
    blocks = user_msgs[0]["content"]
    assert len(blocks) == 2
    assert blocks[0]["type"] == "tool_result"
    assert blocks[1]["type"] == "tool_result"
    assert blocks[0]["tool_use_id"] == "tool_a"
    assert blocks[1]["tool_use_id"] == "tool_b"


def test_convert_messages_openai_nested_tool_calls():
    """Agent 存的 tool_calls 为 OpenAI 嵌套格式，必须能转成合法 Anthropic tool_use。"""
    p = _provider(caps=Capabilities())
    system, msgs = p._convert_messages(
        [
            {
                "role": "assistant",
                "content": "先搜工具",
                "tool_calls": [
                    {
                        "id": "tool_abc",
                        "type": "function",
                        "function": {
                            "name": "search_tools",
                            "arguments": '{"query": "x", "tags": ["a"]}',
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "tool_abc", "content": "{}"},
        ]
    )
    assert system is None
    assert len(msgs) == 2
    parts = msgs[0]["content"]
    assert isinstance(parts, list)
    tu = [x for x in parts if x.get("type") == "tool_use"][0]
    assert tu["name"] == "search_tools"
    assert tu["input"] == {"query": "x", "tags": ["a"]}


def test_injects_thinking_block_for_tool_calls_when_thinking_enabled():
    p = AnthropicCompatProvider(
        name="anthropic-compat",
        base_url="https://example.com/v1",
        api_key="sk-x",
        model="kimi-for-coding",
        capabilities=Capabilities(),
        temperature=0.7,
        max_tokens=4096,
        request_timeout_seconds=30.0,
        stream=False,
        vendor_params={"thinking": {"type": "enabled", "budget_tokens": 16000}},
    )
    _, msgs = p._convert_messages(
        [
            {
                "role": "assistant",
                "content": "先搜工具",
                "tool_calls": [
                    {
                        "id": "tool_abc",
                        "type": "function",
                        "function": {"name": "search_tools", "arguments": "{}"},
                    }
                ],
            }
        ]
    )
    parts = msgs[0]["content"]
    assert isinstance(parts, list)
    assert parts[0]["type"] == "thinking"
    assert isinstance(parts[0]["thinking"], str) and parts[0]["thinking"].strip()
    assert any(isinstance(x, dict) and x.get("type") == "tool_use" for x in parts)


def test_injects_thinking_block_for_final_assistant_when_thinking_enabled():
    p = AnthropicCompatProvider(
        name="anthropic-compat",
        base_url="https://example.com/v1",
        api_key="sk-x",
        model="k3",
        capabilities=Capabilities(reasoning_content=True),
        temperature=0.7,
        max_tokens=4096,
        request_timeout_seconds=30.0,
        stream=False,
        vendor_params={"thinking": {"type": "enabled", "effort": "max"}},
    )
    _, msgs = p._convert_messages(
        [
            {
                "role": "assistant",
                "content": "最终答复",
                "reasoning_content": "先想清楚再答",
            }
        ]
    )
    parts = msgs[0]["content"]
    assert isinstance(parts, list)
    assert parts[0] == {"type": "thinking", "thinking": "先想清楚再答"}
    assert parts[1] == {"type": "text", "text": "最终答复"}


def test_convert_user_pdf_file_block_to_anthropic_document():
    p = _provider(caps=Capabilities(file_input_mime_types=("application/pdf",)))
    _, msgs = p._convert_messages(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "请总结这个 PDF"},
                    {
                        "type": "file",
                        "file": {
                            "filename": "spec.pdf",
                            "file_data": "JVBERi0xLjc=",
                        },
                        "mime_type": "application/pdf",
                    },
                ],
            }
        ]
    )
    blocks = msgs[0]["content"]
    assert blocks[0] == {"type": "text", "text": "请总结这个 PDF"}
    assert blocks[1]["type"] == "document"
    assert blocks[1]["source"]["type"] == "base64"
    assert blocks[1]["source"]["media_type"] == "application/pdf"
    assert blocks[1]["source"]["data"] == "JVBERi0xLjc="


@pytest.mark.asyncio
async def test_close():
    p = _provider(caps=Capabilities())
    await p.close()


@pytest.mark.asyncio
async def test_chat_with_tools_stream_emits_delta_and_tool_calls():
    p = AnthropicCompatProvider(
        name="t",
        base_url="https://example.com/v1",
        api_key="sk-x",
        model="kimi-for-coding",
        capabilities=Capabilities(reasoning_content=True, function_calling=True),
        temperature=0.7,
        max_tokens=4096,
        request_timeout_seconds=30.0,
        stream=True,
        vendor_params={},
    )

    blocks = [
        'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":12}}}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":"先分析"}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"你"}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"好"}}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"tool_1","name":"search_tools","input":{}}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\\"query\\": \\"calendar\\"}"}}\n\n',
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":2}\n\n',
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":7}}\n\n',
        'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]

    class _FakeStreamResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            for b in blocks:
                yield b.encode("utf-8")

    class _FakeStreamContext:
        async def __aenter__(self):
            return _FakeStreamResponse()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    def _fake_stream(*args, **kwargs):
        return _FakeStreamContext()

    p._http_client.stream = _fake_stream  # type: ignore[method-assign]

    deltas: list[str] = []
    reasoning: list[str] = []
    out = await p.chat_with_tools(
        messages=[{"role": "user", "content": "你好"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "search_tools",
                    "description": "search",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                },
            }
        ],
        on_content_delta=lambda s: deltas.append(s),
        on_reasoning_delta=lambda s: reasoning.append(s),
    )

    assert "".join(deltas) == "你好"
    assert "".join(reasoning) == "先分析"
    assert out.content == "你好"
    assert out.reasoning_content == "先分析"
    assert out.finish_reason == "tool_use"
    assert out.usage is not None
    assert out.usage.prompt_tokens == 12
    assert out.usage.completion_tokens == 7
    assert len(out.tool_calls) == 1
    assert out.tool_calls[0].id == "tool_1"
    assert out.tool_calls[0].name == "search_tools"
    assert out.tool_calls[0].arguments == {"query": "calendar"}
    await p.close()


def test_content_delta_has_visible_text_skips_sglang_blank_separator():
    from agent_core.llm.providers.anthropic_compat import (
        _content_delta_has_visible_text,
    )

    assert _content_delta_has_visible_text([], "\n\n") is False
    assert _content_delta_has_visible_text(["\n\n"], "  ") is False
    assert _content_delta_has_visible_text(["\n\n"], "收到") is True
    assert _content_delta_has_visible_text(["收到"], "\n\n") is True


@pytest.mark.asyncio
async def test_chat_with_tools_stream_ignores_blank_text_before_tool_use():
    """SGLang: thinking → text_delta('\\n\\n') → tool_use 不应触发 assistant_delta。"""
    p = AnthropicCompatProvider(
        name="t",
        base_url="https://example.com/v1",
        api_key="sk-x",
        model="qwen",
        capabilities=Capabilities(reasoning_content=True, function_calling=True),
        temperature=0.7,
        max_tokens=4096,
        request_timeout_seconds=30.0,
        stream=True,
        vendor_params={},
    )
    blocks = [
        'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":3}}}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking"}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"call date"}}\n\n',
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"\\n\\n"}}\n\n',
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":1}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"call_1","name":"bash","input":{}}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\\"command\\": \\"date\\"}"}}\n\n',
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":2}\n\n',
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":4}}\n\n',
        'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]

    class _FakeStreamResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            for b in blocks:
                yield b.encode("utf-8")

    class _FakeStreamContext:
        async def __aenter__(self):
            return _FakeStreamResponse()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    p._http_client.stream = lambda *a, **k: _FakeStreamContext()  # type: ignore[method-assign]

    deltas: list[str] = []
    reasoning: list[str] = []
    out = await p.chat_with_tools(
        messages=[{"role": "user", "content": "date"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "run",
                    "parameters": {
                        "type": "object",
                        "properties": {"command": {"type": "string"}},
                    },
                },
            }
        ],
        on_content_delta=lambda s: deltas.append(s),
        on_reasoning_delta=lambda s: reasoning.append(s),
    )
    assert deltas == []
    assert "".join(reasoning) == "call date"
    assert out.content is None
    assert out.tool_calls and out.tool_calls[0].name == "bash"
    await p.close()


@pytest.mark.asyncio
async def test_stream_retries_read_error_before_any_chunk(
    monkeypatch: pytest.MonkeyPatch,
):
    import asyncio

    import httpx

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    p = AnthropicCompatProvider(
        name="t",
        base_url="https://api.kimi.com/coding/v1",
        api_key="sk-x",
        model="k3.1-pro",
        capabilities=Capabilities(function_calling=True),
        temperature=1.0,
        max_tokens=128,
        request_timeout_seconds=30.0,
        stream=True,
        vendor_params={
            "proxy": "http://127.0.0.1:7890",
            "thinking": {"type": "enabled"},
        },
    )
    assert p._proxy_url == "http://127.0.0.1:7890"
    assert "proxy" not in p._vendor_params
    assert p._vendor_params["thinking"]["type"] == "enabled"

    calls = {"n": 0}
    sse = (
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"pong"}}\n\n'
    )

    class _Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield sse.encode()

    class _Ctx:
        async def __aenter__(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ReadError("")
            return _Resp()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    p._http_client.stream = lambda *a, **k: _Ctx()  # type: ignore[method-assign]
    out = await p.chat_with_tools(messages=[{"role": "user", "content": "hi"}])
    assert calls["n"] == 2
    assert out.content == "pong"
    await p.close()
