"""Outbound Linux Foundation A2A (Agent2Agent) HTTP JSON-RPC + SSE runner.

Supports real-world A2A v0.3 / v1.0 remote agents:
- Discovery: ``GET /.well-known/agent-card.json`` (fallback ``/.well-known/agent.json``) with TTL cache
- Execution: ``message/stream`` (SSE) with automatic fallback to ``message/send`` + ``tasks/get`` polling
- Interactive multi-turn: maps remote ``input-required`` to ``waiting_input`` and reuses ``contextId``/``taskId``
- Deliverables: extracts text, JSON data, and file URI parts into ``SubagentArtifact`` & child Thread events
- Cancellation: ``tasks/cancel`` JSON-RPC call
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from agent_core.config import A2AAgentConfig, Config, get_config
from agent_core.thread.models import NewEvent, ThreadCheckpoint
from system.multi_agent.models import (
    ExternalAgentInfo,
    RunnerKind,
    RunStatus,
    SubagentArtifact,
    SubagentOutcome,
)
from system.multi_agent.runners.base import RunnerContext

logger = logging.getLogger(__name__)

_ENV_VAR_RE = re.compile(r"\$\{([^}]+)\}")

_TERMINAL_A2A_STATES = frozenset({"completed", "failed", "canceled", "cancelled", "rejected"})
_WAITING_A2A_STATES = frozenset({"input-required", "auth-required"})


def _expand_env(raw: Optional[str]) -> str:
    if not raw:
        return ""
    return _ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), ""), str(raw))


def _auth_headers(agent_cfg: A2AAgentConfig) -> dict[str, str]:
    headers: dict[str, str] = {}
    token = _expand_env(agent_cfg.auth_token).strip()
    if not token or agent_cfg.auth_type == "none":
        return headers
    if agent_cfg.auth_type == "bearer":
        headers["Authorization"] = f"Bearer {token}"
    elif agent_cfg.auth_type == "header":
        header_name = (agent_cfg.auth_header or "Authorization").strip() or "Authorization"
        headers[header_name] = token
    return headers


def _extract_parts_text_and_artifacts(
    parts: Any, *, default_name: str = ""
) -> tuple[list[str], list[SubagentArtifact]]:
    texts: list[str] = []
    artifacts: list[SubagentArtifact] = []
    if not isinstance(parts, list):
        return texts, artifacts
    for part in parts:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("kind") or part.get("type") or "").strip().lower()
        if kind == "text" or ("text" in part and not kind):
            t = str(part.get("text") or "")
            if t:
                texts.append(t)
        elif kind == "data" or ("data" in part and not kind):
            artifacts.append(
                SubagentArtifact(
                    name=default_name or "data.json",
                    mime_type="application/json",
                    data=part.get("data"),
                )
            )
        elif kind == "file" or "file" in part:
            fobj = part.get("file") if isinstance(part.get("file"), dict) else part
            artifacts.append(
                SubagentArtifact(
                    name=str(fobj.get("name") or default_name or "file"),
                    mime_type=str(
                        fobj.get("mimeType")
                        or fobj.get("mime_type")
                        or "application/octet-stream"
                    ),
                    uri=str(fobj.get("uri") or "") or None,
                    text=str(fobj.get("bytes") or "") or None,
                )
            )
    return texts, artifacts


def _extract_artifacts_list(raw_artifacts: Any) -> tuple[list[str], list[SubagentArtifact]]:
    texts: list[str] = []
    out: list[SubagentArtifact] = []
    if not isinstance(raw_artifacts, list):
        return texts, out
    for art in raw_artifacts:
        if not isinstance(art, dict):
            continue
        name = str(art.get("name") or art.get("artifactId") or "artifact")
        part_texts, part_arts = _extract_parts_text_and_artifacts(
            art.get("parts"), default_name=name
        )
        if part_texts:
            joined = "\n".join(part_texts)
            texts.append(joined)
            out.append(
                SubagentArtifact(
                    name=name,
                    mime_type="text/plain",
                    text=joined,
                )
            )
        out.extend(part_arts)
    return texts, out


def _map_a2a_state(state: str) -> RunStatus:
    s = (state or "").strip().lower()
    if s == "completed":
        return "completed"
    if s in _WAITING_A2A_STATES:
        return "waiting_input"
    if s in ("canceled", "cancelled"):
        return "cancelled"
    if s in ("failed", "rejected"):
        return "failed"
    return "running"


@dataclass
class _CachedCard:
    card: dict[str, Any]
    fetched_at: float


@dataclass
class _ActiveTaskRef:
    rpc_url: str
    task_id: str
    agent_cfg: A2AAgentConfig


class A2ARunner:
    """SubagentRunner backend delegating child Threads to remote A2A agents."""

    kind: RunnerKind = "a2a"

    def __init__(
        self,
        *,
        config: Optional[Config] = None,
        client_factory: Optional[Callable[[], httpx.AsyncClient]] = None,
    ) -> None:
        self._config = config
        self._client_factory = client_factory
        self._client: Optional[httpx.AsyncClient] = None
        self._card_cache: dict[str, _CachedCard] = {}
        self._active_tasks: dict[str, _ActiveTaskRef] = {}

    def _cfg(self, ctx: Optional[RunnerContext] = None) -> Config:
        if ctx is not None and ctx.config is not None:
            return ctx.config
        if self._config is not None:
            return self._config
        return get_config()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            if self._client_factory is not None:
                self._client = self._client_factory()
            else:
                self._client = httpx.AsyncClient(follow_redirects=True, timeout=60.0)
        return self._client

    async def fetch_agent_card(
        self, agent_name: str, agent_cfg: A2AAgentConfig, *, force: bool = False
    ) -> dict[str, Any]:
        ttl = max(0, int(agent_cfg.card_cache_seconds or 0))
        cached = self._card_cache.get(agent_name)
        if not force and cached is not None and (time.monotonic() - cached.fetched_at) < ttl:
            return cached.card

        base = agent_cfg.url.rstrip("/")
        headers = _auth_headers(agent_cfg)
        client = self._http()
        last_err: Optional[Exception] = None
        for suffix in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
            try:
                resp = await client.get(
                    f"{base}{suffix}", headers=headers, timeout=15.0
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        self._card_cache[agent_name] = _CachedCard(
                            card=data, fetched_at=time.monotonic()
                        )
                        return data
            except Exception as exc:
                last_err = exc
        if last_err is not None:
            logger.debug(
                "A2ARunner[%s] agent-card discovery skipped (%s); falling back to configured url",
                agent_name,
                last_err,
            )
        return {"name": agent_name, "url": base, "capabilities": {}}

    async def _rpc_call(
        self,
        rpc_url: str,
        method: str,
        params: dict[str, Any],
        *,
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        body = {
            "jsonrpc": "2.0",
            "id": uuid.uuid4().hex,
            "method": method,
            "params": params,
        }
        resp = await self._http().post(
            rpc_url,
            json=body,
            headers={**headers, "Content-Type": "application/json"},
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            raise RuntimeError(f"A2A 返回非 JSON 对象: {payload!r}")
        if payload.get("error") is not None:
            err = payload["error"]
            code = err.get("code") if isinstance(err, dict) else None
            msg = err.get("message") if isinstance(err, dict) else str(err)
            exc = RuntimeError(f"A2A JSON-RPC error ({code}): {msg}")
            setattr(exc, "rpc_code", code)
            raise exc
        result = payload.get("result")
        return result if isinstance(result, dict) else {"value": result}

    def _parse_task_or_message(
        self,
        obj: dict[str, Any],
        *,
        fallback_context_id: Optional[str] = None,
        fallback_task_id: Optional[str] = None,
    ) -> tuple[RunStatus, str, list[SubagentArtifact], Optional[str], Optional[str], Optional[str]]:
        kind = str(obj.get("kind") or "").strip().lower()
        # Direct Message reply (no persistent Task)
        if kind == "message" or ("parts" in obj and "status" not in obj):
            texts, arts = _extract_parts_text_and_artifacts(obj.get("parts"))
            return (
                "completed",
                "\n".join(texts).strip(),
                arts,
                str(obj.get("contextId") or fallback_context_id or "") or None,
                str(obj.get("taskId") or fallback_task_id or "") or None,
                None,
            )

        task_id = str(obj.get("id") or obj.get("taskId") or fallback_task_id or "") or None
        context_id = str(obj.get("contextId") or fallback_context_id or "") or None
        status_obj = obj.get("status") if isinstance(obj.get("status"), dict) else {}
        raw_state = str(status_obj.get("state") or "completed").strip().lower()
        run_status = _map_a2a_state(raw_state)

        status_msg = (
            status_obj.get("message")
            if isinstance(status_obj.get("message"), dict)
            else None
        )
        msg_texts, msg_arts = (
            _extract_parts_text_and_artifacts(status_msg.get("parts"))
            if status_msg
            else ([], [])
        )
        art_texts, art_objs = _extract_artifacts_list(obj.get("artifacts"))

        # Prefer status message text; append artifact texts if status message empty
        combined_text = "\n".join(msg_texts).strip()
        if not combined_text and art_texts:
            combined_text = "\n\n".join(art_texts).strip()
        all_artifacts = [*msg_arts, *art_objs]
        error_text: Optional[str] = None
        if run_status == "failed":
            error_text = combined_text or f"A2A remote task ended with state={raw_state}"
        return run_status, combined_text, all_artifacts, context_id, task_id, error_text

    async def _run_streaming(
        self,
        rpc_url: str,
        params: dict[str, Any],
        *,
        headers: dict[str, str],
        timeout: float,
        child_thread_id: str,
        agent_cfg: A2AAgentConfig,
    ) -> tuple[RunStatus, str, list[SubagentArtifact], Optional[str], Optional[str], Optional[str]]:
        body = {
            "jsonrpc": "2.0",
            "id": uuid.uuid4().hex,
            "method": "message/stream",
            "params": params,
        }
        stream_headers = {
            **headers,
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
        }
        accumulated_texts: list[str] = []
        accumulated_artifacts: list[SubagentArtifact] = []
        last_status: RunStatus = "running"
        last_error: Optional[str] = None
        context_id: Optional[str] = params.get("message", {}).get("contextId")
        task_id: Optional[str] = params.get("message", {}).get("taskId")

        async with self._http().stream(
            "POST", rpc_url, json=body, headers=stream_headers, timeout=timeout
        ) as resp:
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                raw_bytes = await resp.aread()
                payload = json.loads(raw_bytes.decode("utf-8"))
                if isinstance(payload, dict) and payload.get("error") is not None:
                    err = payload["error"]
                    code = err.get("code") if isinstance(err, dict) else None
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    exc = RuntimeError(f"A2A JSON-RPC error ({code}): {msg}")
                    setattr(exc, "rpc_code", code)
                    raise exc
                result = payload.get("result") if isinstance(payload, dict) else {}
                return self._parse_task_or_message(
                    result if isinstance(result, dict) else {},
                    fallback_context_id=context_id,
                    fallback_task_id=task_id,
                )

            data_lines: list[str] = []
            async for raw_line in resp.aiter_lines():
                line = raw_line.rstrip("\r")
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                    continue
                if line != "":
                    continue
                if not data_lines:
                    continue
                blob = "\n".join(data_lines).strip()
                data_lines.clear()
                if not blob or blob == "[DONE]":
                    continue
                try:
                    frame = json.loads(blob)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get("error") is not None:
                    err = frame["error"]
                    code = err.get("code") if isinstance(err, dict) else None
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    exc = RuntimeError(f"A2A stream error ({code}): {msg}")
                    setattr(exc, "rpc_code", code)
                    raise exc
                ev = frame.get("result") if "result" in frame else frame
                if not isinstance(ev, dict):
                    continue
                ev_kind = str(ev.get("kind") or "").strip().lower()
                if ev.get("contextId"):
                    context_id = str(ev["contextId"])
                if ev.get("taskId") or (ev_kind == "task" and ev.get("id")):
                    task_id = str(ev.get("taskId") or ev.get("id"))
                    self._active_tasks[child_thread_id] = _ActiveTaskRef(
                        rpc_url=rpc_url, task_id=task_id, agent_cfg=agent_cfg
                    )

                if ev_kind == "status-update":
                    st = ev.get("status") if isinstance(ev.get("status"), dict) else {}
                    last_status = _map_a2a_state(str(st.get("state") or ""))
                    msg_obj = st.get("message") if isinstance(st.get("message"), dict) else None
                    if msg_obj:
                        ts, arts = _extract_parts_text_and_artifacts(msg_obj.get("parts"))
                        accumulated_texts.extend(ts)
                        accumulated_artifacts.extend(arts)
                    if last_status == "failed" and not last_error:
                        last_error = "\n".join(accumulated_texts).strip() or "A2A task failed"
                elif ev_kind == "artifact-update":
                    art_obj = ev.get("artifact")
                    if isinstance(art_obj, dict):
                        ts, arts = _extract_artifacts_list([art_obj])
                        accumulated_texts.extend(ts)
                        accumulated_artifacts.extend(arts)
                else:
                    st, txt, arts, cid, tid, err_s = self._parse_task_or_message(
                        ev, fallback_context_id=context_id, fallback_task_id=task_id
                    )
                    last_status = st
                    if txt:
                        accumulated_texts.append(txt)
                    accumulated_artifacts.extend(arts)
                    context_id = cid or context_id
                    task_id = tid or task_id
                    if err_s:
                        last_error = err_s

        if last_status == "running":
            last_status = "completed"
        return (
            last_status,
            "\n".join(t for t in accumulated_texts if t).strip(),
            accumulated_artifacts,
            context_id,
            task_id,
            last_error,
        )

    async def _poll_until_settled(
        self,
        rpc_url: str,
        task_id: str,
        *,
        context_id: Optional[str],
        headers: dict[str, str],
        deadline: float,
    ) -> tuple[RunStatus, str, list[SubagentArtifact], Optional[str], Optional[str], Optional[str]]:
        delay = 0.5
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"A2A task {task_id} polling timed out")
            await asyncio.sleep(min(delay, remaining))
            delay = min(3.0, delay * 1.5)
            result = await self._rpc_call(
                rpc_url,
                "tasks/get",
                {"id": task_id},
                headers=headers,
                timeout=min(30.0, max(5.0, deadline - time.monotonic())),
            )
            st, txt, arts, cid, tid, err_s = self._parse_task_or_message(
                result, fallback_context_id=context_id, fallback_task_id=task_id
            )
            if st != "running":
                return st, txt, arts, cid, tid, err_s

    async def _send_message(
        self,
        ctx: RunnerContext,
        text: str,
        *,
        existing_context_id: Optional[str] = None,
        existing_task_id: Optional[str] = None,
    ) -> SubagentOutcome:
        agent_name = (ctx.spec.agent_name or "").strip()
        cfg = self._cfg(ctx)
        agent_cfg = cfg.multi_agent.a2a_agents.get(agent_name)
        if agent_cfg is None or not agent_cfg.enabled:
            return SubagentOutcome(
                status="failed",
                error=f"A2A Agent {agent_name!r} 未配置或未启用",
            )

        timeout_s = float(
            ctx.spec.timeout_seconds
            if ctx.spec.timeout_seconds is not None and ctx.spec.timeout_seconds > 0
            else agent_cfg.timeout_seconds
        )
        deadline = time.monotonic() + timeout_s
        headers = _auth_headers(agent_cfg)
        card = await self.fetch_agent_card(agent_name, agent_cfg)
        rpc_url = str(card.get("url") or agent_cfg.url).strip()
        caps = card.get("capabilities") if isinstance(card.get("capabilities"), dict) else {}
        supports_stream = bool(agent_cfg.streaming) and (caps.get("streaming") is not False)

        context_id = existing_context_id or f"ctx_{ctx.child_thread_id}"
        msg_obj: dict[str, Any] = {
            "kind": "message",
            "messageId": uuid.uuid4().hex,
            "role": "user",
            "contextId": context_id,
            "parts": [{"kind": "text", "text": text}],
        }
        if existing_task_id:
            msg_obj["taskId"] = existing_task_id
        params = {"message": msg_obj}
        endpoint_label = f"a2a:{agent_name}"

        try:
            if supports_stream:
                try:
                    run_status, output_text, artifacts, context_id, task_id, err_s = (
                        await self._run_streaming(
                            rpc_url,
                            params,
                            headers=headers,
                            timeout=timeout_s,
                            child_thread_id=ctx.child_thread_id,
                            agent_cfg=agent_cfg,
                        )
                    )
                except RuntimeError as exc:
                    if getattr(exc, "rpc_code", None) == -32601:
                        # Server doesn't implement message/stream -> fall back to message/send
                        supports_stream = False
                    else:
                        raise

            if not supports_stream:
                result = await self._rpc_call(
                    rpc_url,
                    "message/send",
                    params,
                    headers=headers,
                    timeout=min(timeout_s, 120.0),
                )
                run_status, output_text, artifacts, context_id, task_id, err_s = (
                    self._parse_task_or_message(
                        result,
                        fallback_context_id=context_id,
                        fallback_task_id=existing_task_id,
                    )
                )

            if task_id:
                self._active_tasks[ctx.child_thread_id] = _ActiveTaskRef(
                    rpc_url=rpc_url, task_id=task_id, agent_cfg=agent_cfg
                )

            if run_status == "running" and task_id:
                run_status, output_text, artifacts, context_id, task_id, err_s = (
                    await self._poll_until_settled(
                        rpc_url,
                        task_id,
                        context_id=context_id,
                        headers=headers,
                        deadline=deadline,
                    )
                )

            # Persist events + artifacts into child Thread
            events: list[NewEvent] = [
                NewEvent(
                    kind="user_message",
                    role="user",
                    text=text,
                    payload={"content": text, "runner": "a2a", "agent": agent_name},
                    author_ref=ctx.owner_ref,
                )
            ]
            if output_text or err_s:
                events.append(
                    NewEvent(
                        kind="assistant_message",
                        role="assistant",
                        text=output_text or err_s or "",
                        payload={
                            "content": output_text or err_s or "",
                            "runner": "a2a",
                            "agent": agent_name,
                            "status": run_status,
                            "context_id": context_id,
                            "task_id": task_id,
                        },
                        author_ref=endpoint_label,
                    )
                )
            for art in artifacts:
                events.append(
                    NewEvent(
                        kind="artifact",
                        role="assistant",
                        text=f"[artifact:{art.name}] {(art.text or art.uri or '')[:300]}",
                        payload=art.to_dict(),
                        author_ref=endpoint_label,
                    )
                )

            ctx.thread_store.append_external_turn(
                ctx.child_thread_id,
                input_text=text,
                events=events,
                checkpoint=ThreadCheckpoint(
                    thread_id=ctx.child_thread_id,
                    recent_messages=[
                        {"role": "user", "content": text},
                        {"role": "assistant", "content": output_text or err_s or ""},
                    ],
                ),
                kind="subagent",
                channel_id="a2a",
                endpoint_id=agent_name,
                author_ref=ctx.owner_ref,
            )

            return SubagentOutcome(
                status=run_status,
                output_text=output_text,
                error=err_s,
                artifacts=artifacts,
                external_session_id=context_id,
                external_task_id=task_id,
                external_endpoint=rpc_url,
            )
        except (TimeoutError, asyncio.TimeoutError):
            await self.cancel(ctx.child_thread_id)
            return SubagentOutcome(
                status="failed",
                error=f"A2A Agent {agent_name!r} 执行超时 ({int(timeout_s)}s)",
                external_session_id=context_id,
                external_endpoint=rpc_url,
            )
        except asyncio.CancelledError:
            await self.cancel(ctx.child_thread_id)
            raise
        except Exception as exc:
            logger.warning(
                "A2ARunner[%s] child=%s failed: %s",
                agent_name,
                ctx.child_thread_id,
                exc,
                exc_info=True,
            )
            return SubagentOutcome(
                status="failed",
                error=str(exc),
                external_session_id=context_id,
                external_endpoint=rpc_url,
            )
        finally:
            if not (ctx.extra.get("keep_active")):
                # Keep _active_tasks only while in-flight; cleared on settle/error
                self._active_tasks.pop(ctx.child_thread_id, None)

    async def run(self, ctx: RunnerContext) -> SubagentOutcome:
        parts = []
        if ctx.spec.context and ctx.spec.context.strip():
            parts.append(f"Context:\n{ctx.spec.context.strip()}\n")
        parts.append(ctx.spec.task.strip())
        return await self._send_message(ctx, "\n".join(parts))

    async def send_followup(
        self, ctx: RunnerContext, message: str
    ) -> SubagentOutcome:
        return await self._send_message(
            ctx,
            message.strip(),
            existing_context_id=ctx.extra.get("external_session_id"),
            existing_task_id=ctx.extra.get("external_task_id"),
        )

    async def cancel(self, child_thread_id: str) -> bool:
        ref = self._active_tasks.pop(child_thread_id, None)
        if ref is None or not ref.task_id:
            return False
        try:
            await self._rpc_call(
                ref.rpc_url,
                "tasks/cancel",
                {"id": ref.task_id},
                headers=_auth_headers(ref.agent_cfg),
                timeout=10.0,
            )
            return True
        except Exception as exc:
            logger.debug(
                "A2ARunner: tasks/cancel failed for task=%s: %s", ref.task_id, exc
            )
            return False

    async def describe_agents(
        self, *, caller_role: str = "admin"
    ) -> list[ExternalAgentInfo]:
        role = (caller_role or "user").strip().lower()
        cfg = self._cfg()
        out: list[ExternalAgentInfo] = []
        for name, a2a_cfg in sorted(cfg.multi_agent.a2a_agents.items()):
            if not a2a_cfg.enabled:
                continue
            allowed = [str(r).strip().lower() for r in (a2a_cfg.allowed_roles or [])]
            if "*" not in allowed and role not in allowed:
                continue
            card = await self.fetch_agent_card(name, a2a_cfg)
            skills_raw = card.get("skills") if isinstance(card.get("skills"), list) else []
            skills = [
                {
                    "id": str(s.get("id") or ""),
                    "name": str(s.get("name") or ""),
                    "description": str(s.get("description") or ""),
                }
                for s in skills_raw
                if isinstance(s, dict)
            ]
            desc = (
                a2a_cfg.description
                or str(card.get("description") or "")
                or f"A2A remote agent ({a2a_cfg.url})"
            )
            caps = dict(card.get("capabilities") or {}) if isinstance(card.get("capabilities"), dict) else {}
            caps.setdefault("protocol", "a2a")
            if card.get("protocolVersion"):
                caps["protocolVersion"] = card["protocolVersion"]
            out.append(
                ExternalAgentInfo(
                    name=name,
                    runner="a2a",
                    description=desc,
                    enabled=a2a_cfg.enabled,
                    allowed_roles=list(a2a_cfg.allowed_roles),
                    endpoint=str(card.get("url") or a2a_cfg.url),
                    skills=skills,
                    capabilities=caps,
                )
            )
        return out

    async def close(self) -> None:
        self._active_tasks.clear()
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
