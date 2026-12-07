"""Tests for unified Main Thread, Turn-1 seed context, silent topic digest, and digest cards."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.config import Config
from agent_core.memory.live_state import (
    build_main_thread_seed_preface,
    strip_transient_context_blocks,
)
from agent_core.thread import NewEvent, ThreadCheckpoint, ThreadStore, TurnInput
from macchiato_bot_cli.thread_admin import main_thread_admin
from system.automation.auth.models import AuthContext
from system.automation.auth.store import AuthStore
from system.automation.cron_thread_notify import (
    append_main_digest_card,
    resolve_notify_thread_ids,
)
from system.automation.endpoint import AgentEndpoint
from system.automation.thread_coordinator import ThreadCoordinator
from system.automation.thread_session import format_inbox_preface
from system.automation.thread_titler import ThreadTitler
from system.automation.topic_digest_worker import TopicDigestWorker, parse_digest_json


def _commit_pair(
    store: ThreadStore,
    thread_id: str,
    user_text: str,
    assistant_text: str,
    *,
    channel_id: str = "dsh",
) -> int:
    turn = store.enqueue_turn(thread_id, TurnInput(text=user_text))
    base_seq = store.start_turn(thread_id, turn.turn_id)
    return store.commit_turn(
        thread_id,
        turn.turn_id,
        base_seq=base_seq,
        events=[
            NewEvent(
                kind="user_input",
                role="user",
                text=user_text,
                payload={"text": user_text, "content": user_text},
                channel_id=channel_id,
            ),
            NewEvent(
                kind="assistant_message",
                role="assistant",
                text=assistant_text,
                payload={"content": assistant_text, "text": assistant_text},
                channel_id=channel_id,
            ),
        ],
        checkpoint=ThreadCheckpoint(
            thread_id=thread_id,
            recent_messages=[
                {"role": "user", "content": user_text},
                {"role": "assistant", "content": assistant_text},
            ],
        ),
    )


def test_store_main_thread_uniqueness_archive_guard_and_notice_flags(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "threads.db", owner_ref="p_u1")
    try:
        t1 = store.create_thread(title="飞书", kind="chat")
        t2 = store.create_thread(title="CLI", kind="chat")
        t1_updated = t1.updated_at

        promoted = store.set_main_thread(t1.thread_id, title="主对话", lock_title=True)
        assert promoted.title == "主对话"
        assert promoted.meta.get("is_main") is True
        assert promoted.meta.get("title_locked") is True
        assert promoted.updated_at == t1_updated
        assert store.get_main_thread().thread_id == t1.thread_id

        # Cannot archive main thread without explicit allow_main=True
        with pytest.raises(ValueError, match="主对话不可归档"):
            store.archive_thread(t1.thread_id)

        # Promoting t2 atomically clears is_main on t1
        store.set_main_thread(t2.thread_id, title="主对话", lock_title=True)
        assert store.get_main_thread().thread_id == t2.thread_id
        assert not (store.get_thread(t1.thread_id).meta or {}).get("is_main")
        assert store.archive_thread(t1.thread_id) is True

        # append_notice_event skips while turn is running and preserves updated_at when requested
        before_updated = store.get_thread(t2.thread_id).updated_at
        before_seq = store.get_thread(t2.thread_id).head_seq
        busy = store.enqueue_turn(t2.thread_id, TurnInput(text="running"))
        store.start_turn(t2.thread_id, busy.turn_id)
        assert store.has_running_turn(t2.thread_id) is True
        skipped = store.append_notice_event(
            t2.thread_id,
            kind="digest_card",
            text="暂存",
            payload={"category": "topic", "title": "测试", "summary": "暂存"},
            channel_id="topic_digest",
            dedupe_key="d1",
            touch_updated_at=False,
            skip_if_running=True,
        )
        assert skipped is None
        assert store.get_thread(t2.thread_id).head_seq == before_seq

        store.mark_turn(t2.thread_id, busy.turn_id, "failed", error="done")
        assert store.has_running_turn(t2.thread_id) is False
        before_notice_updated = store.get_thread(t2.thread_id).updated_at
        seq = store.append_notice_event(
            t2.thread_id,
            kind="digest_card",
            text="结论内容",
            payload={"category": "topic", "title": "测试", "summary": "结论内容"},
            channel_id="topic_digest",
            dedupe_key="d1",
            touch_updated_at=False,
            skip_if_running=True,
        )
        assert seq == before_seq + 1
        assert store.get_thread(t2.thread_id).updated_at == before_notice_updated

        # Explicit allow_main=True permits archiving
        assert store.archive_thread(t2.thread_id, allow_main=True) is True
    finally:
        store.close()


def test_endpoint_cross_entry_converges_on_main_and_exposes_metadata(tmp_path: Path) -> None:
    auth_db = tmp_path / "principals.db"
    mem_p = tmp_path / "mem_p"
    mem_s = tmp_path / "mem_s"
    mem_p.mkdir()
    mem_s.mkdir()
    auth = AuthStore(auth_db)
    try:
        p = auth.ensure_principal(display_name="alice", role="admin", memory_dir=str(mem_p))
        space = auth.ensure_space(
            channel_id="feishu",
            external_id="oc_group_1",
            memory_dir=str(mem_s),
        )
        stores = {
            p.principal_id: ThreadStore(mem_p / "threads.db", owner_ref=p.principal_id),
            space.space_id: ThreadStore(mem_s / "threads.db", owner_ref=space.space_id),
        }
        ep = AgentEndpoint(
            auth_store=auth,
            coordinator=ThreadCoordinator(),
            store_for=lambda owner: stores[owner],
            runner=AsyncMock(),
        )
        cli_auth = AuthContext(
            principal_id=p.principal_id,
            binding_id="b_cli",
            owner_ref=p.principal_id,
            author_ref=p.principal_id,
            role="admin",
            channel_id="cli",
            endpoint_id="local:1",
            memory_dir=str(mem_p),
        )
        feishu_auth = AuthContext(
            principal_id=p.principal_id,
            binding_id="b_feishu",
            owner_ref=p.principal_id,
            author_ref=p.principal_id,
            role="admin",
            channel_id="feishu",
            endpoint_id="ou_123",
            memory_dir=str(mem_p),
        )
        dsh_auth = AuthContext(
            principal_id=p.principal_id,
            binding_id="b_dsh",
            owner_ref=p.principal_id,
            author_ref=p.principal_id,
            role="admin",
            channel_id="dsh",
            endpoint_id="dsh:1",
            memory_dir=str(mem_p),
        )
        space_auth = AuthContext(
            principal_id=p.principal_id,
            binding_id="b_space",
            owner_ref=space.space_id,
            author_ref=p.principal_id,
            role="admin",
            channel_id="feishu",
            endpoint_id="oc_group_1",
            memory_dir=str(mem_s),
        )

        # First personal entry creates unique 主对话 with is_main=True
        p_store = stores[p.principal_id]
        t_cli = ep._resolve_thread(cli_auth, None, p_store)
        t_feishu = ep._resolve_thread(feishu_auth, None, p_store)
        t_dsh = ep._resolve_thread(dsh_auth, None, p_store)
        assert t_cli == t_feishu == t_dsh
        main_meta = p_store.get_thread(t_cli)
        assert main_meta.title == "主对话"
        assert main_meta.meta.get("is_main") is True

        # Group Space does NOT create is_main personal thread
        s_store = stores[space.space_id]
        t_space = ep._resolve_thread(space_auth, None, s_store)
        s_meta = s_store.get_thread(t_space)
        assert s_meta.title != "主对话"
        assert not (s_meta.meta or {}).get("is_main")

        # Switching CLI onto a topic then calling switch_to_main returns to main and clears override
        topic = p_store.create_thread(title="排障话题", kind="chat")
        ep.switch_thread(cli_auth, topic.thread_id)
        assert ep.active_thread(cli_auth) == topic.thread_id
        # Feishu still stays on 主对话
        assert ep.existing_chat_thread(feishu_auth) == t_cli
        assert ep.switch_to_main(cli_auth) == t_cli
        assert auth.get_endpoint_override(p.principal_id, "cli", "local:1") is None

        # list_threads & whoami expose is_main / main_thread_id
        listed = {row["thread_id"]: row for row in ep.list_threads(dsh_auth)}
        assert listed[t_cli]["is_main"] is True
        assert listed[topic.thread_id]["is_main"] is False
        assert ep.whoami(dsh_auth)["main_thread_id"] == t_cli

        # list_messages exposes channel_id on user messages and structured digest_card rows
        _commit_pair(p_store, t_cli, "飞书来的消息", "收到", channel_id="feishu")
        p_store.append_notice_event(
            t_cli,
            kind="digest_card",
            text="已完成配置\n- 监听 18767",
            payload={
                "category": "topic",
                "title": "Nginx 配置",
                "summary": "已完成配置",
                "bullets": ["监听 18767"],
                "status": "archived",
                "source_thread_id": topic.thread_id,
                "digest_key": f"topic:{topic.thread_id}",
                "seq_range": [1, 4],
            },
            channel_id="topic_digest",
            dedupe_key="card-1",
            touch_updated_at=False,
        )
        msgs = ep.list_messages(dsh_auth, thread_id=t_cli, limit=20)
        user_row = next(m for m in msgs if m["role"] == "user")
        assert user_row["channel_id"] == "feishu"
        card_row = next(m for m in msgs if m.get("kind") == "digest_card")
        assert card_row["category"] == "topic"
        assert card_row["title"] == "Nginx 配置"
        assert card_row["bullets"] == ["监听 18767"]
        assert card_row["source_thread_id"] == topic.thread_id
        assert card_row["status"] == "archived"

        # promote_main_thread moves is_main and resets channel overrides
        ep.switch_thread(cli_auth, t_cli)
        res = ep.promote_main_thread(dsh_auth, topic.thread_id, title="主对话", reset_channels=("cli",))
        assert res["thread_id"] == topic.thread_id
        assert res["is_main"] is True
        assert res["cleared_overrides"] == 1
        assert auth.list_principals(status="active")[0].principal_id == p.principal_id

        for s in stores.values():
            s.close()
    finally:
        auth.close()


@pytest.mark.asyncio
async def test_thread_titler_skips_main_thread(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "threads.db", owner_ref="p_t1")
    try:
        main = store.create_thread(title="新会话", kind="chat", meta={"is_main": True})
        _commit_pair(store, main.thread_id, "帮我看看今天有什么重要安排？", "今天下午三点有组会。")
        fake_llm = SimpleNamespace(chat_with_tools=AsyncMock(return_value=SimpleNamespace(content="日程安排")))
        titler = ThreadTitler(
            config=Config(
                llm={
                    "active": "default",
                    "providers": {
                        "default": {
                            "api_key": "test",
                            "base_url": "https://api.openai.com/v1",
                            "model": "test",
                        }
                    },
                }
            ),
            llm_client=fake_llm,
        )
        assert await titler.title_thread_now(store, main.thread_id) is None
        fake_llm.chat_with_tools.assert_not_awaited()
    finally:
        store.close()


def test_main_thread_seed_preface_one_shot_and_strip(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "threads.db", owner_ref="p_s1")
    try:
        main = store.create_thread(title="主对话", kind="chat", meta={"is_main": True, "title_locked": True})
        _commit_pair(store, main.thread_id, "周五之前要把论文实验跑完", "好的，已记下周五截止。")
        _commit_pair(store, main.thread_id, "主 GPU 在 sii-2 上", "明白，我会优先检查 sii-2。")
        topic = store.create_thread(title="实验排障", kind="chat")
        topic_updated = topic.updated_at

        # Main thread itself never receives seed
        assert build_main_thread_seed_preface(store, main.thread_id) == ""

        # Turn 1 on fresh topic (head_seq == 0) gets compact <main-thread-context>
        seed = build_main_thread_seed_preface(store, topic.thread_id, max_chars=800)
        assert seed.startswith("<main-thread-context")
        assert seed.endswith("</main-thread-context>")
        assert len(seed) <= 800
        assert "sii-2" in seed
        t_after = store.get_thread(topic.thread_id)
        assert t_after.meta.get("main_seed_applied") is True
        assert t_after.updated_at == topic_updated

        # Turn 2 / repeat call does NOT re-inject
        assert build_main_thread_seed_preface(store, topic.thread_id, max_chars=800) == ""

        # strip_transient_context_blocks cleanly removes <main-thread-context>
        combined = f"{seed}\n\n帮我查一下 CUDA OOM"
        assert strip_transient_context_blocks(combined) == "帮我查一下 CUDA OOM"
    finally:
        store.close()


def test_parse_digest_json_variants() -> None:
    fenced = '<think>hmm</think>\n```json\n{"worth_recording": true, "summary": "采用方案B", "bullets": ["- 降延迟 40%", "• 改动两处", "· 无额外依赖", "第四条", "第五条被截断"]}\n```'
    parsed = parse_digest_json(fenced)
    assert parsed is not None
    assert parsed["worth_recording"] is True
    assert parsed["summary"] == "采用方案B"
    assert parsed["bullets"] == ["降延迟 40%", "改动两处", "无额外依赖", "第四条"]

    skip = parse_digest_json('{"worth_recording": false, "summary": "", "bullets": []}')
    assert skip == {"worth_recording": False, "summary": "", "bullets": []}
    assert parse_digest_json("not json at all") is None


@pytest.mark.asyncio
async def test_topic_digest_worker_silent_incremental_defer_and_sweep(tmp_path: Path) -> None:
    auth_db = tmp_path / "principals.db"
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    auth = AuthStore(auth_db)
    p = auth.ensure_principal(display_name="bob", role="admin", memory_dir=str(mem_dir))
    store = ThreadStore(mem_dir / "threads.db", owner_ref=p.principal_id)
    try:
        main = store.create_thread(title="主对话", kind="chat", meta={"is_main": True, "title_locked": True})
        topic = store.create_thread(title="性能调优", kind="chat")
        _commit_pair(
            store,
            topic.thread_id,
            "帮我分析一下为什么推理吞吐掉到 12 tok/s，怀疑是 KV cache 没复用",
            "排查确认是每次请求重写 system prompt 时间戳导致前缀缓存失效，已改为固定静态 prompt，吞吐恢复到 48 tok/s。",
        )
        topic_updated = store.get_thread(topic.thread_id).updated_at

        llm_reply = SimpleNamespace(
            content='{"worth_recording": true, "summary": "修复 KV cache 失效，吞吐升至 48 tok/s", "bullets": ["原因：动态 system prompt 破坏前缀命中", "改动：固定静态 prompt"]}'
        )
        fake_llm = SimpleNamespace(chat_with_tools=AsyncMock(return_value=llm_reply))
        cfg = Config(
            llm={
                "active": "default",
                "providers": {
                    "default": {
                        "api_key": "test",
                        "base_url": "https://api.openai.com/v1",
                        "model": "test",
                    }
                },
            }
        )
        cfg.memory.topic_digest_idle_seconds = 7200.0
        worker = TopicDigestWorker(config=cfg, llm_client=fake_llm)

        # Simulate main thread mid-turn -> notice deferred, inbox still appended silently (wake=False)
        main_turn = store.enqueue_turn(main.thread_id, TurnInput(text="busy"))
        store.start_turn(main.thread_id, main_turn.turn_id)
        out = await worker.digest_thread_now(store, topic.thread_id, reason="idle")
        assert out is not None
        assert out["deferred"] is True
        assert out["notice_seq"] is None
        assert out["inbox_id"] is not None
        assert store.get_thread(topic.thread_id).updated_at == topic_updated
        first_watermark = store.get_thread(topic.thread_id).meta["last_digested_seq"]
        assert first_watermark == store.get_thread(topic.thread_id).head_seq

        inbox_item = store.pop_pending_inbox(main.thread_id)
        assert inbox_item is not None
        assert inbox_item.kind == "topic_digest"
        assert inbox_item.wake is False
        preface = format_inbox_preface([inbox_item])
        assert "话题阶段结论" in preface and "性能调优" in preface

        # Repeat digest with no new turns is a no-op
        assert await worker.digest_thread_now(store, topic.thread_id, reason="idle") is None

        # Finish main turn -> notify_turn_committed flushes deferred digest_card
        store.mark_turn(main.thread_id, main_turn.turn_id, "failed", error="finished")
        worker.notify_turn_committed(store, main.thread_id)
        main_cards = [ev for ev in store.events_after(main.thread_id, 0) if ev.kind == "digest_card"]
        assert len(main_cards) == 1
        assert main_cards[0].payload["summary"] == "修复 KV cache 失效，吞吐升至 48 tok/s"

        # Resuming topic and archiving only digests the new delta; LLM failure falls back cleanly
        _commit_pair(
            store,
            topic.thread_id,
            "顺便把压测脚本也提交到 scripts/bench_kv.py 了，后面发版前再跑一次",
            "好的，压测脚本 scripts/bench_kv.py 已记录，发版前执行即可。",
        )
        fake_llm.chat_with_tools = AsyncMock(side_effect=RuntimeError("provider down"))
        out2 = await worker.digest_thread_now(store, topic.thread_id, reason="archive")
        assert out2 is not None
        assert out2["seq_range"][0] == first_watermark + 1
        assert out2["notice_seq"] is not None

        # Trivial short exchange is skipped and watermarked without calling LLM
        trivial = store.create_thread(title="闲聊", kind="chat")
        _commit_pair(store, trivial.thread_id, "你好", "你好！")
        fake_llm.chat_with_tools = AsyncMock(return_value=llm_reply)
        assert await worker.digest_thread_now(store, trivial.thread_id, reason="idle") is None
        fake_llm.chat_with_tools.assert_not_awaited()
        assert store.get_thread(trivial.thread_id).meta["last_digested_seq"] == store.get_thread(trivial.thread_id).head_seq

        # worth_recording=false is watermarked without writing to main
        noise = store.create_thread(title="测试", kind="chat")
        _commit_pair(
            store,
            noise.thread_id,
            "随便发一段足够长的测试文字确认输入框是否正常工作",
            "收到，这是一条足够长的测试回复确认输出流是否正常。",
        )
        fake_llm.chat_with_tools = AsyncMock(
            return_value=SimpleNamespace(content='{"worth_recording": false, "summary": "", "bullets": []}')
        )
        before_cards = len([ev for ev in store.events_after(main.thread_id, 0) if ev.kind == "digest_card"])
        assert await worker.digest_thread_now(store, noise.thread_id, reason="idle") is None
        assert len([ev for ev in store.events_after(main.thread_id, 0) if ev.kind == "digest_card"]) == before_cards

        # sweep_idle_once skips unseeded legacy topics older than 24h, picks up recent 3h-idle topic
        now = datetime.now(timezone.utc)
        old_legacy = store.create_thread(title="远古旧话题", kind="chat")
        _commit_pair(
            store,
            old_legacy.thread_id,
            "很久以前讨论过一个超过二十八字的旧技术方案记录",
            "当时确认保留现状，后续暂不迁移。",
        )
        recent_idle = store.create_thread(title="三小时前的话题", kind="chat")
        _commit_pair(
            store,
            recent_idle.thread_id,
            "帮我对比一下 Redis 和 SQLite WAL 在单机队列下的吞吐和运维成本",
            "结论：单机低并发优先用 SQLite WAL，零额外进程维护成本。",
        )
        with store._write() as cur:
            cur.execute(
                "UPDATE threads SET updated_at=? WHERE thread_id=?",
                ((now - timedelta(days=5)).isoformat(), old_legacy.thread_id),
            )
            cur.execute(
                "UPDATE threads SET updated_at=? WHERE thread_id=?",
                ((now - timedelta(hours=3)).isoformat(), recent_idle.thread_id),
            )
        fake_llm.chat_with_tools = AsyncMock(
            return_value=SimpleNamespace(
                content='{"worth_recording": true, "summary": "单机队列选 SQLite WAL", "bullets": ["零额外进程成本"]}'
            )
        )
        swept = await worker.sweep_idle_once(str(auth_db), now_utc=now)
        assert swept == 1
        assert "last_digested_seq" not in (store.get_thread(old_legacy.thread_id).meta or {})
        assert "last_digested_seq" in (store.get_thread(recent_idle.thread_id).meta or {})
        await worker.close()
    finally:
        store.close()
        auth.close()


def test_cron_notify_prefers_main_and_unified_digest_card_and_cli_promote(
    tmp_path: Path, monkeypatch
) -> None:
    auth_db = tmp_path / "principals.db"
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    auth = AuthStore(auth_db)
    p = auth.ensure_principal(display_name="carol", role="admin", memory_dir=str(mem_dir))
    store = ThreadStore(mem_dir / "threads.db", owner_ref=p.principal_id)
    try:
        feishu_t = store.create_thread(title="飞书", kind="chat")
        cli_t = store.create_thread(title="CLI", kind="chat")
        _commit_pair(store, cli_t.thread_id, "旧 CLI 讨论内容", "旧回复")
        auth.set_endpoint_override(p.principal_id, "cli", "local:1000", cli_t.thread_id)
        auth.set_active_thread(p.principal_id, cli_t.thread_id)
        store.close()

        # Idempotent CLI promote-main with --stamp-existing-topics
        rc = main_thread_admin(
            [
                "principal",
                "promote-main",
                "--principal",
                p.principal_id,
                "--thread",
                feishu_t.thread_id,
                "--title",
                "主对话",
                "--stamp-existing-topics",
                "--auth-db",
                str(auth_db),
            ]
        )
        assert rc == 0
        # Second run is idempotent
        rc2 = main_thread_admin(
            [
                "principal",
                "promote-main",
                "--principal",
                p.principal_id,
                "--thread",
                feishu_t.thread_id,
                "--stamp-existing-topics",
                "--auth-db",
                str(auth_db),
            ]
        )
        assert rc2 == 0
        assert auth.get_endpoint_override(p.principal_id, "cli", "local:1000") is None

        store = ThreadStore(mem_dir / "threads.db", owner_ref=p.principal_id)
        assert store.get_main_thread().thread_id == feishu_t.thread_id
        assert store.get_main_thread().title == "主对话"
        cli_meta = store.get_thread(cli_t.thread_id)
        assert cli_meta.meta.get("last_digested_seq") == cli_meta.head_seq

        # Even if active_thread points to a newer topic, resolve_notify_thread_ids routes to 主对话
        auth.set_active_thread(p.principal_id, cli_t.thread_id)
        assert resolve_notify_thread_ids(p.principal_id, store) == [feishu_t.thread_id]

        # append_main_digest_card supports email/space categories uniformly
        email_res = append_main_digest_card(
            store,
            category="email",
            title="暑研教授回复",
            summary="约周四 10:00 Zoom 面试",
            bullets=["附上 Zoom 链接", "需提前准备 5 分钟 slides"],
            source_ref="gmail:msg_99",
            dedupe_key="email:msg_99",
        )
        assert email_res is not None
        assert email_res["thread_id"] == feishu_t.thread_id
        assert email_res["notice_seq"] is not None
        pending = store.pop_pending_inbox(feishu_t.thread_id)
        assert pending is not None
        assert "邮件摘要" in format_inbox_preface([pending])
    finally:
        store.close()
        auth.close()
