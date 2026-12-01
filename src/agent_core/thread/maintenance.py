"""Offline helpers for Thread databases. Not invoked by the daemon."""

from __future__ import annotations

from agent_core.thread.store import ThreadStore


def archive_open_cron_threads(db_path: str, owner_ref: str) -> int:
    """Archive leftover open ``kind=cron`` rows. Does not delete events."""
    store = ThreadStore(db_path, owner_ref)
    try:
        rows = store.list_threads(limit=100000, kinds=["cron"])
        archived = 0
        for item in rows:
            if store.archive_thread(item.thread_id):
                archived += 1
        return archived
    finally:
        store.close()
