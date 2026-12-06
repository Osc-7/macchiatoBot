"""SQLite store for principals, bindings and active thread pointers."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .models import LoginBinding, Principal, Space


def default_auth_db_path() -> str:
    """Resolve the default path to principals.db respecting env overrides."""
    auth_db = os.environ.get("MACCHIATO_AUTH_DB", "").strip()
    if auth_db:
        return auth_db
    test_dir = os.environ.get("SCHEDULE_AGENT_TEST_DATA_DIR", "").strip()
    if test_dir:
        return str(Path(test_dir) / "auth" / "principals.db")
    return "data/auth/principals.db"


def local_channel_ipc_token_path(
    channel_id: str, auth_db_path: str | None = None
) -> Path:
    safe_ch = (
        "".join(
            c
            for c in (channel_id or "").strip().lower()
            if c.isalnum() or c in {"-", "_"}
        )
        or "channel"
    )
    db_path = Path(auth_db_path or default_auth_db_path())
    return db_path.parent / f".{safe_ch}_ipc.token"


def resolve_local_channel_ipc_token(
    channel_id: str,
    *,
    auth_db_path: str | None = None,
    create_if_missing: bool = False,
) -> str | None:
    """Read (or lazily generate) a local IPC channel secret stored beside principals.db.

    Permissions are restricted to ``0600`` and owned by the auth directory's owner
    so both a root daemon (``--automation-root``) and a non-root deploy-user gateway
    (e.g. ``ubuntu``) can authenticate while isolated ``m_*`` sandbox users cannot
    read the secret.
    """
    token_path = local_channel_ipc_token_path(channel_id, auth_db_path)
    try:
        if token_path.is_file():
            val = token_path.read_text(encoding="utf-8").strip()
            if val:
                return val
    except OSError:
        return None
    if not create_if_missing:
        return None
    try:
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(32)
        fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (token + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(token_path, 0o600)
        if os.geteuid() == 0:
            dir_st = token_path.parent.stat()
            if dir_st.st_uid != 0 or dir_st.st_gid != 0:
                os.chown(token_path, dir_st.st_uid, dir_st.st_gid)
        return token
    except OSError:
        return None


def principal_bash_identity(
    store: Any,
    owner_ref: str,
    admin_owners: Any = None,
    *,
    prefix: str = "m_",
) -> tuple[str, bool]:
    """Principal 的 Linux 账号，以及它是否沿用工作区管理员权限。

    新 Principal 的账号由 principal_id 生成。已经在用的 Linux 账号会保留，
    直到 daemon 能把它改名为 Principal 账号。管理员仍由旧的
    ``channel:user``、登录绑定或 ``role=admin`` 判定，sudo 挂在当前这个账号上。
    """
    ref = (owner_ref or "").strip()
    if not ref or store is None:
        return "", False
    principal = store.get_principal(ref)
    if principal is None:
        getter = getattr(store, "get_space", None)
        space = getter(ref) if callable(getter) else None
        if space is None:
            return "", False
        return str(getattr(space, "os_user", "") or "").strip(), False

    from agent_core.bash_os_user import canonical_principal_os_user

    stored = str(getattr(principal, "os_user", "") or "").strip()
    name = stored or canonical_principal_os_user(
        str(principal.principal_id), prefix=prefix
    )

    owners = {str(item).strip() for item in (admin_owners or []) if str(item).strip()}
    keys: set[str] = {ref}
    legacy = str(getattr(principal, "legacy_key", "") or "").strip()
    if legacy:
        keys.add(legacy)
    lister = getattr(store, "list_bindings", None)
    if callable(lister):
        for binding in lister(principal.principal_id):
            channel = str(getattr(binding, "channel_id", "") or "").strip()
            external = str(getattr(binding, "external_id", "") or "").strip()
            if channel and external:
                keys.add(f"{channel}:{external}")
    is_admin = str(getattr(principal, "role", "") or "") == "admin" or bool(
        keys & owners
    )
    return name, is_admin


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_seen(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class _LockedCursor:
    """Materialized cursor returned by locked AuthStore read queries."""

    def __init__(self, rows: list[sqlite3.Row]) -> None:
        self._rows = rows
        self._idx = 0

    def fetchone(self) -> sqlite3.Row | None:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self) -> list[sqlite3.Row]:
        rest = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rest

    def __iter__(self) -> Iterator[sqlite3.Row]:
        return iter(self.fetchall())


class _LockedSQLiteConnection:
    """Thread-safe proxy ensuring AuthStore reads serialize with _write() under _lock."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._raw = conn
        self._lock = lock

    def execute(self, sql: str, parameters: Any = ()) -> _LockedCursor:
        with self._lock:
            cur = self._raw.execute(sql, parameters)
            try:
                rows = cur.fetchall()
            finally:
                cur.close()
        return _LockedCursor(rows)

    def close(self) -> None:
        with self._lock:
            self._raw.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class AuthStore:
    def __init__(self, db_path: str) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        raw_conn = sqlite3.connect(str(self._path), check_same_thread=False, timeout=30.0)
        raw_conn.row_factory = sqlite3.Row
        raw_conn.execute("PRAGMA journal_mode=WAL")
        raw_conn.execute("PRAGMA busy_timeout=30000")
        self._raw_conn = raw_conn
        self._conn: Any = _LockedSQLiteConnection(raw_conn, self._lock)
        raw_conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS principals (
                principal_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                os_user TEXT,
                memory_dir TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                merged_into TEXT,
                legacy_key TEXT UNIQUE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS spaces (
                space_id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                external_id TEXT NOT NULL,
                os_user TEXT,
                memory_dir TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(channel_id, external_id)
            );
            CREATE TABLE IF NOT EXISTS login_bindings (
                binding_id TEXT PRIMARY KEY,
                principal_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                external_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                revoked_at TEXT,
                UNIQUE(channel_id, external_id)
            );
            CREATE TABLE IF NOT EXISTS binding_codes (
                code_hash TEXT PRIMARY KEY,
                principal_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used_at TEXT
            );
            CREATE TABLE IF NOT EXISTS channel_credentials (
                channel_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS active_threads (
                owner_ref TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS endpoint_overrides (
                principal_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                endpoint_id TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(principal_id, channel_id, endpoint_id)
            );
            CREATE TABLE IF NOT EXISTS endpoint_presence (
                owner_ref TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                endpoint_id TEXT NOT NULL,
                delivery TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                thread_id TEXT,
                PRIMARY KEY(owner_ref, channel_id, endpoint_id)
            );
            CREATE TABLE IF NOT EXISTS principal_remote_workspaces (
                principal_id TEXT PRIMARY KEY,
                login TEXT NOT NULL,
                path TEXT NOT NULL,
                snapshot_json TEXT,
                updated_at TEXT NOT NULL
            );
            """
        )
        self._ensure_presence_thread_column()
        self._ensure_remote_workspace_snapshot_column()
        self._ensure_space_os_user_column()
        self._conn.commit()

    def _ensure_space_os_user_column(self) -> None:
        cols = {
            str(row[1])
            for row in self._conn.execute("PRAGMA table_info(spaces)")
        }
        if "os_user" not in cols:
            self._raw_conn.execute("ALTER TABLE spaces ADD COLUMN os_user TEXT")
        rows = self._raw_conn.execute(
            "SELECT space_id, channel_id, external_id FROM spaces WHERE os_user IS NULL OR os_user=''"
        ).fetchall()
        if rows:
            from agent_core.bash_os_user import logic_os_user_name

            for row in rows:
                name = logic_os_user_name(str(row["channel_id"]), str(row["external_id"]))
                self._raw_conn.execute(
                    "UPDATE spaces SET os_user=? WHERE space_id=?",
                    (name, str(row["space_id"])),
                )

    def _ensure_presence_thread_column(self) -> None:
        cols = {
            str(row[1])
            for row in self._conn.execute("PRAGMA table_info(endpoint_presence)")
        }
        if "thread_id" not in cols:
            self._conn.execute(
                "ALTER TABLE endpoint_presence ADD COLUMN thread_id TEXT"
            )

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._raw_conn.cursor()
            try:
                yield cur
                self._raw_conn.commit()
            except Exception:
                self._raw_conn.rollback()
                raise
            finally:
                cur.close()

    def ensure_principal(
        self,
        *,
        display_name: str,
        memory_dir: str,
        os_user: str | None = None,
        role: str = "user",
        legacy_key: str | None = None,
        principal_id: str | None = None,
    ) -> Principal:
        if legacy_key:
            found = self.get_principal_by_legacy(legacy_key)
            if found is not None:
                return found
        principal_id = principal_id or f"p_{uuid.uuid4().hex}"
        with self._write() as cur:
            cur.execute(
                """
                INSERT INTO principals
                    (principal_id, display_name, role, os_user, memory_dir, legacy_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (principal_id, display_name, role, os_user, memory_dir, legacy_key, _now()),
            )
        return self.get_principal(principal_id)  # type: ignore[return-value]

    def get_principal(self, principal_id: str) -> Principal | None:
        row = self._conn.execute(
            "SELECT * FROM principals WHERE principal_id=?",
            (principal_id,),
        ).fetchone()
        return _principal(row) if row else None

    def list_principals(self, *, status: str | None = None) -> list[Principal]:
        """List principals, optionally filtered by ``status`` (e.g. ``'active'``)."""
        if status is not None:
            rows = self._conn.execute(
                "SELECT * FROM principals WHERE status=? ORDER BY created_at ASC",
                (str(status),),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM principals ORDER BY created_at ASC"
            ).fetchall()
        return [_principal(row) for row in rows]

    def get_principal_by_legacy(self, legacy_key: str) -> Principal | None:
        row = self._conn.execute(
            "SELECT * FROM principals WHERE legacy_key=?",
            (legacy_key,),
        ).fetchone()
        return _principal(row) if row else None

    def ensure_space(
        self,
        *,
        channel_id: str,
        external_id: str,
        memory_dir: str,
        os_user: str | None = None,
    ) -> Space:
        row = self._conn.execute(
            "SELECT * FROM spaces WHERE channel_id=? AND external_id=?",
            (channel_id, external_id),
        ).fetchone()
        if row is not None:
            return _space(row)
        from agent_core.bash_os_user import canonical_space_os_user

        space_id = f"s_{uuid.uuid4().hex}"
        resolved_os_user = (os_user or "").strip() or canonical_space_os_user(space_id)
        with self._write() as cur:
            cur.execute(
                "INSERT INTO spaces(space_id, channel_id, external_id, os_user, memory_dir, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (space_id, channel_id, external_id, resolved_os_user, memory_dir, _now()),
            )
        return self.get_space(space_id)  # type: ignore[return-value]

    def get_space(self, space_id: str) -> Space | None:
        row = self._conn.execute(
            "SELECT * FROM spaces WHERE space_id=?",
            (space_id,),
        ).fetchone()
        return _space(row) if row else None

    def get_space_by_external(self, channel_id: str, external_id: str) -> Space | None:
        row = self._conn.execute(
            "SELECT * FROM spaces WHERE channel_id=? AND external_id=?",
            (channel_id, external_id),
        ).fetchone()
        return _space(row) if row else None

    def bind_login(
        self, *, principal_id: str, channel_id: str, external_id: str
    ) -> LoginBinding:
        existing = self.find_binding(channel_id, external_id)
        # 已绑定的外部身份不能改挂到另一个 Principal。要换人须先撤销绑定。
        if existing is not None:
            if existing.principal_id != principal_id:
                raise ValueError("该外部身份已绑定到其他 Principal，不能改挂")
            return existing
        binding_id = (
            existing.binding_id
            if existing is not None
            else f"b_{uuid.uuid4().hex}"
        )
        with self._write() as cur:
            cur.execute(
                """
                INSERT INTO login_bindings
                    (binding_id, principal_id, channel_id, external_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(channel_id, external_id) DO UPDATE SET
                    principal_id=excluded.principal_id,
                    binding_id=excluded.binding_id,
                    revoked_at=NULL
                """,
                (binding_id, principal_id, channel_id, external_id, _now()),
            )
        found = self.find_binding(channel_id, external_id)
        if found is None:
            raise RuntimeError("binding 写入失败")
        return found

    def list_bindings(self, principal_id: str) -> list[LoginBinding]:
        rows = self._conn.execute(
            """
            SELECT * FROM login_bindings
            WHERE principal_id=? AND revoked_at IS NULL
            """,
            (principal_id,),
        ).fetchall()
        return [
            LoginBinding(
                binding_id=str(row["binding_id"]),
                principal_id=str(row["principal_id"]),
                channel_id=str(row["channel_id"]),
                external_id=str(row["external_id"]),
                revoked_at=row["revoked_at"],
            )
            for row in rows
        ]

    def find_binding(self, channel_id: str, external_id: str) -> LoginBinding | None:
        row = self._conn.execute(
            """
            SELECT * FROM login_bindings
            WHERE channel_id=? AND external_id=? AND revoked_at IS NULL
            """,
            (channel_id, external_id),
        ).fetchone()
        if row is None:
            return None
        return LoginBinding(
            binding_id=str(row["binding_id"]),
            principal_id=str(row["principal_id"]),
            channel_id=str(row["channel_id"]),
            external_id=str(row["external_id"]),
            revoked_at=row["revoked_at"],
        )

    def issue_binding_code(
        self, principal_id: str, channel_id: str, *, ttl_seconds: int = 600
    ) -> str:
        now = _now()
        expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()
        with self._write() as cur:
            cur.execute("DELETE FROM binding_codes WHERE expires_at < ?", (now,))
            for _ in range(10):
                code = f"{secrets.randbelow(1_000_000):06d}"
                try:
                    cur.execute(
                        "INSERT INTO binding_codes(code_hash, principal_id, channel_id, expires_at) VALUES (?, ?, ?, ?)",
                        (_hash_secret(code), principal_id, channel_id, expires),
                    )
                    return code
                except sqlite3.IntegrityError:
                    continue
        raise RuntimeError("生成绑定码失败，请重试")

    _BIND_MAX_FAILS = 5
    _BIND_WINDOW_SECONDS = 600.0

    def _record_bind_failure(self, external_id: str) -> None:
        import time as _time

        now = _time.monotonic()
        fails_map = getattr(self, "_bind_failures", None)
        if fails_map is None:
            fails_map = {}
            self._bind_failures = fails_map
        bucket = [
            ts for ts in fails_map.get(external_id, []) if now - ts < self._BIND_WINDOW_SECONDS
        ]
        bucket.append(now)
        fails_map[external_id] = bucket

    def _check_bind_rate_limit(self, external_id: str) -> None:
        import time as _time

        now = _time.monotonic()
        fails_map = getattr(self, "_bind_failures", None)
        if not fails_map:
            return
        bucket = [
            ts for ts in fails_map.get(external_id, []) if now - ts < self._BIND_WINDOW_SECONDS
        ]
        fails_map[external_id] = bucket
        if len(bucket) >= self._BIND_MAX_FAILS:
            raise ValueError("绑定码尝试次数过多，请 10 分钟后重试")

    def redeem_binding_code(self, code: str, *, channel_id: str, external_id: str) -> LoginBinding:
        self._check_bind_rate_limit(external_id)
        digest = _hash_secret(code.strip())
        now = _now()
        with self._write() as cur:
            row = cur.execute(
                "SELECT * FROM binding_codes WHERE code_hash=?",
                (digest,),
            ).fetchone()
            if row is None or row["used_at"] is not None:
                self._record_bind_failure(external_id)
                raise ValueError("绑定码无效")
            if str(row["channel_id"]) != channel_id:
                self._record_bind_failure(external_id)
                raise ValueError("绑定码频道不匹配")
            if str(row["expires_at"]) < now:
                self._record_bind_failure(external_id)
                raise ValueError("绑定码已过期")
            target_pid = str(row["principal_id"])
            p_row = cur.execute(
                "SELECT status FROM principals WHERE principal_id=?",
                (target_pid,),
            ).fetchone()
            if p_row is None or str(p_row["status"] or "") != "active":
                raise ValueError("目标 Principal 不可用")
            existing = cur.execute(
                """
                SELECT binding_id, principal_id FROM login_bindings
                WHERE channel_id=? AND external_id=? AND revoked_at IS NULL
                """,
                (channel_id, external_id),
            ).fetchone()
            if existing is not None and str(existing["principal_id"]) != target_pid:
                raise ValueError("该外部身份已绑定到其他 Principal，不能改挂")
            cur.execute(
                "UPDATE binding_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL",
                (now, digest),
            )
            if cur.rowcount != 1:
                raise ValueError("绑定码无效")
            binding_id = (
                str(existing["binding_id"])
                if existing is not None
                else f"b_{uuid.uuid4().hex}"
            )
            cur.execute(
                """
                INSERT INTO login_bindings
                    (binding_id, principal_id, channel_id, external_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(channel_id, external_id) DO UPDATE SET
                    principal_id=excluded.principal_id,
                    binding_id=excluded.binding_id,
                    revoked_at=NULL
                """,
                (binding_id, target_pid, channel_id, external_id, now),
            )
        fails_map = getattr(self, "_bind_failures", None)
        if fails_map is not None:
            fails_map.pop(external_id, None)
        return LoginBinding(
            binding_id=binding_id,
            principal_id=target_pid,
            channel_id=channel_id,
            external_id=external_id,
            revoked_at=None,
        )

    def set_channel_token(self, channel_id: str, token: str) -> None:
        with self._write() as cur:
            cur.execute(
                """
                INSERT INTO channel_credentials(channel_id, token_hash) VALUES (?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET token_hash=excluded.token_hash
                """,
                (channel_id, _hash_secret(token)),
            )

    def clear_channel_token(self, channel_id: str) -> None:
        with self._write() as cur:
            cur.execute(
                "DELETE FROM channel_credentials WHERE channel_id=?",
                (channel_id,),
            )

    def has_channel_token(self, channel_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM channel_credentials WHERE channel_id=?",
            (channel_id,),
        ).fetchone()
        return row is not None

    def verify_channel_token(
        self,
        channel_id: str,
        token: str | None,
        *,
        allow_unconfigured: bool = True,
    ) -> bool:
        row = self._conn.execute(
            "SELECT token_hash FROM channel_credentials WHERE channel_id=?",
            (channel_id,),
        ).fetchone()
        if row is None:
            return bool(allow_unconfigured)
        if not token:
            return False
        return hmac.compare_digest(str(row["token_hash"]), _hash_secret(token))

    def set_active_thread(self, owner_ref: str, thread_id: str) -> None:
        with self._write() as cur:
            cur.execute(
                """
                INSERT INTO active_threads(owner_ref, thread_id, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(owner_ref) DO UPDATE SET thread_id=excluded.thread_id, updated_at=excluded.updated_at
                """,
                (owner_ref, thread_id, _now()),
            )

    def get_active_thread(self, owner_ref: str) -> str | None:
        row = self._conn.execute(
            "SELECT thread_id FROM active_threads WHERE owner_ref=?",
            (owner_ref,),
        ).fetchone()
        return str(row["thread_id"]) if row else None

    def set_endpoint_override(
        self, principal_id: str, channel_id: str, endpoint_id: str, thread_id: str
    ) -> None:
        with self._write() as cur:
            cur.execute(
                """
                INSERT INTO endpoint_overrides
                    (principal_id, channel_id, endpoint_id, thread_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(principal_id, channel_id, endpoint_id) DO UPDATE SET
                    thread_id=excluded.thread_id, updated_at=excluded.updated_at
                """,
                (principal_id, channel_id, endpoint_id, thread_id, _now()),
            )

    def clear_endpoint_override(
        self, principal_id: str, channel_id: str, endpoint_id: str
    ) -> None:
        with self._write() as cur:
            row = cur.execute(
                """
                SELECT thread_id FROM endpoint_overrides
                WHERE principal_id=? AND channel_id=? AND endpoint_id=?
                """,
                (principal_id, channel_id, endpoint_id),
            ).fetchone()
            cur.execute(
                """
                DELETE FROM endpoint_overrides
                WHERE principal_id=? AND channel_id=? AND endpoint_id=?
                """,
                (principal_id, channel_id, endpoint_id),
            )
            if row is not None:
                cur.execute(
                    """
                    UPDATE endpoint_presence
                    SET thread_id=NULL
                    WHERE owner_ref=? AND channel_id=? AND endpoint_id=? AND thread_id=?
                    """,
                    (principal_id, channel_id, endpoint_id, row["thread_id"]),
                )

    def get_endpoint_override(
        self, principal_id: str, channel_id: str, endpoint_id: str
    ) -> str | None:
        row = self._conn.execute(
            """
            SELECT thread_id FROM endpoint_overrides
            WHERE principal_id=? AND channel_id=? AND endpoint_id=?
            """,
            (principal_id, channel_id, endpoint_id),
        ).fetchone()
        return str(row["thread_id"]) if row else None

    def touch_presence(
        self,
        owner_ref: str,
        channel_id: str,
        endpoint_id: str,
        delivery: str = "{}",
        *,
        thread_id: str | None = None,
    ) -> None:
        tid = (thread_id or "").strip() or None
        with self._write() as cur:
            cur.execute(
                """
                INSERT INTO endpoint_presence
                    (owner_ref, channel_id, endpoint_id, delivery, last_seen_at, thread_id)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_ref, channel_id, endpoint_id) DO UPDATE SET
                    delivery=excluded.delivery,
                    last_seen_at=excluded.last_seen_at,
                    thread_id=COALESCE(excluded.thread_id, endpoint_presence.thread_id)
                """,
                (owner_ref, channel_id, endpoint_id, delivery, _now(), tid),
            )

    def gc_stale_presence(self, max_age_seconds: float = 7 * 24 * 3600) -> int:
        """Drop presence rows that have not been seen within ``max_age_seconds``."""
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
        removed = 0
        with self._write() as cur:
            rows = cur.execute(
                "SELECT owner_ref, channel_id, endpoint_id, last_seen_at FROM endpoint_presence"
            ).fetchall()
            for row in rows:
                seen = _parse_seen(str(row["last_seen_at"] or ""))
                if seen is None or seen >= cutoff:
                    continue
                cur.execute(
                    """
                    DELETE FROM endpoint_presence
                    WHERE owner_ref=? AND channel_id=? AND endpoint_id=?
                    """,
                    (row["owner_ref"], row["channel_id"], row["endpoint_id"]),
                )
                removed += 1
        return removed

    def list_presence(
        self, owner_ref: str
    ) -> list[tuple[str, str, str | None, str]]:
        """Return ``(channel_id, endpoint_id, thread_id, last_seen_at)`` newest first."""
        self.gc_stale_presence()
        rows = self._conn.execute(
            """
            SELECT channel_id, endpoint_id, thread_id, last_seen_at
            FROM endpoint_presence
            WHERE owner_ref=?
            ORDER BY last_seen_at DESC
            """,
            (owner_ref,),
        ).fetchall()
        return [
            (
                str(row["channel_id"]),
                str(row["endpoint_id"]),
                str(row["thread_id"]) if row["thread_id"] else None,
                str(row["last_seen_at"]),
            )
            for row in rows
        ]

    def list_endpoint_overrides(self, principal_id: str) -> list[tuple[str, str, str]]:
        """Return ``(channel_id, endpoint_id, thread_id)`` newest first."""
        rows = self._conn.execute(
            """
            SELECT channel_id, endpoint_id, thread_id FROM endpoint_overrides
            WHERE principal_id=? ORDER BY updated_at DESC
            """,
            (principal_id,),
        ).fetchall()
        return [
            (str(row["channel_id"]), str(row["endpoint_id"]), str(row["thread_id"]))
            for row in rows
        ]

    def latest_endpoint(self, owner_ref: str) -> tuple[str, str] | None:
        row = self._conn.execute(
            """
            SELECT channel_id, endpoint_id FROM endpoint_presence
            WHERE owner_ref=? ORDER BY last_seen_at DESC LIMIT 1
            """,
            (owner_ref,),
        ).fetchone()
        if row is None:
            return None
        return str(row["channel_id"]), str(row["endpoint_id"])

    def get_owner(self, owner_ref: str) -> Principal | Space | None:
        """Look up either a Principal or a Space by ``owner_ref``."""
        principal = self.get_principal(owner_ref)
        if principal is not None:
            return principal
        return self.get_space(owner_ref)

    def list_active_owners(self) -> list[tuple[str, str, str | None]]:
        """Return ``(owner_ref, memory_dir, os_user)`` for all active Principals and Spaces."""
        owners: list[tuple[str, str, str | None]] = []
        p_rows = self._conn.execute(
            "SELECT principal_id, memory_dir, os_user FROM principals WHERE status='active'"
        ).fetchall()
        for row in p_rows:
            owners.append(
                (
                    str(row["principal_id"]),
                    str(row["memory_dir"]),
                    str(row["os_user"]) if row["os_user"] else None,
                )
            )
        s_rows = self._conn.execute(
            "SELECT space_id, channel_id, external_id, memory_dir FROM spaces"
        ).fetchall()
        for row in s_rows:
            space = Space(
                space_id=str(row["space_id"]),
                channel_id=str(row["channel_id"]),
                external_id=str(row["external_id"]),
                memory_dir=str(row["memory_dir"]),
            )
            owners.append((space.space_id, space.memory_dir, space.os_user))
        return owners

    def _ensure_remote_workspace_snapshot_column(self) -> None:
        cols = {
            str(r[1])
            for r in self._conn.execute(
                "PRAGMA table_info(principal_remote_workspaces)"
            ).fetchall()
        }
        if "snapshot_json" not in cols:
            with self._write() as cur:
                cur.execute(
                    "ALTER TABLE principal_remote_workspaces ADD COLUMN snapshot_json TEXT"
                )

    def set_remote_workspace(
        self, principal_id: str, snapshot: dict[str, Any]
    ) -> None:
        import json

        login = str(snapshot.get("login") or "").strip()
        path = str(
            snapshot.get("resolved_path") or snapshot.get("requested_path") or ""
        ).strip()
        blob = json.dumps(snapshot, ensure_ascii=False, default=str)
        with self._write() as cur:
            cur.execute(
                """
                INSERT INTO principal_remote_workspaces(principal_id, login, path, snapshot_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(principal_id) DO UPDATE SET
                    login=excluded.login,
                    path=excluded.path,
                    snapshot_json=excluded.snapshot_json,
                    updated_at=excluded.updated_at
                """,
                (principal_id, login, path, blob, _now()),
            )

    def get_remote_workspace(self, principal_id: str) -> dict[str, Any] | None:
        import json

        row = self._conn.execute(
            "SELECT login, path, snapshot_json FROM principal_remote_workspaces WHERE principal_id=?",
            (principal_id,),
        ).fetchone()
        if row is None:
            return None
        raw = row["snapshot_json"]
        if raw:
            try:
                parsed = json.loads(str(raw))
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return {
            "login": str(row["login"]),
            "requested_path": str(row["path"]),
        }

    def clear_remote_workspace(self, principal_id: str) -> None:
        with self._write() as cur:
            cur.execute(
                "DELETE FROM principal_remote_workspaces WHERE principal_id=?",
                (principal_id,),
            )

    def mark_merged(self, source_id: str, target_id: str) -> None:
        """Atomically merge source Principal metadata into target Principal."""
        if source_id == target_id:
            raise ValueError("不能将 Principal 合并到自身")
        with self._write() as cur:
            src_row = cur.execute(
                "SELECT role, status FROM principals WHERE principal_id=?",
                (source_id,),
            ).fetchone()
            dst_row = cur.execute(
                "SELECT status FROM principals WHERE principal_id=?",
                (target_id,),
            ).fetchone()
            if src_row is None or dst_row is None:
                raise ValueError("source 或 target Principal 不存在")
            if str(dst_row["status"] or "") != "active":
                raise ValueError("target Principal 必须为 active 状态")
            if str(src_row["role"] or "") == "admin":
                cur.execute(
                    "UPDATE principals SET role='admin' WHERE principal_id=?",
                    (target_id,),
                )
            # Migrate active login bindings to target so bound channels stay usable.
            cur.execute(
                "UPDATE login_bindings SET principal_id=? WHERE principal_id=?",
                (target_id, source_id),
            )
            # Migrate endpoint overrides where target does not already have one.
            overrides = cur.execute(
                "SELECT channel_id, endpoint_id, thread_id, updated_at FROM endpoint_overrides WHERE principal_id=?",
                (source_id,),
            ).fetchall()
            for row in overrides:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO endpoint_overrides
                        (principal_id, channel_id, endpoint_id, thread_id, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        target_id,
                        row["channel_id"],
                        row["endpoint_id"],
                        row["thread_id"],
                        row["updated_at"],
                    ),
                )
            cur.execute(
                "DELETE FROM endpoint_overrides WHERE principal_id=?",
                (source_id,),
            )
            # Migrate endpoint presence.
            presences = cur.execute(
                "SELECT channel_id, endpoint_id, delivery, last_seen_at, thread_id FROM endpoint_presence WHERE owner_ref=?",
                (source_id,),
            ).fetchall()
            for row in presences:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO endpoint_presence
                        (owner_ref, channel_id, endpoint_id, delivery, last_seen_at, thread_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target_id,
                        row["channel_id"],
                        row["endpoint_id"],
                        row["delivery"],
                        row["last_seen_at"],
                        row["thread_id"],
                    ),
                )
            cur.execute(
                "DELETE FROM endpoint_presence WHERE owner_ref=?",
                (source_id,),
            )
            # Preserve active_thread if target has none.
            src_active = cur.execute(
                "SELECT thread_id, updated_at FROM active_threads WHERE owner_ref=?",
                (source_id,),
            ).fetchone()
            if src_active is not None:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO active_threads(owner_ref, thread_id, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (target_id, src_active["thread_id"], src_active["updated_at"]),
                )
                cur.execute(
                    "DELETE FROM active_threads WHERE owner_ref=?",
                    (source_id,),
                )
            src_rw = cur.execute(
                "SELECT login, path, updated_at, snapshot_json FROM principal_remote_workspaces WHERE principal_id=?",
                (source_id,),
            ).fetchone()
            if src_rw is not None:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO principal_remote_workspaces
                        (principal_id, login, path, updated_at, snapshot_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        target_id,
                        src_rw["login"],
                        src_rw["path"],
                        src_rw["updated_at"],
                        src_rw["snapshot_json"],
                    ),
                )
                cur.execute(
                    "DELETE FROM principal_remote_workspaces WHERE principal_id=?",
                    (source_id,),
                )
            cur.execute(
                "DELETE FROM binding_codes WHERE principal_id=?",
                (source_id,),
            )
            cur.execute(
                "UPDATE principals SET status='merged', merged_into=? WHERE principal_id=?",
                (target_id, source_id),
            )

    def set_principal_os_user(self, principal_id: str, os_user: str) -> Principal | None:
        name = (os_user or "").strip()
        if not name:
            return self.get_principal(principal_id)
        with self._write() as cur:
            cur.execute(
                "UPDATE principals SET os_user=? WHERE principal_id=? AND (os_user IS NULL OR os_user='')",
                (name, principal_id),
            )
        return self.get_principal(principal_id)

    def assign_principal_os_user(self, principal_id: str, os_user: str) -> Principal | None:
        """把 Principal 的 Linux 账号写成给定名字，覆盖早先按频道回填的值。"""
        name = (os_user or "").strip()
        if not name:
            return self.get_principal(principal_id)
        with self._write() as cur:
            cur.execute(
                "UPDATE principals SET os_user=? WHERE principal_id=?",
                (name, principal_id),
            )
        return self.get_principal(principal_id)

    def resolve_principal_os_user(self, principal: Principal) -> str:
        """已有 Linux 账号保持不变；缺账号时按 principal_id 分配。"""
        from agent_core.bash_os_user import canonical_principal_os_user

        current = (principal.os_user or "").strip()
        if current:
            return current
        name = canonical_principal_os_user(principal.principal_id)
        updated = self.assign_principal_os_user(principal.principal_id, name)
        if updated is not None and (updated.os_user or "").strip():
            return str(updated.os_user)
        return name

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _principal(row: sqlite3.Row) -> Principal:
    return Principal(
        principal_id=str(row["principal_id"]),
        display_name=str(row["display_name"]),
        role=str(row["role"]),
        os_user=row["os_user"],
        memory_dir=str(row["memory_dir"]),
        status=str(row["status"]),
        merged_into=row["merged_into"],
        legacy_key=row["legacy_key"],
    )


def _space(row: sqlite3.Row) -> Space:
    os_user = ""
    try:
        os_user = str(row["os_user"] or "").strip()
    except (IndexError, KeyError):
        os_user = ""
    return Space(
        space_id=str(row["space_id"]),
        channel_id=str(row["channel_id"]),
        external_id=str(row["external_id"]),
        memory_dir=str(row["memory_dir"]),
        os_user=os_user,
    )
