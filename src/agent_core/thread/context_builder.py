"""Deterministic reconstruction of an AgentCore context from Thread state."""

from __future__ import annotations

from typing import Any

from .models import ThreadEvent, ThreadState


class ContextBuilder:
    """Render checkpoint plus committed tail events as chat messages."""

    def build(self, state: ThreadState) -> list[dict[str, Any]]:
        messages = [dict(message) for message in state.checkpoint.recent_messages]
        for event in state.tail_events:
            rendered = self._render_event(event)
            if rendered is not None:
                messages.append(rendered)
        return messages

    def _render_event(self, event: ThreadEvent) -> dict[str, Any] | None:
        payload = dict(event.payload)
        if event.kind == "user_input":
            return {"role": "user", "content": payload.get("text", event.text)}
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
            return {
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": payload.get("message", event.text),
            }
        if event.kind == "summary_fold":
            return {"role": "user", "content": payload.get("summary", event.text)}
        if event.role and event.text:
            return {"role": event.role, "content": event.text}
        return None
