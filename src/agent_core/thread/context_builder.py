"""Deterministic reconstruction of an AgentCore context from Thread state."""

from __future__ import annotations

import json
from typing import Any

from .models import ThreadEvent, ThreadState


class ContextBuilder:
    """Render checkpoint plus committed tail events as chat messages."""

    def build(self, state: ThreadState) -> list[dict[str, Any]]:
        messages = [dict(message) for message in state.checkpoint.recent_messages]
        for event in state.tail_events:
            if event.kind == "summary_fold":
                summary = str(event.payload.get("summary", event.text) or "").strip()
                if summary:
                    messages = [{"role": "user", "content": summary}]
                continue
            if (
                event.kind == "turn_interrupted"
                and bool(event.payload.get("partial_assistant"))
                and messages
                and messages[-1].get("role") == "assistant"
                and not messages[-1].get("tool_calls")
            ):
                note = str(event.text or "").strip()
                if note:
                    prev = str(messages[-1].get("content") or "")
                    messages[-1] = {**messages[-1], "content": f"{prev}\n\n[系统提示] {note}"}
                continue
            rendered = self._render_event(event)
            if rendered is not None:
                messages.append(rendered)
        return messages

    def _render_event(self, event: ThreadEvent) -> dict[str, Any] | None:
        payload = dict(event.payload)
        if event.kind == "user_input":
            text = str(payload.get("text", event.text) or "")
            if not text.strip():
                content_refs = payload.get("content_refs")
                if isinstance(content_refs, list) and content_refs:
                    text = "[附带媒体内容]"
                else:
                    text = "[用户输入]"
            return {"role": "user", "content": text}
        if event.kind == "assistant_message":
            message: dict[str, Any] = {
                "role": "assistant",
                "content": payload.get("content", event.text),
            }
            if payload.get("tool_calls"):
                message["tool_calls"] = payload["tool_calls"]
            return message
        if event.kind == "tool_result":
            tool_call_id = str(payload.get("tool_call_id") or "").strip()
            if not tool_call_id:
                return None
            if any(k in payload for k in ("success", "data", "error")):
                tool_body: dict[str, Any] = {
                    "success": bool(payload.get("success", True)),
                    "message": str(payload.get("message", event.text) or ""),
                }
                if payload.get("data") is not None:
                    tool_body["data"] = payload["data"]
                if payload.get("error") is not None:
                    tool_body["error"] = payload["error"]
                content = json.dumps(tool_body, ensure_ascii=False, default=str)
            else:
                content = str(payload.get("message", event.text) or "")
            return {
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": content,
            }
        if event.kind == "turn_interrupted":
            note = str(event.text or "").strip()
            if not note:
                return None
            return {"role": "assistant", "content": f"[系统提示] {note}"}
        if event.role and event.text:
            return {"role": event.role, "content": event.text}
        return None
