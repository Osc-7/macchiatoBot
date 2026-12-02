"""Thread-native agent directory projection and visibility filtering.

Combines persistent Thread records from ``ThreadStore`` (including ``kind='subagent'``
child Threads for Native, ACP, and A2A runners) with live ``CorePool`` residency info.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Tuple

from system.automation.thread_session import (
    make_thread_session_id,
    parse_thread_session_id,
    resolve_thread_store,
)

if TYPE_CHECKING:
    from agent_core.thread.models import ThreadMeta
    from agent_core.thread.store import ThreadStore
    from system.kernel.core_pool import CoreEntry, CorePool


def memory_namespace_key(
    session_id: str,
    entry: Optional["CoreEntry"],
    pool: "CorePool",
) -> Tuple[str, str]:
    """Resolve the Owner isolation namespace key for a session."""
    parsed = parse_thread_session_id(session_id)
    if parsed is not None:
        owner_ref, _ = parsed
        ns = "space" if owner_ref.startswith("s_") else "principal"
        return ns, owner_ref

    visited: set[str] = set()
    sid = session_id
    ent: Optional[CoreEntry] = entry
    while ent is not None and sid not in visited:
        visited.add(sid)
        parent = (ent.parent_session_id or "").strip()
        if not parent:
            break
        p_parsed = parse_thread_session_id(parent)
        if p_parsed is not None:
            owner_ref, _ = p_parsed
            ns = "space" if owner_ref.startswith("s_") else "principal"
            return ns, owner_ref
        nxt = pool.get_entry(parent)
        if nxt is None:
            break
        sid = parent
        ent = nxt
    prof = ent.profile if ent is not None else (entry.profile if entry is not None else None)
    fe = (getattr(prof, "frontend_id", None) or "").strip()
    dw = (getattr(prof, "dialog_window_id", None) or "").strip()
    return fe, dw


def project_thread_row(
    meta: "ThreadMeta",
    *,
    pool: Optional["CorePool"] = None,
) -> Dict[str, Any]:
    """Project a persistent ThreadMeta (chat or subagent) into a uniform JSON row."""
    sid = make_thread_session_id(meta.owner_ref, meta.thread_id)
    info = dict(meta.meta or {})
    live_entry = pool.get_entry(sid) if pool is not None else None
    is_sub = meta.kind == "subagent"
    status = (
        str(info.get("run_status") or "completed")
        if is_sub
        else ("active" if live_entry is not None else meta.status)
    )
    row: Dict[str, Any] = {
        "thread_id": meta.thread_id,
        "session_id": sid,
        "parent_thread_id": meta.parent_thread_id,
        "parent_session_id": (
            make_thread_session_id(meta.owner_ref, meta.parent_thread_id)
            if meta.parent_thread_id
            else None
        ),
        "kind": meta.kind,
        "runner": info.get("runner") or ("native" if is_sub else "chat"),
        "status": status,
        "has_loaded_agent": bool(live_entry is not None and live_entry.agent is not None),
        "head_seq": meta.head_seq,
        "updated_at": meta.updated_at,
    }
    if is_sub:
        row["subagent_id"] = meta.thread_id
        row["terminal"] = status in ("completed", "failed", "cancelled")
    if info.get("agent_name"):
        row["agent"] = info["agent_name"]
    task_desc = str(info.get("task_description") or meta.title or "").strip()
    if task_desc:
        row["task_preview"] = (
            (task_desc[:120] + "…") if len(task_desc) > 120 else task_desc
        )
    return row


def list_thread_agents(
    *,
    scope: Literal["my_children", "namespace", "siblings"],
    caller_session_id: str,
    pool: Optional["CorePool"] = None,
    thread_store: Optional["ThreadStore"] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Query durable Threads under the caller's own owner_ref for the requested scope."""
    parsed = parse_thread_session_id(caller_session_id)
    if parsed is None:
        return []
    owner_ref, caller_tid = parsed
    store = thread_store if thread_store is not None else resolve_thread_store(owner_ref)
    if store is None:
        return []

    if scope == "my_children":
        children = store.list_child_threads(
            caller_tid, kinds=["subagent"], include_archived=True, limit=limit
        )
        return [project_thread_row(m, pool=pool) for m in children]

    if scope == "siblings":
        caller_meta = store.get_thread(caller_tid)
        if caller_meta is None or not caller_meta.parent_thread_id:
            return []
        siblings = store.list_child_threads(
            caller_meta.parent_thread_id,
            kinds=["subagent"],
            include_archived=True,
            limit=limit,
        )
        return [project_thread_row(m, pool=pool) for m in siblings]

    if scope == "namespace":
        summaries = store.list_threads(
            limit=limit, include_archived=False, kinds=["chat", "subagent"]
        )
        out: List[Dict[str, Any]] = []
        for s in summaries:
            meta = store.get_thread(s.thread_id)
            if meta is not None:
                out.append(project_thread_row(meta, pool=pool))
        return out

    return []
