"""Tests for system.automation.auth.cleanup and macchiato principal cleanup CLI."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent_core.thread.store import ThreadStore
from macchiato_bot_cli.main import main_async
from macchiato_bot_cli.thread_admin import main_thread_admin
from system.automation.auth.cleanup import cleanup_principals_db
from system.automation.auth.store import AuthStore


def _seed_polluted_auth_db(tmp_path: Path) -> tuple[Path, Path, str, str]:
    db_path = tmp_path / "principals.db"
    auth = AuthStore(str(db_path))

    # 1. Noise principals (cron + subagent + cli flag; shuiyuan users are real Principals and preserved)
    auth.ensure_principal(
        display_name="sub",
        memory_dir=str(tmp_path / "sub"),
        legacy_key="subagent:abc",
    )
    auth.ensure_principal(
        display_name="cron",
        memory_dir=str(tmp_path / "cron"),
        legacy_key="cron:daily",
    )
    auth.ensure_principal(
        display_name="sy",
        memory_dir=str(tmp_path / "sy"),
        legacy_key="shuiyuan:u1",
    )
    bad = auth.ensure_principal(
        display_name="help",
        memory_dir=str(tmp_path / "h"),
        legacy_key="cli:--help",
    )
    auth.bind_login(
        principal_id=bad.principal_id,
        channel_id="cli",
        external_id="local:--help",
    )

    # 2. Feishu group wrongly stored as Principal (with an existing threads.db)
    grp_mem = tmp_path / "grp"
    grp_mem.mkdir()
    grp = auth.ensure_principal(
        display_name="feishu:oc_grp1",
        memory_dir=str(grp_mem),
        legacy_key="feishu:oc_grp1",
    )
    auth.bind_login(
        principal_id=grp.principal_id,
        channel_id="feishu",
        external_id="oc_grp1",
    )
    tstore = ThreadStore(str(grp_mem / "threads.db"), grp.principal_id)
    th = tstore.create_thread(title="group chat")
    tstore.close()

    # 3. Merged admin whose target still has role='user'
    src_admin = auth.ensure_principal(
        display_name="cli-root",
        memory_dir=str(tmp_path / "cli-root"),
        role="admin",
        legacy_key="cli:local:1000",
    )
    dst_user = auth.ensure_principal(
        display_name="feishu:ou_real",
        memory_dir=str(tmp_path / "real"),
        role="user",
        legacy_key="feishu:ou_real",
    )
    with auth._write() as cur:
        cur.execute(
            "UPDATE principals SET status='merged', merged_into=? WHERE principal_id=?",
            (dst_user.principal_id, src_admin.principal_id),
        )

    # 4. Legacy cli:root with local:root binding
    cli_root = auth.ensure_principal(
        display_name="cli:root",
        memory_dir=str(tmp_path / "root"),
        legacy_key="cli:root",
    )
    auth.bind_login(
        principal_id=cli_root.principal_id,
        channel_id="cli",
        external_id="local:root",
    )
    auth.close()
    return db_path, grp_mem, th.thread_id, dst_user.principal_id


def test_cleanup_principals_db_dry_run_and_apply(tmp_path: Path) -> None:
    db_path, grp_mem, thread_id, dst_user_id = _seed_polluted_auth_db(tmp_path)

    # Dry-run MUST NOT modify DB or create backup
    dry = cleanup_principals_db(db_path, apply=False)
    assert dry.dry_run is True
    assert dry.backup_path is None
    assert len(dry.removed_principals) == 3
    assert len(dry.converted_spaces) == 1
    assert len(dry.promoted_admins) == 1
    assert len(dry.fixed_root_bindings) == 1

    # Apply creates backup and fixes all 4 classes cleanly
    applied = cleanup_principals_db(db_path, apply=True)
    assert applied.dry_run is False
    assert applied.backup_path and Path(applied.backup_path).is_file()

    check = AuthStore(str(db_path))
    try:
        assert check.get_principal_by_legacy("subagent:abc") is None
        assert check.get_principal_by_legacy("cron:daily") is None
        assert check.get_principal_by_legacy("shuiyuan:u1") is not None
        assert check.get_principal_by_legacy("cli:--help") is None
        assert check.get_principal_by_legacy("feishu:oc_grp1") is None

        space = check.get_space_by_external("feishu", "oc_grp1")
        assert space is not None
        gstore = ThreadStore(str(grp_mem / "threads.db"), space.space_id)
        assert gstore.get_thread(thread_id) is not None
        gstore.close()

        promoted = check.get_principal(dst_user_id)
        assert promoted is not None and promoted.role == "admin"

        assert check.find_binding("cli", "local:0") is not None
        assert check.find_binding("cli", "local:root") is None
    finally:
        check.close()


def test_principal_cleanup_cli_passthrough_dry_run_and_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, _, _, dst_user_id = _seed_polluted_auth_db(tmp_path)

    # Ensure top-level main_async passes --auth-db verbatim to thread_admin
    with pytest.raises(SystemExit) as exc:
        asyncio.run(
            main_async(
                ["main.py", "principal", "cleanup", "--auth-db", str(db_path)]
            )
        )
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "[DRY-RUN]" in out
    assert "remove noise principals: 3" in out

    # DB untouched after dry-run
    check = AuthStore(str(db_path))
    try:
        assert check.get_principal_by_legacy("subagent:abc") is not None
    finally:
        check.close()

    rc = main_thread_admin(
        ["principal", "cleanup", "--auth-db", str(db_path), "--apply"]
    )
    assert rc == 0
    out_apply = capsys.readouterr().out
    assert "[APPLY]" in out_apply
    assert "backup:" in out_apply

    check2 = AuthStore(str(db_path))
    try:
        assert check2.get_principal_by_legacy("subagent:abc") is None
        promoted = check2.get_principal(dst_user_id)
        assert promoted is not None and promoted.role == "admin"
    finally:
        check2.close()


def test_principal_remote_workspace_snapshot_roundtrip(tmp_path: Path) -> None:
    auth = AuthStore(str(tmp_path / "auth.db"))
    snap = {
        "session_id": "thread:p_1:t_1",
        "login": "sii",
        "requested_path": "~/proj",
        "resolved_path": "/home/sii/proj",
        "profile": "dev",
        "status": "active",
    }
    auth.set_remote_workspace("p_1", snap)
    got = auth.get_remote_workspace("p_1")
    assert got is not None
    assert got["login"] == "sii"
    assert got["resolved_path"] == "/home/sii/proj"
    assert got["profile"] == "dev"
    auth.clear_remote_workspace("p_1")
    assert auth.get_remote_workspace("p_1") is None
    auth.close()
