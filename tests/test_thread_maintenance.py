"""Principal thread and long-term memory merge maintenance tests."""

from __future__ import annotations

from agent_core.thread.maintenance import (
    merge_long_term_memory,
    merge_principal_threads,
)
from agent_core.thread.models import NewEvent, ThreadCheckpoint, TurnInput
from agent_core.thread.store import ThreadStore
from system.automation.auth.store import AuthStore


def test_principal_merge_moves_threads(tmp_path):
    auth = AuthStore(str(tmp_path / "auth.db"))
    source = auth.ensure_principal(
        display_name="feishu", memory_dir=str(tmp_path / "src"), legacy_key="feishu:ou"
    )
    target = auth.ensure_principal(
        display_name="cli", memory_dir=str(tmp_path / "dst"), legacy_key="cli:root"
    )
    source_store = ThreadStore(str(tmp_path / "src.db"), source.principal_id)
    target_store = ThreadStore(str(tmp_path / "dst.db"), target.principal_id)
    thread = source_store.create_thread(title="shared")
    source_store.close()
    target_store.close()

    copied = merge_principal_threads(
        tmp_path / "src.db",
        tmp_path / "dst.db",
        source_owner=source.principal_id,
        target_owner=target.principal_id,
    )
    auth.mark_merged(source.principal_id, target.principal_id)

    assert copied == 1
    merged = ThreadStore(str(tmp_path / "dst.db"), target.principal_id)
    assert merged.get_thread(thread.thread_id) is not None
    assert auth.get_principal(source.principal_id).status == "merged"
    auth.close()
    merged.close()


def test_principal_merge_full_data_fts_memory_and_admin_role(tmp_path):
    auth = AuthStore(str(tmp_path / "auth.db"))
    src_dir = tmp_path / "src_mem"
    dst_dir = tmp_path / "dst_mem"
    (src_dir / "long_term").mkdir(parents=True)
    (dst_dir / "long_term").mkdir(parents=True)
    (src_dir / "long_term" / "MEMORY.md").write_text("# Source\n喜欢拿铁\n", encoding="utf-8")
    (dst_dir / "long_term" / "MEMORY.md").write_text("# Target\n常用 Linux\n", encoding="utf-8")

    source = auth.ensure_principal(
        display_name="cli_admin",
        memory_dir=str(src_dir),
        legacy_key="cli:local:1000",
        role="admin",
    )
    target = auth.ensure_principal(
        display_name="feishu_user",
        memory_dir=str(dst_dir),
        legacy_key="feishu:ou_target",
        role="user",
    )
    auth.bind_login(principal_id=source.principal_id, channel_id="cli", external_id="local:1000")
    auth.bind_login(principal_id=target.principal_id, channel_id="feishu", external_id="ou_target")
    auth.set_endpoint_override(source.principal_id, "cli", "ep1", "th_override")

    s_store = ThreadStore(str(src_dir / "threads.db"), source.principal_id)
    th = s_store.create_thread(title="密码学笔记")
    s_store.set_runtime_prefs(
        th.thread_id,
        approvals_reviewer="auto_review",
        approval_bypass=True,
        update_reviewer=True,
        update_bypass=True,
    )
    turn = s_store.enqueue_turn(
        th.thread_id,
        TurnInput(text="密码学测试关键字"),
        channel_id="cli",
        endpoint_id="ep1",
        author_ref=source.principal_id,
    )
    base_seq = s_store.start_turn(th.thread_id, turn.turn_id)
    s_store.commit_turn(
        th.thread_id,
        turn.turn_id,
        base_seq=base_seq,
        events=[NewEvent(kind="user_message", text="密码学测试关键字", payload={"role": "user"})],
        checkpoint=ThreadCheckpoint(
            thread_id=th.thread_id,
            upto_seq=0,
            running_summary="密码学摘要",
        ),
    )
    s_store.append_inbox(th.thread_id, "cron", {"summary": "提醒", "job": "j1"})
    s_store.close()

    # Target threads.db doesn't even exist yet -> merge_principal_threads must initialize schema
    copied = merge_principal_threads(
        src_dir / "threads.db",
        dst_dir / "threads.db",
        source_owner=source.principal_id,
        target_owner=target.principal_id,
    )
    assert copied == 1
    assert merge_long_term_memory(src_dir, dst_dir, source_label=source.principal_id) is True
    assert merge_long_term_memory(src_dir, dst_dir, source_label=source.principal_id) is False

    auth.mark_merged(source.principal_id, target.principal_id)

    updated_target = auth.get_principal(target.principal_id)
    assert updated_target is not None
    assert updated_target.role == "admin"
    binding = auth.find_binding("cli", "local:1000")
    assert binding is not None
    assert binding.principal_id == target.principal_id
    assert auth.get_endpoint_override(target.principal_id, "cli", "ep1") == "th_override"

    t_store = ThreadStore(str(dst_dir / "threads.db"), target.principal_id)
    assert t_store.get_runtime_prefs(th.thread_id) == ("auto_review", True)
    hits = t_store.search("密码学")
    assert any(h.thread_id == th.thread_id for h in hits)
    assert len(t_store.load_state(th.thread_id).pending_inbox) == 1
    t_store.close()

    merged_md = (dst_dir / "long_term" / "MEMORY.md").read_text(encoding="utf-8")
    assert "常用 Linux" in merged_md
    assert "喜欢拿铁" in merged_md
    auth.close()
