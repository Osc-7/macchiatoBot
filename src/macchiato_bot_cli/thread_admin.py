"""Offline commands for principal administration."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from agent_core.thread.maintenance import (
    merge_long_term_memory,
    merge_principal_threads,
)
from system.automation.auth.cleanup import (
    DEFAULT_EXTRA_DROP_LEGACY,
    cleanup_principals_db,
    format_cleanup_report,
)
from system.automation.auth.store import AuthStore, default_auth_db_path


def main_thread_admin(argv: list[str]) -> int:
    if not argv:
        print("用法: macchiato principal bootstrap|merge|cleanup|promote-main")
        return 2
    if argv[0] == "principal":
        return _principal(argv[1:])
    print(f"未知命令: {argv[0]}")
    return 2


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
    promote = sub.add_parser(
        "promote-main",
        help="将指定 Principal 下的一条 open chat Thread 晋升为唯一主对话（幂等）",
    )
    promote.add_argument("--principal", required=True, help="目标 principal_id")
    promote.add_argument("--thread", required=True, help="要晋升的 thread_id")
    promote.add_argument("--title", default="主对话", help="主对话显示标题（默认「主对话」）")
    promote.add_argument(
        "--clear-channel",
        action="append",
        default=None,
        help="清理指向其他 Thread 的入口 override（默认 cli 与 feishu；可重复传入）",
    )
    promote.add_argument(
        "--stamp-existing-topics",
        action="store_true",
        help="为已有未打水位的非主对话 chat Thread 写入 last_digested_seq=head_seq（不改动 updated_at，避免历史话题首次补刷主对话）",
    )
    promote.add_argument("--auth-db", default=default_db)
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
        if args.action == "promote-main":
            from agent_core.thread.store import ThreadStore

            principal = auth.get_principal(args.principal)
            if principal is None or principal.status != "active":
                print(f"principal 不存在或非 active: {args.principal}")
                return 1
            db_path = Path(principal.memory_dir) / "threads.db"
            if not db_path.exists():
                print(f"threads.db 不存在: {db_path}")
                return 1
            stamped = 0
            store = ThreadStore(str(db_path), principal.principal_id)
            try:
                updated = store.set_main_thread(
                    args.thread,
                    title=args.title,
                    lock_title=True,
                )
                if args.stamp_existing_topics:
                    for item in store.list_threads(limit=500, kinds=["chat"]):
                        if item.thread_id == updated.thread_id:
                            continue
                        tmeta = item.meta or {}
                        if bool(tmeta.get("is_main")) or "last_digested_seq" in tmeta:
                            continue
                        store.update_thread_meta(
                            item.thread_id,
                            {"last_digested_seq": int(item.head_seq or 0)},
                            touch_updated_at=False,
                        )
                        stamped += 1
            finally:
                store.close()
            channels = (
                {c.strip().lower() for c in args.clear_channel if c.strip()}
                if args.clear_channel is not None
                else {"cli", "feishu"}
            )
            cleared = 0
            for ch, ep, ov_tid in auth.list_endpoint_overrides(principal.principal_id):
                if ch.strip().lower() in channels and ov_tid != updated.thread_id:
                    auth.clear_endpoint_override(principal.principal_id, ch, ep)
                    cleared += 1
            auth.set_active_thread(principal.principal_id, updated.thread_id)
            print(
                f"promoted principal={principal.principal_id} "
                f"main_thread={updated.thread_id} title={updated.title!r} "
                f"cleared_overrides={cleared} stamped_topics={stamped}"
            )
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
