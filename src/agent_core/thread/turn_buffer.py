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
        self,
        text: str,
        content_refs: list[dict[str, Any]] | None = None,
        *,
        inbox_wake: bool = False,
        inbox_items: list[dict[str, Any]] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "text": text,
            "content_refs": list(content_refs or []),
        }
        if inbox_wake:
            payload["inbox_wake"] = True
        if inbox_items:
            payload["inbox_items"] = [dict(item) for item in inbox_items if isinstance(item, dict)]
        self._append("user_input", role="user", text=text, payload=payload)

    def add_reply_attachment(self, attachment: dict[str, Any]) -> None:
        """Persist lightweight user-facing reply attachment metadata (never inline base64)."""
        if not isinstance(attachment, dict):
            return
        att_type = str(attachment.get("type") or "").strip().lower()
        if att_type not in {"file", "image"}:
            return
        clean: dict[str, Any] = {"type": att_type}
        for key in (
            "workspace_path",
            "path",
            "url",
            "file_name",
            "name",
            "mime_type",
            "content_type",
            "description",
            "caption",
        ):
            val = attachment.get(key)
            if isinstance(val, str) and val.strip():
                clean[key] = val.strip()
        if not any(k in clean for k in ("workspace_path", "path", "url")):
            return
        label = clean.get("file_name") or clean.get("workspace_path") or clean.get("path") or clean.get("url") or ""
        self._append("reply_attachment", role=None, text=label, payload=clean)

    def add_assistant(
        self,
        content: str | None,
        tool_calls: list[dict[str, Any]] | None = None,
        *,
        interrupted: bool = False,
    ) -> None:
        payload: dict[str, Any] = {"content": content or ""}
        if tool_calls:
            payload["tool_calls"] = [dict(call) for call in tool_calls]
        if interrupted:
            payload["interrupted"] = True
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

    def add_interrupted(
        self,
        note: str,
        *,
        reason: str = "turn cancelled",
        interrupted_tool: str = "",
        partial_assistant: bool = False,
    ) -> None:
        payload: dict[str, Any] = {
            "turn_id": self.turn_id,
            "reason": str(reason or "turn cancelled"),
        }
        if interrupted_tool:
            payload["interrupted_tool"] = interrupted_tool
        if partial_assistant:
            payload["partial_assistant"] = True
        self._append(
            "turn_interrupted",
            role="system",
            text=str(note or "").strip(),
            payload=payload,
        )

    def repair_dangling_tool_calls(self) -> int:
        """Ensure every buffered ``assistant_message`` with ``tool_calls`` has matching ``tool_result`` rows."""
        inserted = 0
        i = 0
        while i < len(self._events):
            ev = self._events[i]
            raw_calls = (
                ev.payload.get("tool_calls")
                if ev.kind == "assistant_message" and isinstance(ev.payload, dict)
                else None
            )
            if not isinstance(raw_calls, list) or not raw_calls:
                i += 1
                continue
            required: list[tuple[str, str]] = []
            for call in raw_calls:
                if not isinstance(call, dict):
                    continue
                cid = str(call.get("id") or "").strip()
                fn = call.get("function")
                cname = (
                    str(fn.get("name") or "").strip()
                    if isinstance(fn, dict)
                    else str(call.get("name") or "").strip()
                )
                if cid:
                    required.append((cid, cname))
            if not required:
                i += 1
                continue
            j = i + 1
            found: set[str] = set()
            while j < len(self._events) and self._events[j].kind == "tool_result":
                tid = str(self._events[j].payload.get("tool_call_id") or "").strip()
                if tid:
                    found.add(tid)
                j += 1
            missing = [(cid, cname) for cid, cname in required if cid not in found]
            if missing:
                for offset, (cid, cname) in enumerate(missing):
                    msg = "工具调用因本轮中断未返回结果"
                    synth = NewEvent(
                        kind="tool_result",
                        role="tool",
                        text=msg,
                        payload={
                            "success": False,
                            "error": "CANCELLED",
                            "message": msg,
                            "tool_call_id": cid,
                            "tool_name": cname,
                        },
                        channel_id=self.channel_id,
                        endpoint_id=self.endpoint_id,
                        author_ref=self.author_ref,
                    )
                    self._events.insert(j + offset, synth)
                    inserted += 1
                i = j + len(missing)
            else:
                i = j
        return inserted

    def drain(self) -> list[NewEvent]:
        events = list(self._events)
        self._events.clear()
        return events

    def snapshot(self) -> list[NewEvent]:
        return list(self._events)
