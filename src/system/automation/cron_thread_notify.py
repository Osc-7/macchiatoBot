"""Deliver finished cron/job summaries onto a Principal's chat Thread.

A cron run opens a one-shot child Thread under the parent chat when that
parent already exists. The visible summary goes to that one parent. Online
fan-out happens only when the job sets ``notify_fanout``.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_core.thread.store import ThreadStore

logger = logging.getLogger(__name__)


def _auth_db_path() -> str:
    from system.automation.auth.store import default_auth_db_path

    return default_auth_db_path()


def _owner_id(owner: Any) -> str:
    return str(
        getattr(owner, "principal_id", None) or getattr(owner, "space_id", "") or ""
    ).strip()


def resolve_principal_for_memory_owner(memory_owner: str):
    """Map job ``memory_owner`` (``feishu:ou_…`` / ``cli:root`` / ``p_…`` / ``s_…`` / ``shuiyuan:…``) to Principal or Space."""
    from system.automation.auth.store import AuthStore

    raw = (memory_owner or "").strip()
    if not raw:
        return None
    store = AuthStore(_auth_db_path())
    try:
        if raw.startswith(("p_", "s_")):
            return store.get_owner(raw)
        if ":" in raw:
            prefix, rest = raw.split(":", 1)
            prefix_clean = prefix.strip()
            rest_clean = rest.strip()
            if prefix_clean in {
                "principal",
                "cli",
                "feishu",
                "dsh",
                "web",
                "shuiyuan",
                "space",
            } and rest_clean.startswith(("p_", "s_")):
                owner = store.get_owner(rest_clean)
                if owner is not None:
                    return owner
            if prefix_clean == "feishu" and rest_clean.startswith(("oc_", "chat_")):
                space = store.get_space_by_external("feishu", rest_clean)
                if space is not None:
                    return space
            if prefix_clean and rest_clean:
                binding = store.find_binding(prefix_clean, rest_clean)
                if binding is not None:
                    principal = store.get_principal(binding.principal_id)
                    if principal is not None and principal.status == "active":
                        return principal
        by_legacy = store.get_principal_by_legacy(raw)
        if by_legacy is not None and by_legacy.status == "active":
            return by_legacy
        # feishu open_id / chat_id without prefix
        if ":" not in raw:
            if raw.startswith(("oc_", "chat_")):
                space = store.get_space_by_external("feishu", raw)
                if space is not None:
                    return space
            binding = store.find_binding("feishu", raw)
            if binding is not None:
                principal = store.get_principal(binding.principal_id)
                if principal is not None and principal.status == "active":
                    return principal
            by_feishu = store.get_principal_by_legacy(f"feishu:{raw}")
            if by_feishu is not None and by_feishu.status == "active":
                return by_feishu
        return None
    finally:
        store.close()


def resolve_default_admin_principal():
    """Return the first active ``role='admin'`` Principal if one exists."""
    from system.automation.auth.store import AuthStore

    path = Path(_auth_db_path())
    if not path.is_file():
        return None
    store = AuthStore(str(path))
    try:
        row = store._conn.execute(
            "SELECT principal_id FROM principals WHERE status='active' AND role='admin' ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return store.get_principal(str(row["principal_id"]))
    finally:
        store.close()


def _usable_chat(thread_store: ThreadStore, thread_id: str) -> bool:
    meta = thread_store.get_thread(thread_id)
    return (
        meta is not None
        and meta.status != "archived"
        and meta.kind == "chat"
    )


def _online_max_age_seconds() -> float:
    try:
        from agent_core.config import get_config

        raw = getattr(get_config().agent, "session_expired_seconds", 1800)
        age = float(raw or 1800)
    except Exception:
        age = 1800.0
    return age if age > 0 else 1800.0


def _parse_seen_at(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _dedupe_usable(thread_store: ThreadStore, thread_ids: list[str]) -> list[str]:
    chosen: list[str] = []
    for thread_id in thread_ids:
        if thread_id in chosen:
            continue
        if _usable_chat(thread_store, thread_id):
            chosen.append(thread_id)
    return chosen


def _online_thread_ids(
    auth: Any,
    owner_ref: str,
    thread_store: ThreadStore,
    *,
    max_age_seconds: float,
) -> list[str]:
    now = datetime.now(timezone.utc)
    found: list[str] = []
    for channel, endpoint, thread_id, seen_at in auth.list_presence(owner_ref):
        seen = _parse_seen_at(seen_at)
        if seen is None or (now - seen).total_seconds() > max_age_seconds:
            continue
        tid = thread_id or auth.get_endpoint_override(owner_ref, channel, endpoint)
        if tid:
            found.append(tid)
    return _dedupe_usable(thread_store, found)


def resolve_notify_thread_ids(
    owner_ref: str,
    thread_store: ThreadStore,
    *,
    notify_thread_id: str | None = None,
    max_age_seconds: float | None = None,
    fanout: bool = False,
) -> list[str]:
    """Chat Threads that should receive this cron summary.

    An explicit id wins. The default is a single parent: the Principal's
    active chat, otherwise the newest open chat. Online fan-out happens only
    when ``fanout`` is set.
    """
    from system.automation.auth.store import AuthStore

    explicit = (notify_thread_id or "").strip()
    if explicit:
        return [explicit] if _usable_chat(thread_store, explicit) else []

    if not fanout:
        main = thread_store.get_main_thread()
        if main is not None and _usable_chat(thread_store, main.thread_id):
            return [main.thread_id]
        auth = AuthStore(_auth_db_path())
        try:
            active = auth.get_active_thread(owner_ref)
        finally:
            auth.close()
        if active and _usable_chat(thread_store, active):
            return [active]
        chats = thread_store.list_threads(limit=1, kinds=["chat"])
        return [chats[0].thread_id] if chats else []

    auth = AuthStore(_auth_db_path())
    active: str | None = None
    try:
        online = _online_thread_ids(
            auth,
            owner_ref,
            thread_store,
            max_age_seconds=(
                _online_max_age_seconds()
                if max_age_seconds is None
                else max_age_seconds
            ),
        )
        if online:
            return online
        attached = _dedupe_usable(
            thread_store,
            [
                thread_id
                for _ch, _ep, thread_id in auth.list_endpoint_overrides(owner_ref)
            ],
        )
        if attached:
            return attached
        active = auth.get_active_thread(owner_ref)
    finally:
        auth.close()
    if active and _usable_chat(thread_store, active):
        return [active]
    chats = thread_store.list_threads(limit=20, kinds=["chat"])
    if chats:
        return [chats[0].thread_id]
    return []


def resolve_notify_thread_id(
    owner_ref: str,
    thread_store: ThreadStore,
    *,
    notify_thread_id: str | None = None,
) -> str | None:
    """First delivery target. Prefer :func:`resolve_notify_thread_ids`."""
    ids = resolve_notify_thread_ids(
        owner_ref, thread_store, notify_thread_id=notify_thread_id
    )
    return ids[0] if ids else None


def open_cron_child_session(
    *,
    memory_owner: str,
    job_name: str,
    notify_thread_id: str | None = None,
) -> tuple[str, str, str] | None:
    """Open a one-shot cron Thread under the parent chat.

    Returns ``(session_id, parent_thread_id, child_thread_id)``.
    """
    from system.automation.thread_session import make_thread_session_id

    principal = resolve_principal_for_memory_owner(memory_owner)
    if principal is None:
        return None
    owner_ref = _owner_id(principal)
    if not owner_ref:
        return None
    db_path = Path(principal.memory_dir) / "threads.db"
    if not db_path.exists():
        return None
    store = ThreadStore(str(db_path), owner_ref)
    try:
        parents = resolve_notify_thread_ids(
            owner_ref,
            store,
            notify_thread_id=notify_thread_id,
            fanout=False,
        )
        if not parents:
            return None
        parent_id = parents[0]
        child = store.create_thread(
            kind="cron",
            title=job_name,
            parent_thread_id=parent_id,
        )
        return (
            make_thread_session_id(owner_ref, child.thread_id),
            parent_id,
            child.thread_id,
        )
    finally:
        store.close()


_DEFERRED_CRON_ARCHIVE: dict[str, tuple[dict[str, Any], str]] = {}
_deferred_lock = threading.Lock()


def note_cron_child_finished(
    session_id: str, metadata: dict[str, Any] | None, memory_owner: str
) -> None:
    """cron 回合结束。还有后台 bash 时先不归档，等任务通知发完再归档。"""
    sid = (session_id or "").strip()
    md = dict(metadata or {})
    if not sid or not str(md.get("child_thread_id") or "").strip():
        return
    from agent_core.tools.bash_job_notify import session_has_open_jobs

    if session_has_open_jobs(sid):
        with _deferred_lock:
            _DEFERRED_CRON_ARCHIVE[sid] = (md, memory_owner)
        return
    archive_cron_child(md, memory_owner)


def flush_deferred_cron_archive(
    session_id: str, *, ignore_pending_wake: bool = False
) -> None:
    sid = (session_id or "").strip()
    if not sid:
        return
    from agent_core.tools.bash_job_notify import session_has_open_jobs

    if session_has_open_jobs(sid):
        return
    if not ignore_pending_wake:
        try:
            from system.automation.thread_session import pending_wake_inbox

            if pending_wake_inbox(sid):
                return
        except Exception:
            pass
    with _deferred_lock:
        item = _DEFERRED_CRON_ARCHIVE.pop(sid, None)
    if item is None:
        return
    archive_cron_child(item[0], item[1])


def archive_cron_child(metadata: dict[str, Any] | None, memory_owner: str) -> None:
    md = metadata if isinstance(metadata, dict) else {}
    child_id = str(md.get("child_thread_id") or "").strip()
    if not child_id:
        return
    principal = resolve_principal_for_memory_owner(memory_owner)
    if principal is None:
        return
    owner_ref = _owner_id(principal)
    if not owner_ref:
        return
    db_path = Path(principal.memory_dir) / "threads.db"
    if not db_path.exists():
        return
    store = ThreadStore(str(db_path), owner_ref)
    try:
        store.archive_thread(child_id)
    finally:
        store.close()


def append_main_digest_card(
    store: ThreadStore,
    *,
    category: str,
    title: str,
    summary: str,
    bullets: list[str] | tuple[str, ...] = (),
    source_thread_id: str = "",
    source_ref: str = "",
    digest_key: str = "",
    status: str = "finished",
    dedupe_key: str | None = None,
    channel_id: str | None = None,
    touch_updated_at: bool = False,
    append_inbox: bool = True,
    wake: bool = False,
    skip_if_running: bool = True,
) -> dict[str, Any] | None:
    """Append a unified collapsed ``digest_card`` to the owner's main chat Thread.

    Supports ``category`` in ``("topic", "cron", "job", "email", "space")`` so future
    email and opt-in group-chat (``Space``) highlights land in ``主对话`` with the exact
    same schema while keeping ``Space`` storage and retrieval ACL strictly isolated.
    """
    main = store.get_main_thread()
    if main is None:
        chats = store.list_threads(limit=1, kinds=["chat"])
        main = chats[0] if chats else None
    if main is None:
        return None
    clean_cat = str(category or "topic").strip().lower() or "topic"
    clean_title = str(title or "").strip() or "摘要"
    clean_summary = str(summary or "").strip() or clean_title
    clean_bullets = [str(b).strip() for b in bullets if str(b).strip()]
    lines = [clean_summary]
    for b in clean_bullets:
        if b != clean_summary:
            lines.append(f"- {b}")
    rendered = "\n".join(lines)
    payload: dict[str, Any] = {
        "category": clean_cat,
        "title": clean_title,
        "summary": clean_summary,
        "bullets": clean_bullets,
        "status": str(status or "finished").strip() or "finished",
        "source_thread_id": str(source_thread_id or "").strip(),
        "source_ref": str(source_ref or "").strip(),
        "digest_key": str(digest_key or "").strip(),
        "text": rendered,
    }
    inbox_id: int | None = None
    if append_inbox:
        inbox_id = store.append_inbox(
            main.thread_id,
            f"{clean_cat}_digest",
            payload,
            wake=wake,
            dedupe_key=dedupe_key,
        )
    notice_seq = store.append_notice_event(
        main.thread_id,
        kind="digest_card",
        text=rendered,
        payload=payload,
        channel_id=channel_id or clean_cat,
        dedupe_key=dedupe_key,
        touch_updated_at=touch_updated_at,
        skip_if_running=skip_if_running,
    )
    return {
        "thread_id": main.thread_id,
        "inbox_id": inbox_id,
        "notice_seq": notice_seq,
    }


def notify_thread_of_cron_result(
    *,
    memory_owner: str,
    job_name: str,
    result_text: str,
    task_id: str = "",
    wake: bool = False,
    notify_thread_id: str | None = None,
    status: str = "finished",
    fanout: bool = False,
) -> bool:
    """Append a cron summary to each target Thread inbox (silent by default; wake when ``wake=True``)."""
    principal = resolve_principal_for_memory_owner(memory_owner)
    if principal is None:
        logger.debug(
            "cron_thread_notify: no principal for memory_owner=%s", memory_owner
        )
        return False
    owner_ref = _owner_id(principal)
    if not owner_ref:
        return False
    memory_dir = Path(principal.memory_dir)
    db_path = memory_dir / "threads.db"
    if not db_path.exists():
        logger.debug(
            "cron_thread_notify: threads.db missing owner=%s path=%s",
            owner_ref,
            db_path,
        )
        return False
    store = ThreadStore(str(db_path), owner_ref)
    keep_store = False
    try:
        thread_ids = resolve_notify_thread_ids(
            owner_ref,
            store,
            notify_thread_id=notify_thread_id,
            fanout=fanout,
        )
        if not thread_ids:
            logger.debug(
                "cron_thread_notify: no chat thread for owner=%s",
                owner_ref,
            )
            return False
        full_text = (result_text or "").strip()
        # Keep inbox preface bounded so next-turn prompt stays lean, while preserving
        # the full Markdown report (up to 64k safety cap) for the visible cron_result card.
        max_notice_chars = 64_000
        notice_text = (
            full_text[: max_notice_chars - 1] + "…"
            if len(full_text) > max_notice_chars
            else full_text
        )
        inbox_text = full_text[:3999] + "…" if len(full_text) > 4000 else full_text
        status_norm = (status or "finished").strip() or "finished"
        if inbox_text:
            inbox_summary = inbox_text
            notice_summary = notice_text
        elif status_norm == "finished":
            inbox_summary = f"定时任务 {job_name} 已完成"
            notice_summary = inbox_summary
        else:
            inbox_summary = f"定时任务 {job_name} 失败"
            notice_summary = inbox_summary
        wrote = False
        for thread_id in thread_ids:
            dedupe = (
                f"cron:{job_name}:{task_id}:{status_norm}:{thread_id}"
                if task_id
                else None
            )
            inbox_id = store.append_inbox(
                thread_id,
                "cron_job",
                {
                    "job_name": job_name,
                    "task_id": task_id,
                    "status": status_norm,
                    "text": inbox_summary,
                    "memory_owner": memory_owner,
                },
                wake=wake,
                dedupe_key=dedupe,
            )
            wrote = wrote or inbox_id is not None
            if inbox_id is not None and not wake:
                try:
                    store.append_notice_event(
                        thread_id,
                        kind="cron_result",
                        text=notice_summary,
                        payload={
                            "job_name": job_name,
                            "task_id": task_id,
                            "status": status_norm,
                            "text": notice_summary,
                            "memory_owner": memory_owner,
                        },
                        channel_id="cron",
                        dedupe_key=dedupe,
                    )
                except Exception as exc:
                    logger.warning(
                        "cron_thread_notify: notice event append failed owner=%s thread=%s job=%s: %s",
                        owner_ref,
                        thread_id,
                        job_name,
                        exc,
                    )
            logger.info(
                "cron_thread_notify: inbox owner=%s thread=%s job=%s inbox_id=%s",
                owner_ref,
                thread_id,
                job_name,
                inbox_id,
            )
        # Best-effort wake through the global scheduler if the daemon registered it.
        if wake and wrote:
            try:
                from agent_core.tools.bash_job_notify import get_notify_dependencies
                from system.automation.thread_session import (
                    get_thread_store_for,
                    make_thread_session_id,
                    remember_thread_store,
                    wake_thread_inbox_if_pending,
                )

                owner = owner_ref
                factory = get_thread_store_for()
                usable = False
                if factory is not None:
                    try:
                        factory(owner)
                        usable = True
                    except Exception:
                        usable = False
                if not usable:
                    keep_store = remember_thread_store(owner, store)
                deps = get_notify_dependencies()
                for thread_id in thread_ids:
                    wake_thread_inbox_if_pending(
                        make_thread_session_id(owner, thread_id),
                        scheduler=deps.get("scheduler"),
                        core_pool=deps.get("core_pool"),
                    )
            except Exception:
                logger.debug("cron_thread_notify: wake skipped", exc_info=True)
        return wrote
    finally:
        if not keep_store:
            store.close()


def should_notify_thread(metadata: dict[str, Any] | None) -> bool:
    md = metadata if isinstance(metadata, dict) else {}
    if not str(md.get("memory_owner") or "").strip():
        return False
    if "notify_thread" in md:
        return bool(md.get("notify_thread"))
    # Default on when the job is scoped to a real memory owner.
    return True
