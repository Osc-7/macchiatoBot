"""Principal Thread and long-term memory merge maintenance utilities."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .store import ThreadStore

__all__ = [
    "merge_long_term_memory",
    "merge_principal_threads",
]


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
            reviewer = (
                row["approvals_reviewer"]
                if "approvals_reviewer" in src_thread_cols
                else None
            )
            bypass = (
                row["approval_bypass"] if "approval_bypass" in src_thread_cols else None
            )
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
                    tuple(
                        event[column]
                        for column in (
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
                        )
                    ),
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
                    (
                        ckpt["thread_id"],
                        ckpt["upto_seq"],
                        ckpt["payload"],
                        ckpt["created_at"],
                    ),
                )
            src_turn_cols = {
                str(r[1])
                for r in source.execute("PRAGMA table_info(turns)").fetchall()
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
                        (
                            turn["lease_expires_at"]
                            if "lease_expires_at" in src_turn_cols
                            else None
                        ),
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
                    tuple(
                        j[c]
                        for c in (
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
                        )
                    ),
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
    existing = (
        dst_md.read_text(encoding="utf-8", errors="replace") if dst_md.is_file() else ""
    )
    if header in existing:
        return False
    sep = "\n\n" if existing.strip() else ""
    dst_md.write_text(
        f"{existing.rstrip()}{sep}{header}\n\n{src_text}\n", encoding="utf-8"
    )
    return True
