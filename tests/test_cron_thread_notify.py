"""Cron stays an ephemeral Core session; results land on Principal memory + chat inbox."""

from __future__ import annotations

from pathlib import Path

from agent_core.thread.store import ThreadStore
from system.automation.agent_task import make_cron_task
from system.automation.auth.store import AuthStore
from system.automation.cron_thread_notify import (
    notify_thread_of_cron_result,
    resolve_notify_thread_id,
    resolve_notify_thread_ids,
    resolve_principal_for_memory_owner,
    should_notify_thread,
)


def test_make_cron_task_is_unique_without_parent_thread():
    task = make_cron_task(
        "daily_digest",
        "生成摘要",
        memory_owner="feishu:ou_test",
        notify_thread=True,
    )
    assert task.session_id.startswith("cron:daily_digest:")
    assert not task.session_id.startswith("thread:")
    again = make_cron_task(
        "daily_digest",
        "生成摘要",
        memory_owner="feishu:ou_test",
    )
    assert again.session_id != task.session_id
    assert task.context_policy.value == "ephemeral"
    assert task.metadata["memory_owner"] == "feishu:ou_test"
    assert task.metadata["notify_thread"] is True


def test_make_cron_task_opens_child_thread(tmp_path: Path, monkeypatch):
    auth_db = tmp_path / "auth" / "principals.db"
    auth_db.parent.mkdir(parents=True)
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="u",
        memory_dir=str(memory_dir),
        legacy_key="feishu:ou_child",
        principal_id="p_child",
    )
    store = ThreadStore(str(memory_dir / "threads.db"), principal.principal_id)
    parent = store.create_thread(title="主对话", kind="chat")
    auth.set_active_thread(principal.principal_id, parent.thread_id)
    auth.close()
    store.close()

    first = make_cron_task("digest", "跑一下", memory_owner="feishu:ou_child")
    second = make_cron_task("digest", "再跑", memory_owner="feishu:ou_child")
    assert first.session_id.startswith(f"thread:{principal.principal_id}:")
    assert first.session_id != second.session_id
    assert first.metadata["parent_thread_id"] == parent.thread_id
    opened = ThreadStore(str(memory_dir / "threads.db"), principal.principal_id)
    child = opened.get_thread(first.metadata["child_thread_id"])
    assert child is not None
    assert child.kind == "cron"
    assert child.parent_thread_id == parent.thread_id
    opened.close()


def test_should_notify_thread_defaults_on_with_memory_owner():
    assert should_notify_thread({"memory_owner": "feishu:ou_x"}) is True
    assert should_notify_thread({"memory_owner": "feishu:ou_x", "notify_thread": False}) is False
    assert should_notify_thread({}) is False
    assert should_notify_thread({"notify_thread": True}) is False  # no owner → nothing to deliver


def test_notify_thread_of_cron_result_writes_inbox_not_new_thread(
    tmp_path: Path, monkeypatch
):
    auth_db = tmp_path / "auth" / "principals.db"
    auth_db.parent.mkdir(parents=True)
    memory_dir = tmp_path / "memory" / "feishu" / "ou_test"
    memory_dir.mkdir(parents=True)

    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="飞书测试",
        memory_dir=str(memory_dir),
        legacy_key="feishu:ou_test",
        principal_id="p_cron_test",
    )
    store = ThreadStore(str(memory_dir / "threads.db"), principal.principal_id)
    main = store.create_thread(title="主对话", kind="chat")
    noise = store.create_thread(title="旧 cron 噪声", kind="cron")
    auth.set_active_thread(principal.principal_id, main.thread_id)
    auth.close()

    assert resolve_principal_for_memory_owner("feishu:ou_test").principal_id == (
        principal.principal_id
    )
    assert resolve_notify_thread_id(principal.principal_id, store) == main.thread_id

    ok = notify_thread_of_cron_result(
        memory_owner="feishu:ou_test",
        job_name="daily_digest",
        result_text="今日摘要：一切正常",
        task_id="task-abc",
        wake=False,
    )
    assert ok is True

    # Still only one chat thread — cron must not spawn a new chat Thread.
    chats = store.list_threads(limit=20, kinds=["chat"])
    assert [t.thread_id for t in chats] == [main.thread_id]
    crons = store.list_threads(limit=20, kinds=["cron"])
    assert [t.thread_id for t in crons] == [noise.thread_id]

    state = store.load_state(main.thread_id)
    pending = list(state.pending_inbox)
    assert len(pending) == 1
    assert pending[0].kind == "cron_job"
    assert pending[0].payload["job_name"] == "daily_digest"
    assert "一切正常" in pending[0].payload["text"]
    assert pending[0].payload["status"] == "finished"

    ok_fail = notify_thread_of_cron_result(
        memory_owner="feishu:ou_test",
        job_name="daily_digest",
        result_text="校验失败",
        task_id="task-abc",
        wake=False,
        status="failed",
    )
    assert ok_fail is True
    failed = list(store.load_state(main.thread_id).pending_inbox)
    assert len(failed) == 2
    assert failed[-1].payload["status"] == "failed"
    assert "校验失败" in failed[-1].payload["text"]

    # Dedupe on same task_id
    ok2 = notify_thread_of_cron_result(
        memory_owner="feishu:ou_test",
        job_name="daily_digest",
        result_text="重复投递",
        task_id="task-abc",
        wake=False,
    )
    assert ok2 is True
    state2 = store.load_state(main.thread_id)
    assert len(list(state2.pending_inbox)) == 2

    # Silent cron deliveries also append deduplicated `cron_result` notice events
    # (role=None so ContextBuilder skips them and avoids double LLM prompt injection).
    from agent_core.thread.context_builder import ContextBuilder

    cron_events = [e for e in store.events_after(main.thread_id, 0) if e.kind == "cron_result"]
    assert len(cron_events) == 2
    assert cron_events[0].role is None
    assert cron_events[0].payload["job_name"] == "daily_digest"
    assert cron_events[0].payload["status"] == "finished"
    assert cron_events[1].payload["status"] == "failed"
    assert ContextBuilder().build(state2) == []
    assert store.get_thread(main.thread_id).head_seq == 2

    store.close()


def test_notify_prefers_active_chat_over_title(tmp_path: Path, monkeypatch):
    auth_db = tmp_path / "auth2" / "principals.db"
    auth_db.parent.mkdir(parents=True)
    memory_dir = tmp_path / "mem2"
    memory_dir.mkdir(parents=True)
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="u",
        memory_dir=str(memory_dir),
        legacy_key="feishu:ou_active",
    )
    store = ThreadStore(str(memory_dir / "threads.db"), principal.principal_id)
    main = store.create_thread(title="主对话", kind="chat")
    other = store.create_thread(title="侧对话", kind="chat")
    auth.set_active_thread(principal.principal_id, other.thread_id)
    auth.close()

    assert resolve_notify_thread_id(principal.principal_id, store) == other.thread_id
    auth = AuthStore(str(auth_db))
    auth.set_endpoint_override(
        principal.principal_id, "feishu", "ou_active", main.thread_id
    )
    auth.touch_presence(principal.principal_id, "feishu", "ou_active")
    auth.close()
    assert (
        resolve_notify_thread_id(principal.principal_id, store) == other.thread_id
    )
    assert (
        resolve_notify_thread_id(
            principal.principal_id, store, notify_thread_id=other.thread_id
        )
        == other.thread_id
    )
    store.close()


def test_notify_fans_out_to_every_online_thread(tmp_path: Path, monkeypatch):
    auth_db = tmp_path / "auth3" / "principals.db"
    auth_db.parent.mkdir(parents=True)
    memory_dir = tmp_path / "mem3"
    memory_dir.mkdir(parents=True)
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="u",
        memory_dir=str(memory_dir),
        legacy_key="feishu:ou_fanout",
    )
    store = ThreadStore(str(memory_dir / "threads.db"), principal.principal_id)
    cli = store.create_thread(title="CLI", kind="chat")
    feishu = store.create_thread(title="飞书", kind="chat")
    idle = store.create_thread(title="没打开的", kind="chat")
    auth.set_endpoint_override(principal.principal_id, "cli", "local:1000", cli.thread_id)
    auth.set_endpoint_override(
        principal.principal_id, "feishu", "ou_fanout", feishu.thread_id
    )
    auth.touch_presence(
        principal.principal_id, "cli", "local:1000", thread_id=cli.thread_id
    )
    auth.touch_presence(
        principal.principal_id, "feishu", "ou_fanout", thread_id=feishu.thread_id
    )
    auth.close()

    targets = resolve_notify_thread_ids(
        principal.principal_id, store, fanout=True
    )
    assert set(targets) == {cli.thread_id, feishu.thread_id}
    assert resolve_notify_thread_ids(principal.principal_id, store) == [
        idle.thread_id
    ]
    assert idle.thread_id not in targets
    assert (
        resolve_notify_thread_ids(
            principal.principal_id, store, notify_thread_id=idle.thread_id
        )
        == [idle.thread_id]
    )

    ok = notify_thread_of_cron_result(
        memory_owner="feishu:ou_fanout",
        job_name="morning_update",
        result_text="早报",
        task_id="task-fan",
        wake=False,
        fanout=True,
    )
    assert ok is True
    for thread_id in (cli.thread_id, feishu.thread_id):
        pending = list(store.load_state(thread_id).pending_inbox)
        assert len(pending) == 1
        assert pending[0].payload["text"] == "早报"
    assert list(store.load_state(idle.thread_id).pending_inbox) == []

    notify_thread_of_cron_result(
        memory_owner="feishu:ou_fanout",
        job_name="morning_update",
        result_text="早报重复",
        task_id="task-fan",
        wake=False,
        fanout=True,
    )
    assert len(list(store.load_state(cli.thread_id).pending_inbox)) == 1
    assert len(list(store.load_state(feishu.thread_id).pending_inbox)) == 1
    store.close()


def test_cron_notify_defaults_to_silent_inbox_and_supports_opt_in_wake(
    tmp_path: Path, monkeypatch
):
    from unittest.mock import patch

    from macchiato_bot_cli.daemon import _maybe_notify_thread_of_cron

    auth_db = tmp_path / "auth_wake" / "principals.db"
    auth_db.parent.mkdir(parents=True)
    memory_dir = tmp_path / "mem_wake"
    memory_dir.mkdir(parents=True)
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="静默通知测试",
        memory_dir=str(memory_dir),
        legacy_key="feishu:ou_silent",
        principal_id="p_silent",
    )
    store = ThreadStore(str(memory_dir / "threads.db"), principal.principal_id)
    main = store.create_thread(title="主对话", kind="chat")
    auth.set_active_thread(principal.principal_id, main.thread_id)
    auth.close()

    # 1. Default notify_thread_of_cron_result writes wake=False and does NOT call wake
    with patch(
        "system.automation.thread_session.wake_thread_inbox_if_pending"
    ) as mock_wake:
        ok = notify_thread_of_cron_result(
            memory_owner="feishu:ou_silent",
            job_name="daily_memory_sync",
            result_text="同步完成",
            task_id="task-silent-1",
        )
    assert ok is True
    mock_wake.assert_not_called()
    pending = list(store.load_state(main.thread_id).pending_inbox)
    assert len(pending) == 1
    assert pending[0].wake is False

    # 2. _maybe_notify_thread_of_cron defaults to wake=False; opt-in via notify_wake=True
    task_default = make_cron_task(
        "daily_memory_sync",
        "sync",
        memory_owner="feishu:ou_silent",
    )
    assert "notify_wake" not in (task_default.metadata or {})
    with patch(
        "system.automation.cron_thread_notify.notify_thread_of_cron_result"
    ) as spy_notify:
        _maybe_notify_thread_of_cron(task_default, "ok")
        spy_notify.assert_called_once()
        assert spy_notify.call_args.kwargs["wake"] is False

    task_wake = make_cron_task(
        "urgent_alert",
        "alert",
        memory_owner="feishu:ou_silent",
        notify_wake=True,
    )
    assert task_wake.metadata["notify_wake"] is True
    with patch(
        "system.automation.cron_thread_notify.notify_thread_of_cron_result"
    ) as spy_notify:
        _maybe_notify_thread_of_cron(task_wake, "urgent")
        spy_notify.assert_called_once()
        assert spy_notify.call_args.kwargs["wake"] is True

    store.close()


def test_cron_notify_keeps_full_markdown_notice_while_bounding_inbox(
    tmp_path: Path, monkeypatch
):
    auth_db = tmp_path / "auth_long" / "principals.db"
    auth_db.parent.mkdir(parents=True)
    memory_dir = tmp_path / "mem_long"
    memory_dir.mkdir(parents=True)
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="长推送测试",
        memory_dir=str(memory_dir),
        legacy_key="feishu:ou_long",
        principal_id="p_long",
    )
    store = ThreadStore(str(memory_dir / "threads.db"), principal.principal_id)
    main = store.create_thread(title="主对话", kind="chat", meta={"is_main": True})
    auth.close()

    long_md = "## 今日论文\n\n" + ("**段落** [paper](https://arxiv.org/abs/2612.07009) 内容。\n" * 160)
    assert len(long_md) > 6500
    ok = notify_thread_of_cron_result(
        memory_owner="feishu:ou_long",
        job_name="hf_daily_papers_push",
        result_text=long_md,
        task_id="task-long-1",
        wake=False,
    )
    assert ok is True
    pending = list(store.load_state(main.thread_id).pending_inbox)
    assert len(pending) == 1
    assert len(pending[0].payload["text"]) == 4000
    assert pending[0].payload["text"].endswith("…")

    events = [ev for ev in store.events_after(main.thread_id, 0) if ev.kind == "cron_result"]
    assert len(events) == 1
    assert events[0].text == long_md.strip()
    assert events[0].payload["text"] == long_md.strip()
    store.close()
