"""End-to-end tests for Principal LIVE_STATE, 3-way deduplicated Recall,
byte-identical system_prompt prefix cache safety, and ACP default HOME.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_core.agent.agent import AgentCore
from agent_core.config import (
    ProviderEntry,
    ACPAgentConfig,
    CommandToolsConfig,
    Config,
    FileToolsConfig,
    LLMConfig,
    MCPConfig,
    MemoryConfig,
    MultiAgentConfig,
    ShuiyuanConfig,
    SkillsConfig,
)
from agent_core.kernel_interface import CoreProfile
from agent_core.memory.live_state import (
    build_live_state_preface_for_turn,
    strip_transient_context_blocks,
)
from agent_core.memory.memory_corpus import MemoryCorpus
from agent_core.memory.workspace_journal import (
    search_local_journal_roots,
    search_workspace_journal_for_agent,
)
from agent_core.remote.workspace_state import (
    activate_remote_workspace,
    release_remote_workspace,
)
from agent_core.thread.models import NewEvent, ThreadCheckpoint, TurnInput
from agent_core.thread.store import ThreadStore
from agent_core.thread.turn_buffer import TurnBuffer
from agent_core.tools import VersionedToolRegistry
from system.automation.live_state_worker import LiveStateWorker
from system.kernel.kernel import AgentKernel
from system.multi_agent.models import SubagentSpec
from system.multi_agent.runners.acp_runner import ACPRunner
from system.multi_agent.runners.base import RunnerContext


def _commit_dialogue_turn(
    store: ThreadStore, thread_id: str, user_text: str, assistant_text: str
) -> int:
    rec = store.enqueue_turn(thread_id, TurnInput(text=user_text))
    base_seq = store.start_turn(thread_id, rec.turn_id)
    events = [
        NewEvent(
            kind="user_input",
            role="user",
            text=user_text,
            payload={"text": user_text},
        ),
        NewEvent(
            kind="assistant_message",
            role="assistant",
            text=assistant_text,
            payload={"content": assistant_text},
        ),
    ]
    ckpt = ThreadCheckpoint(
        thread_id=thread_id,
        upto_seq=base_seq + len(events),
        recent_messages=[
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": assistant_text},
        ],
    )
    return store.commit_turn(
        thread_id, rec.turn_id, base_seq=base_seq, events=events, checkpoint=ckpt
    )


def _minimal_agent_config(tmp_path: Path) -> Config:
    return Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="test-key", model="test-model")}, active="default"),
        memory=MemoryConfig(
            enabled=True,
            memory_base_dir=str(tmp_path / "mem"),
            force_recall=False,
            live_state_enabled=True,
            live_state_debounce_seconds=900.0,
            live_state_turn_threshold=12,
            live_state_chat_flush_timeout_seconds=6.0,
            live_state_cron_flush_timeout_seconds=15.0,
            recall_cross_thread_enabled=True,
            recall_journal_enabled=True,
            recall_max_chars=1000,
        ),
        file_tools=FileToolsConfig(enabled=False),
        command_tools=CommandToolsConfig(enabled=False),
        skills=SkillsConfig(enabled=[]),
        shuiyuan=ShuiyuanConfig(enabled=False),
        mcp=MCPConfig(enabled=False),
    )


def test_live_state_store_ops_idempotency_resolved_retention_and_cap(tmp_path: Path):
    store = ThreadStore(str(tmp_path / "threads.db"), "p_owner1")
    try:
        t1 = store.create_thread(title="main", kind="chat")
        t2 = store.create_thread(title="second", kind="chat")
        assert store.live_state_version() == 0

        # 1. Empty ops (NOOP) advances state_synced_seq WITHOUT bumping version
        v0, app0 = store.apply_live_state_ops(
            [], source_thread_id=t1.thread_id, source_event_seq=4
        )
        assert (v0, app0) == (0, 0)
        assert store.get_thread(t1.thread_id).meta.get("state_synced_seq") == 4

        # 2. Upsert active + resolved items bumps version once
        v1, app1 = store.apply_live_state_ops(
            [
                {
                    "op": "upsert",
                    "key": "chenfeng_meeting",
                    "category": "schedule",
                    "status": "resolved",
                    "summary": "Chenfeng 会议已排定 2026-12-04 08:30–09:00，无需起草回信",
                    "ttl_hours": 72,
                },
                {
                    "op": "upsert",
                    "key": "acp_home",
                    "category": "fact",
                    "status": "active",
                    "summary": "ACP 外部 CLI 需要指向 Principal 家目录 HOME",
                },
            ],
            source_thread_id=t1.thread_id,
            source_event_seq=10,
        )
        assert (v1, app1) == (1, 2)
        items = store.list_live_state()
        assert len(items) == 2
        # Active ordered first, resolved retained to suppress stale MEMORY.md
        assert items[0].item_key == "acp_home"
        assert items[1].item_key == "chenfeng_meeting"
        assert items[1].status == "resolved"

        # 3. Identical re-upsert is idempotent (0 applied, version stays 1)
        v_same, app_same = store.apply_live_state_ops(
            [
                {
                    "op": "upsert",
                    "key": "acp_home",
                    "category": "fact",
                    "status": "active",
                    "summary": "ACP 外部 CLI 需要指向 Principal 家目录 HOME",
                }
            ],
            source_thread_id=t1.thread_id,
            source_event_seq=12,
        )
        assert (v_same, app_same) == (1, 0)

        # 4. Cap enforcement keeps active items over resolved items
        v2, _ = store.apply_live_state_ops(
            [
                {
                    "op": "upsert",
                    "key": "proj_b",
                    "category": "project",
                    "status": "active",
                    "summary": "正在推进项目 B",
                }
            ],
            source_thread_id=t2.thread_id,
            source_event_seq=2,
            max_items=2,
        )
        assert v2 == 2
        kept_keys = [it.item_key for it in store.list_live_state()]
        assert kept_keys == ["proj_b", "acp_home"]

        # 5. Expiry filtering works cleanly
        future_iso = (datetime.now(timezone.utc) + timedelta(days=20)).isoformat()
        assert store.list_live_state(now_iso=future_iso) == []
    finally:
        store.close()


@pytest.mark.asyncio
async def test_live_state_worker_cron_flush_malformed_retry_and_skip_channel(
    tmp_path: Path,
):
    cfg = _minimal_agent_config(tmp_path)
    mem_dir = tmp_path / "owner_mem"
    mem_dir.mkdir(parents=True)
    store = ThreadStore(str(mem_dir / "threads.db"), "p_alice")

    llm_calls: list[str] = []
    fail_next = True

    class _FakeLLM:
        async def chat(self, messages, system_message=None):
            nonlocal fail_next
            llm_calls.append(messages[0]["content"])
            if fail_next:
                fail_next = False
                return SimpleNamespace(content="NOT VALID JSON {{{")
            return SimpleNamespace(
                content="""```json
                {
                  "ops": [
                    {
                      "op": "upsert",
                      "key": "chenfeng_meeting",
                      "category": "schedule",
                      "status": "resolved",
                      "summary": "Chenfeng 会议已排定 2026-12-04 08:30–09:00 Zoom",
                      "ttl_hours": 72
                    },
                    {
                      "op": "upsert",
                      "key": "acp_test",
                      "category": "project",
                      "status": "resolved",
                      "summary": "agy ACP 已调通"
                    }
                  ]
                }
                ```"""
            )

    worker = LiveStateWorker(config=cfg, llm_client=_FakeLLM())  # type: ignore[arg-type]
    try:
        chat_t = store.create_thread(title="主对话", kind="chat")
        cron_t = store.create_thread(title="morning_update", kind="cron")

        # Commit Chenfeng turn + subsequent ACP debugging turns on main Thread
        _commit_dialogue_turn(
            store,
            chat_t.thread_id,
            "帮我看看和 Chenfeng 的 meeting 排好了吗",
            "排好了，2026-12-04（周五）08:30–09:00 北京时间，Zoom 837 449 94903。",
        )
        for i in range(5):
            _commit_dialogue_turn(
                store,
                chat_t.thread_id,
                f"继续调试 ACP 第 {i+1} 步",
                f"第 {i+1} 步结果正常",
            )

        # Shuiyuan channel is skipped
        worker.notify_turn_committed(store, chat_t.thread_id, channel_id="shuiyuan")
        assert (store.owner_ref, chat_t.thread_id) not in worker._debounce_tasks

        # First sync (with default memory_dir=None exercising store.db_path!) receives malformed JSON -> state_synced_seq MUST remain 0 for retry!
        assert store.db_path == mem_dir / "threads.db"
        worker.notify_turn_committed(store, chat_t.thread_id, channel_id="feishu")
        assert (store.owner_ref, chat_t.thread_id) in worker._debounce_tasks
        applied_bad = await worker.sync_thread(store, chat_t.thread_id)
        assert applied_bad == 0
        assert (store.get_thread(chat_t.thread_id).meta or {}).get("state_synced_seq", 0) == 0

        # Pre-cron flush (with default memory_dir=None!) retries, succeeds, extracts BOTH early Chenfeng + late ACP turns,
        # and exports LIVE_STATE.md!
        flushed = await worker.flush_owner_before_turn(
            store,
            current_thread_id=cron_t.thread_id,
            is_cron=True,
            channel_id="cron",
        )
        assert flushed == 2
        # Verify BOTH turn 1 (Chenfeng) AND turn 6 (ACP) were included in the prompt!
        assert "Chenfeng" in llm_calls[-1]
        assert "继续调试 ACP 第 5 步" in llm_calls[-1]
        assert (mem_dir / "LIVE_STATE.md").is_file()
        md_text = (mem_dir / "LIVE_STATE.md").read_text(encoding="utf-8")
        assert "Chenfeng 会议已排定 2026-12-04" in md_text

        # Subsequent flush when no unsynced threads exist is an instant 0-LLM-call no-op
        prev_calls = len(llm_calls)
        flushed_again = await worker.flush_owner_before_turn(
            store, current_thread_id=cron_t.thread_id, is_cron=True
        )
        assert flushed_again == 0
        assert len(llm_calls) == prev_calls

        # Cron thread Turn 1 immediately receives the <shared-state> snapshot!
        preface, ver = build_live_state_preface_for_turn(store, cron_t.thread_id)
        assert ver == 1
        assert "<shared-state version=\"1\">" in preface
        assert "Chenfeng 会议已排定 2026-12-04 08:30–09:00" in preface
    finally:
        await worker.close()
        store.close()


@pytest.mark.asyncio
async def test_prefix_cache_safety_self_skip_cross_thread_diff_and_clean_persistence(
    tmp_path: Path,
):
    cfg = _minimal_agent_config(tmp_path)
    store = ThreadStore(str(tmp_path / "threads.db"), "p_cache")
    try:
        t_a = store.create_thread(title="Thread-A", kind="chat")
        t_b = store.create_thread(title="Thread-B", kind="chat")

        # Seed Thread A with a committed event + initial LIVE_STATE v1
        _commit_dialogue_turn(
            store,
            t_a.thread_id,
            "记住 httplib2 代理超时怎么修",
            "把 httplib2 从 0.32.1 降级到 0.22.0 即可解决 Google API 代理超时。",
        )
        store.apply_live_state_ops(
            [
                {
                    "op": "upsert",
                    "key": "gws_proxy",
                    "category": "fact",
                    "status": "resolved",
                    "summary": "workspace-mcp 代理超时需降级 httplib2==0.22.0",
                }
            ],
            source_thread_id=t_a.thread_id,
            source_event_seq=2,
        )

        with patch("agent_core.agent.agent.LLMClient"):
            agent_b = AgentCore(
                config=cfg,
                tools=[],
                memory_enabled=True,
                core_profile=CoreProfile.default_full(
                    frontend_id="principal", dialog_window_id="p_cache"
                ),
            )
        agent_b._thread_store = store
        agent_b._thread_id = t_b.thread_id
        buf = TurnBuffer(t_b.thread_id, turn_id=1, base_seq=0)
        agent_b._turn_buffer = buf

        # Baseline static system_prompt BEFORE any turns
        sys_p0 = agent_b._build_system_prompt()

        # Turn 1 on Thread B (triggers BOTH initial LIVE_STATE snapshot AND cross-thread Recall!)
        await agent_b.prepare_turn("你还记得之前 httplib2 代理超时怎么解决的吗？")
        sys_p1 = agent_b._build_system_prompt()
        # CRITICAL: system_prompt is 100% BYTE-FOR-BYTE IDENTICAL (0 prefix cache bust!)
        assert sys_p1 == sys_p0

        msg1 = agent_b._context.messages[-1]["content"]
        assert '<shared-state version="1">' in msg1
        assert "httplib2==0.22.0" in msg1
        assert "<memory-recall>" in msg1
        assert "0.32.1 降级到 0.22.0" in msg1
        # Persisted raw user_input in TurnBuffer has ZERO transient wrapper pollution!
        assert buf._events[0].text == "你还记得之前 httplib2 代理超时怎么解决的吗？"
        assert "<shared-state" not in buf._events[0].text
        assert "<memory-recall>" not in buf._events[0].text

        # Turn 2 on Thread B: same recall query + no LIVE_STATE change -> ZERO duplicate blocks!
        await agent_b.prepare_turn("再确认下之前 httplib2 的细节")
        sys_p2 = agent_b._build_system_prompt()
        assert sys_p2 == sys_p0
        msg2 = agent_b._context.messages[-1]["content"]
        assert "<shared-state" not in msg2
        assert "<memory-recall>" not in msg2

        # Thread B ITSELF produces LIVE_STATE v2 -> Thread B Turn 3 MUST skip self-produced diff!
        store.apply_live_state_ops(
            [
                {
                    "op": "upsert",
                    "key": "thread_b_task",
                    "category": "todo",
                    "status": "active",
                    "summary": "Thread B 自己记录的事项",
                }
            ],
            source_thread_id=t_b.thread_id,
            source_event_seq=2,
        )
        await agent_b.prepare_turn("继续往下做")
        msg3 = agent_b._context.messages[-1]["content"]
        assert "<shared-state" not in msg3
        assert store.get_thread(t_b.thread_id).meta.get("seen_state_version") == 2

        # Thread A produces LIVE_STATE v3 -> Thread B Turn 4 gets ONLY Thread A's <shared-state-update>!
        store.apply_live_state_ops(
            [
                {
                    "op": "upsert",
                    "key": "chenfeng_time",
                    "category": "schedule",
                    "status": "resolved",
                    "summary": "周五 08:30 Chenfeng Zoom 会议",
                }
            ],
            source_thread_id=t_a.thread_id,
            source_event_seq=4,
        )
        await agent_b.prepare_turn("看看周五安排")
        sys_p4 = agent_b._build_system_prompt()
        assert sys_p4 == sys_p0
        msg4 = agent_b._context.messages[-1]["content"]
        assert '<shared-state-update version="3">' in msg4
        assert "周五 08:30 Chenfeng Zoom 会议" in msg4
        assert "Thread B 自己记录的事项" not in msg4
    finally:
        store.close()


@pytest.mark.asyncio
async def test_workspace_journal_routes_between_local_and_remote_worker_and_compress_strips(
    tmp_path: Path,
):
    # 1. Local workspace journal scan
    local_ws = tmp_path / "local_ws"
    jdir = local_ws / ".macchiato" / "journal"
    jdir.mkdir(parents=True)
    (jdir / "2026-12-03.md").write_text(
        "# 今日反思\nAutoCanvas 在 macOS 上用 launchd gui/501 托管，严禁用 bootout 停止。",
        encoding="utf-8",
    )

    local_hits = search_local_journal_roots([local_ws], ["AutoCanvas", "bootout"])
    assert len(local_hits) == 1
    assert local_hits[0]["path"] == ".macchiato/journal/2026-12-03.md"
    assert "gui/501" in local_hits[0]["snippet"]

    # 2. Remote workspace active -> routes to remote worker registry instead of local disk!
    cfg = _minimal_agent_config(tmp_path)
    with patch("agent_core.agent.agent.LLMClient"):
        agent = AgentCore(config=cfg, tools=[], memory_enabled=True)
    agent._session_id = "thread:p_rem:t_rem1"
    agent._working_dir = str(local_ws)

    activate_remote_workspace(
        session_id=agent._session_id,
        login="macbook",
        requested_path="/Users/alice/proj",
        ttl_seconds=3600,
    )
    try:
        fake_exec = AsyncMock(
            return_value=SimpleNamespace(
                exit_code=0,
                error=None,
                stdout=json.dumps(
                    [
                        {
                            "name": "2026-12-03.md",
                            "snippet": "Mac 端解码耗时 45ms，远快于 daemon 914ms",
                        }
                    ],
                    ensure_ascii=False,
                ),
            )
        )
        fake_reg = SimpleNamespace(execute_command=fake_exec)
        with patch(
            "agent_core.remote.worker_registry.get_remote_worker_registry",
            return_value=fake_reg,
        ):
            rem_hits = await search_workspace_journal_for_agent(
                agent, ["解码", "45ms"], top_n=2
            )
        assert len(rem_hits) == 1
        assert rem_hits[0]["path"] == "[macbook] .macchiato/journal/2026-12-03.md"
        assert "45ms" in rem_hits[0]["snippet"]
        fake_exec.assert_awaited_once()
    finally:
        release_remote_workspace(agent._session_id)

    # 3. AgentKernel.compress_context strips transient <shared-state*> / <memory-recall> blocks
    #    before summarizing and resets _seen_recall_keys!
    seen_summary_inputs: list[list[dict]] = []

    async def _fake_summarize(_cls_or_agent, msgs):
        seen_summary_inputs.append(list(msgs))
        return "[累计摘要]\n干净摘要\n\n[本段新增]\n新增小结"

    agent._seen_recall_keys.add("corpus:notes/a.md")
    agent._context.messages = [
        {
            "role": "user",
            "content": (
                '<shared-state version="1">\n- item\n</shared-state>\n\n'
                "<memory-recall>\n## 相关记忆检索\n- hit\n</memory-recall>\n\n"
                "真正的第一轮用户问题"
            ),
        },
        {"role": "assistant", "content": "第一轮回答"},
        {"role": "user", "content": "第二轮问题"},
        {"role": "assistant", "content": "第二轮回答"},
        {"role": "user", "content": "第三轮问题"},
        {"role": "assistant", "content": "第三轮回答"},
    ]
    with patch.object(
        AgentKernel, "_summarize_messages", side_effect=_fake_summarize
    ):
        summary, _kept = await AgentKernel.compress_context(
            agent, keep_recent_turns=1
        )
    assert "干净摘要" in summary
    assert seen_summary_inputs
    first_folded = seen_summary_inputs[0][0]["content"]
    assert "<shared-state" not in first_folded
    assert "<memory-recall>" not in first_folded
    assert "真正的第一轮用户问题" in first_folded
    assert agent._seen_recall_keys == set()


@pytest.mark.asyncio
async def test_acp_runner_defaults_home_to_principal_os_user_dir(
    tmp_path: Path, monkeypatch
):
    fake_home = tmp_path / "m_principal_demo"
    fake_home.mkdir()
    acp_script = tmp_path / "echo_home_acp.py"
    acp_script.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    m, i = msg.get('method'), msg.get('id')",
                "    if m == 'initialize':",
                "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':i,'result':{'protocolVersion':1,'agentCapabilities':{}}}) + '\\n')",
                "    elif m == 'session/new':",
                "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':i,'result':{'sessionId':'s1'}}) + '\\n')",
                "    elif m == 'session/prompt':",
                "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'s1','update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'HOME=' + os.environ.get('HOME','')}}}}) + '\\n')",
                "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':i,'result':{'stopReason':'end_turn'}}) + '\\n')",
                "    sys.stdout.flush()",
            ]
        ),
        encoding="utf-8",
    )

    import pwd

    monkeypatch.setattr(
        pwd,
        "getpwnam",
        lambda name: SimpleNamespace(pw_dir=str(fake_home))
        if name == "m_principal_demo"
        else (_ for _ in ()).throw(KeyError(name)),
    )

    cfg = Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        multi_agent=MultiAgentConfig(
            acp_agents={
                "home-check": ACPAgentConfig(
                    command=[sys.executable, "-u", str(acp_script)],
                    default_cwd=str(fake_home),
                    allowed_roles=["admin"],
                )
            }
        ),
    )
    store = ThreadStore(str(tmp_path / "threads.db"), "p_demo")
    runner = ACPRunner(config=cfg)
    try:
        p = store.create_thread(title="p", kind="chat")
        c = store.create_thread(
            parent_thread_id=p.thread_id, kind="subagent", title="c"
        )
        ctx = RunnerContext(
            owner_ref="p_demo",
            parent_session_id=f"thread:p_demo:{p.thread_id}",
            parent_thread_id=p.thread_id,
            child_thread_id=c.thread_id,
            child_session_id=f"thread:p_demo:{c.thread_id}",
            thread_store=store,
            spec=SubagentSpec(task="check home", agent_name="home-check", runner="acp"),
            caller_role="admin",
            caller_os_user="m_principal_demo",
            config=cfg,
        )
        outcome = await runner.run(ctx)
        assert outcome.status == "completed"
        assert outcome.output_text == f"HOME={fake_home}"
    finally:
        await runner.close()
        store.close()
