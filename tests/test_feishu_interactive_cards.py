"""飞书工具 trace 与最终回复 Markdown 卡片结构。"""

from __future__ import annotations

import json

from frontend.feishu.interactive_cards import (
    AGENT_REPLY_STREAM_ELEMENT_ID,
    assistant_reply_card_summary,
    build_agent_reply_card_streaming_shell,
    build_agent_reply_markdown_card,
    build_tool_call_pending_card,
    build_tool_trace_card,
    format_arguments_for_tool_card,
)


def test_build_agent_reply_card_streaming_shell() -> None:
    card = build_agent_reply_card_streaming_shell()
    assert card["schema"] == "2.0"
    assert card["config"].get("streaming_mode") is True
    assert "streaming_config" in card["config"]
    blob = json.dumps(card, ensure_ascii=False)
    assert "Streaming" in blob
    els = card["body"]["elements"]
    assert els[0]["tag"] == "markdown"
    assert els[0]["element_id"] == AGENT_REPLY_STREAM_ELEMENT_ID


def test_format_arguments_bash_plain() -> None:
    s = format_arguments_for_tool_card(
        "bash",
        {"command": "echo hi\nls", "timeout": 180},
    )
    assert "echo hi" in s
    assert "timeout: 180s" in s
    assert s.strip().startswith("{") is False


def test_build_tool_call_pending_card() -> None:
    card = build_tool_call_pending_card(
        tool_name="bash",
        arguments={"command": "ls"},
        tool_call_id="call_abc",
    )
    blob = json.dumps(card, ensure_ascii=False)
    assert "running" in blob
    assert "Input" in blob
    assert "ls" in blob


def test_build_tool_trace_card_roundtrip() -> None:
    card_no_in = build_tool_trace_card(
        tool_name="bash",
        success=True,
        message="ok",
        duration_ms=12,
        error=None,
    )
    s0 = json.dumps(card_no_in, ensure_ascii=False)
    assert "bash" in s0
    assert "Input" not in s0
    assert "Output" in s0

    card = build_tool_trace_card(
        tool_name="bash",
        success=True,
        message="ok",
        duration_ms=12,
        error=None,
        arguments={"command": "ls -la"},
        tool_call_id="call_xyz",
    )
    s = json.dumps(card, ensure_ascii=False)
    assert "Input" in s
    assert "ls -la" in s
    assert "Output" in s
    assert card["schema"] == "2.0"
    assert card["config"].get("width_mode") == "fill"
    assert "summary" in card["config"]


def test_tool_card_shows_purpose_and_review() -> None:
    plain = build_tool_call_pending_card(
        tool_name="bash",
        arguments={"command": "ls", "purpose": "查看目录"},
        tool_call_id="t0",
        review_required=False,
    )
    plain_blob = json.dumps(plain, ensure_ascii=False)
    assert "Review" not in plain_blob
    assert "Reason" not in plain_blob
    assert "Purpose" in plain_blob
    assert "Pending" not in plain_blob

    pending = build_tool_call_pending_card(
        tool_name="bash",
        arguments={
            "command": "rm -rf /tmp/victim",
            "purpose": "按用户要求删除临时目录",
        },
        tool_call_id="t1",
        review_required=True,
        review_trigger="rm -rf 递归删除",
    )
    pending_blob = json.dumps(pending, ensure_ascii=False)
    assert "Purpose" in pending_blob
    assert "按用户要求删除临时目录" in pending_blob
    assert "Review" in pending_blob
    assert "Pending" in pending_blob
    assert "rm -rf 递归删除" in pending_blob

    card = build_tool_trace_card(
        tool_name="bash",
        success=True,
        message="已删除",
        duration_ms=12,
        error=None,
        arguments={
            "command": "rm -rf /tmp/victim",
            "purpose": "按用户要求删除临时目录",
        },
        review_decision="allow",
        review_required=True,
        review_trigger="rm -rf 递归删除",
        review_rationale="用户明确要求删除该临时目录",
    )
    blob = json.dumps(card, ensure_ascii=False)
    assert "Accept | 用户明确要求删除该临时目录" in blob
    assert "Reason" in blob
    assert "rm -rf 递归删除" in blob
    assert "Purpose" in blob
    assert "**Input**" in blob
    assert "**Output**" in blob
    assert "```text" in blob
    assert "按用户要求删除临时目录" in blob
    panels = [
        el
        for el in card["body"]["elements"]
        if el.get("tag") == "collapsible_panel"
    ]
    assert [el["header"]["title"]["content"] for el in panels] == [
        "**Input**",
        "**Output**",
    ]
    assert all(el["expanded"] is False for el in panels)

    long_card = build_tool_trace_card(
        tool_name="bash",
        success=True,
        message="x" * 3000,
        duration_ms=12,
        error=None,
        arguments={
            "command": "ls",
            "purpose": "查看目录",
        },
        review_decision="allow",
        review_rationale="只是列目录",
    )
    panels = [
        el
        for el in long_card["body"]["elements"]
        if el.get("tag") == "collapsible_panel"
    ]
    assert [el["header"]["title"]["content"] for el in panels] == [
        "**Input**",
        "**Output**",
    ]
    assert all(el["expanded"] is False for el in panels)
    assert "```text" in panels[-1]["elements"][0]["content"]


def test_build_tool_trace_card_includes_data_preview() -> None:
    card = build_tool_trace_card(
        tool_name="bash",
        success=False,
        message="命令执行结束，返回码为 127",
        duration_ms=6,
        error="NON_ZERO_EXIT",
        data_preview="--- stderr ---\npip: not found",
    )
    blob = json.dumps(card, ensure_ascii=False)
    assert "Streams" in blob
    assert "pip: not found" in blob


def test_build_agent_reply_markdown_card() -> None:
    card = build_agent_reply_markdown_card(
        "## 标题\n- **粗体** [链接](https://example.com)"
    )
    assert card["schema"] == "2.0"
    body = card["body"]["elements"][0]
    assert body["tag"] == "markdown"
    assert "标题" in body["content"]
    assert card["header"]["title"]["content"] == "回复"
    assert card["header"]["subtitle"]["content"] == "macchiato"
    summary = card["config"]["summary"]["content"]
    assert summary.startswith("Complete ·")
    tags = card["header"].get("text_tag_list") or []
    assert tags and tags[0]["text"]["content"] == "Complete"

    seg = build_agent_reply_markdown_card("中间", reply_phase="segment")
    assert seg["config"]["summary"]["content"].startswith("Segment ·")
    assert (seg["header"]["text_tag_list"][0]["text"]["content"]) == "Segment"

    stream = build_agent_reply_markdown_card("流式", reply_phase="streaming")
    assert stream["config"]["summary"]["content"].startswith("Streaming ·")
    assert stream["header"]["text_tag_list"][0]["text"]["content"] == "Streaming"

    custom = build_agent_reply_markdown_card("x", header_title="说明")
    assert custom["header"]["title"]["content"] == "说明"
    assert custom["header"]["template"] == "grey"


def test_assistant_reply_card_summary() -> None:
    assert assistant_reply_card_summary("final", "hello") == "Complete · hello"
    assert assistant_reply_card_summary("segment", "x") == "Segment · x"
    assert assistant_reply_card_summary("streaming", "") == "Streaming"


def test_resolve_feishu_chat_id_for_session() -> None:
    from frontend.feishu.feishu_turn_hooks import resolve_feishu_chat_id_for_session

    assert resolve_feishu_chat_id_for_session("feishu:chat:oc_abc") == "oc_abc"
    assert resolve_feishu_chat_id_for_session("feishu:user:ou_x") is None

    class _E:
        feishu_chat_id = "oc_from_entry"

    class _Pool:
        def get_entry(self, sid: str):
            return _E() if sid == "feishu:user:ou_x" else None

        def get_live_entry(self, sid: str):
            return self.get_entry(sid)

    assert (
        resolve_feishu_chat_id_for_session("feishu:user:ou_x", core_pool=_Pool())
        == "oc_from_entry"
    )
    assert (
        resolve_feishu_chat_id_for_session(
            "feishu:user:ou_x",
            core_pool=_Pool(),
            chat_id_hint="oc_hint",
        )
        == "oc_hint"
    )
