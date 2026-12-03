"""
Anthropic-compatible Messages API provider.

对接所有兼容 Anthropic Messages API 的端点：官方 Anthropic (Claude)、
Kimi Code (api.kimi.com/coding/v1) 等。

参考：https://docs.anthropic.com/en/api/messages
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional

import httpx

from agent_core.llm.capabilities import Capabilities
from agent_core.llm.http_client import build_async_client, normalize_proxy
from agent_core.llm.providers.openai_compat import _merge_inline_thinking
from agent_core.llm.response import LLMResponse, TokenUsage, ToolCall

from .base import BaseProvider

logger = logging.getLogger(__name__)

# 连接建立后、尚未吐出任何 SSE 字节时可以安全重试。
# ReadError 是对端或中间链路直接断开（不是本地 ReadTimeout），kimi 长思考经常撞上。
_RETRYABLE_TRANSPORT_ERRORS = (
    httpx.RemoteProtocolError,
    httpx.ConnectError,
    httpx.ReadTimeout,
    httpx.ConnectTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.ProxyError,
)
_SSE_LINE_RE = re.compile(r"^(event|data):\s?(.*)")


def assemble_stream_content_blocks(
    blocks: Dict[int, Dict[str, Any]],
) -> Optional[List[Dict[str, Any]]]:
    """把流式 content block 收成下一轮可回放的 Anthropic content。

    思考块必须带 signature。缺签名时返回 None，避免把无签名思考写进历史后被 400。
    """
    if not blocks:
        return None
    out: List[Dict[str, Any]] = []
    for idx in sorted(blocks):
        block = blocks[idx]
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type") or "")
        if kind == "thinking":
            signature = str(block.get("signature") or "")
            if not signature:
                return None
            out.append(
                {
                    "type": "thinking",
                    "thinking": str(block.get("thinking") or ""),
                    "signature": signature,
                }
            )
        elif kind == "redacted_thinking":
            redacted = str(block.get("data") or "")
            if redacted:
                out.append({"type": "redacted_thinking", "data": redacted})
        elif kind == "text":
            text = str(block.get("text") or "")
            if text:
                out.append({"type": "text", "text": text})
        elif kind == "tool_use":
            name = str(block.get("name") or "").strip()
            tool_id = str(block.get("id") or "").strip()
            raw_input = block.get("input")
            if (
                not name
                or not tool_id
                or block.get("input_invalid")
                or not isinstance(raw_input, dict)
            ):
                continue
            out.append(
                {
                    "type": "tool_use",
                    "id": tool_id,
                    "name": name,
                    "input": raw_input,
                }
            )
    return out or None


def _content_delta_has_visible_text(existing_parts: List[str], delta: str) -> bool:
    """SGLang 会在 thinking 与 tool_use 之间插一段 ``\\n\\n`` text 块。

    累计正文仍全是空白时，不要把这段分隔符当成 assistant_delta，
    否则飞书会先弹出空的 Streaming 回复框。已有可见正文后的换行仍照常下发。
    """
    if not isinstance(delta, str) or not delta:
        return False
    return bool(("".join(existing_parts) + delta).strip())


class _AnthropicStreamError(RuntimeError):
    """SSE 流内返回的 error 事件，供 error_info 归类为可重试的流式错误。"""


def _anthropic_image_block(image_url: str) -> Dict[str, Any]:
    raw = image_url.strip()
    if raw.startswith("data:") and ";base64," in raw:
        header, b64 = raw.split(";base64,", 1)
        mime = header[5:].strip() or "image/png"
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": mime, "data": b64},
        }
    return {
        "type": "image",
        "source": {"type": "url", "url": raw},
    }


def _convert_openai_user_content_part_to_anthropic(part: Any) -> Any:
    """将 OpenAI 风格 user content part 转成 Anthropic content block。"""
    if not isinstance(part, dict):
        return part

    part_type = part.get("type")
    if part_type == "text":
        return {"type": "text", "text": str(part.get("text") or "")}

    if part_type == "image_url":
        image_url = (part.get("image_url") or {}).get("url")
        if isinstance(image_url, str) and image_url.strip():
            return _anthropic_image_block(image_url)

    if part_type == "video_url":
        # Kimi Coding（Anthropic Messages 兼容）接受 url 源的 video block；
        # OpenAI 风格 video_url（含 ms://）在此对称转为 Anthropic 形态。
        video_url = (part.get("video_url") or {}).get("url")
        if isinstance(video_url, str) and video_url.strip():
            return {
                "type": "video",
                "source": {"type": "url", "url": video_url.strip()},
            }

    if part_type == "file":
        file_obj = part.get("file") or {}
        mime = str(part.get("mime_type") or "application/octet-stream").strip().lower()
        if mime != "application/pdf":
            return None
        file_data = str(file_obj.get("file_data") or "").strip()
        if not file_data:
            return None
        return {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": mime,
                "data": file_data,
            },
        }

    if part_type == "media_ref":
        media_type = str(part.get("media_type") or "").strip().lower()
        if media_type == "file":
            return None
        # video/image media_ref 应在 hydrate 阶段已变成 video_url/image_url；
        # 若仍落到这里则跳过，避免把本地 path 原样塞进 Anthropic。
        if media_type in {"video", "image"}:
            return None

    return part


def _convert_openai_user_content_to_anthropic(content: Any) -> Any:
    """将 OpenAI 风格 user content 转成 Anthropic Messages content。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return content

    converted: List[Any] = []
    for part in content:
        block = _convert_openai_user_content_part_to_anthropic(part)
        if block is not None:
            converted.append(block)
    return converted


def _is_single_tool_result_user_message(msg: Dict[str, Any]) -> bool:
    if msg.get("role") != "user":
        return False
    c = msg.get("content")
    if not isinstance(c, list) or len(c) != 1:
        return False
    b0 = c[0]
    return isinstance(b0, dict) and b0.get("type") == "tool_result"


def _content_to_blocks(content: Any) -> List[Dict[str, Any]]:
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    return []


def _merge_adjacent_tool_result_user_messages(
    anthropic_messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """合并连续同 role 消息（含多 tool_result user、相邻 user 文本及相邻 assistant），
    防止严格 Anthropic API 对连续同 role 报错 400。"""
    out: List[Dict[str, Any]] = []
    for msg in anthropic_messages:
        role = msg.get("role")
        if out and out[-1].get("role") == role and role in ("user", "assistant"):
            prev_blocks = _content_to_blocks(out[-1].get("content"))
            curr_blocks = _content_to_blocks(msg.get("content"))
            merged = prev_blocks + curr_blocks
            out[-1] = {"role": role, "content": merged if merged else [{"type": "text", "text": " "}]}
        else:
            out.append(msg)
    return out


def _tool_use_input_from_openai_tc(tc: Dict[str, Any]) -> Dict[str, Any]:
    """从 OpenAI 格式 tool_call 解析 Anthropic ``tool_use.input`` 对象。"""
    fn = tc.get("function")
    raw: Any
    if isinstance(fn, dict):
        raw = fn.get("arguments", {})
    else:
        raw = tc.get("arguments", {})
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _tool_name_from_openai_tc(tc: Dict[str, Any]) -> str:
    fn = tc.get("function")
    if isinstance(fn, dict) and fn.get("name"):
        return str(fn.get("name", ""))
    name = tc.get("name")
    return str(name) if name else ""


class AnthropicCompatProvider(BaseProvider):
    """对接 Anthropic 兼容端点的 provider。"""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str,
        model: str,
        capabilities: Capabilities,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        request_timeout_seconds: float = 120.0,
        stream: bool = False,
        vendor_params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self._name = name
        self._model = model
        self._capabilities = capabilities
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._stream = stream
        self._vendor_params = dict(vendor_params or {})

        # 构建 HTTP 客户端
        http_headers = dict(headers or {})
        # Anthropic 需要特定 header
        http_headers.setdefault("anthropic-version", "2023-06-01")
        trust_env = bool(self._vendor_params.pop("trust_env", True))
        proxy_url = normalize_proxy(self._vendor_params.pop("proxy", None))
        self._proxy_url = proxy_url
        self._http_client = build_async_client(
            headers=http_headers,
            timeout=request_timeout_seconds,
            trust_env=trust_env,
            proxy=proxy_url,
        )
        if proxy_url:
            logger.info(
                "AnthropicCompatProvider[%s] 出站代理 %s", self._name, proxy_url
            )
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key

    @property
    def name(self) -> str:
        return self._name

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> Capabilities:
        return self._capabilities

    @property
    def context_window(self) -> int:
        cw = self._capabilities.context_window
        if cw is not None:
            return cw
        # 根据模型名启发式估算
        m = self._model.lower()
        if "claude-3" in m or "kimi" in m:
            return 200_000
        return 100_000

    @property
    def temperature(self) -> float:
        return self._temperature

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    def _build_auth_headers(self) -> Dict[str, str]:
        """构建认证请求头。"""
        headers = {"Authorization": f"Bearer {self._api_key}"}
        headers.update(self._http_client.headers)
        return headers

    async def _make_request(
        self,
        endpoint: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """发送 POST 请求并返回解析后的 JSON 响应。"""
        url = f"{self._base_url}/{endpoint.lstrip('/')}"
        headers = self._build_auth_headers()
        headers["Content-Type"] = "application/json"

        # 合并 vendor_params 到 payload 副本，避免就地污染调用方 dict
        request_payload = dict(payload)
        if self._vendor_params:
            request_payload.update(self._vendor_params)

        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                response = await self._http_client.post(
                    url, headers=headers, json=request_payload
                )
                response.raise_for_status()
                return response.json()
            except _RETRYABLE_TRANSPORT_ERRORS as exc:
                last_exc = exc
                if attempt >= 2:
                    raise
                delay = float(2**attempt)
                logger.warning(
                    "Anthropic 请求瞬时网络错误 (%r)，%.0fs 后重试 (%d/2)",
                    exc,
                    delay,
                    attempt + 1,
                )
                await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    async def _make_stream_request(
        self,
        endpoint: str,
        payload: Dict[str, Any],
        *,
        on_content_delta: Optional[Callable[[str], Any]] = None,
        on_reasoning_delta: Optional[Callable[[str], Any]] = None,
    ) -> LLMResponse:
        """发送 Anthropic SSE 流请求并汇总为 LLMResponse。"""
        url = f"{self._base_url}/{endpoint.lstrip('/')}"
        headers = self._build_auth_headers()
        headers["Content-Type"] = "application/json"

        stream_payload = dict(payload)
        if self._vendor_params:
            stream_payload.update(self._vendor_params)
        stream_payload["stream"] = True

        text_parts: List[str] = []
        thinking_parts: List[str] = []
        finish_reason = "stop"
        usage_input_tokens = 0
        usage_output_tokens = 0

        tool_calls_map: Dict[int, Dict[str, Any]] = {}
        content_blocks: Dict[int, Dict[str, Any]] = {}

        async def _emit_delta(
            cb: Optional[Callable[[str], Any]],
            delta: str,
        ) -> None:
            if not cb or not delta:
                return
            maybe = cb(delta)
            if inspect.isawaitable(maybe):
                await maybe

        def _tool_entry(index: int) -> Dict[str, Any]:
            if index not in tool_calls_map:
                tool_calls_map[index] = {
                    "id": "",
                    "name": "",
                    "input": {},
                    "json_fragments": [],
                }
            return tool_calls_map[index]

        def _finalize_tool_input(entry: Dict[str, Any]) -> None:
            fragments = entry.get("json_fragments") or []
            if not fragments:
                return
            raw = "".join(str(x) for x in fragments if isinstance(x, str)).strip()
            if not raw:
                entry["json_fragments"] = []
                return
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                entry["input_invalid"] = True
                logger.warning(
                    "Anthropic stream tool input JSON 解析失败，已跳过该工具调用，len=%d",
                    len(raw),
                )
            else:
                if isinstance(parsed, dict):
                    entry["input"] = parsed
                else:
                    entry["input_invalid"] = True
            finally:
                entry["json_fragments"] = []

        async def _handle_sse_block(block: str) -> None:
            nonlocal finish_reason, usage_input_tokens, usage_output_tokens
            if not block.strip():
                return

            data_lines: List[str] = []
            event_type: Optional[str] = None
            for line in block.splitlines():
                line = line.rstrip("\r")
                if not line or line.startswith(":"):
                    continue
                m = _SSE_LINE_RE.match(line)
                if not m:
                    continue
                field, value = m.group(1), m.group(2)
                if field == "event":
                    event_type = value
                elif field == "data":
                    data_lines.append(value)

            if not data_lines:
                return
            data_str = "\n".join(data_lines).strip()
            if not data_str or data_str == "[DONE]":
                return

            try:
                data = json.loads(data_str)
            except json.JSONDecodeError:
                logger.debug("忽略无法解析的 Anthropic SSE data: %r", data_str[:300])
                return

            evt_type = data.get("type", event_type or "")
            if evt_type == "message_start":
                msg = data.get("message")
                if isinstance(msg, dict):
                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        usage_input_tokens = int(
                            usage.get("input_tokens") or usage_input_tokens
                        )
                return

            if evt_type == "content_block_start":
                idx = int(data.get("index", 0) or 0)
                block_obj = data.get("content_block")
                if not isinstance(block_obj, dict):
                    return
                btype = block_obj.get("type")
                if btype == "thinking":
                    t = block_obj.get("thinking")
                    thinking_text = t if isinstance(t, str) else ""
                    content_blocks[idx] = {
                        "type": "thinking",
                        "thinking": thinking_text,
                        "signature": str(block_obj.get("signature") or ""),
                    }
                    if thinking_text:
                        thinking_parts.append(thinking_text)
                        await _emit_delta(on_reasoning_delta, thinking_text)
                elif btype == "redacted_thinking":
                    content_blocks[idx] = {
                        "type": "redacted_thinking",
                        "data": str(block_obj.get("data") or ""),
                    }
                elif btype == "text":
                    t = block_obj.get("text")
                    text = t if isinstance(t, str) else ""
                    content_blocks[idx] = {"type": "text", "text": text}
                    if text:
                        emit = _content_delta_has_visible_text(text_parts, text)
                        text_parts.append(text)
                        if emit:
                            await _emit_delta(on_content_delta, text)
                elif btype == "tool_use":
                    entry = _tool_entry(idx)
                    entry["id"] = str(block_obj.get("id") or entry.get("id") or "")
                    entry["name"] = str(
                        block_obj.get("name") or entry.get("name") or ""
                    )
                    if isinstance(block_obj.get("input"), dict):
                        entry["input"] = block_obj.get("input")
                    content_blocks[idx] = {
                        "type": "tool_use",
                        "id": entry["id"],
                        "name": entry["name"],
                        "input": entry.get("input") if isinstance(entry.get("input"), dict) else {},
                    }
                return

            if evt_type == "content_block_delta":
                idx = int(data.get("index", 0) or 0)
                delta = data.get("delta")
                if not isinstance(delta, dict):
                    return
                dtype = delta.get("type")
                if dtype == "text_delta":
                    txt = delta.get("text")
                    if isinstance(txt, str) and txt:
                        block = content_blocks.setdefault(idx, {"type": "text", "text": ""})
                        if block.get("type") == "text":
                            block["text"] = str(block.get("text") or "") + txt
                        emit = _content_delta_has_visible_text(text_parts, txt)
                        text_parts.append(txt)
                        if emit:
                            await _emit_delta(on_content_delta, txt)
                elif dtype == "thinking_delta":
                    thinking = delta.get("thinking")
                    if isinstance(thinking, str) and thinking:
                        block = content_blocks.setdefault(
                            idx, {"type": "thinking", "thinking": "", "signature": ""}
                        )
                        block["thinking"] = str(block.get("thinking") or "") + thinking
                        thinking_parts.append(thinking)
                        await _emit_delta(on_reasoning_delta, thinking)
                elif dtype == "signature_delta":
                    signature = delta.get("signature")
                    if isinstance(signature, str) and signature:
                        block = content_blocks.setdefault(
                            idx, {"type": "thinking", "thinking": "", "signature": ""}
                        )
                        block["signature"] = str(block.get("signature") or "") + signature
                elif dtype == "input_json_delta":
                    partial = delta.get("partial_json")
                    if isinstance(partial, str):
                        _tool_entry(idx)["json_fragments"].append(partial)
                return

            if evt_type == "content_block_stop":
                idx = int(data.get("index", 0) or 0)
                entry = tool_calls_map.get(idx)
                if entry:
                    _finalize_tool_input(entry)
                return

            if evt_type == "message_delta":
                delta = data.get("delta")
                if isinstance(delta, dict):
                    sr = delta.get("stop_reason")
                    if isinstance(sr, str) and sr.strip():
                        finish_reason = sr.strip()
                usage = data.get("usage")
                if isinstance(usage, dict):
                    usage_output_tokens = int(
                        usage.get("output_tokens") or usage_output_tokens
                    )
                return

            if evt_type == "message_stop":
                for entry in tool_calls_map.values():
                    _finalize_tool_input(entry)
                return

            if evt_type == "error":
                err = data.get("error")
                if isinstance(err, dict):
                    raise _AnthropicStreamError(
                        str(err.get("message") or "Anthropic stream error")
                    )
                raise _AnthropicStreamError(f"Anthropic stream error: {data}")

        received_any_chunk = False

        async def _stream_once() -> None:
            nonlocal received_any_chunk
            async with self._http_client.stream(
                "POST",
                url,
                headers=headers,
                json=stream_payload,
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    response.raise_for_status()
                import codecs as _codecs

                decoder = _codecs.getincrementaldecoder("utf-8")(errors="replace")
                buffer = ""
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    received_any_chunk = True
                    try:
                        buffer += decoder.decode(chunk, final=False)
                    except Exception:
                        continue
                    buffer = buffer.replace("\r\n", "\n")
                    while "\n\n" in buffer:
                        block, buffer = buffer.split("\n\n", 1)
                        await _handle_sse_block(block)
                tail_text = decoder.decode(b"", final=True)
                if tail_text:
                    buffer += tail_text.replace("\r\n", "\n")
                if buffer.strip():
                    await _handle_sse_block(buffer)

        for attempt in range(3):
            try:
                await _stream_once()
                break
            except _RETRYABLE_TRANSPORT_ERRORS as exc:
                # 已收到任何流数据后不再重试，避免重复吐字；仅在连接/响应头阶段重试
                if received_any_chunk or attempt >= 2:
                    raise
                delay = float(2**attempt)
                logger.warning(
                    "Anthropic 流式请求瞬时网络错误 (%r)，%.0fs 后重试 (%d/2)",
                    exc,
                    delay,
                    attempt + 1,
                )
                await asyncio.sleep(delay)

        tool_calls: List[ToolCall] = []
        for idx in sorted(tool_calls_map.keys()):
            entry = tool_calls_map[idx]
            _finalize_tool_input(entry)
            block = content_blocks.get(idx)
            if isinstance(block, dict) and block.get("type") == "tool_use":
                block["id"] = entry.get("id")
                block["name"] = entry.get("name")
                block["input"] = entry.get("input")
                block["input_invalid"] = bool(entry.get("input_invalid"))
            if entry.get("input_invalid"):
                continue
            tid = str(entry.get("id") or "").strip()
            tname = str(entry.get("name") or "").strip()
            if not tid or not tname:
                continue
            args = entry.get("input")
            if not isinstance(args, dict):
                continue
            tool_calls.append(ToolCall(id=tid, name=tname, arguments=args))

        content = "".join(text_parts).strip() or None
        reasoning = "".join(thinking_parts).strip() or None
        if content and self._capabilities.thinking_tag_inline:
            content, reasoning = _merge_inline_thinking(content, reasoning)

        usage = TokenUsage(
            prompt_tokens=usage_input_tokens,
            completion_tokens=usage_output_tokens,
            total_tokens=usage_input_tokens + usage_output_tokens,
        )
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            raw_response=None,
            usage=usage,
            reasoning_content=reasoning,
            anthropic_message_content=assemble_stream_content_blocks(content_blocks),
        )

    def _convert_messages(
        self,
        messages: List[Dict[str, Any]],
        system_message: Optional[str] = None,
    ) -> tuple[Optional[str], List[Dict[str, Any]]]:
        """
        将 OpenAI 格式消息转换为 Anthropic 格式。

        Anthropic 格式：
        - system 作为单独参数
        - messages 只包含 user/assistant 角色
        - 不支持 system role 在 messages 数组中

        带 tool_calls 的 assistant 之后，必须在**一条** user 消息里包含与每个 tool_use_id
        对应的 tool_result。若 OpenAI 历史里在两条 role=tool 之间插入了普通 user（或顺序
        不连续），仅靠「相邻合并」会漏掉第二个 tool_result，导致 Kimi/Anthropic 400。
        因此对每条带 tool_calls 的 assistant，会向前扫描到下一条 assistant 为止，按
        tool_calls 顺序收集所有匹配的 role=tool。

        返回：(system_content, anthropic_messages)
        """
        anthropic_messages: List[Dict[str, Any]] = []
        n = len(messages)
        consumed = [False] * n
        i = 0

        thinking_cfg = self._vendor_params.get("thinking")
        thinking_enabled = (
            isinstance(thinking_cfg, dict)
            and str(thinking_cfg.get("type", "")).strip().lower() == "enabled"
        )

        while i < n:
            if consumed[i]:
                i += 1
                continue

            msg = messages[i]
            role = msg.get("role")
            content = msg.get("content")

            if role == "system":
                if system_message:
                    system_message = f"{system_message}\n{content}"
                else:
                    system_message = content
                i += 1
                continue

            if role == "assistant":
                amc = msg.get("anthropic_message_content")
                if isinstance(amc, list) and len(amc) > 0:
                    anthropic_messages.append({"role": "assistant", "content": amc})
                    ids_order = [
                        str(b.get("id", "") or "")
                        for b in amc
                        if isinstance(b, dict) and b.get("type") == "tool_use"
                    ]
                    if ids_order:
                        expected = set(ids_order)
                        tool_body: Dict[str, Any] = {}
                        j = i + 1
                        while j < n and messages[j].get("role") != "assistant":
                            if messages[j].get("role") == "tool":
                                tid = str(messages[j].get("tool_call_id", "") or "")
                                if tid in expected:
                                    tool_body[tid] = messages[j].get("content", "")
                                    consumed[j] = True
                            j += 1
                        blocks: List[Dict[str, Any]] = []
                        for tid in ids_order:
                            if tid in tool_body:
                                blocks.append(
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": tid,
                                        "content": tool_body[tid],
                                    }
                                )
                        if blocks:
                            anthropic_messages.append(
                                {"role": "user", "content": blocks}
                            )
                    i += 1
                    continue

                tool_calls = msg.get("tool_calls") or []
                if tool_calls:
                    content_parts: List[Dict[str, Any]] = []
                    # thinking=enabled 时，部分 Anthropic 兼容端点会要求
                    # assistant(tool_use) 历史也带 thinking 块；跨 provider 切换时
                    # 历史常缺失。这里做通用兼容注入，避免后续轮次 400。
                    if thinking_enabled:
                        reasoning_text = str(msg.get("reasoning_content") or "").strip()
                        content_parts.append(
                            {
                                "type": "thinking",
                                "thinking": reasoning_text
                                or "[compat] missing prior reasoning context",
                            }
                        )
                    if content:
                        content_parts.append({"type": "text", "text": content})
                    ids_order = []
                    for tc in tool_calls:
                        if not isinstance(tc, dict):
                            continue
                        tid = str(tc.get("id", "") or "")
                        ids_order.append(tid)
                        content_parts.append(
                            {
                                "type": "tool_use",
                                "id": tid,
                                "name": _tool_name_from_openai_tc(tc),
                                "input": _tool_use_input_from_openai_tc(tc),
                            }
                        )
                    anthropic_messages.append(
                        {"role": "assistant", "content": content_parts}
                    )

                    expected = set(ids_order)
                    tool_body = {}
                    j = i + 1
                    while j < n and messages[j].get("role") != "assistant":
                        if messages[j].get("role") == "tool":
                            tid = str(messages[j].get("tool_call_id", "") or "")
                            if tid in expected:
                                tool_body[tid] = messages[j].get("content", "")
                                consumed[j] = True
                        j += 1
                    blocks = []
                    for tid in ids_order:
                        if tid in tool_body:
                            blocks.append(
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tid,
                                    "content": tool_body[tid],
                                }
                            )
                    if blocks:
                        anthropic_messages.append({"role": "user", "content": blocks})
                else:
                    # 无 tool_calls 的最终回复也需回传 thinking，否则 Preserved Thinking
                    # / K3 多轮会丢掉上一轮推理（仅 content 字符串不够）。
                    if thinking_enabled:
                        reasoning_text = str(msg.get("reasoning_content") or "").strip()
                        content_parts = [
                            {
                                "type": "thinking",
                                "thinking": reasoning_text
                                or "[compat] missing prior reasoning context",
                            }
                        ]
                        if content:
                            content_parts.append({"type": "text", "text": content})
                        anthropic_messages.append(
                            {"role": "assistant", "content": content_parts}
                        )
                    else:
                        anthropic_messages.append(
                            {"role": "assistant", "content": content or ""}
                        )
                i += 1
                continue

            if role == "tool":
                tool_call_id = msg.get("tool_call_id", "")
                content_text = msg.get("content", "")
                anthropic_messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_call_id,
                                "content": content_text,
                            }
                        ],
                    }
                )
                i += 1
                continue

            if role == "user":
                anthropic_messages.append(
                    {
                        "role": "user",
                        "content": _convert_openai_user_content_to_anthropic(content),
                    }
                )
                i += 1
                continue

            i += 1

        anthropic_messages = _merge_adjacent_tool_result_user_messages(
            anthropic_messages
        )

        return system_message, anthropic_messages

    def _convert_tools(
        self,
        tools: Optional[List[Dict[str, Any]]],
    ) -> Optional[List[Dict[str, Any]]]:
        """
        将 OpenAI 格式工具定义转换为 Anthropic 格式。

        OpenAI 格式：
        {
            "type": "function",
            "function": {
                "name": "...",
                "description": "...",
                "parameters": {...}
            }
        }

        Anthropic 格式：
        {
            "name": "...",
            "description": "...",
            "input_schema": {...}
        }
        """
        if not tools:
            return None

        anthropic_tools = []
        for tool in tools:
            if tool.get("type") == "function":
                func = tool.get("function", {})
                anthropic_tools.append(
                    {
                        "name": func.get("name", ""),
                        "description": func.get("description", ""),
                        "input_schema": func.get(
                            "parameters", {"type": "object", "properties": {}}
                        ),
                    }
                )
        return anthropic_tools

    def _parse_response(self, response_data: Dict[str, Any]) -> LLMResponse:
        """解析 Anthropic API 响应为 LLMResponse。

        扩展思考（extended thinking）：``content`` 中先有 ``thinking`` 块，再有 ``text`` 块，
        见 https://docs.anthropic.com/en/docs/build-with-claude/extended-thinking

        部分兼容端点会把可读思考放在 ``type: \"text\"`` 的前若干块里、最后一块才是对用户回复；
        当 ``capabilities.reasoning_content`` 为真且存在多个 ``text`` 块、又没有规范的
        ``thinking`` 块时，将除最后一块外的 ``text`` 视为推理文本，仅最后一块作为 ``content``。
        """
        content: Optional[str] = None
        tool_calls: List[ToolCall] = []
        finish_reason = response_data.get("stop_reason", "stop")

        content_items = response_data.get("content", [])
        text_parts: List[str] = []
        thinking_parts: List[str] = []

        for item in content_items:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "thinking":
                t = item.get("thinking")
                if isinstance(t, str) and t.strip():
                    thinking_parts.append(t.strip())
            elif item_type == "text":
                t = item.get("text")
                if isinstance(t, str):
                    text_parts.append(t)
            elif item_type == "tool_use":
                tool_calls.append(
                    ToolCall(
                        id=item.get("id", ""),
                        name=item.get("name", ""),
                        arguments=item.get("input", {}),
                    )
                )
            # redacted_thinking 等块不参与展示性 content，多轮需原样回传时由调用方用 raw_response 处理

        reasoning_content: Optional[str] = None
        if thinking_parts:
            reasoning_content = "\n\n".join(thinking_parts).strip()

        if text_parts:
            if reasoning_content:
                # 规范扩展思考：对用户可见部分仅为 text 块
                content = "\n".join(text_parts).strip()
            elif self._capabilities.reasoning_content and len(text_parts) > 1:
                # 兼容：多个 text 块且无端点返回的 thinking 块时，假定最后一块为最终回复
                reasoning_content = "\n\n".join(
                    s.strip() for s in text_parts[:-1] if s.strip()
                ).strip()
                content = (text_parts[-1] or "").strip()
            else:
                content = "\n".join(text_parts).strip()

        if content and self._capabilities.thinking_tag_inline:
            content, reasoning_content = _merge_inline_thinking(
                content, reasoning_content
            )
        if content == "":
            content = None

        if reasoning_content == "":
            reasoning_content = None

        usage_data = response_data.get("usage", {})
        usage = TokenUsage(
            prompt_tokens=usage_data.get("input_tokens", 0),
            completion_tokens=usage_data.get("output_tokens", 0),
            total_tokens=usage_data.get("input_tokens", 0)
            + usage_data.get("output_tokens", 0),
        )

        raw_blocks = response_data.get("content", [])
        anthropic_message_content: Optional[List[Dict[str, Any]]] = None
        if isinstance(raw_blocks, list) and raw_blocks:
            anthropic_message_content = copy.deepcopy(raw_blocks)

        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            raw_response=response_data,
            usage=usage,
            reasoning_content=reasoning_content,
            anthropic_message_content=anthropic_message_content,
        )

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        system_message: Optional[str] = None,
        max_tokens_override: Optional[int] = None,
    ) -> LLMResponse:
        """不带工具的基础对话。"""
        system, anthropic_messages = self._convert_messages(messages, system_message)

        effective_max_tokens = (
            int(max_tokens_override)
            if max_tokens_override and max_tokens_override > 0
            else self._max_tokens
        )
        payload: Dict[str, Any] = {
            "model": self._model,
            "messages": anthropic_messages,
            "max_tokens": effective_max_tokens,
            "temperature": self._temperature,
        }

        if system:
            payload["system"] = system

        if self._stream:
            return await self._make_stream_request("/messages", payload)
        response_data = await self._make_request("/messages", payload)
        return self._parse_response(response_data)

    async def chat_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        system_message: Optional[str] = None,
        tool_choice: str = "auto",
        on_content_delta: Optional[Callable[[str], Any]] = None,
        on_reasoning_delta: Optional[Callable[[str], Any]] = None,
        max_tokens_override: Optional[int] = None,
    ) -> LLMResponse:
        """支持工具调用的对话。"""
        system, anthropic_messages = self._convert_messages(messages, system_message)
        anthropic_tools = self._convert_tools(tools)

        effective_max_tokens = (
            int(max_tokens_override)
            if max_tokens_override and max_tokens_override > 0
            else self._max_tokens
        )
        payload: Dict[str, Any] = {
            "model": self._model,
            "messages": anthropic_messages,
            "max_tokens": effective_max_tokens,
            "temperature": self._temperature,
        }

        if system:
            payload["system"] = system

        if anthropic_tools and self._capabilities.function_calling:
            payload["tools"] = anthropic_tools
            # Anthropic 的 tool_choice 格式
            if tool_choice == "auto":
                payload["tool_choice"] = {"type": "auto"}
            elif tool_choice == "required":
                payload["tool_choice"] = {"type": "any"}
            elif tool_choice == "none":
                payload["tool_choice"] = {"type": "none"}
            else:
                # 指定具体工具
                payload["tool_choice"] = {"type": "tool", "name": tool_choice}

        if self._stream:
            return await self._make_stream_request(
                "/messages",
                payload,
                on_content_delta=on_content_delta,
                on_reasoning_delta=on_reasoning_delta,
            )
        response_data = await self._make_request("/messages", payload)
        return self._parse_response(response_data)

    async def chat_with_image(
        self,
        prompt: str,
        image_url: str,
        system_message: Optional[str] = None,
        model_override: Optional[str] = None,
    ) -> LLMResponse:
        """多模态识图。"""
        # Anthropic 支持 base64 图片
        # 注意：这里简化处理，假设 image_url 是 http(s) URL
        # 实际使用中可能需要先下载图片转为 base64

        # 对于 Kimi Code 等支持 URL 的端点，直接传 URL
        # 对于需要 base64 的端点，需要先下载转换
        # 这里采用通用方案：传 URL，让后端处理

        system, _ = self._convert_messages([], system_message)

        anthropic_messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    _anthropic_image_block(image_url),
                ],
            }
        ]

        payload: Dict[str, Any] = {
            "model": model_override or self._model,
            "messages": anthropic_messages,
            "max_tokens": self._max_tokens,
            "temperature": self._temperature,
        }

        if system:
            payload["system"] = system

        response_data = await self._make_request("/messages", payload)
        return self._parse_response(response_data)

    async def close(self) -> None:
        """释放底层 HTTP 连接。"""
        await self._http_client.aclose()
