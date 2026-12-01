"""Attach an existing Thread database to a loaded AgentCore."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from .context_builder import ContextBuilder
from .store import ThreadStore

logger = logging.getLogger(__name__)


def threads_db_path(owner_dir: str | Path) -> Path:
    return Path(owner_dir) / "threads.db"


def restore_agent_from_thread_db(
    agent: Any,
    *,
    owner_dir: str | Path,
    owner_ref: str,
    session_id: str,
) -> bool:
    """Restore context when this owner already has a Thread checkpoint.

    Missing databases are ignored so legacy checkpoint loading stays unchanged.
    """
    path = threads_db_path(owner_dir)
    if not path.exists():
        return False
    store = ThreadStore(str(path), owner_ref=owner_ref)
    thread = store.get_thread(session_id) or store.get_thread_by_legacy(session_id)
    if thread is None:
        store.close()
        return False
    state = store.load_state(thread.thread_id)
    if state.checkpoint.upto_seq <= 0 and not state.tail_events:
        store.close()
        return False
    messages = ContextBuilder().build(state)
    checkpoint = state.checkpoint
    restore = getattr(agent, "restore_from_thread_checkpoint", None)
    if not callable(restore):
        store.close()
        return False
    from dataclasses import replace

    prev_store = getattr(agent, "_thread_store", None)
    restore(replace(checkpoint, recent_messages=messages, thread_id=thread.thread_id))
    agent._thread_store = store
    agent._thread_id = thread.thread_id
    agent._owner_ref = owner_ref
    if prev_store is not None and prev_store is not store:
        closer = getattr(prev_store, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                pass
    _swap_chat_tools(agent, store)
    logger.info(
        "CorePool: restored thread %s for session=%s upto_seq=%s",
        thread.thread_id,
        session_id,
        checkpoint.upto_seq,
    )
    return True


def _swap_chat_tools(agent: Any, store: ThreadStore) -> None:
    registry = getattr(agent, "tool_registry", None)
    catalog = getattr(agent, "_tool_catalog", None)
    if registry is None and catalog is None:
        return
    from system.tools.thread_chat_tools import build_thread_chat_tools

    thread_tools = build_thread_chat_tools(store)
    for target in (registry, catalog):
        if target is None:
            continue
        for name in ("chat_search", "chat_context", "chat_scroll"):
            if hasattr(target, "unregister"):
                target.unregister(name)
        for tool in thread_tools:
            if hasattr(target, "register"):
                target.register(tool)
