"""path_grants ACL 持久化与跨渠道 Principal 归一化测试。"""

from __future__ import annotations

import json

from agent_core.agent.path_grants import (
    add_ephemeral_path_prefix,
    append_user_path_prefix,
    clear_ephemeral_path_grants_for_tests,
    list_ephemeral_path_prefixes,
    load_user_path_prefixes,
)


def test_load_empty(tmp_path):
    assert load_user_path_prefixes(str(tmp_path / "acl"), "cli", "u1", access_mode="write") == []


def test_append_and_load_idempotent(tmp_path):
    base = str(tmp_path / "acl")
    append_user_path_prefix(base, "feishu", "ou_x", str(tmp_path / "a"), access_mode="write")
    append_user_path_prefix(base, "feishu", "ou_x", str(tmp_path / "a"), access_mode="write")
    p = load_user_path_prefixes(base, "feishu", "ou_x", access_mode="write")
    assert len(p) == 1
    assert p[0] == str((tmp_path / "a").resolve())
    f = tmp_path / "acl" / "feishu" / "ou_x" / "writable_roots.json"
    data = json.loads(f.read_text(encoding="utf-8"))
    assert len(data["prefixes"]) == 1


def test_principal_acl_shared_across_channels(tmp_path):
    """同一 Principal 在 feishu 写入的持久与临时 grant 在 cli/dsh 下立即可见。"""
    clear_ephemeral_path_grants_for_tests()
    base = str(tmp_path / "acl")
    pid = "p_abc1234567890"
    target = str(tmp_path / "shared_dir")

    append_user_path_prefix(base, "feishu", pid, target, access_mode="write", owner_ref=pid)
    assert load_user_path_prefixes(base, "cli", pid, access_mode="write", owner_ref=pid) == [
        str((tmp_path / "shared_dir").resolve())
    ]
    assert (tmp_path / "acl" / "principal" / pid / "writable_roots.json").is_file()

    add_ephemeral_path_prefix("feishu", pid, target, access_mode="read", owner_ref=pid)
    assert list_ephemeral_path_prefixes("dsh", pid, access_mode="read", owner_ref=pid) == [
        str((tmp_path / "shared_dir").resolve())
    ]
    clear_ephemeral_path_grants_for_tests()
