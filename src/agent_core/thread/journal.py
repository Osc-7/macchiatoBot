"""Idempotent tool-journal helpers used by AgentKernel."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .models import JournalKey

if TYPE_CHECKING:
    from agent_core.tools.base import ToolResult

_INLINE_RESULT_JSON_MAX_BYTES = 16_384

_READ_ONLY_TOOLS = frozenset(
    {
        "read_file",
        "list_dir",
        "list_files",
        "search_files",
        "grep",
        "glob",
        "search_tools",
        "chat_search",
        "chat_context",
        "chat_scroll",
        "memory_search",
        "goal_list",
        "list_goals",
        "list_events",
        "list_tasks",
        "get_events",
        "get_tasks",
        "get_schedule",
        "get_current_time",
        "get_sync_status",
        "get_digest",
        "list_notifications",
        "get_automation_activity",
        "list_scheduled_jobs",
        "list_scheduled_wakes",
        "web_search",
        "extract_web_content",
        "recognize_image",
        "load_skill",
        "list_agents",
        "wait_subagent",
        "get_subagent_status",
        "ask_user",
        "request_permission",
        "canvas_list_courses",
        "canvas_list_assignments",
        "canvas_get_assignment",
        "canvas_list_files",
        "canvas_list_announcements",
        "shuiyuan_browse_latest",
        "shuiyuan_browse_top",
        "shuiyuan_get_topic",
        "shuiyuan_search",
        "shuiyuan_get_user_activity",
        "shuiyuan_list_categories",
    }
)


def args_hash(tool_name: str, arguments: dict[str, Any] | None) -> str:
    visible = {
        key: value
        for key, value in dict(arguments or {}).items()
        if not str(key).startswith("__")
    }
    raw = json.dumps(
        {"tool": tool_name, "args": visible},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def tool_has_side_effect(tool_name: str, definition: Any = None) -> bool:
    """Default-deny side-effect classifier.

    Explicit ``definition.side_effect=True`` always returns True. Only tools in
    ``_READ_ONLY_TOOLS`` (or explicitly marked ``read_only=True`` without
    ``side_effect=True``) are treated as side-effect-free.
    """
    if definition is not None and bool(getattr(definition, "side_effect", False)):
        return True
    name = (tool_name or "").strip()
    if not name:
        return True
    if "__" in name:
        return True
    if name in _READ_ONLY_TOOLS:
        return False
    if definition is not None and bool(getattr(definition, "read_only", False)):
        return False
    return True


def replay_finished_tool(
    agent: Any, tool_name: str, arguments: dict[str, Any] | None
) -> "ToolResult | None":
    """Return the recorded result when this turn already finished the same call."""
    store = getattr(agent, "thread_store", None)
    buffer = getattr(agent, "_turn_buffer", None)
    thread_id = getattr(agent, "thread_id", None)
    if store is None or buffer is None or not thread_id:
        return None
    from agent_core.tools.base import ToolResult

    call_index = int(getattr(agent, "_thread_tool_seq", 0))
    agent._thread_tool_seq = call_index + 1
    key = JournalKey(str(thread_id), int(buffer.turn_id), call_index)
    agent._last_journal_key = key
    definition = None
    registry = getattr(agent, "tool_registry", None)
    if registry is not None and hasattr(registry, "get"):
        try:
            tool = registry.get(tool_name)
            if tool is not None and hasattr(tool, "get_definition"):
                definition = tool.get_definition()
        except Exception:
            definition = None
    digest = args_hash(tool_name, arguments)
    entry = store.journal_begin(
        key,
        tool_name=tool_name,
        args_hash=digest,
        side_effect=tool_has_side_effect(tool_name, definition),
    )
    if entry is None:
        return None
    if entry.status == "started":
        if entry.side_effect:
            return ToolResult(
                success=False,
                message="上次执行未完成，已阻止重复副作用",
                error="JOURNAL_INCOMPLETE",
                data={"replayed": True, "status": "started"},
                metadata={"journal_replay": True},
            )
        return None
    return _tool_result_from_journal(entry, store=store)


def _read_journal_json(raw: str, *, store: Any = None) -> dict[str, Any] | None:
    if raw.startswith("json:"):
        text = raw[5:]
    elif raw.startswith("file:") and store is not None:
        rel = raw[5:].strip()
        base = getattr(store, "_path", None)
        if not rel or base is None:
            return None
        base_dir = Path(base).parent.resolve()
        blob_path = (base_dir / rel).resolve()
        try:
            blob_path.relative_to(base_dir)
        except ValueError:
            return None
        if not blob_path.is_file():
            return None
        try:
            text = blob_path.read_text(encoding="utf-8")
        except OSError:
            return None
    else:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _tool_result_from_journal(entry: Any, *, store: Any = None) -> "ToolResult":
    from agent_core.tools.base import ToolResult

    raw = str(entry.result_ref or "")
    payload = _read_journal_json(raw, store=store)
    if payload is not None and "success" in payload:
        return ToolResult(
            success=bool(payload.get("success")),
            message=str(payload.get("message") or ""),
            data=payload.get("data"),
            error=payload.get("error"),
            metadata={
                **dict(payload.get("metadata") or {}),
                "journal_replay": True,
            },
        )
    return ToolResult(
        success=str(entry.status) == "finished",
        message=str(entry.result_summary or ""),
        data={"replayed": True, "result_ref": entry.result_ref},
        metadata={"journal_replay": True},
        error=None if str(entry.status) == "finished" else "JOURNAL_FAILED",
    )


def finish_tool_journal(agent: Any, result: "ToolResult") -> None:
    store = getattr(agent, "thread_store", None)
    key = getattr(agent, "_last_journal_key", None)
    if store is None or key is None:
        return
    summary = str(getattr(result, "message", "") or "")[:500]
    status = "finished" if getattr(result, "success", False) else "failed"
    raw_json = result.to_json()
    result_ref = "json:" + raw_json
    if len(raw_json.encode("utf-8")) > _INLINE_RESULT_JSON_MAX_BYTES:
        base = getattr(store, "_path", None)
        if base is not None:
            rel = f"journal_blobs/{key.thread_id}_{key.turn_id}_{key.call_index}.json"
            blob_path = Path(base).parent / rel
            try:
                blob_path.parent.mkdir(parents=True, exist_ok=True)
                blob_path.write_text(raw_json, encoding="utf-8")
                result_ref = "file:" + rel
            except OSError:
                result_ref = None
        else:
            result_ref = None
    store.journal_finish(
        key,
        status=status,
        summary=summary,
        result_ref=result_ref,
    )
    agent._last_journal_key = None
