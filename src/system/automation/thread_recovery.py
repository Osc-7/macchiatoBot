"""Startup recovery for Thread turns left pending or running by the last process."""

from __future__ import annotations

import logging
from pathlib import Path

from agent_core.thread.store import ThreadStore

logger = logging.getLogger(__name__)


def _owner_dirs() -> list[tuple[str, Path]]:
    from system.automation.auth.store import AuthStore, default_auth_db_path

    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    try:
        auth = AuthStore(default_auth_db_path())
    except Exception:
        logger.debug("thread recovery: auth db unavailable", exc_info=True)
        return found
    try:
        owners = auth.list_active_owners()
    finally:
        auth.close()
    for owner_ref, memory_dir, _os_user in owners:
        owner = str(owner_ref or "").strip()
        memory = Path(str(memory_dir or ""))
        db_path = memory / "threads.db"
        if not owner or not db_path.exists():
            continue
        resolved = db_path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        found.append((owner, db_path))
    return found


def recover_all_thread_stores() -> None:
    """Interrupt running turns and leave pending turns for replay."""
    for owner, db_path in _owner_dirs():
        store = ThreadStore(str(db_path), owner)
        try:
            report = store.recover_on_startup()
            for turn in report.interrupted_turns:
                try:
                    store.append_inbox(
                        turn.thread_id,
                        "system",
                        {
                            "text": "上一轮执行中断",
                            "turn_id": turn.turn_id,
                            "status": "interrupted",
                        },
                        wake=False,
                        dedupe_key=f"interrupted:{turn.thread_id}:{turn.turn_id}",
                    )
                except Exception:
                    logger.debug(
                        "thread recovery: append_inbox skipped owner=%s thread=%s turn=%s",
                        owner,
                        turn.thread_id,
                        turn.turn_id,
                        exc_info=True,
                    )
            if report.interrupted_turns or report.requeued_turns:
                logger.info(
                    "thread recovery owner=%s interrupted=%d pending=%d",
                    owner,
                    len(report.interrupted_turns),
                    len(report.requeued_turns),
                )
        except Exception:
            logger.exception("thread recovery failed owner=%s", owner)
        finally:
            store.close()


def pending_thread_turns() -> list[tuple[str, str, object]]:
    """Return ``(owner_ref, db_path, TurnRecord)`` still pending after recovery."""
    pending: list[tuple[str, str, object]] = []
    for owner, db_path in _owner_dirs():
        store = ThreadStore(str(db_path), owner)
        try:
            for turn in store.pending_turns():
                pending.append((owner, str(db_path), turn))
        except Exception:
            logger.exception("thread recovery: list pending failed owner=%s", owner)
        finally:
            store.close()
    return pending
