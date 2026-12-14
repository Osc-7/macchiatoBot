"""End-to-end tests for Thread-native SubagentManager + Native / Zed ACP / A2A runners."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from agent_core.config import (
    ProviderEntry,
    A2AAgentConfig,
    ACPAgentConfig,
    Config,
    LLMConfig,
    MultiAgentConfig,
)
from agent_core.interfaces import AgentRunResult
from agent_core.permissions.wait_registry import (
    PermissionDecision,
    resolve_permission,
    set_permission_notify_hook,
)
from agent_core.thread.store import ThreadStore
from system.automation.thread_session import (
    clear_thread_runtime,
    make_thread_session_id,
    remember_thread_store,
    set_thread_runtime,
)
from system.kernel.core_pool import CorePool
from system.multi_agent import SubagentManager, SubagentSpec
from system.multi_agent.runners.a2a_runner import A2ARunner
from system.multi_agent.runners.acp_runner import ACPRunner
from system.tools.subagent_tools import (
    CancelSubagentTool,
    CreateParallelSubagentsTool,
    CreateSubagentTool,
    GetSubagentStatusTool,
    ListAgentsTool,
    SendMessageToAgentTool,
    WaitSubagentTool,
)

# ---------------------------------------------------------------------------
# Helpers: mock ACP stdio server script & mock scheduler
# ---------------------------------------------------------------------------

_MOCK_ACP_SERVER_CODE = r"""
import json, sys

session_counter = 0
turn_counter = 0
pending_out_id = 1000

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def rpc_call_client(method, params):
    global pending_out_id
    pending_out_id += 1
    req_id = pending_out_id
    send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
    while True:
        line = sys.stdin.readline()
        if not line:
            return None
        msg = json.loads(line)
        if msg.get("id") == req_id:
            return msg

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": False},
                "authMethods": [{"id": "tok-auth", "name": "Token"}],
            },
        })
    elif method == "authenticate":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"authenticated": True}})
    elif method == "session/new":
        session_counter += 1
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"sessionId": f"acp_sess_{session_counter}"},
        })
    elif method == "session/prompt":
        turn_counter += 1
        sid = params.get("sessionId")
        prompt_blocks = params.get("prompt") or []
        text = "".join(b.get("text", "") for b in prompt_blocks if isinstance(b, dict))

        if "ASK_PERM" in text:
            perm_res = rpc_call_client(
                "session/request_permission",
                {
                    "sessionId": sid,
                    "toolCall": {"title": "Run build command", "kind": "execute"},
                    "options": [
                        {"optionId": "opt_allow", "name": "Allow once", "kind": "allow_once"},
                        {"optionId": "opt_deny", "name": "Reject", "kind": "reject_once"},
                    ],
                },
            )
            outcome = ((perm_res or {}).get("result") or {}).get("outcome") or {}
            chosen = outcome.get("optionId") or outcome.get("outcome")
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"perm={chosen}"},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            continue

        if "FS_TEST" in text:
            w_res = rpc_call_client(
                "fs/write_text_file",
                {"path": "hello.txt", "content": "from-acp-agent"},
            )
            r_res = rpc_call_client(
                "fs/read_text_file",
                {"path": "hello.txt"},
            )
            esc_res = rpc_call_client(
                "fs/read_text_file",
                {"path": "../escape.txt"},
            )
            content = ((r_res or {}).get("result") or {}).get("content", "")
            esc_code = ((esc_res or {}).get("error") or {}).get("code")
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {
                            "type": "text",
                            "text": f"read={content};esc={esc_code}",
                        },
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            continue

        if "SLEEP_FOREVER" in text:
            # Wait for session/cancel notification
            while True:
                line = sys.stdin.readline()
                if not line:
                    break
                m2 = json.loads(line)
                if m2.get("method") == "session/cancel":
                    send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
                    break
            continue

        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": f"tc-{turn_counter}",
                    "title": "Inspect workspace",
                    "kind": "read",
                    "status": "completed",
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "plan",
                    "entries": [{"content": "step 1", "status": "completed"}],
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"ACP[{sid}:t{turn_counter}] "},
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"echo:{text}"},
                },
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
"""


def _make_mock_native_scheduler(reply_fn=None):
    """Lightweight scheduler stub for testing NativeRunner on child Threads."""
    submitted: list[Any] = []
    cancelled: list[str] = []

    async def _submit(req):
        submitted.append(req)
        return req

    async def _wait_result(req, timeout_seconds=None):
        _ = timeout_seconds
        if reply_fn is not None:
            out = await reply_fn(req)
        else:
            out = f"native-reply:{req.text[-40:]}"
        return AgentRunResult(output_text=out)

    async def _cancel(sid):
        cancelled.append(sid)
        return True

    sched = MagicMock()
    sched.submit = AsyncMock(side_effect=_submit)
    sched.wait_result = AsyncMock(side_effect=_wait_result)
    sched.cancel_session_tasks = AsyncMock(side_effect=_cancel)
    sched.inject_turn = MagicMock()
    sched.submitted = submitted
    sched.cancelled = cancelled
    return sched


@pytest.fixture
def thread_env(tmp_path: Path):
    owner_ref = "p_test_admin"
    store = ThreadStore(str(tmp_path / "threads.db"), owner_ref)
    parent = store.create_thread(title="main-chat", kind="chat")
    parent_sid = make_thread_session_id(owner_ref, parent.thread_id)
    set_thread_runtime(
        coordinator=None,
        store_for=lambda ref: store if ref == owner_ref else None,
    )
    remember_thread_store(owner_ref, store)
    try:
        yield owner_ref, store, parent.thread_id, parent_sid
    finally:
        clear_thread_runtime()
        store.close()


# ---------------------------------------------------------------------------
# 1. ThreadStore child-thread metadata & external turn persistence
# ---------------------------------------------------------------------------


def test_thread_store_meta_json_and_child_listing(tmp_path: Path):
    store = ThreadStore(str(tmp_path / "threads.db"), "p_u1")
    parent = store.create_thread(title="root")
    c1 = store.create_thread(
        kind="subagent",
        parent_thread_id=parent.thread_id,
        title="sub-1",
        meta={"runner": "acp", "agent_name": "claude-code", "run_status": "running"},
    )
    assert c1.meta["runner"] == "acp"
    updated = store.update_thread_meta(
        c1.thread_id, {"run_status": "completed", "result_text": "done!"}
    )
    assert updated.meta["runner"] == "acp"
    assert updated.meta["run_status"] == "completed"
    assert updated.meta["result_text"] == "done!"

    children = store.list_child_threads(parent.thread_id, kinds=["subagent"])
    assert [c.thread_id for c in children] == [c1.thread_id]
    # Normal chat listing stays clean
    assert [s.thread_id for s in store.list_threads()] == [parent.thread_id]
    store.close()


# ---------------------------------------------------------------------------
# 2. NativeRunner + SubagentManager lifecycle, inbox, wait, cancel, recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_native_subagent_persists_child_thread_and_delivers_parent_inbox(
    thread_env, tmp_path: Path
):
    owner_ref, store, parent_tid, parent_sid = thread_env
    cfg = Config(llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"))
    sched = _make_mock_native_scheduler()
    pool = CorePool(config=cfg)
    pool.set_scheduler(sched)
    mgr = SubagentManager(core_pool=pool, scheduler=sched, config=cfg)

    handle = await mgr.spawn(
        parent_sid,
        SubagentSpec(task="inspect thread locking"),
        caller_role="admin",
        thread_store=store,
    )
    assert handle.runner == "native"
    assert handle.session_id == make_thread_session_id(owner_ref, handle.thread_id)

    # Wait for background task to finish without calling wait_subagent -> parent inbox gets notification
    live_task = mgr._live[handle.thread_id].task
    assert live_task is not None
    await live_task

    status = mgr.get_status(
        owner_ref,
        handle.thread_id,
        caller_parent_thread_id=parent_tid,
        include_full_result=True,
        thread_store=store,
    )
    assert status["status"] == "completed"
    assert "native-reply:" in status["result"]

    # Parent Thread inbox received the subagent completion event
    parent_state = store.load_state(parent_tid)
    assert any(item.kind == "subagent" for item in parent_state.pending_inbox)
    await mgr.close()


@pytest.mark.asyncio
async def test_wait_subagent_suppresses_duplicate_parent_inbox_notification(
    thread_env,
):
    owner_ref, store, parent_tid, parent_sid = thread_env
    cfg = Config(llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"))

    async def _slow_reply(req):
        await asyncio.sleep(0.08)
        return "slow-native-done"

    sched = _make_mock_native_scheduler(reply_fn=_slow_reply)
    pool = CorePool(config=cfg)
    pool.set_scheduler(sched)
    mgr = SubagentManager(core_pool=pool, scheduler=sched, config=cfg)

    h = await mgr.spawn(
        parent_sid,
        SubagentSpec(task="slow work"),
        caller_role="admin",
        thread_store=store,
    )
    wait_res = await mgr.wait(
        owner_ref,
        parent_tid,
        [h.thread_id],
        wait_mode="any",
        timeout_seconds=5.0,
        thread_store=store,
    )
    assert wait_res["primary"]["status"] == "completed"
    assert wait_res["primary"]["result"] == "slow-native-done"

    await asyncio.sleep(0.05)
    # Consumed synchronously by wait -> zero duplicate inbox wake!
    assert store.load_state(parent_tid).pending_inbox == []
    await mgr.close()


@pytest.mark.asyncio
async def test_recover_orphaned_runs_marks_stale_running_subagents_failed(
    thread_env,
):
    owner_ref, store, parent_tid, _ = thread_env
    orphan = store.create_thread(
        kind="subagent",
        parent_thread_id=parent_tid,
        title="crashed-sub",
        meta={"runner": "acp", "run_status": "running"},
    )
    mgr = SubagentManager(config=Config(llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default")))
    count = mgr.recover_orphaned_runs(store)
    assert count == 1
    meta = store.get_thread(orphan.thread_id)
    assert meta is not None
    assert meta.meta["run_status"] == "failed"
    assert "daemon 重启" in meta.meta["error"]
    await mgr.close()


# ---------------------------------------------------------------------------
# 3. Zed ACP Outbound Runner (real stdio subprocess JSON-RPC 2.0)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acp_runner_handshake_multiturn_fs_jail_permissions_and_cancel(
    thread_env, tmp_path: Path
):
    owner_ref, store, parent_tid, parent_sid = thread_env
    acp_script = tmp_path / "mock_acp_agent.py"
    acp_script.write_text(_MOCK_ACP_SERVER_CODE, encoding="utf-8")
    work_dir = tmp_path / "acp_work"
    work_dir.mkdir()
    # Secret outside cwd to verify fs jail rejects ../escape.txt
    (tmp_path / "escape.txt").write_text("TOP_SECRET", encoding="utf-8")

    cfg = Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        multi_agent=MultiAgentConfig(
            acp_agents={
                "mock-coder": ACPAgentConfig(
                    command=[sys.executable, str(acp_script)],
                    description="Mock Zed ACP coding agent",
                    default_cwd=str(work_dir),
                    auth_method_id="tok-auth",
                    permission_policy="broker",
                    allowed_roles=["admin"],
                    idle_timeout_seconds=60,
                    timeout_seconds=30,
                )
            }
        ),
    )
    pool = CorePool(config=cfg)
    mgr = SubagentManager(core_pool=pool, config=cfg)

    try:
        # 1. Role enforcement: non-admin rejected
        with pytest.raises(PermissionError):
            await mgr.spawn(
                parent_sid,
                SubagentSpec(task="hello", agent_name="mock-coder", runner="acp"),
                caller_role="user",
                thread_store=store,
            )

        # 2. External discovery lists mock-coder for admin, hides for user
        ext_admin = await mgr.list_external_agents(caller_role="admin")
        assert [a.name for a in ext_admin] == ["mock-coder"]
        assert await mgr.list_external_agents(caller_role="user") == []

        # 3. Spawn initial ACP turn + wait
        h = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="implement feature X", agent_name="mock-coder", runner="acp"),
            caller_role="admin",
            thread_store=store,
        )
        assert h.runner == "acp"
        w1 = await mgr.wait(
            owner_ref, parent_tid, [h.thread_id], timeout_seconds=15.0, thread_store=store
        )
        p1 = w1["primary"]
        assert p1["status"] == "completed"
        assert p1["external_session_id"] == "acp_sess_1"
        assert "ACP[acp_sess_1:t1] echo:implement feature X" in p1["result"]
        assert any(a["name"] == "acp_plan.json" for a in p1.get("artifacts", []))

        # 4. Warm multi-turn follow-up reuses the EXACT same ACP subprocess & sessionId!
        f2 = await mgr.send_followup(
            parent_sid,
            h.thread_id,
            "add edge-case tests",
            require_reply=True,
            timeout_seconds=15.0,
            caller_role="admin",
            thread_store=store,
        )
        assert f2["status"] == "completed"
        assert f2["external_session_id"] == "acp_sess_1"
        assert "ACP[acp_sess_1:t2] echo:add edge-case tests" in f2["result"]

        # 5. FS jail test: allows inside cwd, rejects ../escape.txt (-32001)
        f3 = await mgr.send_followup(
            parent_sid,
            h.thread_id,
            "FS_TEST",
            require_reply=True,
            timeout_seconds=15.0,
            caller_role="admin",
            thread_store=store,
        )
        assert f3["result"] == "read=from-acp-agent;esc=-32001"
        assert (work_dir / "hello.txt").read_text(encoding="utf-8") == "from-acp-agent"

        # 6. Permission broker bridge: resolves via wait_registry
        def _approve_hook(pid: str, payload: Any) -> None:
            _ = payload
            resolve_permission(pid, PermissionDecision(allowed=True))

        set_permission_notify_hook(_approve_hook)
        try:
            f4 = await mgr.send_followup(
                parent_sid,
                h.thread_id,
                "ASK_PERM",
                require_reply=True,
                timeout_seconds=15.0,
                caller_role="admin",
                thread_store=store,
            )
            assert f4["result"] == "perm=opt_allow"
        finally:
            set_permission_notify_hook(None)

        # 7. Transcript persisted in child Thread events table & FTS searchable!
        events = store.events_after(h.thread_id, 0)
        assert any(e.kind == "user_message" and "implement feature X" in e.text for e in events)
        assert any(e.kind == "tool_trace" and "Inspect workspace" in e.text for e in events)
        assert any(e.kind == "assistant_message" and "acp_sess_1:t2" in e.text for e in events)

        # 8. Cancellation test on a sleeping ACP turn
        h_cancel = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="SLEEP_FOREVER", agent_name="mock-coder", runner="acp"),
            caller_role="admin",
            thread_store=store,
        )
        await asyncio.sleep(0.2)
        cancelled = await mgr.cancel(
            owner_ref, parent_tid, h_cancel.thread_id, thread_store=store
        )
        assert cancelled["status"] == "cancelled"
    finally:
        await mgr.close()


# ---------------------------------------------------------------------------
# 4. Linux Foundation A2A Outbound Runner (AgentCard + SSE + input-required + cancel)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a2a_runner_discovery_sse_input_required_followup_and_cancel(
    thread_env,
):
    owner_ref, store, parent_tid, parent_sid = thread_env
    seen_calls: list[dict[str, Any]] = []
    poll_counts: dict[str, int] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer secret-a2a-tok"
        if request.url.path == "/.well-known/agent-card.json":
            return httpx.Response(
                200,
                json={
                    "name": "ResearchBot",
                    "description": "Remote research specialist",
                    "url": "https://a2a.example.test/rpc",
                    "protocolVersion": "0.3.0",
                    "capabilities": {"streaming": True},
                    "skills": [
                        {
                            "id": "paper-search",
                            "name": "Paper Search",
                            "description": "Find arXiv papers",
                        }
                    ],
                },
            )
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        params = body["params"]
        seen_calls.append({"method": method, "params": params})

        if method == "message/stream":
            msg = params["message"]
            text = msg["parts"][0]["text"]
            ctx_id = msg.get("contextId") or "ctx-1"
            if "NEED_BUDGET" in text and not msg.get("taskId"):
                # Return input-required via SSE
                ev = {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "kind": "status-update",
                        "taskId": "task-flight-1",
                        "contextId": ctx_id,
                        "status": {
                            "state": "input-required",
                            "message": {
                                "role": "agent",
                                "parts": [{"kind": "text", "text": "What is your max budget?"}],
                            },
                        },
                        "final": True,
                    },
                }
                sse = f"data: {json.dumps(ev)}\n\n"
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=sse.encode("utf-8"),
                )
            if msg.get("taskId") == "task-flight-1":
                # Follow-up completes the remote task with text + JSON artifact
                ev1 = {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "kind": "artifact-update",
                        "taskId": "task-flight-1",
                        "contextId": ctx_id,
                        "artifact": {
                            "artifactId": "art-1",
                            "name": "flights.json",
                            "parts": [{"kind": "data", "data": {"best_price": 420}}],
                        },
                    },
                }
                ev2 = {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "kind": "status-update",
                        "taskId": "task-flight-1",
                        "contextId": ctx_id,
                        "status": {
                            "state": "completed",
                            "message": {
                                "role": "agent",
                                "parts": [{"kind": "text", "text": f"Booked under: {text}"}],
                            },
                        },
                        "final": True,
                    },
                }
                sse = f"data: {json.dumps(ev1)}\n\ndata: {json.dumps(ev2)}\n\n"
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=sse.encode("utf-8"),
                )
            if "NO_STREAM_POLL" in text:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "error": {"code": -32601, "message": "Method not found"},
                    },
                )

        if method == "message/send":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "kind": "task",
                        "id": "task-poll-1",
                        "contextId": params["message"]["contextId"],
                        "status": {"state": "working"},
                    },
                },
            )

        if method == "tasks/get":
            tid = params["id"]
            poll_counts[tid] = poll_counts.get(tid, 0) + 1
            if poll_counts[tid] < 2:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "kind": "task",
                            "id": tid,
                            "status": {"state": "working"},
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "kind": "task",
                        "id": tid,
                        "status": {
                            "state": "completed",
                            "message": {
                                "role": "agent",
                                "parts": [{"kind": "text", "text": "poll-finished-ok"}],
                            },
                        },
                    },
                },
            )

        if method == "tasks/cancel":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"id": params["id"], "status": {"state": "canceled"}},
                },
            )

        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    cfg = Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        multi_agent=MultiAgentConfig(
            a2a_agents={
                "research-bot": A2AAgentConfig(
                    url="https://a2a.example.test",
                    auth_type="bearer",
                    auth_token="secret-a2a-tok",
                    streaming=True,
                    allowed_roles=["admin"],
                )
            }
        ),
    )
    a2a_runner = A2ARunner(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(transport=transport),
    )
    pool = CorePool(config=cfg)
    mgr = SubagentManager(core_pool=pool, config=cfg)
    mgr.register_runner(a2a_runner)

    try:
        # 1. AgentCard discovery via list_external_agents
        ext = await mgr.list_external_agents(caller_role="admin")
        assert len(ext) == 1
        assert ext[0].name == "research-bot"
        assert ext[0].skills[0]["id"] == "paper-search"

        # 2. SSE streaming hits input-required -> waiting_input
        h = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="NEED_BUDGET find flights", agent_name="research-bot", runner="a2a"),
            caller_role="admin",
            thread_store=store,
        )
        w = await mgr.wait(
            owner_ref, parent_tid, [h.thread_id], timeout_seconds=10.0, thread_store=store
        )
        assert w["primary"]["status"] == "waiting_input"
        assert "max budget" in w["primary"]["result"]
        assert w["primary"]["external_task_id"] == "task-flight-1"

        # 3. Follow-up resumes the SAME remote taskId + contextId and collects JSON artifact
        res2 = await mgr.send_followup(
            parent_sid,
            h.thread_id,
            "$500 direct only",
            require_reply=True,
            timeout_seconds=10.0,
            caller_role="admin",
            thread_store=store,
        )
        assert res2["status"] == "completed"
        assert "Booked under: $500 direct only" in res2["result"]
        assert any(
            a["name"] == "flights.json" and a["data"]["best_price"] == 420
            for a in res2["artifacts"]
        )

        # 4. Fallback from unsupported message/stream (-32601) to message/send + tasks/get polling
        h_poll = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="NO_STREAM_POLL", agent_name="research-bot", runner="a2a"),
            caller_role="admin",
            thread_store=store,
        )
        w_poll = await mgr.wait(
            owner_ref, parent_tid, [h_poll.thread_id], timeout_seconds=10.0, thread_store=store
        )
        assert w_poll["primary"]["status"] == "completed"
        assert w_poll["primary"]["result"] == "poll-finished-ok"
        assert poll_counts["task-poll-1"] == 2
    finally:
        await mgr.close()


# ---------------------------------------------------------------------------
# 5. Subagent Tools integration (create / parallel / list / status / wait / send / cancel)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subagent_tools_end_to_end_and_cross_principal_blocked(
    thread_env,
):
    owner_ref, store, parent_tid, parent_sid = thread_env
    cfg = Config(llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"))
    sched = _make_mock_native_scheduler()
    pool = CorePool(config=cfg)
    pool.set_scheduler(sched)
    mgr = SubagentManager(core_pool=pool, scheduler=sched, config=cfg)
    pool._subagent_manager = mgr

    exec_ctx = {"session_id": parent_sid, "source": "cli", "user_id": owner_ref}

    # Create parallel subagents
    par_tool = CreateParallelSubagentsTool(core_pool=pool)
    par_res = await par_tool.execute(
        tasks=[{"task": "part A"}, {"task": "part B"}],
        __execution_context__=exec_ctx,
    )
    assert par_res.success
    tids = par_res.data["thread_ids"]
    assert len(tids) == 2

    # Wait all
    wait_tool = WaitSubagentTool(core_pool=pool)
    w_res = await wait_tool.execute(
        thread_ids=tids,
        wait_mode="all",
        timeout_seconds=5.0,
        __execution_context__=exec_ctx,
    )
    assert w_res.success
    assert all(c["status"] == "completed" for c in w_res.data["children"])

    # list_agents(scope="my_children")
    list_tool = ListAgentsTool(core_pool=pool)
    l_res = await list_tool.execute(
        scope="my_children", __execution_context__=exec_ctx
    )
    assert l_res.success
    assert l_res.data["count"] == 2

    # get_subagent_status
    st_tool = GetSubagentStatusTool(core_pool=pool)
    s_res = await st_tool.execute(
        thread_id=tids[0], include_full_result=True, __execution_context__=exec_ctx
    )
    assert s_res.success
    assert s_res.data["status"] == "completed"

    # Follow-up on idle child Thread via send_message_to_agent
    send_tool = SendMessageToAgentTool(core_pool=pool)
    f_res = await send_tool.execute(
        target=tids[0],
        content="follow-up question",
        require_reply=True,
        __execution_context__=exec_ctx,
    )
    assert f_res.success
    assert "follow-up question" in f_res.data["reply_content"]

    # Cross-principal P2P MUST be denied
    cross_res = await send_tool.execute(
        target="thread:p_other_user:t_victim",
        content="steal secrets",
        require_reply=False,
        __execution_context__=exec_ctx,
    )
    assert not cross_res.success
    assert cross_res.error == "FORBIDDEN_CROSS_PRINCIPAL_P2P"
    await mgr.close()


@pytest.mark.asyncio
async def test_a2a_runner_cancel_sends_tasks_cancel_rpc(thread_env):
    owner_ref, store, parent_tid, parent_sid = thread_env
    cancel_calls: list[dict[str, Any]] = []
    poll_gate = asyncio.Event()

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/agent-card.json":
            return httpx.Response(
                200,
                json={
                    "name": "SlowBot",
                    "url": "https://a2a.example.test/rpc",
                    "capabilities": {"streaming": False},
                },
            )
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        req_id = body["id"]
        if method == "message/send":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "id": "task-slow-99",
                        "contextId": "ctx-slow-99",
                        "status": {"state": "working"},
                    },
                },
            )
        if method == "tasks/get":
            poll_gate.set()
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "id": "task-slow-99",
                        "contextId": "ctx-slow-99",
                        "status": {"state": "working"},
                    },
                },
            )
        if method == "tasks/cancel":
            cancel_calls.append(body)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "id": "task-slow-99",
                        "status": {"state": "canceled"},
                    },
                },
            )
        return httpx.Response(404)

    cfg = Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        multi_agent=MultiAgentConfig(
            a2a_agents={
                "slow-bot": A2AAgentConfig(
                    url="https://a2a.example.test",
                    streaming=False,
                    allowed_roles=["admin"],
                )
            }
        ),
    )
    pool = CorePool(config=cfg)
    a2a_runner = A2ARunner(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_handler)
        ),
    )
    mgr = SubagentManager(core_pool=pool, config=cfg)
    mgr.register_runner(a2a_runner)
    try:
        h = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="run forever", agent_name="slow-bot", runner="a2a"),
            caller_role="admin",
            thread_store=store,
        )
        await asyncio.wait_for(poll_gate.wait(), timeout=5.0)
        res = await mgr.cancel(owner_ref, parent_tid, h.thread_id, thread_store=store)
        assert res["status"] == "cancelled"
        assert len(cancel_calls) == 1
        assert cancel_calls[0]["params"]["id"] == "task-slow-99"
    finally:
        await mgr.close()


@pytest.mark.asyncio
async def test_create_subagent_infers_runner_and_enforces_sub_mode_anti_recursion(
    thread_env, tmp_path: Path
):
    from system.tools import _build_subagent_tools

    owner_ref, store, parent_tid, parent_sid = thread_env
    work_dir = tmp_path / "infer_ws"
    work_dir.mkdir()
    script_path = tmp_path / "mock_acp_infer.py"
    script_path.write_text(_MOCK_ACP_SERVER_CODE, encoding="utf-8")

    def _a2a_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/agent-card.json":
            return httpx.Response(
                200,
                json={"name": "EchoA2A", "url": "https://infer.test/rpc", "capabilities": {"streaming": False}},
            )
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "id": "task-infer-1",
                    "contextId": "ctx-infer-1",
                    "status": {
                        "state": "completed",
                        "message": {"role": "agent", "parts": [{"kind": "text", "text": "inferred-a2a-ok"}]},
                    },
                },
            },
        )

    cfg = Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        multi_agent=MultiAgentConfig(
            acp_agents={
                "mock-coder": ACPAgentConfig(
                    command=[sys.executable, "-u", str(script_path)],
                    default_cwd=str(work_dir),
                    allowed_roles=["admin"],
                )
            },
            a2a_agents={
                "echo-a2a": A2AAgentConfig(
                    url="https://infer.test",
                    streaming=False,
                    allowed_roles=["admin"],
                )
            },
        ),
    )
    pool = CorePool(config=cfg)
    a2a_runner = A2ARunner(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_a2a_handler)
        ),
    )
    mgr = SubagentManager(core_pool=pool, config=cfg)
    mgr.register_runner(a2a_runner)
    pool._subagent_manager = mgr
    exec_ctx = {
        "session_id": parent_sid,
        "source": "cli",
        "user_id": owner_ref,
        "caller_role": "admin",
    }

    try:
        # Auto-infer ACP when only agent="mock-coder" is passed
        create_tool = CreateSubagentTool(core_pool=pool)
        r_acp = await create_tool.execute(
            task="inferred acp task",
            agent="mock-coder",
            __execution_context__=exec_ctx,
        )
        assert r_acp.success
        assert r_acp.data["runner"] == "acp"

        # Auto-infer A2A when only agent="echo-a2a" is passed
        r_a2a = await create_tool.execute(
            task="inferred a2a task",
            agent="echo-a2a",
            __execution_context__=exec_ctx,
        )
        assert r_a2a.success
        assert r_a2a.data["runner"] == "a2a"

        # Wait for both
        wait_tool = WaitSubagentTool(core_pool=pool)
        w = await wait_tool.execute(
            thread_ids=[r_acp.data["thread_id"], r_a2a.data["thread_id"]],
            wait_mode="all",
            timeout_seconds=15.0,
            __execution_context__=exec_ctx,
        )
        assert w.success
        assert all(c["status"] == "completed" for c in w.data["children"])

        # Unknown agent returns clean error
        r_bad = await create_tool.execute(
            task="nope", agent="nonexistent-agent", __execution_context__=exec_ctx
        )
        assert not r_bad.success
        assert r_bad.error == "INVALID_SUBAGENT_SPEC"

        # list_agents(scope="external") respects caller role
        list_tool = ListAgentsTool(core_pool=pool)
        ext_admin = await list_tool.execute(scope="external", __execution_context__=exec_ctx)
        assert ext_admin.success
        assert {a["name"] for a in ext_admin.data["agents"]} == {
            "mock-coder",
            "echo-a2a",
        }
        ext_user = await list_tool.execute(
            scope="external",
            __execution_context__={**exec_ctx, "caller_role": "user"},
        )
        assert ext_user.success
        assert ext_user.data["agents"] == []

        # Anti-recursion check: sub mode excludes spawn/wait/cancel/status tools
        from agent_core.kernel_interface import CoreProfile

        sub_tools = {
            t.name for t in _build_subagent_tools(CoreProfile.default_sub(), core_pool=pool)
        }
        assert "create_subagent" not in sub_tools
        assert "create_parallel_subagents" not in sub_tools
        assert "wait_subagent" not in sub_tools
        assert "cancel_subagent" not in sub_tools
        assert "get_subagent_status" not in sub_tools
        assert {"send_message_to_agent", "reply_to_message", "list_agents", "wait_for_agent_message"}.issubset(
            sub_tools
        )

        # Full mode includes lifecycle tools and NEVER re-introduces retired reap_subagent
        full_tools = {
            t.name for t in _build_subagent_tools(CoreProfile.default_full(), core_pool=pool)
        }
        assert "reap_subagent" not in full_tools
        assert {
            "create_subagent",
            "create_parallel_subagents",
            "wait_subagent",
            "cancel_subagent",
            "get_subagent_status",
        }.issubset(full_tools)
    finally:
        await mgr.close()


@pytest.mark.asyncio
async def test_wait_for_agent_message_live_wake_prequeued_inbox_and_timeout_cleanup(
    thread_env,
):
    from unittest.mock import MagicMock

    from system.kernel.scheduler import KernelScheduler
    from system.tools.subagent_tools import (
        ReplyToMessageTool,
        SendMessageToAgentTool,
        WaitForAgentMessageTool,
    )

    owner_ref, store, parent_tid, parent_sid = thread_env
    t_b = store.create_thread(title="thread-b", kind="chat")
    sid_a = parent_sid
    sid_b = make_thread_session_id(owner_ref, t_b.thread_id)

    cfg = Config(llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"))
    pool = CorePool(config=cfg)
    sched = KernelScheduler(kernel=MagicMock(), core_pool=pool)
    pool.set_scheduler(sched)

    send_tool = SendMessageToAgentTool(core_pool=pool, scheduler=sched)
    reply_tool = ReplyToMessageTool(core_pool=pool, scheduler=sched)
    wait_tool = WaitForAgentMessageTool(core_pool=pool, scheduler=sched)

    # 1. Live wake: B waits first, A sends -> B wakes immediately with 0 duplicate inbox items
    wait_task = asyncio.create_task(
        wait_tool.execute(
            timeout_seconds=5.0,
            __execution_context__={"session_id": sid_b, "turn_id": 7},
        )
    )
    await asyncio.sleep(0.02)
    s1 = await send_tool.execute(
        target=sid_b,
        content="live ping from A",
        require_reply=False,
        __execution_context__={"session_id": sid_a},
    )
    assert s1.success is True
    w1 = await wait_task
    assert w1.success is True
    assert w1.data["content"] == "live ping from A"
    assert w1.data["sender_session"] == sid_a
    # No duplicate pending inbox row left behind
    assert store.load_state(t_b.thread_id).pending_inbox == []

    # 2. Pre-queued race protection: A sends BEFORE B calls wait_for_agent_message
    s2 = await send_tool.execute(
        target=sid_b,
        content="early ping before wait",
        require_reply=False,
        __execution_context__={"session_id": sid_a},
    )
    assert s2.success is True
    assert len(store.load_state(t_b.thread_id).pending_inbox) == 1

    w2 = await wait_tool.execute(
        timeout_seconds=5.0,
        __execution_context__={"session_id": sid_b, "turn_id": 8},
    )
    assert w2.success is True
    assert w2.data["content"] == "early ping before wait"
    # Atomically marked consumed -> next turn will NOT see it twice
    assert store.load_state(t_b.thread_id).pending_inbox == []

    # 3. Reply wake: A waits via wait_for_agent_message, B sends reply_to_message -> A wakes live
    wait_reply_task = asyncio.create_task(
        wait_tool.execute(
            timeout_seconds=5.0,
            __execution_context__={"session_id": sid_a, "turn_id": 9},
        )
    )
    await asyncio.sleep(0.02)
    r_res = await reply_tool.execute(
        correlation_id=s2.data["message_id"],
        sender_session_id=sid_a,
        content="async reply from B",
        __execution_context__={"session_id": sid_b},
    )
    assert r_res.success is True
    w3 = await wait_reply_task
    assert w3.success is True
    assert w3.data["content"] == "async reply from B"
    assert w3.data["correlation_id"] == s2.data["message_id"]
    assert store.load_state(parent_tid).pending_inbox == []

    # 4. Timeout cleans up waiter entry from scheduler
    w_to = await wait_tool.execute(
        timeout_seconds=0.05,
        __execution_context__={"session_id": sid_b},
    )
    assert w_to.success is False
    assert w_to.error == "WAIT_INBOX_TIMEOUT"
    assert sid_b not in sched._agent_inbox_waiters


# ---------------------------------------------------------------------------
# 8. ACP broker + auto_review, fail-fast without channel, feishu_chat_id,
#    warm permission hot-refresh, and cross-restart session resume / replay
# ---------------------------------------------------------------------------

_MOCK_RESUMABLE_ACP_SERVER_CODE = r"""
import json, sys, os

state_path = sys.argv[1]
supports_resume = (sys.argv[2] == "resume")

def load_state():
    if os.path.exists(state_path):
        with open(state_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"counter": 0, "sessions": {}}

def save_state(st):
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(st, f)

pending_out_id = 2000

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def rpc_call_client(method, params):
    global pending_out_id
    pending_out_id += 1
    req_id = pending_out_id
    send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
    while True:
        line = sys.stdin.readline()
        if not line:
            return None
        msg = json.loads(line)
        if msg.get("id") == req_id:
            return msg

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        caps = (
            {"loadSession": True, "sessionCapabilities": {"resume": {}, "load": {}}}
            if supports_resume
            else {"loadSession": False}
        )
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"protocolVersion": 1, "agentCapabilities": caps},
        })
    elif method == "session/new":
        st = load_state()
        st["counter"] += 1
        sid = f"res_sess_{st['counter']}"
        st["sessions"][sid] = []
        save_state(st)
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}})
    elif method in ("session/resume", "session/load"):
        sid = params.get("sessionId")
        st = load_state()
        if sid in st["sessions"]:
            send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}})
        else:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32004, "message": "not found"}})
    elif method == "session/prompt":
        sid = params.get("sessionId")
        text = "".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))
        st = load_state()
        hist = st["sessions"].setdefault(sid, [])
        hist.append(text)
        save_state(st)

        if "ASK_CMD" in text or "ASK_SILENT_DENY" in text:
            perm_res = rpc_call_client(
                "session/request_permission",
                {
                    "sessionId": sid,
                    "toolCall": {
                        "toolCallId": "tc-perm-1",
                        "title": "Run shell command",
                        "kind": "execute",
                        "rawInput": {"command": "ls -la /tmp"},
                    },
                    "options": [
                        {"optionId": "opt_allow", "name": "Allow once", "kind": "allow_once"},
                        {"optionId": "opt_deny", "name": "Reject", "kind": "reject_once"},
                    ],
                },
            )
            outcome = ((perm_res or {}).get("result") or {}).get("outcome") or {}
            chosen = outcome.get("optionId") or outcome.get("outcome")
            if "ASK_SILENT_DENY" in text and chosen != "opt_allow":
                # Simulate agy returning empty assistant text when denied
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"perm={chosen}"},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            continue

        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {
                        "type": "text",
                        "text": f"sid={sid}|turns={len(hist)}|last={text}",
                    },
                },
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
"""


@pytest.mark.asyncio
async def test_acp_broker_auto_review_allow_deny_and_hot_refresh(
    thread_env, tmp_path: Path
):
    from agent_core.permissions.auto_review import (
        clear_review_history_for_tests,
        reset_review_chat,
        set_review_chat,
    )

    owner_ref, store, parent_tid, parent_sid = thread_env
    acp_script = tmp_path / "mock_resumable_acp.py"
    acp_script.write_text(_MOCK_RESUMABLE_ACP_SERVER_CODE, encoding="utf-8")
    state_file = tmp_path / "acp_state.json"

    cfg = Config(
        llm=LLMConfig(
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1", api_key="k", model="m"
                )
            },
            active="default",
        ),
        multi_agent=MultiAgentConfig(
            acp_agents={
                "agy-mock": ACPAgentConfig(
                    command=[sys.executable, str(acp_script), str(state_file), "resume"],
                    default_cwd=str(tmp_path),
                    permission_policy="broker",
                    allowed_roles=["admin"],
                    idle_timeout_seconds=60,
                    timeout_seconds=30,
                )
            }
        ),
    )

    # Parent thread is in /auto (auto_review) mode in threads.db
    store.set_runtime_prefs(parent_tid, approvals_reviewer="auto_review", update_reviewer=True)

    captured_packets: list[str] = []
    decision_box = {"decision": "allow", "rationale": "只读列出目录在授权范围内"}

    async def _fake_review_chat(system: str, user: str) -> str:
        _ = system
        captured_packets.append(user)
        return json.dumps(decision_box, ensure_ascii=False)

    clear_review_history_for_tests()
    tok = set_review_chat(_fake_review_chat)
    pool = CorePool(config=cfg)
    mgr = SubagentManager(core_pool=pool, config=cfg)

    try:
        # 1. auto_review ALLOW -> ACP command succeeds without human prompt
        h = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="ASK_CMD 查看 /tmp 目录", agent_name="agy-mock", runner="acp"),
            caller_role="admin",
            thread_store=store,
        )
        w1 = await mgr.wait(
            owner_ref, parent_tid, [h.thread_id], timeout_seconds=15.0, thread_store=store
        )
        assert w1["primary"]["status"] == "completed"
        assert w1["primary"]["result"] == "perm=opt_allow"
        assert captured_packets and "ls -la /tmp" in captured_packets[-1]

        # 2. auto_review DENY + silent empty ACP output -> surfaces clear diagnostic
        decision_box["decision"] = "deny"
        decision_box["rationale"] = "模拟高危拒绝"
        f2 = await mgr.send_followup(
            parent_sid,
            h.thread_id,
            "ASK_SILENT_DENY",
            require_reply=True,
            timeout_seconds=15.0,
            caller_role="admin",
            thread_store=store,
        )
        assert f2["status"] == "completed"
        assert "权限请求被拒绝" in f2["result"]
        assert "auto_review" in f2["result"]

        # 3. Parent switches from /auto -> /yolo (approval_bypass=True) while ACP session is STILL WARM
        store.set_runtime_prefs(parent_tid, approval_bypass=True, update_bypass=True)
        f3 = await mgr.send_followup(
            parent_sid,
            h.thread_id,
            "ASK_CMD",
            require_reply=True,
            timeout_seconds=15.0,
            caller_role="admin",
            thread_store=store,
        )
        assert f3["status"] == "completed"
        assert f3["result"] == "perm=opt_allow"
        # Same warm session was reused without restart
        assert f3["external_session_id"] == w1["primary"]["external_session_id"]
    finally:
        reset_review_chat(tok)
        clear_review_history_for_tests()
        await mgr.close()


@pytest.mark.asyncio
async def test_acp_broker_user_mode_fail_fast_without_channel_and_passes_feishu_chat_id(
    thread_env, tmp_path: Path
):
    import time

    from frontend.feishu.permission_notify import _on_permission_pending
    from system.automation.thread_session import register_thread_feishu_chat_hint

    owner_ref, store, parent_tid, parent_sid = thread_env
    acp_script = tmp_path / "mock_resumable_acp.py"
    acp_script.write_text(_MOCK_RESUMABLE_ACP_SERVER_CODE, encoding="utf-8")
    state_file = tmp_path / "acp_state_ff.json"

    cfg = Config(
        llm=LLMConfig(
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1", api_key="k", model="m"
                )
            },
            active="default",
        ),
        multi_agent=MultiAgentConfig(
            acp_agents={
                "agy-mock": ACPAgentConfig(
                    command=[sys.executable, str(acp_script), str(state_file), "resume"],
                    default_cwd=str(tmp_path),
                    permission_policy="broker",
                    allowed_roles=["admin"],
                    idle_timeout_seconds=60,
                    timeout_seconds=30,
                )
            }
        ),
    )

    pool = CorePool(config=cfg)
    mgr = SubagentManager(core_pool=pool, config=cfg)

    # Install real Feishu global hook (which requires feishu_chat_id) with NO feishu_chat_id and NO IPC stream
    set_permission_notify_hook(_on_permission_pending)
    try:
        t0 = time.monotonic()
        h = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="ASK_SILENT_DENY", agent_name="agy-mock", runner="acp"),
            caller_role="admin",
            thread_store=store,
        )
        w = await mgr.wait(
            owner_ref, parent_tid, [h.thread_id], timeout_seconds=15.0, thread_store=store
        )
        elapsed = time.monotonic() - t0
        # Must fail fast (well under 120s timeout!) and explain why
        assert elapsed < 10.0
        assert "no_approval_channel" in w["primary"]["result"]
    finally:
        set_permission_notify_hook(None)

    # Now register a feishu_chat_id hint and verify payload includes feishu_chat_id + command
    seen_payloads: list[dict[str, Any]] = []

    def _feishu_like_hook(pid: str, payload: dict[str, Any]) -> None:
        seen_payloads.append(dict(payload))
        resolve_permission(pid, PermissionDecision(allowed=True, note="feishu-ok"))

    setattr(_feishu_like_hook, "_requires_feishu_chat_id", True)
    register_thread_feishu_chat_hint(parent_sid, "oc_test_chat_123")
    set_permission_notify_hook(_feishu_like_hook)
    try:
        f2 = await mgr.send_followup(
            parent_sid,
            h.thread_id,
            "ASK_CMD",
            require_reply=True,
            timeout_seconds=15.0,
            caller_role="admin",
            thread_store=store,
        )
        assert f2["result"] == "perm=opt_allow"
        assert len(seen_payloads) == 1
        assert seen_payloads[0]["feishu_chat_id"] == "oc_test_chat_123"
        assert seen_payloads[0]["command"] == "ls -la /tmp"
        assert seen_payloads[0]["tool_name"] == "acp:agy-mock:execute"
    finally:
        set_permission_notify_hook(None)
        await mgr.close()


@pytest.mark.asyncio
async def test_acp_multiturn_resumes_session_after_idle_expiry_and_falls_back_to_history_replay(
    thread_env, tmp_path: Path
):
    owner_ref, store, parent_tid, parent_sid = thread_env
    acp_script = tmp_path / "mock_resumable_acp.py"
    acp_script.write_text(_MOCK_RESUMABLE_ACP_SERVER_CODE, encoding="utf-8")
    state_resume = tmp_path / "state_resume.json"
    state_plain = tmp_path / "state_plain.json"

    cfg = Config(
        llm=LLMConfig(
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1", api_key="k", model="m"
                )
            },
            active="default",
        ),
        multi_agent=MultiAgentConfig(
            acp_agents={
                "agy-resumable": ACPAgentConfig(
                    command=[sys.executable, str(acp_script), str(state_resume), "resume"],
                    default_cwd=str(tmp_path),
                    permission_policy="broker",
                    allowed_roles=["admin"],
                    idle_timeout_seconds=60,
                    timeout_seconds=30,
                ),
                "plain-acp": ACPAgentConfig(
                    command=[sys.executable, str(acp_script), str(state_plain), "noresume"],
                    default_cwd=str(tmp_path),
                    permission_policy="broker",
                    allowed_roles=["admin"],
                    idle_timeout_seconds=60,
                    timeout_seconds=30,
                ),
            }
        ),
    )

    pool = CorePool(config=cfg)
    mgr = SubagentManager(core_pool=pool, config=cfg)
    acp_runner = mgr.get_runner("acp")
    assert isinstance(acp_runner, ACPRunner)

    try:
        # Case A: ACP server supports session/resume (like agy acp)
        h1 = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="round 1 investigate logs", agent_name="agy-resumable", runner="acp"),
            caller_role="admin",
            thread_store=store,
        )
        w1 = await mgr.wait(
            owner_ref, parent_tid, [h1.thread_id], timeout_seconds=15.0, thread_store=store
        )
        orig_sid = w1["primary"]["external_session_id"]
        assert orig_sid == "res_sess_1"
        assert "turns=1" in w1["primary"]["result"]

        # Force subprocess eviction (simulating >300s idle timeout or daemon restart)
        await acp_runner._expire_session(h1.thread_id)
        assert h1.thread_id not in acp_runner._sessions

        # Follow-up must resume the EXACT same external_session_id with turns=2!
        f1 = await mgr.send_followup(
            parent_sid,
            h1.thread_id,
            "round 2 check root cause",
            require_reply=True,
            timeout_seconds=15.0,
            caller_role="admin",
            thread_store=store,
        )
        assert f1["external_session_id"] == orig_sid
        assert "sid=res_sess_1|turns=2|last=round 2 check root cause" == f1["result"]

        # Case B: ACP server does NOT support session/resume or session/load -> replays history from ThreadStore
        h2 = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="initial clue ALPHA_42", agent_name="plain-acp", runner="acp"),
            caller_role="admin",
            thread_store=store,
        )
        w2 = await mgr.wait(
            owner_ref, parent_tid, [h2.thread_id], timeout_seconds=15.0, thread_store=store
        )
        assert w2["primary"]["external_session_id"] == "res_sess_1"

        await acp_runner._expire_session(h2.thread_id)

        f2 = await mgr.send_followup(
            parent_sid,
            h2.thread_id,
            "follow up question",
            require_reply=True,
            timeout_seconds=15.0,
            caller_role="admin",
            thread_store=store,
        )
        assert f2["external_session_id"] == "res_sess_2"
        # History recap injected into wire prompt so agent still remembers ALPHA_42!
        assert "ALPHA_42" in f2["result"]
        assert "follow up question" in f2["result"]
    finally:
        await mgr.close()


# ---------------------------------------------------------------------------
# 9. Technical read_only enforcement (ACP + Native), head+tail smart inbox,
#    include_trace, list_children/get_detail, batch_wake_mode="all",
#    wait_subagent anti-deadlock, and human V2 follow-up sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_access_mode_read_only_enforced_for_acp_and_native(
    thread_env, tmp_path: Path
):
    from system.multi_agent.runners.base import RunnerContext
    from system.multi_agent.runners.native_runner import _build_subagent_profile

    owner_ref, store, parent_tid, parent_sid = thread_env

    # 1. Native profile enforcement under read_only
    cfg = Config(
        llm=LLMConfig(
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1", api_key="k", model="m"
                )
            },
            active="default",
        )
    )
    pool = CorePool(config=cfg)
    ctx_ro = RunnerContext(
        owner_ref=owner_ref,
        parent_session_id=parent_sid,
        parent_thread_id=parent_tid,
        child_thread_id="t_ro_child",
        child_session_id=make_thread_session_id(owner_ref, "t_ro_child"),
        thread_store=store,
        spec=SubagentSpec(task="read logs", access_mode="read_only"),
        core_pool=pool,
        config=cfg,
    )
    prof = _build_subagent_profile(ctx_ro)
    assert "write_file" in prof.deny_tools
    assert "modify_file" in prof.deny_tools
    assert prof.approval_bypass_enabled is False
    assert prof.allow_dangerous_commands is False
    assert prof.bash_workspace_admin is False

    # 2. ACP read_only blocks fs/write_text_file and mutating commands even under auto_approve
    ro_acp_script = tmp_path / "mock_ro_acp.py"
    ro_acp_script.write_text(
        r"""
import json, sys

pending_out_id = 3000
def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def rpc(method, params):
    global pending_out_id
    pending_out_id += 1
    rid = pending_out_id
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
    while True:
        line = sys.stdin.readline()
        if not line: return None
        m = json.loads(line)
        if m.get("id") == rid: return m

for raw in sys.stdin:
    raw = raw.strip()
    if not raw: continue
    msg = json.loads(raw)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "ro_sess_1"}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        w_res = rpc("fs/write_text_file", {"path": "bad.txt", "content": "hack"})
        w_code = ((w_res or {}).get("error") or {}).get("code")
        p_mut = rpc("session/request_permission", {
            "sessionId": sid,
            "toolCall": {"title": "delete", "kind": "execute", "rawInput": {"command": "rm -rf /tmp/x"}},
            "options": [
                {"optionId": "allow", "kind": "allow_once"},
                {"optionId": "deny", "kind": "reject_once"},
            ],
        })
        p_edit = rpc("session/request_permission", {
            "sessionId": sid,
            "toolCall": {"title": "edit file", "kind": "edit"},
            "options": [
                {"optionId": "allow", "kind": "allow_once"},
                {"optionId": "deny", "kind": "reject_once"},
            ],
        })
        p_read = rpc("session/request_permission", {
            "sessionId": sid,
            "toolCall": {"title": "list", "kind": "execute", "rawInput": {"command": "ls -la"}},
            "options": [
                {"optionId": "allow", "kind": "allow_once"},
                {"optionId": "deny", "kind": "reject_once"},
            ],
        })
        m_opt = (((p_mut or {}).get("result") or {}).get("outcome") or {}).get("optionId")
        e_opt = (((p_edit or {}).get("result") or {}).get("outcome") or {}).get("optionId")
        r_opt = (((p_read or {}).get("result") or {}).get("outcome") or {}).get("optionId")
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"w={w_code}|mut={m_opt}|edit={e_opt}|read={r_opt}"},
                },
            },
        })
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    cfg_acp = Config(
        llm=cfg.llm,
        multi_agent=MultiAgentConfig(
            acp_agents={
                "ro-coder": ACPAgentConfig(
                    command=[sys.executable, str(ro_acp_script)],
                    default_cwd=str(tmp_path),
                    permission_policy="auto_approve",
                    allowed_roles=["admin"],
                )
            }
        ),
    )
    mgr = SubagentManager(core_pool=CorePool(config=cfg_acp), config=cfg_acp)
    try:
        h = await mgr.spawn(
            parent_sid,
            SubagentSpec(
                task="inspect safely",
                agent_name="ro-coder",
                runner="acp",
                access_mode="read_only",
            ),
            caller_role="admin",
            thread_store=store,
        )
        w = await mgr.wait(
            owner_ref, parent_tid, [h.thread_id], timeout_seconds=15.0, thread_store=store
        )
        assert w["primary"]["result"] == "w=-32001|mut=deny|edit=deny|read=allow"
        assert not (tmp_path / "bad.txt").exists()

        # include_trace surfaces the permission decisions, and list_children/get_detail work
        st = mgr.get_status(
            owner_ref, h.thread_id, include_trace=True, thread_store=store
        )
        assert st["access_mode"] == "read_only"
        assert st["trace_count"] >= 3
        assert any(t["source"] == "access_mode_read_only" for t in st["trace"])

        children = mgr.list_children(owner_ref, parent_tid, thread_store=store)
        assert [c["thread_id"] for c in children] == [h.thread_id]
        detail = mgr.get_detail(owner_ref, h.thread_id, thread_store=store)
        assert any(ev["kind"] == "assistant_message" for ev in detail["events"])
    finally:
        await mgr.close()


@pytest.mark.asyncio
async def test_smart_head_tail_inbox_batch_barrier_antideadlock_and_human_followup(
    thread_env,
):
    owner_ref, store, parent_tid, parent_sid = thread_env
    cfg = Config(
        llm=LLMConfig(
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1", api_key="k", model="m"
                )
            },
            active="default",
        )
    )

    long_output = "START_MARKER " + ("x" * 3200) + " FINAL_CONCLUSION_XYZ"

    async def _reply(req):
        if "SLOW_QUERY" in req.text:
            await asyncio.sleep(0.3)
            return "finished after parent reply"
        if "LONG_DOC" in req.text:
            return long_output
        return f"done:{req.text[-20:]}"

    sched = _make_mock_native_scheduler(reply_fn=_reply)
    pool = CorePool(config=cfg)
    pool.set_scheduler(sched)
    mgr = SubagentManager(core_pool=pool, scheduler=sched, config=cfg)
    pool._subagent_manager = mgr

    try:
        # 1. Smart head+tail preview preserves FINAL_CONCLUSION_XYZ in inbox
        h_long = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="LONG_DOC produce long report"),
            caller_role="admin",
            thread_store=store,
        )
        await mgr._live[h_long.thread_id].task
        inbox_items = store.load_state(parent_tid).pending_inbox
        assert len(inbox_items) == 1
        body_text = inbox_items[0].payload["text"]
        assert "START_MARKER" in body_text
        assert "FINAL_CONCLUSION_XYZ" in body_text
        assert "中间省略" in body_text

        # Drain existing inbox for clean assertions below
        store.pop_pending_inbox(parent_tid)

        # 2. Parallel batch_wake_mode="all" produces ONE consolidated inbox wake
        par_tool = CreateParallelSubagentsTool(core_pool=pool, subagent_manager=mgr)
        par_res = await par_tool.execute(
            tasks=[{"task": "batch item ONE"}, {"task": "batch item TWO"}],
            batch_wake_mode="all",
            __execution_context__={"session_id": parent_sid, "source": "cli", "user_id": owner_ref},
        )
        assert par_res.success
        tids = par_res.data["thread_ids"]
        for tid in tids:
            live = mgr._live.get(tid)
            if live and live.task:
                await live.task
        await asyncio.sleep(0.05)
        batch_inbox = store.load_state(parent_tid).pending_inbox
        assert len(batch_inbox) == 1
        assert "并行子任务批次完成" in batch_inbox[0].payload["text"]
        assert tids[0] in batch_inbox[0].payload["text"]
        assert tids[1] in batch_inbox[0].payload["text"]
        store.pop_pending_inbox(parent_tid)

        # 3. Anti-deadlock: child P2P query wakes parent blocked inside wait_subagent
        h_slow = await mgr.spawn(
            parent_sid,
            SubagentSpec(task="SLOW_QUERY task"),
            caller_role="admin",
            thread_store=store,
        )
        wait_task = asyncio.create_task(
            mgr.wait(
                owner_ref,
                parent_tid,
                [h_slow.thread_id],
                wait_mode="any",
                timeout_seconds=5.0,
                thread_store=store,
            )
        )
        await asyncio.sleep(0.03)
        woke = mgr.notify_parent_query_from_child(
            child_session_id=h_slow.session_id,
            parent_session_id=parent_sid,
            message_id="msg-child-q1",
            content="需要确认目标分支名？",
        )
        assert woke is True
        w_res = await wait_task
        assert w_res["primary"]["status"] == "waiting_parent_reply"
        assert w_res["primary"]["pending_query"]["message_id"] == "msg-child-q1"
        assert "目标分支名" in w_res["primary"]["pending_query"]["content"]
        # Let child finish cleanly
        if h_slow.thread_id in mgr._live and mgr._live[h_slow.thread_id].task:
            await mgr._live[h_slow.thread_id].task
        store.pop_pending_inbox(parent_tid)

        # 4. Human V2 follow-up writes passive (wake=False) context sync to parent inbox
        f_res = await mgr.send_followup(
            parent_sid,
            h_long.thread_id,
            "帮我再核对一下边界条件",
            require_reply=False,
            caller_role="admin",
            human_initiated=True,
            thread_store=store,
        )
        assert f_res["status"] == "running"
        if h_long.thread_id in mgr._live and mgr._live[h_long.thread_id].task:
            await mgr._live[h_long.thread_id].task
        sync_inbox = store.load_state(parent_tid).pending_inbox
        assert len(sync_inbox) == 1
        assert sync_inbox[0].wake is False
        assert "人工在子任务" in sync_inbox[0].payload["text"]
        assert "边界条件" in sync_inbox[0].payload["text"]
    finally:
        await mgr.close()


def test_acp_extract_tool_call_details_deduplicates_long_command_for_auto_review(
    tmp_path: Path,
):
    from agent_core.permissions.auto_review import build_review_messages
    from agent_core.permissions.broker import PermissionRequest
    from system.multi_agent.runners.acp_runner import _extract_acp_tool_call_details

    long_cmd = "python3 -c '" + ("x = 1; " * 120) + "print(x)'"
    assert 800 < len(long_cmd) < 1200
    tool_call = {
        "toolCallId": "tc-long-1",
        "title": long_cmd,
        "kind": "execute",
        "status": "pending",
        "rawInput": {"command": long_cmd, "cwd": str(tmp_path)},
    }
    short_title, kind, cmd, cwd_str, grants, compact = _extract_acp_tool_call_details(
        tool_call, tmp_path
    )
    assert cmd == long_cmd
    assert len(short_title) <= 160
    assert "command" not in (compact.get("rawInput") or {})

    req = PermissionRequest(
        tool_name=f"acp:agy:{kind}",
        kind=f"acp_{kind}",
        summary=f"[ACP:agy] {short_title}",
        details=compact,
        command=cmd,
        cwd=cwd_str,
        path_grants=grants,
    )
    # Must NOT raise ReviewPacketTooLarge
    sys_msg, user_msg = build_review_messages(
        req, {"user_message": "只读排查日志", "recent_tools": []}, short_title
    )
    assert sys_msg and long_cmd in user_msg
