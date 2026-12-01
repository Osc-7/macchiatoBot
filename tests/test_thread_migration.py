"""Legacy owner directories import into principals and threads."""

import json

from agent_core.bash_os_user import canonical_principal_os_user
from agent_core.memory.chat_history_db import ChatHistoryDB
from agent_core.thread.importer import import_owner_dir, merge_principal_threads
from agent_core.thread.store import ThreadStore
from system.automation.auth.store import AuthStore


def test_legacy_owner_imports_principal_thread_and_keeps_os_user(tmp_path):
    owner = tmp_path / "memory" / "cli" / "root"
    owner.mkdir(parents=True)
    history = ChatHistoryDB(str(owner / "chat_history.db"))
    history.write_message("cli:root", "user", "旧的 CLI 消息", source="cli")
    history.close()
    (owner / "checkpoint.json").write_text(
        json.dumps(
            {
                "session_id": "cli:root",
                "active_goals": [{"id": "g1", "title": "继续"}],
                "running_summary": "旧摘要",
                "turn_count": 4,
            }
        ),
        encoding="utf-8",
    )
    auth = AuthStore(str(tmp_path / "auth.db"))

    principal_id, thread_ids = import_owner_dir(
        auth, source="cli", user_id="root", owner_dir=owner
    )

    principal = auth.get_principal(principal_id)
    assert principal is not None
    assert principal.os_user == canonical_principal_os_user(principal_id)
    assert auth.find_binding("cli", "local:0") is not None
    assert auth.get_active_thread(principal_id) == thread_ids[-1]
    store = ThreadStore(str(owner / "threads.db"), principal_id)
    state = store.load_state(thread_ids[-1])
    assert any(event.text == "旧的 CLI 消息" for event in state.tail_events) or any(
        item.get("content") == "旧的 CLI 消息" for item in state.checkpoint.recent_messages
    )
    assert state.checkpoint.active_goals[0]["title"] == "继续"
    auth.close()
    store.close()


def test_import_keeps_each_chat_and_homes_the_newest(tmp_path):
    owner = tmp_path / "memory" / "feishu" / "ou_x"
    owner.mkdir(parents=True)
    history = ChatHistoryDB(str(owner / "chat_history.db"))
    history.write_message(
        "feishu:user:ou_x:1",
        "user",
        "旧的",
        timestamp="2026-04-29T00:00:00",
        source="feishu",
    )
    history.write_message(
        "feishu:user:ou_x:2",
        "user",
        "新的",
        timestamp="2026-11-29T00:00:00",
        source="feishu",
    )
    history.close()
    auth = AuthStore(str(tmp_path / "auth.db"))
    principal_id, thread_ids = import_owner_dir(
        auth, source="feishu", user_id="ou_x", owner_dir=owner
    )
    store = ThreadStore(str(owner / "threads.db"), principal_id)
    open_chats = store.list_threads(limit=10, kinds=["chat"])
    assert len(open_chats) == 2
    assert len(thread_ids) == 2
    home = auth.get_endpoint_override(principal_id, "feishu", "ou_x")
    newest = store.get_thread_by_legacy("feishu:user:ou_x:2")
    assert newest is not None
    assert home == newest.thread_id
    assert auth.get_active_thread(principal_id) == newest.thread_id
    store.close()
    auth.close()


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


def test_migrate_memory_base_skips_noise_and_imports_feishu_group_as_space(tmp_path):
    from agent_core.thread.importer import migrate_memory_base

    base = tmp_path / "memory"
    # Noise sources that must be skipped by default
    for noise_src, noise_uid in (
        ("subagent", "sub_123"),
        ("cron", "job_1"),
        ("shuiyuan", "u_1"),
        ("cli", "--help"),
    ):
        d = base / noise_src / noise_uid
        d.mkdir(parents=True)
        h = ChatHistoryDB(str(d / "chat_history.db"))
        h.write_message(f"{noise_src}:{noise_uid}", "user", "noise", source=noise_src)
        h.close()

    # Valid Feishu group chat oc_* -> must become Space, not Principal
    grp_dir = base / "feishu" / "oc_group_abc"
    grp_dir.mkdir(parents=True)
    h = ChatHistoryDB(str(grp_dir / "chat_history.db"))
    h.write_message("feishu:oc_group_abc", "user", "大家好", source="feishu")
    h.close()

    # Valid Feishu direct user ou_* -> Principal
    usr_dir = base / "feishu" / "ou_real_user"
    usr_dir.mkdir(parents=True)
    h = ChatHistoryDB(str(usr_dir / "chat_history.db"))
    h.write_message("feishu:ou_real_user", "user", "你好", source="feishu")
    h.close()

    auth = AuthStore(str(tmp_path / "auth.db"))
    report = migrate_memory_base(base, auth)

    assert auth.get_space_by_external("feishu", "oc_group_abc") is not None
    assert auth.get_principal_by_legacy("feishu:oc_group_abc") is None
    assert auth.get_principal_by_legacy("feishu:ou_real_user") is not None
    assert auth.get_principal_by_legacy("subagent:sub_123") is None
    assert auth.get_principal_by_legacy("shuiyuan:u_1") is None
    assert auth.get_principal_by_legacy("cli:--help") is None
    assert len(report.principals) == 2  # 1 Space + 1 Principal
    auth.close()


def test_principal_merge_full_data_fts_memory_and_admin_role(tmp_path):
    from agent_core.thread.importer import merge_long_term_memory
    from agent_core.thread.models import NewEvent, ThreadCheckpoint, TurnInput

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
    assert merge_long_term_memory(src_dir, dst_dir, source_label=source.principal_id) is False  # idempotent

    auth.mark_merged(source.principal_id, target.principal_id)

    # Admin role promoted & bindings/overrides migrated
    updated_target = auth.get_principal(target.principal_id)
    assert updated_target is not None
    assert updated_target.role == "admin"
    binding = auth.find_binding("cli", "local:1000")
    assert binding is not None
    assert binding.principal_id == target.principal_id
    assert auth.get_endpoint_override(target.principal_id, "cli", "ep1") == "th_override"

    # Full thread state + FTS + prefs + inbox preserved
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
