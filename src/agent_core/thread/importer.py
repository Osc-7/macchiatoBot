"""Import legacy source/user memory directories into Principal and Thread rows."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import NewEvent, ThreadCheckpoint, TurnInput
from .store import ThreadStore

DEFAULT_MIGRATE_SOURCES: tuple[str, ...] = ("cli", "feishu", "dsh")


@dataclass
class ImportReport:
    principals: list[str] = field(default_factory=list)
    threads: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    dry_run: bool = False


def migrate_memory_base(
    memory_base: str | Path,
    auth_store: Any,
    *,
    dry_run: bool = False,
    allowed_sources: tuple[str, ...] | list[str] | None = DEFAULT_MIGRATE_SOURCES,
) -> ImportReport:
    """Import ``data/memory/{source}/{user_id}`` trees.

    By default only imports interactive channel sources (``cli``, ``feishu``,
    ``dsh``) and skips ephemeral ``subagent``/``cron``/``shuiyuan`` trees and
    flag-like garbage directories (e.g. ``--help``).
    """
    report = ImportReport(dry_run=dry_run)
    base = Path(memory_base)
    if not base.is_dir():
        return report
    allowed = (
        {str(s).strip() for s in allowed_sources if str(s).strip()}
        if allowed_sources is not None
        else None
    )
    for source_dir in sorted(path for path in base.iterdir() if path.is_dir()):
        if source_dir.name.startswith("."):
            continue
        if allowed is not None and source_dir.name not in allowed:
            report.skipped.append(str(source_dir))
            continue
        for user_dir in sorted(path for path in source_dir.iterdir() if path.is_dir()):
            if user_dir.name.startswith((".", "-")):
                report.skipped.append(str(user_dir))
                continue
            imported = import_owner_dir(
                auth_store,
                source=source_dir.name,
                user_id=user_dir.name,
                owner_dir=user_dir,
                dry_run=dry_run,
            )
            if imported is None:
                report.skipped.append(str(user_dir))
                continue
            report.principals.append(imported[0])
            report.threads.extend(imported[1])
    return report


def _external_id_for_legacy(source: str, user_id: str) -> str:
    if source != "cli":
        return user_id
    if user_id == "root":
        return "local:0"
    if user_id.startswith("local:"):
        return user_id
    return f"local:{user_id}"


def import_owner_dir(
    auth_store: Any,
    *,
    source: str,
    user_id: str,
    owner_dir: Path,
    dry_run: bool = False,
) -> tuple[str, list[str]] | None:
    owner_dir = _prefer_live_memory_dir(source, user_id, owner_dir)
    history = owner_dir / "chat_history.db"
    checkpoint = owner_dir / "checkpoint.json"
    if not history.exists() and not checkpoint.exists() and not (owner_dir / "threads.db").exists():
        return None
    if dry_run:
        return (f"dry:{source}:{user_id}", _session_ids(history))
    is_group = source == "feishu" and (
        user_id.startswith("chat_") or user_id.startswith("oc_")
    )
    external_id = _external_id_for_legacy(source, user_id)
    if is_group:
        space = auth_store.ensure_space(
            channel_id="feishu",
            external_id=user_id,
            memory_dir=str(owner_dir),
        )
        owner_ref = space.space_id
        principal_id = owner_ref
    else:
        from agent_core.bash_os_user import canonical_principal_os_user

        principal = auth_store.ensure_principal(
            display_name=f"{source}:{user_id}",
            os_user=None,
            memory_dir=str(owner_dir),
            legacy_key=f"{source}:{user_id}",
        )
        principal_id = principal.principal_id
        auth_store.set_principal_os_user(
            principal_id, canonical_principal_os_user(principal_id)
        )
        owner_ref = principal.principal_id
        if source in {"cli", "feishu", "dsh"}:
            auth_store.bind_login(
                principal_id=principal_id,
                channel_id=source,
                external_id=external_id,
            )
        if str(getattr(principal, "memory_dir", "")) != str(owner_dir):
            _update_principal_memory_dir(auth_store, principal_id, str(owner_dir))
    store = ThreadStore(str(owner_dir / "threads.db"), owner_ref=owner_ref)
    thread_ids: list[str] = []
    try:
        for session_id, rows in _messages_by_session(history).items():
            thread_kind = _thread_kind_for_legacy_session(session_id)
            thread = store.get_thread_by_legacy(session_id) or store.create_thread(
                legacy_session_id=session_id,
                title=session_id,
                kind=thread_kind,
            )
            if store.load_state(thread.thread_id).thread.head_seq == 0 and rows:
                _commit_legacy_rows(store, thread.thread_id, rows, channel_id=source)
            if thread_kind != "chat":
                store.archive_thread(thread.thread_id)
            thread_ids.append(thread.thread_id)
        _apply_checkpoint(store, checkpoint, thread_ids)
        _bind_channel_home(
            auth_store,
            store,
            history,
            owner_ref=owner_ref,
            principal_id=principal_id,
            source=source,
            user_id=user_id,
            external_id=external_id,
        )
    finally:
        store.close()
    return principal_id, thread_ids


def merge_principal_threads(
    source_db: str | Path,
    target_db: str | Path,
    *,
    source_owner: str,
    target_owner: str,
) -> int:
    """Copy Thread rows (threads, events, FTS, checkpoints, turns, journal, inbox) into target."""
    src_path = Path(source_db)
    dst_path = Path(target_db)
    if not src_path.is_file():
        return 0
    # Ensure target schema (including FTS trigram & runtime pref columns) is initialized.
    init_store = ThreadStore(str(dst_path), target_owner)
    init_store.close()

    if src_path.resolve() == dst_path.resolve():
        conn = sqlite3.connect(str(dst_path), timeout=30.0)
        try:
            cur = conn.execute(
                "UPDATE threads SET owner_ref=? WHERE owner_ref=?",
                (target_owner, source_owner),
            )
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()

    source = sqlite3.connect(str(src_path), timeout=30.0)
    target = sqlite3.connect(str(dst_path), timeout=30.0)
    source.row_factory = sqlite3.Row
    try:
        src_thread_cols = {
            str(r[1]) for r in source.execute("PRAGMA table_info(threads)").fetchall()
        }
        rows = source.execute(
            "SELECT * FROM threads WHERE owner_ref=?",
            (source_owner,),
        ).fetchall()
        copied = 0
        for row in rows:
            tid = str(row["thread_id"])
            exists = target.execute(
                "SELECT 1 FROM threads WHERE thread_id=?",
                (tid,),
            ).fetchone()
            if exists:
                continue
            legacy_sid = row["legacy_session_id"]
            if legacy_sid:
                legacy_conflict = target.execute(
                    "SELECT 1 FROM threads WHERE legacy_session_id=?",
                    (legacy_sid,),
                ).fetchone()
                if legacy_conflict:
                    legacy_sid = None
            reviewer = row["approvals_reviewer"] if "approvals_reviewer" in src_thread_cols else None
            bypass = row["approval_bypass"] if "approval_bypass" in src_thread_cols else None
            target.execute(
                """
                INSERT INTO threads
                    (thread_id, owner_ref, kind, parent_thread_id, title, head_seq,
                     last_turn_id, status, legacy_session_id, created_at, updated_at,
                     approvals_reviewer, approval_bypass)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    target_owner,
                    row["kind"],
                    row["parent_thread_id"],
                    row["title"],
                    row["head_seq"],
                    row["last_turn_id"],
                    row["status"],
                    legacy_sid,
                    row["created_at"],
                    row["updated_at"],
                    reviewer,
                    bypass,
                ),
            )
            events = source.execute(
                "SELECT * FROM events WHERE thread_id=? ORDER BY seq",
                (tid,),
            ).fetchall()
            for event in events:
                target.execute(
                    """
                    INSERT OR IGNORE INTO events
                        (thread_id, seq, turn_id, kind, role, text, payload, channel_id,
                         endpoint_id, author_ref, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    tuple(event[column] for column in (
                        "thread_id",
                        "seq",
                        "turn_id",
                        "kind",
                        "role",
                        "text",
                        "payload",
                        "channel_id",
                        "endpoint_id",
                        "author_ref",
                        "created_at",
                    )),
                )
                target.execute(
                    """
                    INSERT INTO events_fts
                        (text, thread_id, event_seq, created_at, channel_id, role, kind)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event["text"],
                        event["thread_id"],
                        event["seq"],
                        event["created_at"],
                        event["channel_id"],
                        event["role"],
                        event["kind"],
                    ),
                )
            for ckpt in source.execute(
                "SELECT * FROM checkpoints WHERE thread_id=?", (tid,)
            ).fetchall():
                target.execute(
                    """
                    INSERT OR REPLACE INTO checkpoints(thread_id, upto_seq, payload, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (ckpt["thread_id"], ckpt["upto_seq"], ckpt["payload"], ckpt["created_at"]),
                )
            src_turn_cols = {
                str(r[1]) for r in source.execute("PRAGMA table_info(turns)").fetchall()
            }
            for turn in source.execute(
                "SELECT * FROM turns WHERE thread_id=?", (tid,)
            ).fetchall():
                target.execute(
                    """
                    INSERT OR IGNORE INTO turns
                        (thread_id, turn_id, kind, status, base_seq, input_ref,
                         channel_id, endpoint_id, author_ref, error,
                         created_at, started_at, finished_at, lease_owner, lease_expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        turn["thread_id"],
                        turn["turn_id"],
                        turn["kind"],
                        turn["status"],
                        turn["base_seq"],
                        turn["input_ref"],
                        turn["channel_id"],
                        turn["endpoint_id"],
                        turn["author_ref"],
                        turn["error"],
                        turn["created_at"],
                        turn["started_at"],
                        turn["finished_at"],
                        turn["lease_owner"] if "lease_owner" in src_turn_cols else None,
                        turn["lease_expires_at"] if "lease_expires_at" in src_turn_cols else None,
                    ),
                )
            for j in source.execute(
                "SELECT * FROM tool_journal WHERE thread_id=?", (tid,)
            ).fetchall():
                target.execute(
                    """
                    INSERT OR IGNORE INTO tool_journal
                        (thread_id, turn_id, call_index, tool_name, args_hash,
                         side_effect, status, result_summary, result_ref, created_at, finished_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    tuple(j[c] for c in (
                        "thread_id",
                        "turn_id",
                        "call_index",
                        "tool_name",
                        "args_hash",
                        "side_effect",
                        "status",
                        "result_summary",
                        "result_ref",
                        "created_at",
                        "finished_at",
                    )),
                )
            for inbox in source.execute(
                "SELECT * FROM inbox WHERE thread_id=? ORDER BY inbox_id", (tid,)
            ).fetchall():
                target.execute(
                    """
                    INSERT OR IGNORE INTO inbox
                        (thread_id, kind, payload, wake, dedupe_key, consumed_turn_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        inbox["thread_id"],
                        inbox["kind"],
                        inbox["payload"],
                        inbox["wake"],
                        inbox["dedupe_key"],
                        inbox["consumed_turn_id"],
                        inbox["created_at"],
                    ),
                )
            copied += 1
        target.commit()
        return copied
    finally:
        source.close()
        target.close()


def merge_long_term_memory(
    source_memory_dir: str | Path,
    target_memory_dir: str | Path,
    *,
    source_label: str,
) -> bool:
    """Append source ``long_term/MEMORY.md`` into target by section (no semantic merge)."""
    src_md = Path(source_memory_dir) / "long_term" / "MEMORY.md"
    if not src_md.is_file():
        return False
    src_text = src_md.read_text(encoding="utf-8", errors="replace").strip()
    if not src_text:
        return False
    dst_md = Path(target_memory_dir) / "long_term" / "MEMORY.md"
    if src_md.resolve() == dst_md.resolve():
        return False
    dst_md.parent.mkdir(parents=True, exist_ok=True)
    header = f"## Merged from {source_label}"
    existing = dst_md.read_text(encoding="utf-8", errors="replace") if dst_md.is_file() else ""
    if header in existing:
        return False
    sep = "\n\n" if existing.strip() else ""
    dst_md.write_text(f"{existing.rstrip()}{sep}{header}\n\n{src_text}\n", encoding="utf-8")
    return True


def _prefer_live_memory_dir(source: str, user_id: str, owner_dir: Path) -> Path:
    """If OS-home memory has the live history, import that tree instead of a stale copy."""
    try:
        from agent_core.agent.memory_paths import (
            _resolve_os_home_memory_owner_dir,
            _should_use_os_home_layout,
        )
        from agent_core.config import get_config

        cfg = get_config()
        if not _should_use_os_home_layout(cfg, source=source, user_id=user_id):
            return owner_dir
        base = Path(cfg.memory.memory_base_dir or "./data/memory").resolve()
        current = owner_dir.resolve()
        if current != base and base not in current.parents:
            return owner_dir
        home = _resolve_os_home_memory_owner_dir(cfg, source=source, user_id=user_id)
    except Exception:
        return owner_dir
    try:
        if home.resolve() == owner_dir.resolve():
            return owner_dir
    except OSError:
        return owner_dir
    if (home / "chat_history.db").exists() or (home / "threads.db").exists():
        return home
    return owner_dir


def _update_principal_memory_dir(auth_store: Any, principal_id: str, memory_dir: str) -> None:
    writer = getattr(auth_store, "_write", None)
    if writer is None:
        return
    with writer() as cur:
        cur.execute(
            "UPDATE principals SET memory_dir=? WHERE principal_id=?",
            (memory_dir, principal_id),
        )


def _bind_channel_home(
    auth_store: Any,
    store: ThreadStore,
    history: Path,
    *,
    owner_ref: str,
    principal_id: str,
    source: str,
    user_id: str,
    external_id: str,
) -> None:
    """Point this channel at its newest human session. Do not collapse other Threads."""
    legacy = _newest_human_session(history, source=source)
    thread = store.get_thread_by_legacy(legacy) if legacy else None
    if thread is None:
        chats = store.list_threads(limit=1, kinds=["chat"])
        thread_id = chats[0].thread_id if chats else None
    else:
        thread_id = thread.thread_id
    if not thread_id:
        return
    if source in {"cli", "feishu", "dsh"} and external_id:
        auth_store.set_endpoint_override(principal_id, source, external_id, thread_id)
    auth_store.set_active_thread(owner_ref, thread_id)


def _newest_human_session(history: Path, *, source: str) -> str | None:
    if not history.exists():
        return None
    conn = sqlite3.connect(str(history))
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "messages" not in tables:
            return None
        prefix = "feishu:user:" if source == "feishu" else f"{source}:"
        row = conn.execute(
            """
            SELECT session_id FROM messages
            WHERE session_id LIKE ? AND session_id NOT LIKE 'cron:%'
              AND session_id NOT LIKE 'thread:%'
            GROUP BY session_id
            ORDER BY MAX(timestamp) DESC
            LIMIT 1
            """,
            (prefix + "%",),
        ).fetchone()
        if row is None and source == "feishu":
            row = conn.execute(
                """
                SELECT session_id FROM messages
                WHERE session_id LIKE 'feishu:%' AND session_id NOT LIKE 'cron:%'
                  AND session_id NOT LIKE 'thread:%'
                GROUP BY session_id
                ORDER BY MAX(timestamp) DESC
                LIMIT 1
                """
            ).fetchone()
        return str(row[0]) if row else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _thread_kind_for_legacy_session(session_id: str) -> str:
    """Map old session ids onto Thread kinds.

    Everyday human chats stay ``chat``. Cron / automation sessions become
    ``cron`` so they do not clutter the default conversation list.
    """
    sid = str(session_id or "").strip()
    if sid.startswith("cron:") or ":cron:" in sid:
        return "cron"
    if sid.startswith(("sub:", "job:", "automation:")):
        return "system"
    return "chat"


def _session_ids(history: Path) -> list[str]:
    return list(_messages_by_session(history))


def _messages_by_session(history: Path) -> dict[str, list[sqlite3.Row]]:
    if not history.exists():
        return {}
    conn = sqlite3.connect(str(history))
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "messages" not in tables:
            return {}
        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in conn.execute("SELECT * FROM messages ORDER BY id"):
            grouped.setdefault(str(row["session_id"]), []).append(row)
        return grouped
    finally:
        conn.close()


def _commit_legacy_rows(
    store: ThreadStore, thread_id: str, rows: list[sqlite3.Row], *, channel_id: str
) -> None:
    events: list[NewEvent] = []
    messages: list[dict[str, Any]] = []
    for row in rows:
        role = str(row["role"])
        content = str(row["content"] or "")
        kind = {
            "user": "user_input",
            "assistant": "assistant_message",
            "tool": "tool_result",
        }.get(role, "message")
        events.append(
            NewEvent(
                kind=kind,
                role=role,
                text=content,
                payload={"text": content, "tool_name": row["tool_name"]},
                channel_id=channel_id,
            )
        )
        messages.append({"role": role, "content": content})
    turn = store.enqueue_turn(
        thread_id, TurnInput(text="legacy import"), kind="system", channel_id=channel_id
    )
    base_seq = store.start_turn(thread_id, turn.turn_id)
    store.commit_turn(
        thread_id,
        turn.turn_id,
        base_seq=base_seq,
        events=events,
        checkpoint=ThreadCheckpoint(
            thread_id=thread_id, recent_messages=messages[-40:]
        ),
    )


def _apply_checkpoint(
    store: ThreadStore, path: Path, thread_ids: list[str]
) -> None:
    if not path.exists() or not thread_ids:
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    session_id = str(data.get("session_id") or "")
    thread = store.get_thread_by_legacy(session_id) if session_id else None
    if thread is None:
        thread = store.get_thread(thread_ids[0])
    if thread is None:
        return
    goals = data.get("active_goals") if isinstance(data.get("active_goals"), list) else []
    state = store.load_state(thread.thread_id)
    checkpoint = ThreadCheckpoint(
        thread_id=thread.thread_id,
        upto_seq=state.thread.head_seq,
        turn_count=int(data.get("turn_count") or state.checkpoint.turn_count),
        compression_round=int(data.get("compression_round") or 0),
        running_summary=data.get("running_summary"),
        recent_messages=list(data.get("recent_messages") or state.checkpoint.recent_messages),
        active_goals=[item for item in goals if isinstance(item, dict)],
        preferred_llm_provider=(
            str(data.get("preferred_llm_provider")).strip() or None
            if data.get("preferred_llm_provider")
            else None
        ),
        token_usage={
            str(key): int(value)
            for key, value in dict(data.get("token_usage") or {}).items()
            if isinstance(value, int)
        },
    )
    turn = store.enqueue_turn(thread.thread_id, TurnInput(text="checkpoint"), kind="system")
    base_seq = store.start_turn(thread.thread_id, turn.turn_id)
    store.commit_turn(
        thread.thread_id,
        turn.turn_id,
        base_seq=base_seq,
        events=[
            NewEvent(
                kind="goal_update",
                role="system",
                text="",
                payload={"active_goals": checkpoint.active_goals},
            )
        ],
        checkpoint=checkpoint,
    )
