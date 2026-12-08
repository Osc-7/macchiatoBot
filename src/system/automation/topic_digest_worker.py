"""Silent topic-to-main digest worker.

When a non-main chat Thread (topic window) is idle for ``topic_digest_idle_seconds``
(default 2 hours) or manually archived, extracts a concise structured conclusion card
with the lightweight small model and writes it **silently** into the Principal's unique
``is_main=True`` Thread:

1. ``store.append_inbox(main_id, "topic_digest", ..., wake=False)`` — so the very next
   turn on ``主对话`` (Feishu / CLI / Web, warm or cold) learns the conclusion with zero
   extra main-model turn and zero push buzz.
2. ``store.append_notice_event(main_id, kind="digest_card", ..., skip_if_running=True,
   touch_updated_at=False)`` — visible collapsed summary card in Web/history without
   triggering a ``ThreadConflict`` CAS collision if ``主对话`` happens to be mid-turn
   (deferred notices flush right after ``主对话``'s active turn commits).

Watermark ``meta["last_digested_seq"]`` guarantees incremental, spam-free updates if the
user later returns to continue a previously digested topic.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from agent_core.config import Config, get_config
from agent_core.memory.live_state import strip_transient_context_blocks

if TYPE_CHECKING:
    from agent_core.llm.client import LLMClient
    from agent_core.thread.store import ThreadStore

logger = logging.getLogger(__name__)

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_DIGEST_SYSTEM_PROMPT = """你是一个后台对话结论整理器。用户在一个独立「话题窗口」里完成了阶段性讨论，现在需要往用户的「主对话」静默插入一条默认折叠的简短结论卡。

规则：
1. 如果这段新增对话只是纯寒暄（如“你好”“谢谢”“好的”）、测试、或没有任何实质信息/结论/决定/产出，输出：
   `{"worth_recording": false, "summary": "", "bullets": []}`
2. 否则输出严格 JSON：
   `{"worth_recording": true, "summary": "一句核心结论（<=70字，直接说结果）", "bullets": ["要点1（<=90字）", "要点2"]}`
3. `bullets` 最多 4 条，优先保留：最终结论/决定、产出的文件路径或链接、明确待办与截止时间、重要数据/发现。
4. 不要编造未提及的内容；不要输出 JSON 以外的任何文字。
"""

_MIN_SUBSTANTIVE_CHARS = 28
_MAX_TRANSCRIPT_CHARS = 3600
_MAX_MSG_CHARS = 480
_LLM_TIMEOUT_SECONDS = 45.0


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_utc(raw: str) -> Optional[datetime]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_digest_json(raw: str) -> Optional[dict[str, Any]]:
    """Parse strict digest JSON from small-model output (tolerant of think blocks/fences)."""
    text = _THINK_RE.sub("", str(raw or "")).strip()
    if not text:
        return None
    m = _CODE_FENCE_RE.search(text)
    candidate = m.group(1).strip() if m else text
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start >= 0 and end > start:
            candidate = candidate[start : end + 1]
    try:
        parsed = json.loads(candidate)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    worth = parsed.get("worth_recording")
    if worth is False:
        return {"worth_recording": False, "summary": "", "bullets": []}
    summary = re.sub(r"\s+", " ", str(parsed.get("summary") or "")).strip()
    raw_bullets = parsed.get("bullets")
    bullets: list[str] = []
    if isinstance(raw_bullets, list):
        for item in raw_bullets:
            clean = re.sub(r"\s+", " ", str(item or "")).strip().lstrip("-•· ")
            if clean:
                bullets.append(clean[:140])
            if len(bullets) >= 4:
                break
    if not summary and bullets:
        summary = bullets[0]
    if not summary:
        return None
    if len(summary) > 120:
        summary = summary[:119].rstrip() + "…"
    return {"worth_recording": True, "summary": summary, "bullets": bullets}


def collect_unsynced_topic_dialogue(
    store: "ThreadStore",
    thread_id: str,
    *,
    after_seq: int = 0,
) -> tuple[list[tuple[str, str]], int, int, int]:
    """Collect visible user/assistant messages after ``after_seq``.

    Returns ``(pairs, max_seq, user_count, assistant_count)``.
    """
    from system.automation.thread_session import is_internal_inbox_wake_event

    events = store.events_after(thread_id, max(0, int(after_seq or 0)))
    pairs: list[tuple[str, str]] = []
    max_seq = int(after_seq or 0)
    user_count = 0
    assistant_count = 0
    for ev in events:
        if ev.seq > max_seq:
            max_seq = ev.seq
        if ev.kind in ("user_input", "user_message"):
            if is_internal_inbox_wake_event(ev):
                continue
            raw = str(
                ev.text or ev.payload.get("text") or ev.payload.get("content") or ""
            )
            cleaned = re.sub(r"\s+", " ", strip_transient_context_blocks(raw)).strip()
            if not cleaned or cleaned.startswith("/"):
                continue
            user_count += 1
            pairs.append(("user", cleaned))
        elif ev.kind == "assistant_message":
            raw = str(
                ev.text or ev.payload.get("content") or ev.payload.get("text") or ""
            )
            cleaned = re.sub(r"\s+", " ", strip_transient_context_blocks(raw)).strip()
            if not cleaned:
                continue
            assistant_count += 1
            pairs.append(("assistant", cleaned))
    return pairs, max_seq, user_count, assistant_count


def _format_transcript(pairs: list[tuple[str, str]], *, title: str, is_update: bool) -> str:
    head = (
        f"话题标题：{title}\n"
        f"类型：{'续聊增量更新（请总结本次新增轮次的进展与结论）' if is_update else '完整阶段总结'}\n"
        "对话记录：\n"
    )
    budget = _MAX_TRANSCRIPT_CHARS - len(head)
    lines: list[str] = []
    used = 0
    # Prefer the tail when a topic has many turns so conclusions stay in view.
    for role, text in reversed(pairs):
        clipped = text if len(text) <= _MAX_MSG_CHARS else text[: _MAX_MSG_CHARS - 1] + "…"
        tag = "用户" if role == "user" else "助手"
        line = f"{tag}：{clipped}"
        if used + len(line) + 1 > budget:
            if not lines:
                lines.append(line[: max(80, budget - 1)] + "…")
            break
        lines.append(line)
        used += len(line) + 1
    lines.reverse()
    return head + "\n".join(lines)


def _fallback_digest(title: str, pairs: list[tuple[str, str]]) -> dict[str, Any]:
    last_assistant = ""
    last_user = ""
    for role, text in reversed(pairs):
        if role == "assistant" and not last_assistant:
            last_assistant = text
        elif role == "user" and not last_user:
            last_user = text
        if last_assistant and last_user:
            break
    source = last_assistant or last_user or title
    first_sentence = re.split(r"[。！？\n]", source, maxsplit=1)[0].strip() or source
    if len(first_sentence) > 90:
        first_sentence = first_sentence[:89].rstrip() + "…"
    bullets: list[str] = []
    if last_user:
        u_short = last_user[:80] + ("…" if len(last_user) > 80 else "")
        bullets.append(f"最近讨论：{u_short}")
    return {
        "worth_recording": True,
        "summary": first_sentence,
        "bullets": bullets,
    }


def _render_card_text(title: str, summary: str, bullets: list[str]) -> str:
    lines = [summary.strip() or title]
    for b in bullets:
        clean = b.strip()
        if clean and clean != summary.strip():
            lines.append(f"- {clean}")
    return "\n".join(lines)


class TopicDigestWorker:
    """Debounced idle + immediate archive silent topic digest coordinator."""

    def __init__(
        self,
        *,
        config: Optional[Config] = None,
        llm_client: Optional["LLMClient"] = None,
    ) -> None:
        self._config = config
        self._injected_llm = llm_client
        self._cached_llm: Optional["LLMClient"] = None
        self._cached_provider_key: Optional[str] = None
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._debounce_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        # (owner_ref, main_thread_id) -> list of pending notice dicts awaiting idle main thread
        self._deferred_notices: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._sweeper_task: Optional[asyncio.Task[None]] = None
        self._closed = False

    def _cfg(self) -> Config:
        return self._config if self._config is not None else get_config()

    def is_enabled(self) -> bool:
        if self._closed:
            return False
        mem = getattr(self._cfg(), "memory", None)
        return bool(getattr(mem, "topic_digest_enabled", True))

    def idle_seconds(self) -> float:
        mem = getattr(self._cfg(), "memory", None)
        return max(60.0, float(getattr(mem, "topic_digest_idle_seconds", 7200.0) or 7200.0))

    def scan_interval_seconds(self) -> float:
        mem = getattr(self._cfg(), "memory", None)
        return max(
            15.0, float(getattr(mem, "topic_digest_scan_interval_seconds", 300.0) or 300.0)
        )

    def _lock_for(self, owner_ref: str, thread_id: str) -> asyncio.Lock:
        key = (owner_ref, thread_id)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _get_llm_client(self) -> Optional["LLMClient"]:
        if self._injected_llm is not None:
            return self._injected_llm
        cfg = self._cfg()
        desired = str(
            getattr(cfg.memory, "live_state_provider", "")
            or getattr(cfg.llm, "summary_model", "")
            or ""
        ).strip()
        if self._cached_llm is not None and self._cached_provider_key == desired:
            return self._cached_llm
        try:
            from agent_core.llm.client import LLMClient

            self._cached_llm = LLMClient(
                config=cfg, model_override=desired if desired else None
            )
            self._cached_provider_key = desired
            return self._cached_llm
        except Exception as exc:
            logger.warning("TopicDigestWorker: failed to init LLMClient: %s", exc)
            return None

    async def _summarize(
        self, title: str, pairs: list[tuple[str, str]], *, is_update: bool
    ) -> dict[str, Any]:
        client = self._get_llm_client()
        if client is None:
            return _fallback_digest(title, pairs)
        prompt = _format_transcript(pairs, title=title, is_update=is_update)
        try:
            resp = await asyncio.wait_for(
                client.chat_with_tools(
                    system_message=_DIGEST_SYSTEM_PROMPT,
                    messages=[{"role": "user", "content": prompt}],
                    tools=[],
                ),
                timeout=_LLM_TIMEOUT_SECONDS,
            )
            parsed = parse_digest_json(getattr(resp, "content", "") or "")
            if parsed is not None:
                return parsed
        except Exception as exc:
            logger.warning(
                "TopicDigestWorker: LLM summarize failed title=%r, using fallback: %s",
                title,
                exc,
            )
        return _fallback_digest(title, pairs)

    def flush_deferred_notices(self, store: "ThreadStore", main_thread_id: str) -> int:
        """Flush any ``digest_card`` notice events deferred while ``main_thread_id`` was mid-turn."""
        key = (store.owner_ref, main_thread_id)
        pending = self._deferred_notices.get(key)
        if not pending:
            return 0
        flushed = 0
        remaining: list[dict[str, Any]] = []
        for item in pending:
            try:
                seq = store.append_notice_event(
                    main_thread_id,
                    kind="digest_card",
                    text=item["text"],
                    payload=item["payload"],
                    channel_id=item["channel_id"],
                    dedupe_key=item["dedupe_key"],
                    touch_updated_at=False,
                    skip_if_running=True,
                )
                if seq is not None:
                    flushed += 1
                elif store.has_running_turn(main_thread_id):
                    remaining.append(item)
                # Otherwise already deduplicated; drop safely.
            except Exception as exc:
                logger.warning(
                    "TopicDigestWorker: deferred flush failed owner=%s main=%s: %s",
                    store.owner_ref,
                    main_thread_id,
                    exc,
                )
        if remaining:
            self._deferred_notices[key] = remaining
        else:
            self._deferred_notices.pop(key, None)
        return flushed

    async def digest_thread_now(
        self,
        store: "ThreadStore",
        thread_id: str,
        *,
        reason: str = "idle",
    ) -> Optional[dict[str, Any]]:
        """Extract and silently write a topic digest card into the owner's main Thread."""
        if not self.is_enabled():
            return None
        tid = str(thread_id or "").strip()
        if not tid:
            return None
        lock = self._lock_for(store.owner_ref, tid)
        async with lock:
            meta = store.get_thread(tid)
            if meta is None or meta.kind != "chat":
                return None
            tmeta = meta.meta or {}
            if bool(tmeta.get("is_main")):
                return None
            if reason == "idle" and meta.status != "open":
                return None
            if reason == "idle" and store.has_running_turn(tid):
                return None
            main = store.get_main_thread()
            if main is None or main.thread_id == tid:
                return None

            after_seq = int(tmeta.get("last_digested_seq") or 0)
            if int(meta.head_seq or 0) <= after_seq:
                return None

            pairs, max_seq, user_cnt, asst_cnt = collect_unsynced_topic_dialogue(
                store, tid, after_seq=after_seq
            )
            if max_seq <= after_seq:
                return None
            if user_cnt == 0 or asst_cnt == 0:
                if reason == "archive":
                    store.update_thread_meta(
                        tid,
                        {"last_digested_seq": max_seq, "last_digested_at": _iso_now()},
                        touch_updated_at=False,
                    )
                return None

            total_chars = sum(len(text) for _r, text in pairs)
            if user_cnt == 1 and asst_cnt == 1 and total_chars < _MIN_SUBSTANTIVE_CHARS:
                store.update_thread_meta(
                    tid,
                    {"last_digested_seq": max_seq, "last_digested_at": _iso_now()},
                    touch_updated_at=False,
                )
                return None

            title = str(meta.title or "").strip() or tid
            is_update = after_seq > 0
            result = await self._summarize(title, pairs, is_update=is_update)
            if self._closed:
                return None

            now_iso = _iso_now()
            if not result.get("worth_recording", True):
                store.update_thread_meta(
                    tid,
                    {"last_digested_seq": max_seq, "last_digested_at": now_iso},
                    touch_updated_at=False,
                )
                return None

            summary = str(result.get("summary") or "").strip()
            bullets = list(result.get("bullets") or [])
            rendered_text = _render_card_text(title, summary, bullets)
            seq_start = after_seq + 1
            dedupe_key = f"topic_digest:{tid}:{seq_start}:{max_seq}"
            digest_key = f"topic:{tid}"
            status = "archived" if reason == "archive" else ("updated" if is_update else "finished")
            card_payload: dict[str, Any] = {
                "category": "topic",
                "title": title,
                "summary": summary,
                "bullets": bullets,
                "status": status,
                "reason": reason,
                "source_thread_id": tid,
                "digest_key": digest_key,
                "seq_range": [seq_start, max_seq],
                "text": rendered_text,
            }

            # 1. Silent inbox entry (never wakes main model or buzzes Feishu)
            inbox_id = store.append_inbox(
                main.thread_id,
                "topic_digest",
                card_payload,
                wake=False,
                dedupe_key=dedupe_key,
            )
            # 2. Visible collapsed notice card (deferred if main is mid-turn to avoid CAS conflict)
            notice_seq = store.append_notice_event(
                main.thread_id,
                kind="digest_card",
                text=rendered_text,
                payload=card_payload,
                channel_id="topic_digest",
                dedupe_key=dedupe_key,
                touch_updated_at=False,
                skip_if_running=True,
            )
            deferred = False
            if notice_seq is None and store.has_running_turn(main.thread_id):
                dkey = (store.owner_ref, main.thread_id)
                bucket = self._deferred_notices.setdefault(dkey, [])
                if not any(item.get("dedupe_key") == dedupe_key for item in bucket):
                    bucket.append(
                        {
                            "text": rendered_text,
                            "payload": card_payload,
                            "channel_id": "topic_digest",
                            "dedupe_key": dedupe_key,
                        }
                    )
                deferred = True

            store.update_thread_meta(
                tid,
                {
                    "last_digested_seq": max_seq,
                    "last_digested_at": now_iso,
                    "last_digest_reason": reason,
                },
                touch_updated_at=False,
            )
            logger.info(
                "TopicDigestWorker: digested owner=%s topic=%s -> main=%s reason=%s seq=%d..%d inbox=%s notice=%s deferred=%s",
                store.owner_ref,
                tid,
                main.thread_id,
                reason,
                seq_start,
                max_seq,
                inbox_id,
                notice_seq,
                deferred,
            )
            return {
                "main_thread_id": main.thread_id,
                "source_thread_id": tid,
                "title": title,
                "summary": summary,
                "bullets": bullets,
                "inbox_id": inbox_id,
                "notice_seq": notice_seq,
                "deferred": deferred,
                "seq_range": [seq_start, max_seq],
            }

    def _spawn(self, coro: Any) -> Optional[asyncio.Task[Any]]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _cancel_debounce(self, owner_ref: str, thread_id: str) -> None:
        prev = self._debounce_tasks.pop((owner_ref, thread_id), None)
        if prev is not None and not prev.done():
            prev.cancel()

    def notify_turn_committed(self, store: "ThreadStore", thread_id: str) -> None:
        """Called right after a Thread turn commits."""
        if self._closed:
            return
        try:
            meta = store.get_thread(thread_id)
        except Exception:
            return
        if meta is None or meta.kind != "chat":
            return
        if bool((meta.meta or {}).get("is_main")):
            self.flush_deferred_notices(store, thread_id)
            return
        if not self.is_enabled() or meta.status != "open":
            return
        db_path = str(getattr(store, "db_path", "") or "")
        owner_ref = store.owner_ref
        if not db_path:
            return
        delay = self.idle_seconds()
        self._cancel_debounce(owner_ref, thread_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _debounced() -> None:
            try:
                await asyncio.sleep(delay)
                if self._closed:
                    return
                from agent_core.thread.store import ThreadStore as _TS

                local_store = _TS(db_path, owner_ref)
                try:
                    await self.digest_thread_now(local_store, thread_id, reason="idle")
                finally:
                    local_store.close()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(
                    "TopicDigestWorker: idle digest failed owner=%s thread=%s: %s",
                    owner_ref,
                    thread_id,
                    exc,
                )
            finally:
                self._debounce_tasks.pop((owner_ref, thread_id), None)

        self._debounce_tasks[(owner_ref, thread_id)] = loop.create_task(_debounced())

    def notify_thread_archived(
        self, store: "ThreadStore", thread_id: str
    ) -> Optional[asyncio.Task[Any]]:
        """Trigger immediate silent digest writeback when a non-main topic is archived."""
        if not self.is_enabled():
            return None
        db_path = str(getattr(store, "db_path", "") or "")
        owner_ref = store.owner_ref
        if not db_path:
            return None
        self._cancel_debounce(owner_ref, thread_id)

        async def _run() -> None:
            from agent_core.thread.store import ThreadStore as _TS

            local_store = _TS(db_path, owner_ref)
            try:
                await self.digest_thread_now(local_store, thread_id, reason="archive")
            except Exception as exc:
                logger.warning(
                    "TopicDigestWorker: archive digest failed owner=%s thread=%s: %s",
                    owner_ref,
                    thread_id,
                    exc,
                )
            finally:
                local_store.close()

        return self._spawn(_run())

    async def sweep_idle_once(
        self,
        auth_db_path: str,
        *,
        now_utc: Optional[datetime] = None,
        max_per_sweep: int = 3,
    ) -> int:
        """Scan active Principals for idle un-digested topics (survives daemon restarts).

        Topics whose ``last_digested_seq`` was never set and whose ``updated_at`` is older
        than ``max(idle_seconds * 4, 86400)`` are skipped so pre-feature legacy topics do
        not flood ``主对话`` retroactively.
        """
        if not self.is_enabled():
            return 0
        from agent_core.thread.store import ThreadStore as _TS
        from system.automation.auth.store import AuthStore

        now = now_utc or datetime.now(timezone.utc)
        idle_s = self.idle_seconds()
        max_unseeded_age_s = max(idle_s * 4.0, 86_400.0)
        done = 0
        auth = AuthStore(auth_db_path)
        try:
            principals = auth.list_principals(status="active")
        except Exception:
            return 0
        finally:
            auth.close()

        for p in principals:
            if self._closed or done >= max_per_sweep:
                break
            db_path = Path(p.memory_dir) / "threads.db"
            if not db_path.exists():
                continue
            store = _TS(str(db_path), p.principal_id)
            try:
                main = store.get_main_thread()
                if main is None:
                    continue
                if (p.principal_id, main.thread_id) in self._deferred_notices:
                    self.flush_deferred_notices(store, main.thread_id)
                for item in store.list_threads(limit=40, kinds=["chat"]):
                    if self._closed or done >= max_per_sweep:
                        break
                    tmeta = item.meta or {}
                    if bool(tmeta.get("is_main")) or item.thread_id == main.thread_id:
                        continue
                    has_watermark = "last_digested_seq" in tmeta
                    after_seq = int(tmeta.get("last_digested_seq") or 0)
                    if int(item.head_seq or 0) <= after_seq:
                        continue
                    updated = _parse_iso_utc(item.updated_at)
                    if updated is None:
                        continue
                    age_s = (now - updated).total_seconds()
                    if age_s < idle_s:
                        continue
                    if not has_watermark and age_s > max_unseeded_age_s:
                        continue
                    out = await self.digest_thread_now(store, item.thread_id, reason="idle")
                    if out is not None:
                        done += 1
            finally:
                store.close()
        return done

    def start_sweeper(self, auth_db_path: str) -> None:
        if self._closed or self._sweeper_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _loop() -> None:
            while not self._closed:
                try:
                    await asyncio.sleep(self.scan_interval_seconds())
                    if self._closed:
                        break
                    await self.sweep_idle_once(auth_db_path)
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    logger.warning("TopicDigestWorker: sweep failed: %s", exc)

        self._sweeper_task = loop.create_task(_loop())

    async def close(self) -> None:
        self._closed = True
        if self._sweeper_task is not None and not self._sweeper_task.done():
            self._sweeper_task.cancel()
        tasks: list[asyncio.Task[Any]] = []
        if self._sweeper_task is not None:
            tasks.append(self._sweeper_task)
            self._sweeper_task = None
        for task in list(self._debounce_tasks.values()):
            if not task.done():
                task.cancel()
            tasks.append(task)
        self._debounce_tasks.clear()
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
            tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


_global_topic_digest_worker: Optional[TopicDigestWorker] = None


def get_topic_digest_worker() -> Optional[TopicDigestWorker]:
    return _global_topic_digest_worker


def set_topic_digest_worker(worker: Optional[TopicDigestWorker]) -> None:
    global _global_topic_digest_worker
    _global_topic_digest_worker = worker
