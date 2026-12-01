"""Offline commands for Thread migration and principal administration."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from agent_core.thread.importer import (
    merge_long_term_memory,
    merge_principal_threads,
    migrate_memory_base,
)
from system.automation.auth.cleanup import (
    DEFAULT_EXTRA_DROP_LEGACY,
    cleanup_principals_db,
    format_cleanup_report,
)
from system.automation.auth.store import AuthStore, default_auth_db_path


def main_thread_admin(argv: list[str]) -> int:
    if not argv:
        print(
            "用法: macchiato migrate threads | macchiato principal bootstrap|merge|cleanup"
        )
        return 2
    if argv[0] == "migrate":
        return _migrate(argv[1:])
    if argv[0] == "principal":
        return _principal(argv[1:])
    print(f"未知命令: {argv[0]}")
    return 2


def _migrate(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="macchiato migrate")
    parser.add_argument("topic", nargs="?", default="threads")
    parser.add_argument("--memory-base", default="data/memory")
    parser.add_argument("--auth-db", default=default_auth_db_path())
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.topic != "threads":
        print("目前只支持 migrate threads")
        return 2
    auth = AuthStore(args.auth_db)
    try:
        report = migrate_memory_base(
            args.memory_base, auth, dry_run=args.dry_run
        )
    finally:
        auth.close()
    print(
        f"principals={len(report.principals)} threads={len(report.threads)} "
        f"skipped={len(report.skipped)} dry_run={report.dry_run}"
    )
    return 0


def _principal(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="macchiato principal")
    sub = parser.add_subparsers(dest="action", required=True)
    default_db = default_auth_db_path()
    boot = sub.add_parser("bootstrap")
    boot.add_argument("--name", required=True)
    boot.add_argument("--uid", type=int, default=0)
    boot.add_argument("--host-id", default="local")
    boot.add_argument("--auth-db", default=default_db)
    boot.add_argument("--memory-dir", default="data/principals/admin")
    merge = sub.add_parser("merge")
    merge.add_argument("--from", dest="source_id", required=True)
    merge.add_argument("--into", dest="target_id", required=True)
    merge.add_argument("--auth-db", default=default_db)
    merge.add_argument("--source-db", default=None)
    merge.add_argument("--target-db", default=None)
    cleanup = sub.add_parser(
        "cleanup",
        help="清理 principals.db 中的历史脏数据（默认 dry-run，不修改数据库）",
    )
    cleanup.add_argument("--auth-db", default=default_db)
    cleanup.add_argument(
        "--apply",
        action="store_true",
        help="先创建时间戳备份再执行清理（默认仅 dry-run 检查）",
    )
    cleanup.add_argument(
        "--drop-legacy",
        action="append",
        default=[],
        help="额外要删除的 legacy_key（可重复传入）",
    )
    args = parser.parse_args(argv)
    if args.action == "cleanup":
        extra = list(DEFAULT_EXTRA_DROP_LEGACY) + list(args.drop_legacy or [])
        report = cleanup_principals_db(
            args.auth_db, apply=bool(args.apply), extra_drop_legacy=extra
        )
        print(format_cleanup_report(report))
        return 0
    auth = AuthStore(args.auth_db)
    try:
        if args.action == "bootstrap":
            from agent_core.bash_os_user import canonical_principal_os_user

            memory_dir = str(Path(args.memory_dir))
            Path(memory_dir).mkdir(parents=True, exist_ok=True)
            legacy_key = f"cli:{args.host_id}:{args.uid}"
            principal = auth.ensure_principal(
                display_name=args.name,
                memory_dir=memory_dir,
                os_user=None,
                role="admin",
                legacy_key=legacy_key,
            )
            os_user = canonical_principal_os_user(principal.principal_id)
            principal = (
                auth.set_principal_os_user(principal.principal_id, os_user)
                or principal
            )
            binding = auth.bind_login(
                principal_id=principal.principal_id,
                channel_id="cli",
                external_id=f"{args.host_id}:{args.uid}",
            )
            print(f"principal={principal.principal_id} binding={binding.binding_id}")
            return 0
        source = auth.get_principal(args.source_id)
        target = auth.get_principal(args.target_id)
        if source is None or target is None:
            print("principal 不存在")
            return 1
        if source.principal_id == target.principal_id:
            print("不能将 principal 合并到自身")
            return 1
        if source.status != "active" or target.status != "active":
            print(
                f"只能合并 active 状态的 principal（source={source.status}, target={target.status}）"
            )
            return 1
        source_db = args.source_db or str(Path(source.memory_dir) / "threads.db")
        target_db = args.target_db or str(Path(target.memory_dir) / "threads.db")
        copied = merge_principal_threads(
            source_db,
            target_db,
            source_owner=source.principal_id,
            target_owner=target.principal_id,
        )
        mem_merged = merge_long_term_memory(
            source.memory_dir,
            target.memory_dir,
            source_label=source.principal_id,
        )
        auth.mark_merged(source.principal_id, target.principal_id)
        print(f"merged threads={copied} memory_appended={mem_merged}")
        return 0
    finally:
        auth.close()


if __name__ == "__main__":
    sys.exit(main_thread_admin(sys.argv[1:]))
