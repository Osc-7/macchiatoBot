"""Map a DSH work item onto a job thread and the parent inbox."""

from __future__ import annotations

from agent_core.thread.models import ThreadMeta
from agent_core.thread.store import ThreadStore


def open_work_item(
    store: ThreadStore,
    *,
    parent_thread_id: str,
    work_item_id: str,
    title: str | None = None,
) -> ThreadMeta:
    legacy = f"dsh:{work_item_id}"
    existing = store.get_thread_by_legacy(legacy)
    if existing is not None:
        return existing
    return store.create_thread(
        kind="job",
        title=title or work_item_id,
        parent_thread_id=parent_thread_id,
        legacy_session_id=legacy,
    )


def post_work_item_result(
    store: ThreadStore,
    *,
    parent_thread_id: str,
    work_item_id: str,
    status: str,
    text: str,
) -> int | None:
    kind = "job_finished" if status == "finished" else "job_failed"
    return store.append_inbox(
        parent_thread_id,
        kind,
        {"work_item_id": work_item_id, "status": status, "text": text},
        wake=True,
        dedupe_key=f"dsh:{work_item_id}:{status}",
    )


def claim_worker_lease(
    store: ThreadStore, thread_id: str, turn_id: int, worker_id: str, ttl_seconds: float
) -> str:
    return store.claim_lease(thread_id, turn_id, worker_id, ttl_seconds)
