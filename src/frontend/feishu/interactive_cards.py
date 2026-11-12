"""飞书交互卡片：工具 trace、最终回复（Markdown 渲染）。

视觉与结构参考飞书卡片 JSON 2.0：
https://open.feishu.cn/document/feishu-cards/feishu-card-overview
https://open.feishu.cn/document/uAjLw4CM/ukzMukzMukzM/feishu-cards/card-json-v2-structure
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Literal, Optional

# 助手回复卡片标题区标记：流式中 / 进工具前的片段 / 本轮最终
AssistantReplyPhase = Literal["streaming", "segment", "final"]

# 飞书卡片内 markdown 单元素不宜过长，避免发送失败
_MAX_TOOL_ARG_JSON = 2400
_MAX_TOOL_MESSAGE = 4000
_MAX_DATA_PREVIEW_IN_CARD = 6000
_MAX_REPLY_MARKDOWN = 12000

# 视觉取向：中性灰主色 + 标签点状态（贴近 Claude Code / IDE 面板，非高饱和「运营横幅」）
_TOOL_HEADER_TEMPLATE = "grey"
_REPLY_HEADER_TEMPLATE = "grey"
# 仅使用文档示例中出现过的 standard_icon token，避免无效图标导致发送失败
_ICON_ASSISTANT = "robot_outlined"
_ICON_PANEL = "down-small-ccm_outlined"

_SUBTITLE_TOOL = "Tool run · macchiato"
_SUBTITLE_COMPOSER = "macchiato"

# 飞书卡片 markdown 的 text_size：仅影响字号档位，**无法指定字体族**（由客户端渲染）。
# 可选如 normal_v2、notation_v1（若客户端不支持会回退，可改回 normal_v2）
_MD_TOOL = "notation_v1"
_MD_REPLY = "normal_v2"


def _truncate(s: str, max_len: int) -> str:
    t = (s or "").strip()
    if len(t) <= max_len:
        return t
    return t[: max_len - 1] + "…"


def _element_id(kind: str, seed: str) -> str:
    """同一张卡片内唯一的 element_id：字母开头，≤20 字符。"""
    h = hashlib.md5(seed.encode("utf-8")).hexdigest()[:8]
    raw = f"{kind}_{h}"
    if not raw[0].isalpha():
        raw = f"id_{raw}"
    return raw[:20]


def _fence_body(s: str) -> str:
    """避免与 markdown 围栏冲突。"""
    t = s.replace("```", "`\u200b``")
    return t


def _arguments_block(arguments: Any) -> str:
    if arguments is None:
        return "（无参数）"
    if isinstance(arguments, str):
        raw = arguments.strip()
        if not raw:
            return "（无参数）"
        return _truncate(_fence_body(raw), _MAX_TOOL_ARG_JSON)
    try:
        dumped = json.dumps(arguments, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        dumped = str(arguments)
    return _truncate(_fence_body(dumped), _MAX_TOOL_ARG_JSON)


def split_tool_purpose(arguments: Any) -> tuple[str, Any]:
    """把 purpose 从参数里拆出来，卡片上单独展示。"""
    parsed = arguments
    if isinstance(arguments, str):
        text = arguments.strip()
        if not text:
            return "", arguments
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return "", arguments
    if isinstance(parsed, dict) and "purpose" in parsed:
        purpose = str(parsed.get("purpose") or "").strip()
        rest = {key: value for key, value in parsed.items() if key != "purpose"}
        return purpose, rest
    return "", arguments


def _decision_word(decision: Optional[str], *, pending: bool = False) -> str:
    if pending and not decision:
        return "Pending"
    return {
        "allow": "Accept",
        "deny": "Reject",
        "timeout": "Timeout",
        "error": "Error",
        "oversize": "Human review required",
    }.get(str(decision or ""), "—")


def _meta_line(title: str, body: str) -> Dict[str, Any]:
    """上面三段用同一行高：标题和内容在同一行。"""
    text = " ".join(str(body or "").split()) or "—"
    return _markdown_el(
        f"**{title}**  {text}",
        margin="0px",
        text_size="normal_v2",
    )


def _collapsed_panel(title: str, content: str, *, seed: str) -> Dict[str, Any]:
    """Input / Output 默认收起，点开后再看代码块。"""
    return {
        "tag": "collapsible_panel",
        "element_id": _element_id("cp", f"{seed}|{title}"),
        "expanded": False,
        "vertical_spacing": "8px",
        "padding": "4px 4px 8px 4px",
        "header": {
            "title": {
                "tag": "markdown",
                "content": f"**{title}**",
            },
            "vertical_align": "center",
            "icon": {
                "tag": "standard_icon",
                "token": _ICON_PANEL,
                "color": "grey",
                "size": "14px 14px",
            },
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "background_color": "grey",
        "border": {"color": "grey", "corner_radius": "6px"},
        "elements": [
            _markdown_el(content, margin="0px", text_size=_MD_TOOL),
        ],
    }


def _collapsed_code(title: str, body: str, *, seed: str) -> Dict[str, Any]:
    text = _fence_body(str(body or "").strip() or "—")
    return _collapsed_panel(title, f"```text\n{text}\n```", seed=seed)


def format_arguments_for_tool_card(tool_name: str, arguments: Any) -> str:
    """
    工具调用展示用参数文本：bash 等优先「像终端一样」展示，避免整段 JSON。

    其它工具仍用 JSON/字符串化，保证信息完整。
    """
    name = (tool_name or "").strip().lower()
    if name == "bash" and isinstance(arguments, dict):
        cmd = arguments.get("command")
        if cmd is not None:
            lines: List[str] = [str(cmd).rstrip()]
            to = arguments.get("timeout")
            if to is not None and str(to).strip():
                lines.append("")
                lines.append(f"(timeout: {to}s)")
            return _truncate(_fence_body("\n".join(lines)), _MAX_TOOL_ARG_JSON)
    return _arguments_block(arguments)


def _card_config_base(*, summary: str) -> Dict[str, Any]:
    """共享：撑满会话宽度 + 会话列表摘要（见官方 config.summary）。"""
    return {
        "update_multi": True,
        "width_mode": "fill",
        "summary": {"content": _truncate(summary.strip(), 100)},
    }


def _markdown_el(
    content: str,
    *,
    margin: str = "0px 0px 0px 0px",
    text_size: str = "normal_v2",
) -> Dict[str, Any]:
    return {
        "tag": "markdown",
        "content": content,
        "text_align": "left",
        "text_size": text_size,
        "margin": margin,
    }


def _hr_el(seed: str) -> Dict[str, Any]:
    return {
        "tag": "hr",
        "element_id": _element_id("hr", seed),
        "margin": "8px 0px 8px 0px",
    }


def _tool_input_body_elements(
    tool_name: str,
    arguments: Any,
    *,
    seed: str,
) -> List[Dict[str, Any]]:
    """与 build_tool_call_pending_card 中 Input 区块一致，供结果卡 PATCH 时复用。"""
    name = (tool_name or "unknown").strip() or "unknown"
    _purpose, arguments = split_tool_purpose(arguments)
    args_text = format_arguments_for_tool_card(name, arguments)
    return [_collapsed_code("Input", args_text, seed=seed)]


def _review_status_elements(
    *,
    review_required: Optional[bool],
    review_decision: Optional[str],
    review_trigger: Optional[str],
    review_rationale: Optional[str],
    pending: bool,
) -> List[Dict[str, Any]]:
    """未进审查时不写 Review / Reason。Reason 是触发原因，审查意见跟在结论后面。"""
    if not review_decision and not review_required:
        return []
    decision = _decision_word(review_decision, pending=pending and not review_decision)
    opinion = " ".join(str(review_rationale or "").split())
    review_text = f"{decision} | {opinion}" if opinion else decision
    trigger = str(review_trigger or "").strip() or "需要审查"
    return [
        _meta_line("Review", review_text),
        _meta_line("Reason", trigger),
    ]


def _structured_tool_elements(
    tool_name: str,
    arguments: Any,
    *,
    seed: str,
    purpose: str,
    review_required: Optional[bool] = None,
    review_decision: Optional[str] = None,
    review_trigger: Optional[str] = None,
    review_rationale: Optional[str] = None,
    pending: bool = False,
    output: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Review、Purpose、Input、Output 用同一套标题和行距。"""
    _purpose, rest = split_tool_purpose(arguments)
    command = format_arguments_for_tool_card(tool_name, rest).strip() or "—"
    elements: List[Dict[str, Any]] = [
        *_review_status_elements(
            review_required=review_required,
            review_decision=review_decision,
            review_trigger=review_trigger,
            review_rationale=review_rationale,
            pending=pending,
        ),
        _meta_line("Purpose", purpose),
        _hr_el(f"{seed}|meta"),
        _collapsed_code("Input", command, seed=f"{seed}|in"),
    ]
    if output is not None:
        elements.append(_collapsed_code("Output", output, seed=f"{seed}|out"))
    return elements


def build_tool_call_pending_card(
    *,
    tool_name: str,
    arguments: Any,
    tool_call_id: str,
    review_required: Optional[bool] = None,
    review_trigger: Optional[str] = None,
) -> Dict[str, Any]:
    """
    tool_call 阶段立即发送：只含 Input，标签 running。
    与 tool_result 卡片分离，避免长时间执行时聊天区空白。
    """
    name = (tool_name or "unknown").strip() or "unknown"
    name_short = _truncate(name, 36)
    purpose, _rest = split_tool_purpose(arguments)
    seed = f"{tool_call_id}|{name_short}"
    elements = _structured_tool_elements(
        name,
        arguments,
        seed=seed,
        purpose=purpose,
        review_required=review_required,
        review_trigger=review_trigger,
        pending=True,
    )

    summary = _truncate(f"{name_short} · running", 100)
    header: Dict[str, Any] = {
        "template": _TOOL_HEADER_TEMPLATE,
        "title": {
            "tag": "plain_text",
            "content": f"› {name_short} · …",
        },
        "subtitle": {"tag": "plain_text", "content": _SUBTITLE_TOOL},
        "text_tag_list": [
            {
                "tag": "text_tag",
                "element_id": _element_id("tg_run", seed),
                "text": {"tag": "plain_text", "content": "running"},
                "color": "blue",
            },
        ],
        "padding": "12px 14px 12px 14px",
    }
    return {
        "schema": "2.0",
        "config": _card_config_base(summary=summary),
        "header": header,
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 12px 14px",
            "vertical_spacing": "8px",
            "horizontal_spacing": "medium",
            "elements": elements,
        },
    }


def build_tool_trace_card(
    *,
    tool_name: str,
    success: bool,
    message: str,
    duration_ms: int,
    error: Optional[str],
    data_preview: Optional[str] = None,
    arguments: Optional[Any] = None,
    tool_call_id: Optional[str] = None,
    review_decision: Optional[str] = None,
    review_rationale: Optional[str] = None,
    review_required: Optional[bool] = None,
    review_trigger: Optional[str] = None,
) -> Dict[str, Any]:
    """
    tool_result 阶段发送：Output / streams / error；若提供 ``arguments``（与 tool_call 一致），
    同时保留 **Input** 区块，便于 PATCH 后仍能看见命令与参数。
    """
    name = (tool_name or "unknown").strip() or "unknown"
    name_short = _truncate(name, 36)
    status = "ok" if success else "error"
    tpl = _TOOL_HEADER_TEMPLATE
    tag_status_color = "green" if success else "red"
    msg = _truncate(_fence_body(message or ""), _MAX_TOOL_MESSAGE)
    err_line = ""
    if error and str(error).strip():
        err_line = f"\n\n**exit / error**\n\n`{_truncate(str(error), 280)}`"
    dur = int(duration_ms) if duration_ms is not None else 0
    tc_seed = (tool_call_id or "").strip() or "no_id"
    seed = f"{tc_seed}|{name}|{dur}"

    dp = (data_preview or "").strip()
    if dp:
        dp = _truncate(_fence_body(dp), _MAX_DATA_PREVIEW_IN_CARD)
    purpose, _rest = split_tool_purpose(arguments)
    if review_required is None and review_decision:
        review_required = True
    elif review_required is None and purpose:
        review_required = False
    use_sections = review_required is not None or bool(review_decision) or bool(purpose)
    result_body = (msg if msg else "（无文本消息）") + err_line
    if dp and use_sections:
        result_body += "\n" + dp
    elif dp:
        result_body += "\n\n#### Streams\n\n```text\n" + dp + "\n```"
    elements: List[Dict[str, Any]] = []
    if use_sections:
        elements.extend(
            _structured_tool_elements(
                name,
                arguments,
                seed=f"{tc_seed}|{name_short}|in",
                purpose=purpose,
                review_required=review_required,
                review_decision=review_decision,
                review_trigger=review_trigger,
                review_rationale=review_rationale,
                output=result_body,
            )
        )
    elif arguments is not None:
        elements.extend(
            _tool_input_body_elements(
                name, arguments, seed=f"{tc_seed}|{name_short}|in"
            )
        )
        elements.append(_hr_el(f"{seed}|hr"))

    if not use_sections:
        elements.append(_collapsed_panel("Output", result_body, seed=seed))

    summary = f"{name_short} · {status} · {dur}ms"
    header = {
        "template": tpl,
        "title": {
            "tag": "plain_text",
            "content": f"› {name_short}",
        },
        "subtitle": {"tag": "plain_text", "content": _SUBTITLE_TOOL},
        "text_tag_list": [
            {
                "tag": "text_tag",
                "element_id": _element_id("tg_ok", seed),
                "text": {"tag": "plain_text", "content": status},
                "color": tag_status_color,
            },
            {
                "tag": "text_tag",
                "element_id": _element_id("tg_ms", seed),
                "text": {"tag": "plain_text", "content": f"{dur} ms"},
                "color": "neutral",
            },
        ],
        "padding": "12px 14px 12px 14px",
    }

    return {
        "schema": "2.0",
        "config": _card_config_base(summary=summary),
        "header": header,
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 12px 14px",
            "vertical_spacing": "8px",
            "horizontal_spacing": "medium",
            "elements": elements,
        },
    }


# CardKit「流式更新文本」：markdown 组件须带稳定 element_id（≤20 字符）。
# 见 https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/cardkit-v1/card-element/content
AGENT_REPLY_STREAM_ELEMENT_ID = "mm_reply_md"


def _reply_tag_for_phase(phase: AssistantReplyPhase) -> tuple[str, str]:
    """返回 (标签文案, 飞书 text_tag color)。标签使用英文以便在会话列表里一眼区分。"""
    if phase == "streaming":
        return ("Streaming", "blue")
    if phase == "segment":
        return ("Segment", "blue")
    return ("Complete", "violet")


def _reply_summary_for_phase(phase: AssistantReplyPhase, content_preview: str) -> str:
    one = (content_preview or "").replace("\n", " ").strip()
    if len(one) > 80:
        one = one[:79] + "…"
    label = _reply_tag_for_phase(phase)[0]
    if not one:
        return _truncate(label, 100)
    return _truncate(f"{label} · {one}", 100)


def assistant_reply_card_summary(
    phase: AssistantReplyPhase, content_preview: str
) -> str:
    """供 CardKit 关闭流式时写 config.summary，与 build_agent_reply_markdown_card 一致。"""
    return _reply_summary_for_phase(phase, content_preview)


def build_agent_reply_card_streaming_shell(
    *,
    reply_phase: AssistantReplyPhase = "streaming",
) -> Dict[str, Any]:
    """
    创建卡片实体用 JSON（POST /open-apis/cardkit/v1/cards），开启 streaming_mode；
    再通过 card_id 发消息，并用 PUT .../elements/{element_id}/content 流式推全量文本。

    见 https://open.feishu.cn/document/cardkit-v1/streaming-updates-openapi-overview
    """
    title = "回复"
    tag_txt, tag_color = _reply_tag_for_phase(reply_phase)
    cfg: Dict[str, Any] = {
        "update_multi": True,
        "width_mode": "fill",
        "summary": {"content": ""},
        "streaming_mode": True,
        "streaming_config": {
            "print_frequency_ms": {
                "default": 70,
                "android": 70,
                "ios": 70,
                "pc": 70,
            },
            "print_step": {
                "default": 1,
                "android": 1,
                "ios": 1,
                "pc": 1,
            },
            "print_strategy": "fast",
        },
    }
    header: Dict[str, Any] = {
        "template": _REPLY_HEADER_TEMPLATE,
        "title": {"tag": "plain_text", "content": title},
        "subtitle": {"tag": "plain_text", "content": _SUBTITLE_COMPOSER},
        "icon": {
            "tag": "standard_icon",
            "token": _ICON_ASSISTANT,
            "color": "grey",
        },
        "text_tag_list": [
            {
                "tag": "text_tag",
                "element_id": _element_id("tg_md", f"ck_{reply_phase}"),
                "text": {"tag": "plain_text", "content": tag_txt},
                "color": tag_color,
            },
        ],
        "padding": "12px 14px 12px 14px",
    }
    return {
        "schema": "2.0",
        "config": cfg,
        "header": header,
        "body": {
            "direction": "vertical",
            "padding": "6px 14px 16px 14px",
            "vertical_spacing": "medium",
            "elements": [
                {
                    "tag": "markdown",
                    "element_id": AGENT_REPLY_STREAM_ELEMENT_ID,
                    "content": "\u200b",
                    "text_align": "left",
                    "text_size": _MD_REPLY,
                    "margin": "0px 0px 0px 0px",
                },
            ],
        },
    }


def build_agent_reply_markdown_card(
    markdown: str,
    *,
    header_title: str = "回复",
    reply_phase: AssistantReplyPhase = "final",
) -> Dict[str, Any]:
    """
    助手输出：卡片内 Markdown；标题区副标题 + 图标 + 会话摘要。

    ``reply_phase``：streaming=Streaming（流式中）；segment=Segment（进工具前的段落）；final=Complete（本轮最终）。
    纯文本消息仍应走 send_text_message + filter_markdown_for_feishu。
    """
    raw = markdown or ""
    content = _truncate(raw, _MAX_REPLY_MARKDOWN)
    title = _truncate((header_title or "回复").strip() or "回复", 40)
    summary_seed = content[:80].replace("\n", " ")
    summary = _reply_summary_for_phase(reply_phase, summary_seed)
    tag_label, tag_color = _reply_tag_for_phase(reply_phase)

    tpl = _REPLY_HEADER_TEMPLATE

    header: Dict[str, Any] = {
        "template": tpl,
        "title": {"tag": "plain_text", "content": title},
        "subtitle": {
            "tag": "plain_text",
            "content": _SUBTITLE_COMPOSER,
        },
        "icon": {
            "tag": "standard_icon",
            "token": _ICON_ASSISTANT,
            "color": "grey",
        },
        "text_tag_list": [
            {
                "tag": "text_tag",
                "element_id": _element_id("tg_md", f"{reply_phase}_{summary_seed}"),
                "text": {"tag": "plain_text", "content": tag_label},
                "color": tag_color,
            },
        ],
        "padding": "12px 14px 12px 14px",
    }

    return {
        "schema": "2.0",
        "config": _card_config_base(summary=summary),
        "header": header,
        "body": {
            "direction": "vertical",
            "padding": "6px 14px 16px 14px",
            "vertical_spacing": "medium",
            "elements": [
                _markdown_el(content, margin="0px 0px 0px 0px", text_size=_MD_REPLY),
            ],
        },
    }
