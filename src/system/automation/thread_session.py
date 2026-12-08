"""Helpers for thread-scoped session ids and background inbox delivery.

Session ids for authenticated AgentEndpoint turns look like::

    thread:{owner_ref}:{thread_id}

Background job / subagent completion should append a Thread inbox event for
those sessions instead of racing inject_turn against an in-flight turn.
Legacy session ids keep the inject_turn path.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from agent_core.thread.store import ThreadStore

logger = logging.getLogger(__name__)

_THREAD_PREFIX = "thread:"
_lock = threading.RLock()
_coordinator: Any = None
_store_for: Optional[Callable[[str], ThreadStore]] = None
_remembered_stores: dict[str, ThreadStore] = {}
_session_channels: dict[str, str] = {}
_session_feishu_chat_hints: dict[str, str] = {}
_channels_loaded = False
_channels_path = ""


def parse_thread_session_id(session_id: str) -> tuple[str, str] | None:
    """Return ``(owner_ref, thread_id)`` for ``thread:owner:thread`` ids."""
    sid = (session_id or "").strip()
    if not sid.startswith(_THREAD_PREFIX):
        return None
    rest = sid[len(_THREAD_PREFIX) :]
    owner, sep, thread_id = rest.rpartition(":")
    owner = owner.strip()
    thread_id = thread_id.strip()
    if not sep or not owner or not thread_id:
        return None
    return owner, thread_id


def make_thread_session_id(owner_ref: str, thread_id: str) -> str:
    return f"{_THREAD_PREFIX}{owner_ref}:{thread_id}"


def is_thread_session(session_id: str) -> bool:
    return parse_thread_session_id(session_id) is not None


def set_thread_runtime(
    *,
    coordinator: Any = None,
    store_for: Callable[[str], ThreadStore] | None = None,
) -> None:
    """Bind the daemon ThreadCoordinator / store factory for background delivery."""
    global _coordinator, _store_for
    with _lock:
        if coordinator is not None:
            _coordinator = coordinator
        if store_for is not None:
            _store_for = store_for


def clear_thread_runtime(*, coordinator: Any = None) -> None:
    """Clear daemon Thread runtime bindings when an IPC server stops."""
    global _coordinator, _store_for
    with _lock:
        if coordinator is None or _coordinator is coordinator:
            _coordinator = None
            _store_for = None


def get_thread_coordinator() -> Any:
    with _lock:
        return _coordinator


def remember_thread_store(owner_ref: str, store: ThreadStore) -> bool:
    """Keep one store for an owner when the daemon factory cannot serve it.

    Returns True when ``store`` is the retained connection and must stay open.
    """
    owner = (owner_ref or "").strip()
    if not owner:
        return False
    with _lock:
        current = _remembered_stores.get(owner)
        if current is not None and current is not store:
            return False
        _remembered_stores[owner] = store
        return True


def get_thread_store_for() -> Callable[[str], ThreadStore] | None:
    with _lock:
        return _store_for


def _channel_file() -> Path:
    from system.automation.repositories import _automation_base_dir

    return _automation_base_dir() / "thread_session_channels.json"


def _load_channels_locked() -> None:
    global _channels_loaded, _channels_path
    path = _channel_file()
    path_key = str(path)
    if _channels_loaded and _channels_path == path_key:
        return
    if _channels_path != path_key:
        _session_channels.clear()
    _channels_loaded = True
    _channels_path = path_key
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.debug("thread channel map unreadable", exc_info=True)
        return
    if not isinstance(data, dict):
        return
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, str) and key and value:
            _session_channels.setdefault(key, value)


def _save_channels_locked() -> None:
    path = _channel_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(_session_channels, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception:
        logger.debug("thread channel map write failed", exc_info=True)


def register_thread_session_channel(session_id: str, channel_id: str) -> None:
    sid = (session_id or "").strip()
    channel = (channel_id or "").strip()
    if not sid or not channel:
        return
    with _lock:
        _load_channels_locked()
        if _session_channels.get(sid) == channel:
            return
        _session_channels[sid] = channel
        _save_channels_locked()


def channel_of_thread_session(session_id: str) -> str | None:
    with _lock:
        _load_channels_locked()
        channel = _session_channels.get((session_id or "").strip())
    if not channel:
        return None
    return channel.strip() or None


def resolve_thread_store(owner_ref: str) -> ThreadStore | None:
    factory = get_thread_store_for()
    if factory is not None:
        try:
            return factory(owner_ref)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "thread_session: resolve store failed owner=%s: %s", owner_ref, exc
            )
    with _lock:
        remembered = _remembered_stores.get((owner_ref or "").strip())
    return remembered


def deliver_thread_inbox(
    session_id: str,
    *,
    kind: str,
    payload: dict[str, Any],
    wake: bool = True,
    dedupe_key: str | None = None,
    text: str = "",
) -> bool:
    """Append an inbox event for a thread session.

    Returns True when the session is a thread session and the write succeeded.
    Callers should fall back to inject_turn when this returns False.
    """
    parsed = parse_thread_session_id(session_id)
    if parsed is None:
        return False
    owner_ref, thread_id = parsed
    store = resolve_thread_store(owner_ref)
    if store is None:
        logger.warning(
            "thread_session: no store factory for inbox owner=%s thread=%s",
            owner_ref,
            thread_id,
        )
        return False
    body = dict(payload)
    if text and "text" not in body:
        body["text"] = text
    try:
        inbox_id = store.append_inbox(
            thread_id,
            kind,
            body,
            wake=wake,
            dedupe_key=dedupe_key,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "thread_session: append_inbox failed owner=%s thread=%s: %s",
            owner_ref,
            thread_id,
            exc,
        )
        return False
    logger.info(
        "thread_session: inbox appended owner=%s thread=%s kind=%s inbox_id=%s wake=%s",
        owner_ref,
        thread_id,
        kind,
        inbox_id,
        wake,
    )
    return True


def pending_wake_inbox(session_id: str) -> list[Any]:
    parsed = parse_thread_session_id(session_id)
    if parsed is None:
        return []
    owner_ref, thread_id = parsed
    store = resolve_thread_store(owner_ref)
    if store is None:
        return []
    try:
        state = store.load_state(thread_id)
    except Exception:
        return []
    return [item for item in state.pending_inbox if bool(getattr(item, "wake", False))]


# Wake turns must not repeat the inbox body. prepare_turn drains pending
# inbox and prepends format_inbox_preface exactly once.
INBOX_WAKE_CUE = "有待处理后台事件，请阅读收件箱并处理。"


def is_internal_inbox_wake_event(event: Any) -> bool:
    """Return True for synthetic user_input events created to trigger an inbox wake.

    These events stay in ThreadStore so ContextBuilder keeps alternating user/assistant
    roles for the LLM, while user-facing history/title/digest views omit them so
    frontends do not render fake user bubbles.
    """
    payload = getattr(event, "payload", None)
    if isinstance(payload, dict) and payload.get("inbox_wake"):
        return True
    text = str(
        getattr(event, "text", "")
        or (payload.get("text") if isinstance(payload, dict) else "")
        or (payload.get("content") if isinstance(payload, dict) else "")
        or ""
    ).strip()
    return text == INBOX_WAKE_CUE


def format_inbox_preface(items: list[Any]) -> str:
    """Render pending inbox items as a system preface for prepare_turn."""
    if not items:
        return ""
    lines = ["[后台事件]"]
    for item in items:
        kind = str(getattr(item, "kind", "") or "")
        payload = getattr(item, "payload", None)
        if not isinstance(payload, dict):
            payload = {}
        if kind in ("topic_digest", "email_digest", "space_digest", "job_digest", "cron_digest"):
            title = str(payload.get("title") or payload.get("source_thread_id") or "摘要").strip()
            summary = str(payload.get("summary") or payload.get("text") or "").strip()
            bullets = payload.get("bullets")
            bullet_str = ""
            if isinstance(bullets, list):
                cleaned = [str(b).strip() for b in bullets if str(b).strip()]
                if cleaned:
                    bullet_str = "；".join(cleaned[:3])
            status = str(payload.get("status") or "").strip()
            if kind == "topic_digest":
                tag = "话题归档结论" if status == "archived" else "话题阶段结论"
            else:
                tag = {
                    "email_digest": "邮件摘要",
                    "space_digest": "群聊摘要",
                    "job_digest": "后台任务摘要",
                    "cron_digest": "定时任务摘要",
                }.get(kind, "摘要")
            body = f"{summary}（{bullet_str}）" if (summary and bullet_str and bullet_str != summary) else (summary or bullet_str)
            lines.append(f"- [{tag}] {title}: {body}" if body else f"- [{tag}] {title}")
            continue
        text = str(payload.get("text") or "").strip()
        job_id = str(
            payload.get("job_id")
            or payload.get("work_item_id")
            or payload.get("job_name")
            or payload.get("subagent_id")
            or payload.get("sender_session")
            or ""
        ).strip()
        status = str(payload.get("status") or payload.get("message_type") or "").strip()
        bits = [kind]
        if job_id:
            bits.append(f"job={job_id}")
        if status:
            bits.append(f"status={status}")
        head = " ".join(bits)
        if text:
            lines.append(f"- {head}: {text}")
        else:
            lines.append(f"- {head}")
    return "\n".join(lines)


def begin_injected_thread_turn(
    store: Any,
    thread_id: str,
    text: str,
    *,
    source: str = "system",
    frontend_id: str = "",
) -> tuple[Any, int]:
    """Open a system turn for an inbox wake that did not come through Endpoint."""
    from agent_core.thread.models import TurnInput

    record = store.enqueue_turn(
        thread_id,
        TurnInput(
            text=text,
            metadata={"source": source or "system", "frontend_id": frontend_id},
        ),
        kind="system",
        channel_id=source or None,
    )
    base_seq = store.start_turn(thread_id, record.turn_id)
    return record, int(base_seq)


def register_thread_feishu_chat_hint(session_id: str, chat_id: str) -> None:
    sid = (session_id or "").strip()
    cid = (chat_id or "").strip()
    if not sid or not cid:
        return
    with _lock:
        _session_feishu_chat_hints[sid] = cid


def feishu_chat_hint_for_thread_session(session_id: str) -> str | None:
    with _lock:
        cid = _session_feishu_chat_hints.get((session_id or "").strip())
    return cid or None


def wake_thread_inbox_if_pending(
    session_id: str,
    *,
    scheduler: Any = None,
    core_pool: Any = None,
    chat_id_hint: str | None = None,
) -> bool:
    """If a thread session has wakeable inbox items, schedule a serialized wake turn.

    Production path: delegates to ``ThreadCoordinator.schedule_inbox_wake`` so
    user turns and inbox-wake turns NEVER race on ``commit_turn()`` / ``base_seq``.
    Fallback path (standalone tests without a Coordinator wake runner): injects
    via ``scheduler.inject_turn`` only when both Coordinator and Scheduler are idle.
    """
    sid = (session_id or "").strip()
    parsed = parse_thread_session_id(sid)
    if parsed is None:
        return False
    owner_ref, thread_id = parsed
    if chat_id_hint:
        register_thread_feishu_chat_hint(sid, chat_id_hint)
    pending = pending_wake_inbox(sid)
    if not pending:
        return False

    coordinator = get_thread_coordinator()
    if coordinator is not None and callable(
        getattr(coordinator, "has_wake_runner", None)
    ) and coordinator.has_wake_runner():
        store = resolve_thread_store(owner_ref)
        if store is None:
            return False
        scheduled = bool(coordinator.schedule_inbox_wake(store, thread_id))
        if scheduled:
            logger.info(
                "thread_session: inbox wake scheduled via coordinator session=%s pending=%d",
                sid,
                len(pending),
            )
        return scheduled

    # Standalone fallback when no coordinator wake runner is registered.
    if coordinator is not None:
        if coordinator.is_running(thread_id) or coordinator.queued_count(thread_id) > 0:
            return False
    if scheduler is None:
        return False
    cnt_fn = getattr(scheduler, "session_inflight_request_count", None)
    inflight = 0
    if callable(cnt_fn):
        try:
            inflight = int(cnt_fn(sid))
        except (TypeError, ValueError):
            inflight = 0
    if inflight > 0:
        return False
    text = INBOX_WAKE_CUE
    if not text:
        return False
    from agent_core.kernel_interface.action import KernelRequest
    from agent_core.tools.bash_job_notify import build_feishu_inject_metadata

    inject_md: dict[str, Any] = {
        "source": channel_of_thread_session(sid) or "cli",
        "user_id": owner_ref,
        "inbox_wake": True,
    }
    feishu_md = build_feishu_inject_metadata(
        sid,
        core_pool,
        chat_id_hint=chat_id_hint or feishu_chat_hint_for_thread_session(sid),
        markdown_header_title="后台事件",
    )
    if feishu_md:
        inject_md.update(feishu_md)
    request = KernelRequest.create(
        text=text,
        session_id=sid,
        frontend_id="thread_inbox",
        priority=-1,
        metadata=inject_md,
    )
    try:
        scheduler.inject_turn(request)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "thread_session: inbox wake inject failed session=%s: %s", sid, exc
        )
        return False
    logger.info(
        "thread_session: inbox wake injected session=%s pending=%d",
        sid,
        len(pending),
    )
    return True
