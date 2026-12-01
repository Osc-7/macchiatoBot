"""Safe maintenance cleanup for polluted legacy rows in data/auth/principals.db.

Default mode is DRY-RUN (read-only). Pass ``apply=True`` (or ``--apply`` via
``macchiato principal cleanup``) during a maintenance window (after stopping
``macchiato.target``) to create a consistent timestamped SQLite backup and apply fixes:

1. Remove non-interactive noise principals (``subagent:*``, ``shuiyuan:*``, ``cron:*``,
   flag-like ``cli:-*`` / ``cli:.*`` and any ``extra_drop_legacy`` keys) plus their
   orphaned bindings, overrides, presence, active_threads, and remote workspace rows.
2. Convert Feishu group chats (``feishu:oc_*`` / ``feishu:chat_*``) wrongly stored
   in ``principals`` into proper ``spaces`` rows, rewriting ``owner_ref`` inside
   their ``threads.db`` if present.
3. Promote merge targets whose merged source Principal had ``role='admin'`` so
   merged admins keep ``role='admin'``.
4. Fix legacy ``cli:local:root`` binding to ``cli:local:0`` (matching Linux SO_PEERCRED).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from system.automation.auth.store import AuthStore

NOISE_LEGACY_PREFIXES = ("subagent:", "shuiyuan:", "cron:")
DEFAULT_EXTRA_DROP_LEGACY = ("cli:--help", "cli:2", "feishu:u42")


@dataclass
class CleanupReport:
    db_path: str
    dry_run: bool
    backup_path: str | None = None
    removed_principals: list[tuple[str, str]] = field(default_factory=list)
    converted_spaces: list[tuple[str, str, str]] = field(default_factory=list)
    promoted_admins: list[tuple[str, str]] = field(default_factory=list)
    fixed_root_bindings: list[tuple[str, str]] = field(default_factory=list)


def _is_noise_legacy_key(legacy_key: str, extra_drop: set[str]) -> bool:
    key = (legacy_key or "").strip()
    if not key:
        return False
    if key in extra_drop:
        return True
    if key.startswith(NOISE_LEGACY_PREFIXES):
        return True
    src, sep, uid = key.partition(":")
    if sep and src == "cli" and uid.startswith(("-", ".")):
        return True
    return False


def _is_feishu_group_legacy_key(legacy_key: str) -> str | None:
    key = (legacy_key or "").strip()
    if not key.startswith("feishu:"):
        return None
    ext = key.split(":", 1)[1].strip()
    if ext.startswith(("oc_", "chat_")):
        return ext
    return None


def _rewrite_threads_db_owner(
    memory_dir: str, old_owner: str, new_owner: str
) -> int:
    db_path = Path(memory_dir) / "threads.db"
    if not db_path.is_file():
        return 0
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        cur = conn.execute(
            "UPDATE threads SET owner_ref=? WHERE owner_ref=?",
            (new_owner, old_owner),
        )
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()


def _create_sqlite_backup(src_path: Path, dst_path: Path) -> None:
    src_conn = sqlite3.connect(str(src_path), timeout=30.0)
    try:
        dst_conn = sqlite3.connect(str(dst_path), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def cleanup_principals_db(
    db_path: str | Path,
    *,
    apply: bool = False,
    extra_drop_legacy: Iterable[str] = DEFAULT_EXTRA_DROP_LEGACY,
) -> CleanupReport:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Auth DB not found: {path}")

    extra_drop = {str(k).strip() for k in extra_drop_legacy if str(k).strip()}
    report = CleanupReport(db_path=str(path), dry_run=not apply)

    # First pass: inspect using read-only connection so dry-run never touches the file.
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        principals = conn.execute(
            "SELECT principal_id, display_name, role, os_user, memory_dir, status, merged_into, legacy_key FROM principals"
        ).fetchall()
        bindings = conn.execute(
            "SELECT binding_id, principal_id, channel_id, external_id FROM login_bindings WHERE revoked_at IS NULL"
        ).fetchall()
    finally:
        conn.close()

    by_id = {str(r["principal_id"]): dict(r) for r in principals}

    noise_ids: list[tuple[str, str]] = []
    group_rows: list[tuple[dict, str]] = []
    admin_promotions: list[tuple[str, str]] = []
    root_binding_fixes: list[tuple[str, str]] = []

    for row in principals:
        pid = str(row["principal_id"])
        legacy = str(row["legacy_key"] or "").strip()
        if _is_noise_legacy_key(legacy, extra_drop):
            noise_ids.append((pid, legacy))
            continue
        group_ext = _is_feishu_group_legacy_key(legacy)
        if group_ext:
            group_rows.append((dict(row), group_ext))
            continue
        if (
            str(row["status"] or "") == "merged"
            and str(row["role"] or "") == "admin"
            and row["merged_into"]
        ):
            target_id = str(row["merged_into"])
            target = by_id.get(target_id)
            if target is not None and str(target.get("role") or "") != "admin":
                admin_promotions.append(
                    (target_id, str(target.get("legacy_key") or ""))
                )

    noise_id_set = {nid for nid, _ in noise_ids}
    for b in bindings:
        if str(b["channel_id"]) == "cli" and str(b["external_id"]) == "local:root":
            pid = str(b["principal_id"])
            if pid not in noise_id_set:
                root_binding_fixes.append((str(b["binding_id"]), pid))

    report.removed_principals = list(noise_ids)
    report.promoted_admins = list(dict.fromkeys(admin_promotions))
    report.fixed_root_bindings = list(root_binding_fixes)

    if not apply:
        for row, ext in group_rows:
            report.converted_spaces.append(
                (str(row["principal_id"]), f"space:feishu:{ext}", ext)
            )
        return report

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak.{stamp}")
    _create_sqlite_backup(path, backup)
    report.backup_path = str(backup)

    store = AuthStore(str(path))
    try:
        # 1. Convert Feishu group chats to Spaces and rewrite their threads.db owner_ref.
        for row, ext in group_rows:
            pid = str(row["principal_id"])
            mem_dir = str(row["memory_dir"] or "")
            space = store.ensure_space(
                channel_id="feishu",
                external_id=ext,
                memory_dir=mem_dir,
            )
            _rewrite_threads_db_owner(mem_dir, pid, space.space_id)
            with store._write() as cur:
                cur.execute(
                    "UPDATE active_threads SET owner_ref=? WHERE owner_ref=?",
                    (space.space_id, pid),
                )
                cur.execute(
                    "DELETE FROM login_bindings WHERE principal_id=?", (pid,)
                )
                cur.execute(
                    "DELETE FROM endpoint_overrides WHERE principal_id=?", (pid,)
                )
                cur.execute(
                    "DELETE FROM endpoint_presence WHERE owner_ref=?", (pid,)
                )
                cur.execute(
                    "DELETE FROM principal_remote_workspaces WHERE principal_id=?",
                    (pid,),
                )
                cur.execute("DELETE FROM principals WHERE principal_id=?", (pid,))
            report.converted_spaces.append((pid, space.space_id, ext))

        # 2. Remove noise principals and orphaned references.
        with store._write() as cur:
            for pid, _legacy in noise_ids:
                cur.execute(
                    "DELETE FROM login_bindings WHERE principal_id=?", (pid,)
                )
                cur.execute(
                    "DELETE FROM endpoint_overrides WHERE principal_id=?", (pid,)
                )
                cur.execute(
                    "DELETE FROM endpoint_presence WHERE owner_ref=?", (pid,)
                )
                cur.execute(
                    "DELETE FROM active_threads WHERE owner_ref=?", (pid,)
                )
                cur.execute(
                    "DELETE FROM principal_remote_workspaces WHERE principal_id=?",
                    (pid,),
                )
                cur.execute("DELETE FROM principals WHERE principal_id=?", (pid,))

            # 3. Promote merged admin targets.
            for target_id, _legacy in report.promoted_admins:
                cur.execute(
                    "UPDATE principals SET role='admin' WHERE principal_id=?",
                    (target_id,),
                )

            # 4. Fix cli:local:root -> cli:local:0 (avoid conflict if local:0 already bound).
            existing_zero = cur.execute(
                "SELECT binding_id FROM login_bindings WHERE channel_id='cli' AND external_id='local:0'"
            ).fetchone()
            for binding_id, _pid in root_binding_fixes:
                if existing_zero is None:
                    cur.execute(
                        "UPDATE login_bindings SET external_id='local:0' WHERE binding_id=?",
                        (binding_id,),
                    )
                    existing_zero = (binding_id,)
    finally:
        store.close()
    return report


def format_cleanup_report(report: CleanupReport) -> str:
    mode = "APPLY" if not report.dry_run else "DRY-RUN"
    lines = [f"[{mode}] db={report.db_path}"]
    if report.backup_path:
        lines.append(f"  backup: {report.backup_path}")
    lines.append(f"  remove noise principals: {len(report.removed_principals)}")
    for pid, legacy in report.removed_principals[:10]:
        lines.append(f"    - {pid} ({legacy})")
    if len(report.removed_principals) > 10:
        lines.append(f"    ... +{len(report.removed_principals) - 10} more")
    lines.append(f"  convert Feishu groups -> spaces: {len(report.converted_spaces)}")
    for old_pid, space_id, ext in report.converted_spaces:
        lines.append(f"    - {old_pid} -> {space_id} (feishu:{ext})")
    lines.append(f"  promote merged admins: {len(report.promoted_admins)}")
    for target_id, legacy in report.promoted_admins:
        lines.append(f"    - {target_id} ({legacy}) -> role=admin")
    lines.append(f"  fix cli:local:root -> local:0: {len(report.fixed_root_bindings)}")
    for bid, pid in report.fixed_root_bindings:
        lines.append(f"    - {bid} ({pid})")
    return "\n".join(lines)
