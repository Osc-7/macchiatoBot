"""In-memory event buffer for one AgentCore turn."""

from __future__ import annotations

import dataclasses
import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_core.tools.base import ToolResult

from .models import NewEvent


class TurnBuffer:
    """Collect turn events without exposing uncommitted state to readers."""

    def __init__(
        self,
        thread_id: str,
        turn_id: int,
        base_seq: int,
        author_ref: str | None = None,
        channel_id: str | None = None,
        endpoint_id: str | None = None,
    ) -> None:
        self.thread_id = thread_id
        self.turn_id = int(turn_id)
        self.base_seq = int(base_seq)
        self.author_ref = author_ref
        self.channel_id = channel_id
        self.endpoint_id = endpoint_id
        self._events: list[NewEvent] = []

    def _append(
        self,
        kind: str,
        *,
        role: str | None = None,
        text: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        self._events.append(
            NewEvent(
                kind=kind,
                role=role,
                text=text,
                payload=dict(payload or {}),
                channel_id=self.channel_id,
                endpoint_id=self.endpoint_id,
                author_ref=self.author_ref,
            )
        )

    def add_user_input(
        self, text: str, content_refs: list[dict[str, Any]] | None = None
    ) -> None:
        payload = {"text": text, "content_refs": list(content_refs or [])}
        self._append("user_input", role="user", text=text, payload=payload)

    def add_assistant(
        self, content: str | None, tool_calls: list[dict[str, Any]] | None = None
    ) -> None:
        payload: dict[str, Any] = {"content": content or ""}
        if tool_calls:
            payload["tool_calls"] = [dict(call) for call in tool_calls]
        self._append(
            "assistant_message", role="assistant", text=content or "", payload=payload
        )

    def add_tool_result(
        self, tool_call_id: str, tool_name: str, result: ToolResult
    ) -> None:
        if hasattr(result, "to_json") and callable(result.to_json):
            try:
                parsed = json.loads(result.to_json())
                payload = parsed if isinstance(parsed, dict) else {"data": parsed}
            except Exception:
                payload = {"message": str(getattr(result, "message", "") or result)}
        elif dataclasses.is_dataclass(result):
            payload = json.loads(
                json.dumps(dataclasses.asdict(result), ensure_ascii=False, default=str)
            )
        elif isinstance(result, dict):
            payload = json.loads(
                json.dumps(result, ensure_ascii=False, default=str)
            )
        else:
            payload = {"result": str(result)}
        payload.update({"tool_call_id": tool_call_id, "tool_name": tool_name})
        text = str(getattr(result, "message", "") or payload.get("message", ""))
        self._append("tool_result", role="tool", text=text, payload=payload)

    def add_fold(self, cumulative_summary: str, compression_round: int) -> None:
        text = (cumulative_summary or "").strip()
        if text and not text.startswith("[会话进行中摘要]"):
            text = f"[会话进行中摘要]\n{text}"
        self._append(
            "summary_fold",
            role="user",
            text=text,
            payload={
                "summary": text,
                "compression_round": int(compression_round),
            },
        )

    def add_state(self, kind: str, payload: dict[str, Any]) -> None:
        self._append(
            kind, role="system", text=str(payload.get("text", "")), payload=payload
        )

    def drain(self) -> list[NewEvent]:
        events = list(self._events)
        self._events.clear()
        return events

    def snapshot(self) -> list[NewEvent]:
        return list(self._events)
