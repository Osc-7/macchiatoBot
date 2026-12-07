"""SQLite-backed append-only Thread storage.

Each ``ThreadStore`` owns one database. Writes are serialized with a process
lock and use ``BEGIN IMMEDIATE`` so turn commits have a clear compare-and-swap
boundary even when readers are active.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .models import (
    InboxItem,
    JournalEntry,
    JournalKey,
    LiveStateItem,
    NewEvent,
    RecoveryReport,
    SearchHit,
    ThreadCheckpoint,
    ThreadConflict,
    ThreadEvent,
    ThreadMeta,
    ThreadState,
    ThreadSummary,
    TurnInput,
    TurnRecord,
    TurnStatus,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
    )


class ThreadStore:
    """Persist threads, turns, events, checkpoints, inbox items and journals."""

    def __init__(self, db_path: str, owner_ref: str) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self.owner_ref = str(owner_ref).strip()
        if not self.owner_ref:
            raise ValueError("owner_ref 不能为空")
        self._conn: sqlite3.Connection | None = None
        self._read_local = threading.local()
        self._read_conns: list[sqlite3.Connection] = []
        self._lock = threading.RLock()
        self._ensure_schema()

    @property
    def db_path(self) -> Path:
        """Path to the underlying ``threads.db`` SQLite file."""
        return self._path

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(
                str(self._path), check_same_thread=False, timeout=30.0
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA foreign_keys=ON")
        return self._conn

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            try:
                yield cur
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()

    def _get_read_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._read_local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                str(self._path), check_same_thread=False, timeout=30.0
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            self._read_local.conn = conn
            with self._lock:
                self._read_conns.append(conn)
        return conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Cursor]:
        cur = self._get_read_conn().cursor()
        try:
            yield cur
        finally:
            cur.close()

    @staticmethod
    def _ensure_thread_columns(conn: sqlite3.Connection) -> None:
        cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(threads)")}
        if "approvals_reviewer" not in cols:
            conn.execute("ALTER TABLE threads ADD COLUMN approvals_reviewer TEXT")
        if "approval_bypass" not in cols:
            conn.execute("ALTER TABLE threads ADD COLUMN approval_bypass INTEGER")

    def _ensure_fts_trigram(self, conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='events_fts'"
        ).fetchone()
        sql = str(row[0] or "") if row is not None else ""
        if "trigram" in sql:
            return
        conn.execute("DROP TABLE IF EXISTS events_fts")
        conn.execute(
            """
            CREATE VIRTUAL TABLE events_fts USING fts5(
                text,
                thread_id UNINDEXED,
                event_seq UNINDEXED,
                created_at UNINDEXED,
                channel_id UNINDEXED,
                role UNINDEXED,
                kind UNINDEXED,
                tokenize='trigram'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO events_fts(text, thread_id, event_seq, created_at, channel_id, role, kind)
            SELECT text, thread_id, seq, created_at, channel_id, role, kind FROM events
            """
        )

    def _ensure_schema(self) -> None:
        with self._lock:
            conn = self._get_conn()
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS threads (
                    thread_id TEXT PRIMARY KEY,
                    owner_ref TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'chat',
                    parent_thread_id TEXT,
                    title TEXT,
                    head_seq INTEGER NOT NULL DEFAULT 0,
                    last_turn_id INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'open',
                    legacy_session_id TEXT UNIQUE,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_threads_owner_updated
                    ON threads(owner_ref, updated_at DESC);
            """)
            self._ensure_thread_columns(conn)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    thread_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    turn_id INTEGER,
                    kind TEXT NOT NULL,
                    role TEXT,
                    text TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL,
                    channel_id TEXT,
                    endpoint_id TEXT,
                    author_ref TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(thread_id, seq)
                );
                CREATE INDEX IF NOT EXISTS idx_events_thread_turn
                    ON events(thread_id, turn_id, seq);
                CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
                    text,
                    thread_id UNINDEXED,
                    event_seq UNINDEXED,
                    created_at UNINDEXED,
                    channel_id UNINDEXED,
                    role UNINDEXED,
                    kind UNINDEXED,
                    tokenize='trigram'
                );
                CREATE TABLE IF NOT EXISTS turns (
                    thread_id TEXT NOT NULL,
                    turn_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    base_seq INTEGER,
                    input_ref TEXT NOT NULL,
                    channel_id TEXT,
                    endpoint_id TEXT,
                    author_ref TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    PRIMARY KEY(thread_id, turn_id)
                );
                CREATE INDEX IF NOT EXISTS idx_turns_status
                    ON turns(status, created_at);
                CREATE TABLE IF NOT EXISTS checkpoints (
                    thread_id TEXT NOT NULL,
                    upto_seq INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(thread_id, upto_seq)
                );
                CREATE TABLE IF NOT EXISTS tool_journal (
                    thread_id TEXT NOT NULL,
                    turn_id INTEGER NOT NULL,
                    call_index INTEGER NOT NULL,
                    tool_name TEXT NOT NULL,
                    args_hash TEXT NOT NULL,
                    side_effect INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    result_summary TEXT,
                    result_ref TEXT,
                    created_at TEXT NOT NULL,
                    finished_at TEXT,
                    PRIMARY KEY(thread_id, turn_id, call_index)
                );
                CREATE TABLE IF NOT EXISTS inbox (
                    thread_id TEXT NOT NULL,
                    inbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    wake INTEGER NOT NULL DEFAULT 0,
                    dedupe_key TEXT UNIQUE,
                    consumed_turn_id INTEGER,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_inbox_pending
                    ON inbox(thread_id, consumed_turn_id, inbox_id);
                CREATE TABLE IF NOT EXISTS live_state_items (
                    owner_ref TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    category TEXT NOT NULL,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    source_thread_id TEXT NOT NULL,
                    source_event_seq INTEGER NOT NULL DEFAULT 0,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT,
                    PRIMARY KEY(owner_ref, item_key)
                );
                CREATE INDEX IF NOT EXISTS idx_live_state_owner_version
                    ON live_state_items(owner_ref, version DESC);
                CREATE TABLE IF NOT EXISTS live_state_meta (
                    owner_ref TEXT PRIMARY KEY,
                    version INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                """)
            self._ensure_column(conn, "turns", "lease_owner", "TEXT")
            self._ensure_column(conn, "turns", "lease_expires_at", "TEXT")
            self._ensure_column(conn, "threads", "meta_json", "TEXT NOT NULL DEFAULT '{}'")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_threads_parent "
                "ON threads(owner_ref, parent_thread_id, updated_at DESC)"
            )
            self._ensure_fts_trigram(conn)
            conn.commit()

    @staticmethod
    def _ensure_column(
        conn: sqlite3.Connection, table: str, column: str, declaration: str
    ) -> None:
        cur = conn.execute(f"PRAGMA table_info({table})")
        cols = {str(row[1]) for row in cur.fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    @staticmethod
    def _new_thread_id() -> str:
        return f"t_{uuid.uuid4().hex}"

    def create_thread(
        self,
        *,
        kind: str = "chat",
        title: str | None = None,
        parent_thread_id: str | None = None,
        legacy_session_id: str | None = None,
        thread_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> ThreadMeta:
        thread_id = str(thread_id or self._new_thread_id())
        now = _now()
        meta_blob = _json(dict(meta or {}))
        with self._write() as cur:
            cur.execute(
                """
                INSERT INTO threads
                    (thread_id, owner_ref, kind, parent_thread_id, title, meta_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    self.owner_ref,
                    kind,
                    parent_thread_id,
                    title,
                    meta_blob,
                    now,
                    now,
                ),
            )
            if legacy_session_id is not None:
                cur.execute(
                    "UPDATE threads SET legacy_session_id=? WHERE thread_id=?",
                    (legacy_session_id, thread_id),
                )
        return self.get_thread(thread_id)  # type: ignore[return-value]

    def open_child_thread(
        self,
        *,
        parent_thread_id: str,
        kind: str = "job",
        legacy_key: str,
        title: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> ThreadMeta:
        """Idempotently open a child Thread (subagent/job/cron) under ``parent_thread_id``."""
        legacy = str(legacy_key or "").strip()
        now = _now()
        meta_blob = _json(dict(meta or {}))
        with self._write() as cur:
            if legacy:
                row = cur.execute(
                    "SELECT * FROM threads WHERE legacy_session_id=? AND owner_ref=?",
                    (legacy, self.owner_ref),
                ).fetchone()
                if row is not None:
                    return self._thread(row)
            thread_id = f"t_{uuid.uuid4().hex}"
            cur.execute(
                """
                INSERT INTO threads(
                    thread_id, owner_ref, kind, title, status, head_seq,
                    meta_json, created_at, updated_at, parent_thread_id, legacy_session_id
                ) VALUES (?, ?, ?, ?, 'open', 0, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    self.owner_ref,
                    kind,
                    (title or legacy or kind).strip() or kind,
                    meta_blob,
                    now,
                    now,
                    parent_thread_id,
                    legacy or None,
                ),
            )
            created_row = cur.execute(
                "SELECT * FROM threads WHERE thread_id=?", (thread_id,)
            ).fetchone()
            return self._thread(created_row)

    def update_thread_meta(
        self,
        thread_id: str,
        patch: dict[str, Any],
        *,
        replace: bool = False,
        touch_updated_at: bool = True,
    ) -> ThreadMeta:
        """Atomically merge (or replace) ``meta_json`` on an owned Thread."""
        now = _now()
        with self._write() as cur:
            row = self._thread_for_cursor(cur, thread_id)
            if replace:
                merged = dict(patch or {})
            else:
                merged = dict(row.meta)
                merged.update(patch or {})
            next_updated = now if touch_updated_at else row.updated_at
            cur.execute(
                "UPDATE threads SET meta_json=?, updated_at=? WHERE thread_id=? AND owner_ref=?",
                (_json(merged), next_updated, thread_id, self.owner_ref),
            )
            updated = cur.execute(
                "SELECT * FROM threads WHERE thread_id=? AND owner_ref=?",
                (thread_id, self.owner_ref),
            ).fetchone()
            return self._thread(updated)

    def rename_thread(
        self,
        thread_id: str,
        title: str,
        *,
        lock: bool | None = None,
        touch_updated_at: bool = True,
        only_if_unlocked: bool = False,
    ) -> ThreadMeta:
        """Update the display title of an owned Thread.

        - ``lock=True`` sets ``meta["title_locked"] = True`` (manual rename).
        - ``lock=False`` removes ``meta["title_locked"]``.
        - ``lock=None`` preserves existing ``meta_json``.
        - ``touch_updated_at=False`` keeps ``updated_at`` untouched so renaming
          or background auto-naming does not reorder chronological lists.
        - ``only_if_unlocked=True`` atomically skips the update if the thread
          already has ``meta["title_locked"]`` truthy.
        """
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("title 不能为空")
        now = _now()
        with self._write() as cur:
            row = self._thread_for_cursor(cur, thread_id)
            if only_if_unlocked and bool((row.meta or {}).get("title_locked")):
                return row
            next_updated = now if touch_updated_at else row.updated_at
            if lock is not None:
                merged = dict(row.meta)
                if lock:
                    merged["title_locked"] = True
                else:
                    merged.pop("title_locked", None)
                cur.execute(
                    "UPDATE threads SET title=?, meta_json=?, updated_at=? WHERE thread_id=? AND owner_ref=?",
                    (clean_title, _json(merged), next_updated, thread_id, self.owner_ref),
                )
            else:
                cur.execute(
                    "UPDATE threads SET title=?, updated_at=? WHERE thread_id=? AND owner_ref=?",
                    (clean_title, next_updated, thread_id, self.owner_ref),
                )
            updated = cur.execute(
                "SELECT * FROM threads WHERE thread_id=? AND owner_ref=?",
                (thread_id, self.owner_ref),
            ).fetchone()
            return self._thread(updated)

    def get_main_thread(self) -> ThreadMeta | None:
        """Return the owner's single open ``is_main=True`` chat Thread, if any."""
        with self._read() as cur:
            row = cur.execute(
                """
                SELECT * FROM threads
                WHERE owner_ref=? AND status='open' AND kind='chat'
                  AND json_extract(meta_json, '$.is_main') = 1
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (self.owner_ref,),
            ).fetchone()
            return self._thread(row) if row is not None else None

    def set_main_thread(
        self,
        thread_id: str,
        *,
        title: str | None = None,
        lock_title: bool = True,
    ) -> ThreadMeta:
        """Atomically promote an owned open ``chat`` Thread as the owner's unique main Thread.

        Clears ``is_main`` from any other Thread owned by this store without touching
        ``updated_at`` so historical chronological ordering stays intact.
        """
        clean_tid = str(thread_id or "").strip()
        if not clean_tid:
            raise ValueError("thread_id 不能为空")
        clean_title = str(title).strip() if title is not None else None
        with self._write() as cur:
            target = self._thread_for_cursor(cur, clean_tid)
            if target.status != "open":
                raise ValueError(f"只能将 open 状态的对话设为主对话: {clean_tid}")
            if target.kind != "chat":
                raise ValueError(f"只能将 chat 类型的对话设为主对话: {target.kind}")
            others = cur.execute(
                """
                SELECT thread_id, meta_json FROM threads
                WHERE owner_ref=? AND thread_id<>?
                  AND json_extract(meta_json, '$.is_main') = 1
                """,
                (self.owner_ref, clean_tid),
            ).fetchall()
            for other in others:
                raw_meta = other["meta_json"] if hasattr(other, "keys") else other[1]
                other_id = other["thread_id"] if hasattr(other, "keys") else other[0]
                try:
                    parsed = json.loads(raw_meta) if raw_meta else {}
                except Exception:
                    parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {}
                parsed.pop("is_main", None)
                cur.execute(
                    "UPDATE threads SET meta_json=? WHERE thread_id=? AND owner_ref=?",
                    (_json(parsed), other_id, self.owner_ref),
                )
            merged = dict(target.meta or {})
            merged["is_main"] = True
            if lock_title:
                merged["title_locked"] = True
            next_title = clean_title if clean_title else target.title
            cur.execute(
                "UPDATE threads SET title=?, meta_json=? WHERE thread_id=? AND owner_ref=?",
                (next_title, _json(merged), clean_tid, self.owner_ref),
            )
            updated = cur.execute(
                "SELECT * FROM threads WHERE thread_id=? AND owner_ref=?",
                (clean_tid, self.owner_ref),
            ).fetchone()
            return self._thread(updated)

    def has_running_turn(self, thread_id: str) -> bool:
        """Return True if ``thread_id`` currently has a turn in ``running`` state."""
        with self._read() as cur:
            row = cur.execute(
                "SELECT 1 FROM turns WHERE thread_id=? AND status='running' LIMIT 1",
                (str(thread_id or "").strip(),),
            ).fetchone()
            return row is not None

    def append_notice_event(
        self,
        thread_id: str,
        *,
        kind: str,
        text: str,
        payload: dict[str, Any] | None = None,
        channel_id: str | None = "cron",
        dedupe_key: str | None = None,
        touch_updated_at: bool = True,
        skip_if_running: bool = False,
    ) -> int | None:
        """Atomically append a non-turn display notice event (``role=None``) to an owned Thread.

        Because ``role`` is ``None``, ``ContextBuilder`` ignores it (avoiding duplicate
        prompt injection when the same item also sits in ``thread_inbox``), while
        ``threads.head_seq`` (and optionally ``threads.updated_at``) advances so frontends
        (DSH, CLI, Dashboard) sync it chronologically.
        When ``skip_if_running=True`` and a turn is currently running on ``thread_id``,
        returns ``None`` without touching ``head_seq`` to avoid CAS ``ThreadConflict``.
        Returns the assigned ``seq``, or ``None`` when deduplicated or skipped.
        """
        clean_kind = str(kind or "").strip()
        if not clean_kind:
            raise ValueError("kind 不能为空")
        clean_text = str(text or "")
        body = dict(payload or {})
        clean_dedupe = str(dedupe_key or "").strip()
        if clean_dedupe:
            body["dedupe_key"] = clean_dedupe
        now = _now()
        with self._write() as cur:
            row = self._thread_for_cursor(cur, thread_id)
            if skip_if_running:
                running = cur.execute(
                    "SELECT 1 FROM turns WHERE thread_id=? AND status='running' LIMIT 1",
                    (thread_id,),
                ).fetchone()
                if running is not None:
                    return None
            if clean_dedupe:
                dup = cur.execute(
                    "SELECT seq FROM events WHERE thread_id=? AND kind=? "
                    "AND json_extract(payload, '$.dedupe_key')=? LIMIT 1",
                    (thread_id, clean_kind, clean_dedupe),
                ).fetchone()
                if dup is not None:
                    return None
            next_seq = int(row.head_seq) + 1
            cur.execute(
                """
                INSERT INTO events(
                    thread_id, seq, turn_id, kind, role, text, payload,
                    channel_id, endpoint_id, author_ref, created_at
                ) VALUES (?, ?, NULL, ?, NULL, ?, ?, ?, NULL, NULL, ?)
                """,
                (
                    thread_id,
                    next_seq,
                    clean_kind,
                    clean_text,
                    _json(body),
                    channel_id,
                    now,
                ),
            )
            if clean_text.strip():
                cur.execute(
                    """
                    INSERT INTO events_fts(
                        text, thread_id, event_seq, created_at, channel_id, role, kind
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_text,
                        thread_id,
                        next_seq,
                        now,
                        channel_id or "",
                        "",
                        clean_kind,
                    ),
                )
            next_updated = now if touch_updated_at else row.updated_at
            cur.execute(
                "UPDATE threads SET head_seq=?, updated_at=? WHERE thread_id=? AND owner_ref=?",
                (next_seq, next_updated, thread_id, self.owner_ref),
            )
            return next_seq

    def list_child_threads(
        self,
        parent_thread_id: str,
        *,
        kinds: list[str] | None = None,
        include_archived: bool = True,
        limit: int = 50,
    ) -> list[ThreadMeta]:
        """List child threads whose ``parent_thread_id`` matches under this owner."""
        where = "owner_ref=? AND parent_thread_id=?"
        params: list[Any] = [self.owner_ref, str(parent_thread_id)]
        if not include_archived:
            where += " AND status <> 'archived'"
        if kinds is not None:
            wanted = [str(k).strip() for k in kinds if str(k).strip()]
            if wanted:
                marks = ",".join("?" for _ in wanted)
                where += f" AND kind IN ({marks})"
                params.extend(wanted)
        with self._read() as cur:
            cur.execute(
                f"SELECT * FROM threads WHERE {where} ORDER BY updated_at DESC LIMIT ?",
                (*params, max(0, int(limit))),
            )
            rows = cur.fetchall()
        return [self._thread(row) for row in rows]

    def append_external_turn(
        self,
        thread_id: str,
        *,
        input_text: str,
        events: list[NewEvent],
        checkpoint: ThreadCheckpoint | None = None,
        kind: str = "subagent",
        channel_id: str | None = None,
        endpoint_id: str | None = None,
        author_ref: str | None = None,
    ) -> int:
        """Atomically record a turn + events produced by an external runner (ACP/A2A)."""
        turn = self.enqueue_turn(
            thread_id,
            TurnInput(text=input_text),
            kind=kind,
            channel_id=channel_id,
            endpoint_id=endpoint_id,
            author_ref=author_ref,
        )
        base_seq = self.start_turn(thread_id, turn.turn_id)
        ckpt = checkpoint or ThreadCheckpoint(
            thread_id=thread_id,
            upto_seq=base_seq,
        )
        return self.commit_turn(
            thread_id,
            turn.turn_id,
            base_seq=base_seq,
            events=events,
            checkpoint=ckpt,
        )

    def get_thread_by_legacy(self, legacy_session_id: str) -> ThreadMeta | None:
        legacy = str(legacy_session_id or "").strip()
        if not legacy:
            return None
        with self._read() as cur:
            cur.execute(
                "SELECT * FROM threads WHERE legacy_session_id=? AND owner_ref=?",
                (legacy, self.owner_ref),
            )
            row = cur.fetchone()
        return self._thread(row) if row else None

    def get_thread(self, thread_id: str) -> ThreadMeta | None:
        with self._read() as cur:
            cur.execute(
                "SELECT * FROM threads WHERE thread_id=? AND owner_ref=?",
                (thread_id, self.owner_ref),
            )
            row = cur.fetchone()
        return self._thread(row) if row else None

    def list_threads(
        self,
        *,
        limit: int = 20,
        include_archived: bool = False,
        kinds: list[str] | None = None,
    ) -> list[ThreadSummary]:
        """List threads for this owner.

        By default only non-archived ``chat`` threads are returned, so cron/job
        imports and system sessions stay out of the everyday conversation list.
        """
        where = "owner_ref=?"
        params: list[Any] = [self.owner_ref]
        if not include_archived:
            where += " AND status <> 'archived'"
        wanted = list(kinds) if kinds is not None else ["chat"]
        wanted = [str(k).strip() for k in wanted if str(k).strip()]
        if wanted:
            marks = ",".join("?" for _ in wanted)
            where += f" AND kind IN ({marks})"
            params.extend(wanted)
        with self._read() as cur:
            cur.execute(
                f"SELECT * FROM threads WHERE {where} ORDER BY updated_at DESC LIMIT ?",
                (*params, max(0, int(limit))),
            )
            rows = cur.fetchall()
        return [self._summary(row) for row in rows]

    def archive_thread(self, thread_id: str, *, allow_main: bool = False) -> bool:
        """Mark a thread as archived without deleting history (protects ``is_main`` unless forced)."""
        now = _now()
        with self._write() as cur:
            row = self._thread_for_cursor(cur, thread_id)
            if not allow_main and bool((row.meta or {}).get("is_main")):
                raise ValueError("主对话不可归档")
            cur.execute(
                "UPDATE threads SET status='archived', updated_at=? WHERE thread_id=?",
                (now, thread_id),
            )
            return int(cur.rowcount or 0) > 0

    def fork_thread(
        self,
        source_thread_id: str,
        *,
        title: str | None = None,
    ) -> ThreadMeta:
        """Clone an owned Thread's events, checkpoints, and metadata into a new chat Thread."""
        now = _now()
        new_id = f"t_{uuid.uuid4().hex}"
        with self._write() as cur:
            src = cur.execute(
                "SELECT * FROM threads WHERE thread_id=? AND owner_ref=?",
                (source_thread_id, self.owner_ref),
            ).fetchone()
            if src is None:
                raise KeyError(f"thread 不存在: {source_thread_id}")
            new_title = (
                str(title).strip()
                if title is not None and str(title).strip()
                else (str(src["title"]).strip() if src["title"] else None)
            )
            cur.execute(
                """
                INSERT INTO threads(
                    thread_id, owner_ref, kind, parent_thread_id, title,
                    head_seq, last_turn_id, status, legacy_session_id,
                    meta_json, approvals_reviewer, approval_bypass,
                    created_at, updated_at
                ) VALUES (?, ?, 'chat', ?, ?, ?, ?, 'open', NULL, ?, ?, ?, ?, ?)
                """,
                (
                    new_id,
                    self.owner_ref,
                    source_thread_id,
                    new_title,
                    int(src["head_seq"] or 0),
                    int(src["last_turn_id"] or 0),
                    str(src["meta_json"] or "{}"),
                    src["approvals_reviewer"],
                    src["approval_bypass"],
                    now,
                    now,
                ),
            )
            cur.execute(
                """
                INSERT INTO events(
                    thread_id, seq, turn_id, kind, role, text, payload,
                    channel_id, endpoint_id, author_ref, created_at
                )
                SELECT
                    ?, seq, turn_id, kind, role, text, payload,
                    channel_id, endpoint_id, author_ref, created_at
                FROM events
                WHERE thread_id=?
                ORDER BY seq ASC
                """,
                (new_id, source_thread_id),
            )
            cur.execute(
                """
                INSERT INTO events_fts(
                    text, thread_id, event_seq, created_at, channel_id, role, kind
                )
                SELECT
                    text, thread_id, seq, created_at, channel_id, role, kind
                FROM events
                WHERE thread_id=?
                """,
                (new_id,),
            )
            ckpt_rows = cur.execute(
                "SELECT upto_seq, payload, created_at FROM checkpoints WHERE thread_id=? ORDER BY upto_seq ASC",
                (source_thread_id,),
            ).fetchall()
            for ckpt_row in ckpt_rows:
                try:
                    ckpt_data = json.loads(str(ckpt_row["payload"] or "{}"))
                    if isinstance(ckpt_data, dict):
                        ckpt_data["thread_id"] = new_id
                        ckpt_blob = _json(ckpt_data)
                    else:
                        ckpt_blob = str(ckpt_row["payload"] or "{}")
                except Exception:
                    ckpt_blob = str(ckpt_row["payload"] or "{}")
                cur.execute(
                    "INSERT INTO checkpoints(thread_id, upto_seq, payload, created_at) VALUES (?, ?, ?, ?)",
                    (new_id, int(ckpt_row["upto_seq"]), ckpt_blob, str(ckpt_row["created_at"])),
                )
            row = cur.execute(
                "SELECT * FROM threads WHERE thread_id=?", (new_id,)
            ).fetchone()
        return self._thread(row)

    def enqueue_turn(
        self,
        thread_id: str,
        inp: TurnInput,
        *,
        kind: str = "user",
        channel_id: str | None = None,
        endpoint_id: str | None = None,
        author_ref: str | None = None,
    ) -> TurnRecord:
        now = _now()
        with self._write() as cur:
            thread = self._require_open_thread(cur, thread_id)
            turn_id = thread.last_turn_id + 1
            cur.execute(
                """
                INSERT INTO turns
                    (thread_id, turn_id, kind, status, input_ref, channel_id, endpoint_id,
                     author_ref, created_at)
                VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    turn_id,
                    kind,
                    _json(inp.to_dict()),
                    channel_id,
                    endpoint_id,
                    author_ref,
                    now,
                ),
            )
            cur.execute(
                "UPDATE threads SET last_turn_id=?, updated_at=? WHERE thread_id=?",
                (turn_id, now, thread_id),
            )
            row = cur.execute(
                "SELECT * FROM turns WHERE thread_id=? AND turn_id=?",
                (thread_id, turn_id),
            ).fetchone()
        return self._turn(row)  # type: ignore[arg-type]

    def start_turn(self, thread_id: str, turn_id: int) -> int:
        now = _now()
        with self._write() as cur:
            thread = self._thread_for_cursor(cur, thread_id)
            row = cur.execute(
                "SELECT status, base_seq FROM turns WHERE thread_id=? AND turn_id=?",
                (thread_id, turn_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"turn 不存在: {thread_id}/{turn_id}")
            if row["status"] == "running":
                return int(row["base_seq"] or 0)
            if row["status"] != "pending":
                raise ThreadConflict(f"turn 状态不能启动: {row['status']}")
            cur.execute(
                "UPDATE turns SET status='running', base_seq=?, started_at=? WHERE thread_id=? AND turn_id=?",
                (thread.head_seq, now, thread_id, turn_id),
            )
            return thread.head_seq

    def refresh_running_base_seq(self, thread_id: str, turn_id: int) -> int:
        """Point a running turn at the current head so a conflicted commit can retry."""
        with self._write() as cur:
            thread = self._thread_for_cursor(cur, thread_id)
            row = cur.execute(
                "SELECT status FROM turns WHERE thread_id=? AND turn_id=?",
                (thread_id, turn_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"turn 不存在: {thread_id}/{turn_id}")
            if row["status"] != "running":
                raise ThreadConflict(f"turn 状态不能重试提交: {row['status']}")
            cur.execute(
                "UPDATE turns SET base_seq=? WHERE thread_id=? AND turn_id=?",
                (thread.head_seq, thread_id, turn_id),
            )
            return int(thread.head_seq)

    def pending_turns(self) -> list[TurnRecord]:
        with self._read() as cur:
            rows = cur.execute(
                """
                SELECT * FROM turns
                WHERE status='pending'
                  AND thread_id IN (
                      SELECT thread_id FROM threads
                      WHERE owner_ref=? AND status != 'archived'
                  )
                ORDER BY created_at, turn_id
                """,
                (self.owner_ref,),
            ).fetchall()
        return [self._turn(row) for row in rows]

    def get_runtime_prefs(self, thread_id: str) -> tuple[str | None, bool | None]:
        """Return ``(approvals_reviewer, approval_bypass)``. None means unset."""
        with self._read() as cur:
            row = cur.execute(
                """
                SELECT approvals_reviewer, approval_bypass FROM threads
                WHERE thread_id=? AND owner_ref=?
                """,
                (thread_id, self.owner_ref),
            ).fetchone()
        if row is None:
            return None, None
        reviewer = str(row["approvals_reviewer"] or "").strip()
        if reviewer not in {"user", "auto_review"}:
            reviewer = None
        raw_bypass = row["approval_bypass"]
        bypass = None if raw_bypass is None else bool(raw_bypass)
        return reviewer, bypass

    def set_runtime_prefs(
        self,
        thread_id: str,
        *,
        approvals_reviewer: str | None = None,
        approval_bypass: bool | None = None,
        update_reviewer: bool = False,
        update_bypass: bool = False,
    ) -> None:
        with self._write() as cur:
            self._thread_for_cursor(cur, thread_id)
            if update_reviewer:
                reviewer = (approvals_reviewer or "").strip()
                if reviewer not in {"user", "auto_review"}:
                    reviewer = ""
                cur.execute(
                    "UPDATE threads SET approvals_reviewer=? WHERE thread_id=?",
                    (reviewer or None, thread_id),
                )
            if update_bypass:
                cur.execute(
                    "UPDATE threads SET approval_bypass=? WHERE thread_id=?",
                    (None if approval_bypass is None else int(bool(approval_bypass)), thread_id),
                )

    def commit_turn(
        self,
        thread_id: str,
        turn_id: int,
        *,
        base_seq: int,
        events: list[NewEvent],
        checkpoint: ThreadCheckpoint,
        consumed_inbox_ids: list[int] | None = None,
        lease_owner: str | None = None,
        turn_status: TurnStatus = "committed",
        error: str | None = None,
    ) -> int:
        if turn_status not in ("committed", "interrupted"):
            raise ValueError(f"commit_turn 不支持的状态: {turn_status}")
        now = _now()
        consumed = list(consumed_inbox_ids or [])
        with self._write() as cur:
            thread = self._thread_for_cursor(cur, thread_id)
            if thread.head_seq != int(base_seq):
                raise ThreadConflict(
                    f"thread head 已变化: expected={base_seq}, actual={thread.head_seq}"
                )
            turn = cur.execute(
                "SELECT status, lease_owner, lease_expires_at FROM turns WHERE thread_id=? AND turn_id=?",
                (thread_id, turn_id),
            ).fetchone()
            if turn is None:
                raise KeyError(f"turn 不存在: {thread_id}/{turn_id}")
            if turn["status"] != "running":
                raise ThreadConflict(f"turn 状态不能提交: {turn['status']}")
            db_lease_owner = turn["lease_owner"]
            db_lease_expires = turn["lease_expires_at"]
            if db_lease_owner is not None:
                if lease_owner != db_lease_owner:
                    raise ThreadConflict("turn lease 已被其他 worker 持有")
                if db_lease_expires and str(db_lease_expires) < now:
                    raise ThreadConflict("turn lease 已过期，不能提交")
            head = thread.head_seq
            for event in events:
                head += 1
                self._insert_event(cur, thread_id, head, turn_id, event, now)
            checkpoint = replace(checkpoint, thread_id=thread_id, upto_seq=head)
            cur.execute(
                "INSERT OR REPLACE INTO checkpoints(thread_id, upto_seq, payload, created_at) VALUES (?, ?, ?, ?)",
                (thread_id, head, _json(asdict(checkpoint)), now),
            )
            cur.execute(
                """
                UPDATE turns SET status=?, error=?, finished_at=?
                WHERE thread_id=? AND turn_id=?
                """,
                (
                    turn_status,
                    error if turn_status == "interrupted" else None,
                    now,
                    thread_id,
                    turn_id,
                ),
            )
            if consumed:
                marks = ",".join("?" for _ in consumed)
                cur.execute(
                    f"UPDATE inbox SET consumed_turn_id=? WHERE thread_id=? AND inbox_id IN ({marks}) AND consumed_turn_id IS NULL",
                    (turn_id, thread_id, *consumed),
                )
            cur.execute(
                "UPDATE threads SET head_seq=?, updated_at=? WHERE thread_id=?",
                (head, now, thread_id),
            )
            cur.execute(
                """
                DELETE FROM checkpoints
                WHERE thread_id=? AND upto_seq NOT IN (
                    SELECT upto_seq FROM checkpoints
                    WHERE thread_id=?
                    ORDER BY upto_seq DESC
                    LIMIT 2
                )
                """,
                (thread_id, thread_id),
            )
        return head

    def save_checkpoint(self, thread_id: str, checkpoint: ThreadCheckpoint) -> int:
        """Persist the current context without committing the open turn.

        Used right after compress so a crash does not restore the pre-fold
        messages while long-term memory already has the chapter.
        """
        now = _now()
        with self._write() as cur:
            thread = self._require_open_thread(cur, thread_id)
            seq = int(thread.head_seq)
            saved = replace(checkpoint, thread_id=thread_id, upto_seq=seq)
            cur.execute(
                "INSERT OR REPLACE INTO checkpoints(thread_id, upto_seq, payload, created_at) VALUES (?, ?, ?, ?)",
                (thread_id, seq, _json(asdict(saved)), now),
            )
            cur.execute(
                """
                DELETE FROM checkpoints
                WHERE thread_id=? AND upto_seq NOT IN (
                    SELECT upto_seq FROM checkpoints
                    WHERE thread_id=?
                    ORDER BY upto_seq DESC
                    LIMIT 2
                )
                """,
                (thread_id, thread_id),
            )
        return seq

    def mark_turn(
        self,
        thread_id: str,
        turn_id: int,
        status: TurnStatus,
        *,
        error: str | None = None,
        events: tuple[NewEvent, ...] | list[NewEvent] = (),
    ) -> None:
        if status not in {"pending", "running", "committed", "interrupted", "failed"}:
            raise ValueError(f"无效 turn 状态: {status}")
        now = _now()
        with self._write() as cur:
            thread = self._thread_for_cursor(cur, thread_id)
            if status in {"failed", "interrupted"}:
                cur_row = cur.execute(
                    "SELECT status FROM turns WHERE thread_id=? AND turn_id=?",
                    (thread_id, turn_id),
                ).fetchone()
                if cur_row is not None and str(cur_row["status"] or "") == "committed":
                    # Never overwrite an already-committed turn (e.g. timeout/commit race).
                    return
            for event in events:
                thread = replace(thread, head_seq=thread.head_seq + 1)
                self._insert_event(cur, thread_id, thread.head_seq, turn_id, event, now)
            cur.execute(
                "UPDATE turns SET status=?, error=?, finished_at=? WHERE thread_id=? AND turn_id=?",
                (
                    status,
                    error,
                    now if status in {"committed", "interrupted", "failed"} else None,
                    thread_id,
                    turn_id,
                ),
            )
            cur.execute(
                "UPDATE threads SET head_seq=?, updated_at=? WHERE thread_id=?",
                (thread.head_seq, now, thread_id),
            )

    def recover_on_startup(self) -> RecoveryReport:
        requeued: list[TurnRecord] = []
        interrupted: list[TurnRecord] = []
        now = _now()
        with self._write() as cur:
            cur.execute(
                "SELECT * FROM turns WHERE thread_id IN (SELECT thread_id FROM threads WHERE owner_ref=?) AND status IN ('pending','running') ORDER BY created_at, turn_id",
                (self.owner_ref,),
            )
            rows = cur.fetchall()
            for row in rows:
                record = self._turn(row)
                if record.status == "pending":
                    requeued.append(record)
                    continue
                thread = self._thread_for_cursor(cur, record.thread_id)
                payload = {
                    "text": record.input.text,
                    "content_refs": record.input.content_refs,
                }
                head = thread.head_seq + 1
                user_event = NewEvent(
                    kind="user_input",
                    role="user",
                    text=record.input.text,
                    payload=payload,
                    channel_id=record.channel_id,
                    endpoint_id=record.endpoint_id,
                    author_ref=record.author_ref,
                )
                self._insert_event(
                    cur, record.thread_id, head, record.turn_id, user_event, now
                )
                head += 1
                finished_tools, unknown_tools = self._journal_names(
                    cur, record.thread_id, record.turn_id
                )
                interrupted_event = NewEvent(
                    kind="turn_interrupted",
                    role="system",
                    text="上一轮执行中断",
                    payload={
                        "turn_id": record.turn_id,
                        "finished_tools": finished_tools,
                        "unknown_tools": unknown_tools,
                    },
                )
                self._insert_event(
                    cur, record.thread_id, head, record.turn_id, interrupted_event, now
                )
                cur.execute(
                    "UPDATE turns SET status='interrupted', finished_at=?, error=? WHERE thread_id=? AND turn_id=?",
                    (now, "进程重启时 turn 正在运行", record.thread_id, record.turn_id),
                )
                cur.execute(
                    "UPDATE threads SET head_seq=?, updated_at=? WHERE thread_id=?",
                    (head, now, record.thread_id),
                )
                interrupted.append(
                    replace(
                        record,
                        status="interrupted",
                        error="进程重启时 turn 正在运行",
                        finished_at=now,
                    )
                )
        return RecoveryReport(requeued_turns=requeued, interrupted_turns=interrupted)

    def load_state(self, thread_id: str) -> ThreadState:
        """Read thread metadata, latest checkpoint, tail events, and pending inbox atomically."""
        conn = self._get_read_conn()
        cur = conn.cursor()
        try:
            conn.execute("BEGIN DEFERRED")
            t_row = cur.execute(
                "SELECT * FROM threads WHERE thread_id=? AND owner_ref=?",
                (thread_id, self.owner_ref),
            ).fetchone()
            if t_row is None:
                raise KeyError(f"thread 不存在: {thread_id}")
            thread = self._thread(t_row)
            ck_row = cur.execute(
                "SELECT payload FROM checkpoints WHERE thread_id=? ORDER BY upto_seq DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
            checkpoint = (
                self._checkpoint(json.loads(ck_row["payload"]))
                if ck_row is not None
                else ThreadCheckpoint(thread_id=thread_id, upto_seq=0)
            )
            ev_rows = cur.execute(
                "SELECT * FROM events WHERE thread_id=? AND seq>? ORDER BY seq",
                (thread_id, int(checkpoint.upto_seq)),
            ).fetchall()
            tail = [self._event(row) for row in ev_rows]
            in_rows = cur.execute(
                "SELECT * FROM inbox WHERE thread_id=? AND consumed_turn_id IS NULL ORDER BY inbox_id",
                (thread_id,),
            ).fetchall()
            inbox = [self._inbox(row) for row in in_rows]
            return ThreadState(
                thread=thread, checkpoint=checkpoint, tail_events=tail, pending_inbox=inbox
            )
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            cur.close()

    def latest_checkpoint(self, thread_id: str) -> ThreadCheckpoint | None:
        if self.get_thread(thread_id) is None:
            raise KeyError(f"thread 不存在: {thread_id}")
        with self._read() as cur:
            cur.execute(
                "SELECT payload FROM checkpoints WHERE thread_id=? ORDER BY upto_seq DESC LIMIT 1",
                (thread_id,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return self._checkpoint(json.loads(row["payload"]))

    def events_after(self, thread_id: str, seq: int) -> list[ThreadEvent]:
        if self.get_thread(thread_id) is None:
            raise KeyError(f"thread 不存在: {thread_id}")
        with self._read() as cur:
            cur.execute(
                "SELECT * FROM events WHERE thread_id=? AND seq>? ORDER BY seq",
                (thread_id, int(seq)),
            )
            return [self._event(row) for row in cur.fetchall()]

    def journal_begin(
        self,
        key: JournalKey,
        *,
        tool_name: str,
        args_hash: str,
        side_effect: bool,
    ) -> JournalEntry | None:
        if self.get_thread(key.thread_id) is None:
            raise KeyError(f"thread 不存在: {key.thread_id}")
        now = _now()
        with self._write() as cur:
            row = cur.execute(
                "SELECT * FROM tool_journal WHERE thread_id=? AND turn_id=? AND call_index=?",
                (key.thread_id, key.turn_id, key.call_index),
            ).fetchone()
            if row is not None:
                if row["args_hash"] != args_hash or row["tool_name"] != tool_name:
                    raise ThreadConflict("tool journal key 已被不同参数占用")
                return self._journal(row)
            cur.execute(
                """
                INSERT INTO tool_journal
                    (thread_id, turn_id, call_index, tool_name, args_hash, side_effect, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'started', ?)
                """,
                (
                    key.thread_id,
                    key.turn_id,
                    key.call_index,
                    tool_name,
                    args_hash,
                    int(side_effect),
                    now,
                ),
            )
        return None

    def journal_finish(
        self,
        key: JournalKey,
        *,
        status: str,
        summary: str,
        result_ref: str | None = None,
    ) -> None:
        if self.get_thread(key.thread_id) is None:
            raise KeyError(f"thread 不存在: {key.thread_id}")
        with self._write() as cur:
            cur.execute(
                """
                UPDATE tool_journal SET status=?, result_summary=?, result_ref=?, finished_at=?
                WHERE thread_id=? AND turn_id=? AND call_index=?
                """,
                (
                    status,
                    summary,
                    result_ref,
                    _now(),
                    key.thread_id,
                    key.turn_id,
                    key.call_index,
                ),
            )

    def append_inbox(
        self,
        thread_id: str,
        kind: str,
        payload: dict[str, Any],
        *,
        wake: bool = False,
        dedupe_key: str | None = None,
    ) -> int | None:
        """Append an inbox event without advancing ``threads.head_seq``.

        ``wake=True`` is only a persistence hint; scheduling and consuming wake
        turns is owned exclusively by ``ThreadCoordinator``.
        """
        with self._write() as cur:
            self._require_open_thread(cur, thread_id)
            if dedupe_key:
                existing = cur.execute(
                    "SELECT inbox_id FROM inbox WHERE dedupe_key=?", (dedupe_key,)
                ).fetchone()
                if existing is not None:
                    return int(existing["inbox_id"])
            cur.execute(
                "INSERT INTO inbox(thread_id, kind, payload, wake, dedupe_key, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (thread_id, kind, _json(payload), int(wake), dedupe_key, _now()),
            )
            return int(cur.lastrowid)

    def pop_pending_inbox(
        self,
        thread_id: str,
        *,
        kinds: tuple[str, ...] | list[str] | None = None,
        consumed_turn_id: int = 0,
    ) -> InboxItem | None:
        """Atomically claim and return the oldest unconsumed inbox item (optionally filtered by kind)."""
        kind_list = [str(k).strip() for k in (kinds or []) if str(k).strip()]
        with self._write() as cur:
            self._thread_for_cursor(cur, thread_id)
            if kind_list:
                marks = ",".join("?" for _ in kind_list)
                row = cur.execute(
                    f"SELECT * FROM inbox WHERE thread_id=? AND consumed_turn_id IS NULL "
                    f"AND kind IN ({marks}) ORDER BY inbox_id ASC LIMIT 1",
                    [thread_id, *kind_list],
                ).fetchone()
            else:
                row = cur.execute(
                    "SELECT * FROM inbox WHERE thread_id=? AND consumed_turn_id IS NULL "
                    "ORDER BY inbox_id ASC LIMIT 1",
                    (thread_id,),
                ).fetchone()
            if row is None:
                return None
            inbox_id = int(row["inbox_id"])
            cur.execute(
                "UPDATE inbox SET consumed_turn_id=? WHERE inbox_id=? AND consumed_turn_id IS NULL",
                (int(consumed_turn_id), inbox_id),
            )
            updated_row = cur.execute(
                "SELECT * FROM inbox WHERE inbox_id=?",
                (inbox_id,),
            ).fetchone()
            return self._inbox(updated_row if updated_row is not None else row)

    def search(
        self,
        query: str,
        *,
        thread_ids: list[str] | None = None,
        exclude_thread_id: str | None = None,
        kinds: list[str] | tuple[str, ...] | None = None,
        top_k: int = 5,
    ) -> list[SearchHit]:
        query = str(query or "").replace("\x00", " ").strip()
        limit = max(0, int(top_k))
        if not query or limit == 0:
            return []
        tokens = [token for token in query.split() if token][:32]
        if not tokens:
            return []
        kind_list = [str(k).strip() for k in (kinds or []) if str(k).strip()]
        excl_tid = str(exclude_thread_id or "").strip() or None
        # FTS5 trigram cannot index terms shorter than 3 characters (e.g. 1-2 char CJK words).
        use_like = any(len(token) < 3 for token in tokens)
        fts_ok = False
        rows: list[sqlite3.Row] = []
        if not use_like:
            fts_query = " OR ".join(
                '"' + token.replace('"', '""') + '"' for token in tokens
            )
            clauses = [
                "f.text MATCH ?",
                "f.thread_id IN (SELECT thread_id FROM threads WHERE owner_ref=?)",
            ]
            params: list[Any] = [fts_query, self.owner_ref]
            if thread_ids:
                marks = ",".join("?" for _ in thread_ids)
                clauses.append(f"f.thread_id IN ({marks})")
                params.extend(thread_ids)
            if excl_tid:
                clauses.append("f.thread_id != ?")
                params.append(excl_tid)
            if kind_list:
                marks = ",".join("?" for _ in kind_list)
                clauses.append(f"f.kind IN ({marks})")
                params.extend(kind_list)
            params.append(limit)
            try:
                with self._read() as cur:
                    cur.execute(
                        f"SELECT f.* FROM events_fts f WHERE {' AND '.join(clauses)} ORDER BY rank LIMIT ?",
                        params,
                    )
                    rows = cur.fetchall()
                fts_ok = True
            except sqlite3.OperationalError:
                fts_ok = False
        if use_like or not fts_ok:
            like_clauses = ["e.text LIKE ? ESCAPE '\\'" for _ in tokens]
            clauses = [
                "(" + " OR ".join(like_clauses) + ")",
                "e.thread_id IN (SELECT thread_id FROM threads WHERE owner_ref=?)",
            ]
            params = [
                "%"
                + token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                + "%"
                for token in tokens
            ]
            params.append(self.owner_ref)
            if thread_ids:
                marks = ",".join("?" for _ in thread_ids)
                clauses.append(f"e.thread_id IN ({marks})")
                params.extend(thread_ids)
            if excl_tid:
                clauses.append("e.thread_id != ?")
                params.append(excl_tid)
            if kind_list:
                marks = ",".join("?" for _ in kind_list)
                clauses.append(f"e.kind IN ({marks})")
                params.extend(kind_list)
            params.append(limit)
            with self._read() as cur:
                cur.execute(
                    f"""
                    SELECT e.thread_id, e.seq AS event_seq, e.created_at,
                           e.channel_id, e.role, e.kind, e.text
                    FROM events e
                    WHERE {' AND '.join(clauses)}
                    ORDER BY e.created_at DESC, e.seq DESC
                    LIMIT ?
                    """,
                    params,
                )
                rows = cur.fetchall()

        titles: dict[str, str | None] = {}
        matched_tids = list({str(row["thread_id"]) for row in rows})
        if matched_tids:
            marks = ",".join("?" for _ in matched_tids)
            with self._read() as cur:
                cur.execute(
                    f"SELECT thread_id, title FROM threads WHERE owner_ref=? AND thread_id IN ({marks})",
                    [self.owner_ref, *matched_tids],
                )
                for trow in cur.fetchall():
                    titles[str(trow["thread_id"])] = trow["title"]

        return [
            SearchHit(
                thread_id=str(row["thread_id"]),
                event_seq=int(row["event_seq"]),
                created_at=str(row["created_at"]),
                channel_id=row["channel_id"],
                role=row["role"],
                kind=str(row["kind"]),
                snippet=str(row["text"]),
                thread_title=titles.get(str(row["thread_id"])),
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Principal-scoped Shared Memory (LIVE_STATE)
    # ------------------------------------------------------------------

    def live_state_version(self) -> int:
        """Return current monotonic LIVE_STATE version for ``self.owner_ref`` (0 if empty)."""
        with self._read() as cur:
            row = cur.execute(
                "SELECT version FROM live_state_meta WHERE owner_ref=?",
                (self.owner_ref,),
            ).fetchone()
            return int(row["version"]) if row is not None else 0

    def list_live_state(
        self,
        *,
        since_version: int = 0,
        exclude_source_thread_id: str | None = None,
        include_expired: bool = False,
        now_iso: str | None = None,
    ) -> list[LiveStateItem]:
        """List LIVE_STATE items for ``self.owner_ref`` (active first, newest first)."""
        now_s = str(now_iso or _now())
        clauses = ["owner_ref=?"]
        params: list[Any] = [self.owner_ref]
        if int(since_version) > 0:
            clauses.append("version > ?")
            params.append(int(since_version))
        excl = str(exclude_source_thread_id or "").strip()
        if excl:
            clauses.append("source_thread_id != ?")
            params.append(excl)
        if not include_expired:
            clauses.append("(expires_at IS NULL OR expires_at > ?)")
            params.append(now_s)
        with self._read() as cur:
            cur.execute(
                f"""
                SELECT * FROM live_state_items
                WHERE {' AND '.join(clauses)}
                ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END ASC,
                         updated_at DESC,
                         version DESC
                """,
                params,
            )
            return [self._live_state_item(r) for r in cur.fetchall()]

    def list_unsynced_threads(
        self,
        *,
        kinds: tuple[str, ...] = ("chat", "cron"),
        exclude_thread_id: str | None = None,
        limit: int = 10,
    ) -> list[ThreadMeta]:
        """Return open threads whose ``head_seq`` exceeds ``meta_json.state_synced_seq``."""
        kind_list = [str(k).strip() for k in kinds if str(k).strip()]
        if not kind_list:
            return []
        marks = ",".join("?" for _ in kind_list)
        clauses = [
            "owner_ref=?",
            "status='open'",
            "head_seq > 0",
            f"kind IN ({marks})",
        ]
        params: list[Any] = [self.owner_ref, *kind_list]
        excl = str(exclude_thread_id or "").strip()
        if excl:
            clauses.append("thread_id != ?")
            params.append(excl)
        params.append(max(1, int(limit) * 3))
        out: list[ThreadMeta] = []
        with self._read() as cur:
            cur.execute(
                f"""
                SELECT * FROM threads
                WHERE {' AND '.join(clauses)}
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                params,
            )
            for row in cur.fetchall():
                meta = self._thread(row)
                synced = int(meta.meta.get("state_synced_seq") or 0)
                if meta.head_seq > synced:
                    out.append(meta)
                    if len(out) >= limit:
                        break
        return out

    def apply_live_state_ops(
        self,
        ops: list[dict[str, Any]],
        *,
        source_thread_id: str,
        source_event_seq: int,
        max_items: int = 25,
        max_summary_chars: int = 220,
        now_iso: str | None = None,
    ) -> tuple[int, int]:
        """Atomically apply LIVE_STATE patch ops and advance ``state_synced_seq``.

        Returns ``(current_version, applied_count)``. When ``ops`` produces zero
        effective changes, ``version`` is NOT incremented so other Threads see zero
        spurious update notifications.
        """
        now_s = str(now_iso or _now())
        now_dt = datetime.fromisoformat(now_s)
        valid_categories = {"schedule", "todo", "project", "decision", "fact"}
        valid_statuses = {"active", "resolved", "invalidated"}

        with self._write() as cur:
            # Verify source thread belongs to this owner (if it exists)
            src_row = cur.execute(
                "SELECT meta_json FROM threads WHERE thread_id=? AND owner_ref=?",
                (source_thread_id, self.owner_ref),
            ).fetchone()
            if src_row is None:
                raise KeyError(f"thread 不存在或越权: {source_thread_id}")

            # Purge expired entries opportunistically
            cur.execute(
                "DELETE FROM live_state_items WHERE owner_ref=? AND expires_at IS NOT NULL AND expires_at <= ?",
                (self.owner_ref, now_s),
            )

            meta_row = cur.execute(
                "SELECT version FROM live_state_meta WHERE owner_ref=?",
                (self.owner_ref,),
            ).fetchone()
            cur_version = int(meta_row["version"]) if meta_row is not None else 0
            next_version = cur_version + 1
            applied = 0

            for raw_op in ops or []:
                if not isinstance(raw_op, dict):
                    continue
                op_kind = str(raw_op.get("op") or "").strip().lower()
                key = str(raw_op.get("key") or "").strip().lower()[:80]
                if not key:
                    continue
                if op_kind == "remove":
                    res = cur.execute(
                        "DELETE FROM live_state_items WHERE owner_ref=? AND item_key=?",
                        (self.owner_ref, key),
                    )
                    if res.rowcount > 0:
                        applied += 1
                    continue
                if op_kind != "upsert":
                    continue
                summary = " ".join(str(raw_op.get("summary") or "").split()).strip()
                if not summary:
                    continue
                if len(summary) > max_summary_chars:
                    summary = summary[: max_summary_chars - 1].rstrip() + "…"
                category = str(raw_op.get("category") or "fact").strip().lower()
                if category not in valid_categories:
                    category = "fact"
                status = str(raw_op.get("status") or "active").strip().lower()
                if status not in valid_statuses:
                    status = "active"

                raw_ttl = raw_op.get("ttl_hours")
                ttl_hours: float | None = None
                if raw_ttl is not None:
                    try:
                        val = float(raw_ttl)
                        if val > 0:
                            ttl_hours = val
                    except (TypeError, ValueError):
                        ttl_hours = None
                if ttl_hours is None:
                    ttl_hours = 72.0 if status in ("resolved", "invalidated") else 336.0
                expires_at = (now_dt + timedelta(hours=ttl_hours)).isoformat()

                existing = cur.execute(
                    "SELECT category, status, summary FROM live_state_items WHERE owner_ref=? AND item_key=?",
                    (self.owner_ref, key),
                ).fetchone()
                if (
                    existing is not None
                    and str(existing["category"]) == category
                    and str(existing["status"]) == status
                    and str(existing["summary"]) == summary
                ):
                    continue

                cur.execute(
                    """
                    INSERT INTO live_state_items
                        (owner_ref, item_key, category, status, summary,
                         source_thread_id, source_event_seq, version, updated_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(owner_ref, item_key) DO UPDATE SET
                        category=excluded.category,
                        status=excluded.status,
                        summary=excluded.summary,
                        source_thread_id=excluded.source_thread_id,
                        source_event_seq=excluded.source_event_seq,
                        version=excluded.version,
                        updated_at=excluded.updated_at,
                        expires_at=excluded.expires_at
                    """,
                    (
                        self.owner_ref,
                        key,
                        category,
                        status,
                        summary,
                        source_thread_id,
                        int(source_event_seq),
                        next_version,
                        now_s,
                        expires_at,
                    ),
                )
                applied += 1

            final_version = cur_version
            if applied > 0:
                final_version = next_version
                cur.execute(
                    """
                    INSERT INTO live_state_meta(owner_ref, version, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(owner_ref) DO UPDATE SET
                        version=excluded.version,
                        updated_at=excluded.updated_at
                    """,
                    (self.owner_ref, final_version, now_s),
                )
                # Enforce max_items cap: keep active newest first, evict oldest resolved/stale first
                cap = max(1, int(max_items))
                cur.execute(
                    """
                    DELETE FROM live_state_items
                    WHERE owner_ref=? AND item_key NOT IN (
                        SELECT item_key FROM live_state_items
                        WHERE owner_ref=?
                        ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END ASC,
                                 updated_at DESC,
                                 version DESC
                        LIMIT ?
                    )
                    """,
                    (self.owner_ref, self.owner_ref, cap),
                )

            # Advance state_synced_seq on source_thread_id monotonically
            merged_meta = self._parse_meta_json(src_row)
            prev_seq = int(merged_meta.get("state_synced_seq") or 0)
            if int(source_event_seq) > prev_seq:
                merged_meta["state_synced_seq"] = int(source_event_seq)
                cur.execute(
                    "UPDATE threads SET meta_json=? WHERE thread_id=? AND owner_ref=?",
                    (_json(merged_meta), source_thread_id, self.owner_ref),
                )

            return final_version, applied

    def context(self, thread_id: str, seq: int, n: int = 5) -> list[ThreadEvent]:
        if self.get_thread(thread_id) is None:
            raise KeyError(f"thread 不存在: {thread_id}")
        with self._read() as cur:
            cur.execute(
                "SELECT * FROM events WHERE thread_id=? AND seq BETWEEN ? AND ? ORDER BY seq",
                (thread_id, max(1, int(seq) - int(n)), int(seq) + int(n)),
            )
            return [self._event(row) for row in cur.fetchall()]

    def scroll(
        self, thread_id: str, seq: int, direction: str, n: int = 5
    ) -> list[ThreadEvent]:
        if self.get_thread(thread_id) is None:
            raise KeyError(f"thread 不存在: {thread_id}")
        if direction not in {"before", "after"}:
            raise ValueError("direction 必须是 before 或 after")
        order = "DESC" if direction == "before" else "ASC"
        op = "<" if direction == "before" else ">"
        with self._read() as cur:
            cur.execute(
                f"SELECT * FROM events WHERE thread_id=? AND seq {op} ? ORDER BY seq {order} LIMIT ?",
                (thread_id, int(seq), max(0, int(n))),
            )
            events = [self._event(row) for row in cur.fetchall()]
        return list(reversed(events)) if direction == "before" else events

    def list_journal(self, thread_id: str, turn_id: int) -> list[JournalEntry]:
        if self.get_thread(thread_id) is None:
            raise KeyError(f"thread 不存在: {thread_id}")
        with self._read() as cur:
            cur.execute(
                "SELECT * FROM tool_journal WHERE thread_id=? AND turn_id=? ORDER BY call_index",
                (thread_id, int(turn_id)),
            )
            return [self._journal(row) for row in cur.fetchall()]

    def claim_lease(
        self, thread_id: str, turn_id: int, owner: str, ttl_seconds: float
    ) -> str:
        lease_owner = str(owner or "").strip()
        if not lease_owner:
            raise ValueError("lease owner 不能为空")
        expires = (
            datetime.now(timezone.utc) + timedelta(seconds=float(ttl_seconds))
        ).isoformat()
        with self._write() as cur:
            thread = self._thread_for_cursor(cur, thread_id)
            row = cur.execute(
                "SELECT status, base_seq FROM turns WHERE thread_id=? AND turn_id=?",
                (thread_id, int(turn_id)),
            ).fetchone()
            if row is None or row["status"] != "running":
                raise ThreadConflict("只有 running turn 可以获取 lease")
            cur.execute(
                "UPDATE turns SET lease_owner=?, lease_expires_at=? WHERE thread_id=? AND turn_id=?",
                (lease_owner, expires, thread_id, int(turn_id)),
            )
            base_seq = int(row["base_seq"] or thread.head_seq)
        return f"{int(turn_id)}:{base_seq}"

    def renew_lease(
        self, thread_id: str, turn_id: int, owner: str, ttl_seconds: float
    ) -> str:
        expires = (
            datetime.now(timezone.utc) + timedelta(seconds=float(ttl_seconds))
        ).isoformat()
        with self._write() as cur:
            self._thread_for_cursor(cur, thread_id)
            row = cur.execute(
                "SELECT status, base_seq, lease_owner FROM turns WHERE thread_id=? AND turn_id=?",
                (thread_id, int(turn_id)),
            ).fetchone()
            if row is None or row["lease_owner"] != owner or row["status"] != "running":
                raise ThreadConflict("lease 不属于该 worker 或 turn 已结束")
            cur.execute(
                "UPDATE turns SET lease_expires_at=? WHERE thread_id=? AND turn_id=?",
                (expires, thread_id, int(turn_id)),
            )
            return f"{int(turn_id)}:{int(row['base_seq'] or 0)}"

    def expire_due_leases(self, *, now: str | None = None) -> list[TurnRecord]:
        current = now or _now()
        expired: list[TurnRecord] = []
        with self._write() as cur:
            cur.execute(
                """
                SELECT * FROM turns
                WHERE status='running' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?
                  AND thread_id IN (SELECT thread_id FROM threads WHERE owner_ref=?)
                """,
                (current, self.owner_ref),
            )
            rows = cur.fetchall()
            for row in rows:
                record = self._turn(row)
                thread = self._thread_for_cursor(cur, record.thread_id)
                head = thread.head_seq + 1
                self._insert_event(
                    cur,
                    record.thread_id,
                    head,
                    record.turn_id,
                    NewEvent(
                        kind="user_input",
                        role="user",
                        text=record.input.text,
                        payload={
                            "text": record.input.text,
                            "content_refs": record.input.content_refs,
                        },
                        channel_id=record.channel_id,
                        endpoint_id=record.endpoint_id,
                        author_ref=record.author_ref,
                    ),
                    current,
                )
                head += 1
                finished_tools, unknown_tools = self._journal_names(
                    cur, record.thread_id, record.turn_id
                )
                self._insert_event(
                    cur,
                    record.thread_id,
                    head,
                    record.turn_id,
                    NewEvent(
                        kind="turn_interrupted",
                        role="system",
                        text="worker lease 已过期",
                        payload={
                            "turn_id": record.turn_id,
                            "reason": "lease_expired",
                            "finished_tools": finished_tools,
                            "unknown_tools": unknown_tools,
                        },
                    ),
                    current,
                )
                cur.execute(
                    "UPDATE turns SET status='interrupted', error=?, finished_at=? WHERE thread_id=? AND turn_id=?",
                    ("lease expired", current, record.thread_id, record.turn_id),
                )
                cur.execute(
                    "UPDATE threads SET head_seq=?, updated_at=? WHERE thread_id=?",
                    (head, current, record.thread_id),
                )
                expired.append(replace(record, status="interrupted", error="lease expired"))
        return expired

    @staticmethod
    def _journal_names(
        cur: sqlite3.Cursor, thread_id: str, turn_id: int
    ) -> tuple[list[str], list[str]]:
        cur.execute(
            "SELECT tool_name, status FROM tool_journal WHERE thread_id=? AND turn_id=? ORDER BY call_index",
            (thread_id, int(turn_id)),
        )
        finished: list[str] = []
        unknown: list[str] = []
        for row in cur.fetchall():
            name = str(row["tool_name"])
            if row["status"] == "finished":
                finished.append(name)
            elif row["status"] == "started":
                unknown.append(name)
        return finished, unknown

    def close(self) -> None:
        with self._lock:
            for rconn in self._read_conns:
                try:
                    rconn.close()
                except Exception:
                    pass
            self._read_conns.clear()
            self._read_local = threading.local()
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _thread_for_cursor(self, cur: sqlite3.Cursor, thread_id: str) -> ThreadMeta:
        row = cur.execute(
            "SELECT * FROM threads WHERE thread_id=? AND owner_ref=?",
            (thread_id, self.owner_ref),
        ).fetchone()
        if row is None:
            raise KeyError(f"thread 不存在: {thread_id}")
        return self._thread(row)

    def _require_open_thread(self, cur: sqlite3.Cursor, thread_id: str) -> ThreadMeta:
        thread = self._thread_for_cursor(cur, thread_id)
        if thread.status != "open":
            raise ThreadConflict(f"thread 已归档: {thread_id}")
        return thread

    @staticmethod
    def _insert_event(
        cur: sqlite3.Cursor,
        thread_id: str,
        seq: int,
        turn_id: int | None,
        event: NewEvent,
        created_at: str,
    ) -> None:
        cur.execute(
            """
            INSERT INTO events(thread_id, seq, turn_id, kind, role, text, payload,
                               channel_id, endpoint_id, author_ref, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                thread_id,
                seq,
                turn_id,
                event.kind,
                event.role,
                event.text,
                _json(event.payload),
                event.channel_id,
                event.endpoint_id,
                event.author_ref,
                created_at,
            ),
        )
        cur.execute(
            "INSERT INTO events_fts(text, thread_id, event_seq, created_at, channel_id, role, kind) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                event.text,
                thread_id,
                seq,
                created_at,
                event.channel_id,
                event.role,
                event.kind,
            ),
        )

    @staticmethod
    def _parse_meta_json(row: sqlite3.Row) -> dict[str, Any]:
        try:
            raw = row["meta_json"]
        except (KeyError, IndexError):
            return {}
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    @classmethod
    def _thread(cls, row: sqlite3.Row) -> ThreadMeta:
        return ThreadMeta(
            thread_id=str(row["thread_id"]),
            owner_ref=str(row["owner_ref"]),
            kind=str(row["kind"]),
            parent_thread_id=row["parent_thread_id"],
            title=row["title"],
            head_seq=int(row["head_seq"]),
            last_turn_id=int(row["last_turn_id"]),
            status=str(row["status"]),
            legacy_session_id=row["legacy_session_id"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            meta=cls._parse_meta_json(row),
        )

    @classmethod
    def _summary(cls, row: sqlite3.Row) -> ThreadSummary:
        return ThreadSummary(
            thread_id=str(row["thread_id"]),
            owner_ref=str(row["owner_ref"]),
            kind=str(row["kind"]),
            title=row["title"],
            head_seq=int(row["head_seq"]),
            last_turn_id=int(row["last_turn_id"]),
            status=str(row["status"]),
            updated_at=str(row["updated_at"]),
            parent_thread_id=row["parent_thread_id"],
            meta=cls._parse_meta_json(row),
        )

    @staticmethod
    def _turn(row: sqlite3.Row) -> TurnRecord:
        return TurnRecord(
            thread_id=str(row["thread_id"]),
            turn_id=int(row["turn_id"]),
            kind=str(row["kind"]),
            status=str(row["status"]),
            base_seq=int(row["base_seq"]) if row["base_seq"] is not None else None,
            input=TurnInput.from_dict(json.loads(row["input_ref"])),
            channel_id=row["channel_id"],
            endpoint_id=row["endpoint_id"],
            author_ref=row["author_ref"],
            error=row["error"],
            created_at=str(row["created_at"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    @staticmethod
    def _event(row: sqlite3.Row) -> ThreadEvent:
        raw = json.loads(row["payload"])
        return ThreadEvent(
            thread_id=str(row["thread_id"]),
            seq=int(row["seq"]),
            turn_id=int(row["turn_id"]) if row["turn_id"] is not None else None,
            kind=str(row["kind"]),
            role=row["role"],
            text=str(row["text"]),
            payload=raw if isinstance(raw, dict) else {},
            channel_id=row["channel_id"],
            endpoint_id=row["endpoint_id"],
            author_ref=row["author_ref"],
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _checkpoint(raw: dict[str, Any]) -> ThreadCheckpoint:
        values = dict(raw)
        for key in (
            "recent_messages",
            "active_goals",
            "decisions",
            "open_questions",
            "artifact_refs",
        ):
            if not isinstance(values.get(key), list):
                values[key] = []
        if not isinstance(values.get("jobs"), dict):
            values["jobs"] = {}
        if not isinstance(values.get("token_usage"), dict):
            values["token_usage"] = {}
        return ThreadCheckpoint(
            thread_id=str(values.get("thread_id", "")),
            upto_seq=int(values.get("upto_seq", 0)),
            turn_count=int(values.get("turn_count", 0)),
            compression_round=int(values.get("compression_round", 0)),
            running_summary=values.get("running_summary"),
            recent_messages=values["recent_messages"],
            active_goals=values["active_goals"],
            decisions=[str(item) for item in values["decisions"]],
            open_questions=[str(item) for item in values["open_questions"]],
            artifact_refs=values["artifact_refs"],
            jobs=values["jobs"],
            preferred_llm_provider=values.get("preferred_llm_provider"),
            token_usage={
                str(key): int(value) for key, value in values["token_usage"].items()
            },
        )

    @staticmethod
    def _inbox(row: sqlite3.Row) -> InboxItem:
        return InboxItem(
            thread_id=str(row["thread_id"]),
            inbox_id=int(row["inbox_id"]),
            kind=str(row["kind"]),
            payload=json.loads(row["payload"]),
            wake=bool(row["wake"]),
            consumed_turn_id=(
                int(row["consumed_turn_id"])
                if row["consumed_turn_id"] is not None
                else None
            ),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _journal(row: sqlite3.Row) -> JournalEntry:
        return JournalEntry(
            key=JournalKey(
                str(row["thread_id"]), int(row["turn_id"]), int(row["call_index"])
            ),
            tool_name=str(row["tool_name"]),
            args_hash=str(row["args_hash"]),
            side_effect=bool(row["side_effect"]),
            status=str(row["status"]),
            result_summary=row["result_summary"],
            result_ref=row["result_ref"],
            created_at=str(row["created_at"]),
            finished_at=row["finished_at"],
        )

    @staticmethod
    def _live_state_item(row: sqlite3.Row) -> LiveStateItem:
        return LiveStateItem(
            owner_ref=str(row["owner_ref"]),
            item_key=str(row["item_key"]),
            category=str(row["category"]),
            status=str(row["status"]),
            summary=str(row["summary"]),
            source_thread_id=str(row["source_thread_id"]),
            source_event_seq=int(row["source_event_seq"]),
            version=int(row["version"]),
            updated_at=str(row["updated_at"]),
            expires_at=row["expires_at"],
        )
