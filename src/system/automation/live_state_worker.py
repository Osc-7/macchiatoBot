"""Background debounce & on-demand flush worker for Principal LIVE_STATE."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from zoneinfo import ZoneInfo

from agent_core.config import Config, get_config
from agent_core.memory.live_state import (
    LIVE_STATE_SYSTEM_PROMPT,
    build_live_state_extraction_prompt,
    export_live_state_markdown,
    extract_unsynced_dialogue_batches,
    parse_live_state_ops_json,
)

if TYPE_CHECKING:
    from agent_core.llm.client import LLMClient
    from agent_core.thread.store import ThreadStore

logger = logging.getLogger(__name__)


class LiveStateWorker:
    """Per-owner serialized Sleep-time updater and pre-turn flush coordinator."""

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
        self._owner_locks: dict[str, asyncio.Lock] = {}
        self._debounce_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._unsynced_turns: dict[tuple[str, str], int] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    def _cfg(self) -> Config:
        return self._config or get_config()

    @staticmethod
    def _resolve_memory_dir(
        store: "ThreadStore", memory_dir: Optional[str | Path]
    ) -> Path:
        if memory_dir is not None:
            return Path(memory_dir)
        p = getattr(store, "db_path", None) or getattr(store, "_path", None)
        if p is not None:
            return Path(p).parent
        return Path(".")

    def _lock_for(self, owner_ref: str) -> asyncio.Lock:
        lock = self._owner_locks.get(owner_ref)
        if lock is None:
            lock = asyncio.Lock()
            self._owner_locks[owner_ref] = lock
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
            logger.warning("LiveStateWorker: failed to init LLMClient: %s", exc)
            return None

    def is_enabled_for(self, *, channel_id: str = "") -> bool:
        if self._closed:
            return False
        cfg = self._cfg()
        mem_cfg = getattr(cfg, "memory", None)
        if mem_cfg is None or not getattr(mem_cfg, "enabled", True):
            return False
        if not getattr(mem_cfg, "live_state_enabled", True):
            return False
        ch = str(channel_id or "").strip().lower()
        skip = {
            str(x).strip().lower()
            for x in (getattr(mem_cfg, "live_state_skip_channels", None) or [])
            if str(x).strip()
        }
        if ch and ch in skip:
            return False
        return True

    def notify_turn_committed(
        self,
        store: "ThreadStore",
        thread_id: str,
        *,
        channel_id: str = "",
        memory_dir: Optional[str | Path] = None,
    ) -> None:
        """Schedule debounced Sleep-time extraction (or immediate threshold sync) after a commit."""
        if not self.is_enabled_for(channel_id=channel_id):
            return
        meta = store.get_thread(thread_id)
        if meta is None or meta.kind not in ("chat", "cron"):
            return

        key = (store.owner_ref, thread_id)
        count = self._unsynced_turns.get(key, 0) + 1
        self._unsynced_turns[key] = count

        old_timer = self._debounce_tasks.pop(key, None)
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()

        cfg = self._cfg()
        threshold = int(getattr(cfg.memory, "live_state_turn_threshold", 12) or 0)
        debounce_s = float(
            getattr(cfg.memory, "live_state_debounce_seconds", 900.0) or 900.0
        )
        resolved_mem_dir = self._resolve_memory_dir(store, memory_dir)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        if threshold > 0 and count >= threshold:
            task = loop.create_task(
                self.sync_thread(store, thread_id, memory_dir=resolved_mem_dir)
            )
            self._track_bg(task)
            return

        async def _debounced() -> None:
            try:
                await asyncio.sleep(max(0.05, debounce_s))
                await self.sync_thread(store, thread_id, memory_dir=resolved_mem_dir)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(
                    "LiveStateWorker: debounced sync failed owner=%s thread=%s: %s",
                    store.owner_ref,
                    thread_id,
                    exc,
                )

        t = loop.create_task(_debounced())
        self._debounce_tasks[key] = t

    def _track_bg(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def flush_owner_before_turn(
        self,
        store: "ThreadStore",
        *,
        current_thread_id: Optional[str] = None,
        is_cron: bool = False,
        channel_id: str = "",
        memory_dir: Optional[str | Path] = None,
    ) -> int:
        """Flush unsynced sibling Threads into LIVE_STATE before starting a cron or cross-Thread turn.

        Fast path: if no other ``chat``/``cron`` Thread has ``head_seq > state_synced_seq``,
        returns ``0`` immediately with zero LLM calls and zero latency.
        """
        if not self.is_enabled_for(channel_id=channel_id):
            return 0
        cfg = self._cfg()
        timeout_s = float(
            getattr(cfg.memory, "live_state_cron_flush_timeout_seconds", 15.0)
            if is_cron
            else getattr(cfg.memory, "live_state_chat_flush_timeout_seconds", 6.0)
        )
        if timeout_s <= 0:
            return 0

        unsynced = store.list_unsynced_threads(
            kinds=("chat", "cron"),
            exclude_thread_id=None if is_cron else current_thread_id,
            limit=6,
        )
        if not unsynced:
            return 0

        resolved_mem_dir = self._resolve_memory_dir(store, memory_dir)
        for tmeta in unsynced:
            tkey = (store.owner_ref, tmeta.thread_id)
            timer = self._debounce_tasks.pop(tkey, None)
            if timer is not None and not timer.done():
                timer.cancel()

        async def _flush_all() -> int:
            total_applied = 0
            # Sync oldest-updated first so newer Threads naturally win conflicts
            for tmeta in reversed(unsynced):
                total_applied += await self.sync_thread(
                    store, tmeta.thread_id, memory_dir=resolved_mem_dir
                )
            return total_applied

        task = asyncio.create_task(_flush_all())
        self._track_bg(task)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        except asyncio.TimeoutError:
            logger.info(
                "LiveStateWorker: pre-turn flush timed out after %.1fs (continuing in background) owner=%s",
                timeout_s,
                store.owner_ref,
            )
            return 0
        except Exception as exc:
            logger.warning(
                "LiveStateWorker: pre-turn flush error owner=%s: %s",
                store.owner_ref,
                exc,
            )
            return 0

    async def sync_thread(
        self,
        store: "ThreadStore",
        thread_id: str,
        *,
        memory_dir: Optional[str | Path] = None,
    ) -> int:
        """Extract unsynced turns of ``thread_id`` into ``store`` LIVE_STATE under owner lock."""
        cfg = self._cfg()
        tz_name = (
            getattr(getattr(cfg, "time", None), "timezone", None) or "Asia/Shanghai"
        )
        max_items = int(getattr(cfg.memory, "live_state_max_items", 25) or 25)
        export_md = bool(getattr(cfg.memory, "live_state_export_md", True))
        resolved_mem_dir = self._resolve_memory_dir(store, memory_dir)

        async with self._lock_for(store.owner_ref):
            meta = store.get_thread(thread_id)
            if meta is None:
                return 0
            batches = extract_unsynced_dialogue_batches(
                store, thread_id, tz_name=tz_name
            )
            if not batches:
                self._unsynced_turns.pop((store.owner_ref, thread_id), None)
                return 0

            total_applied = 0
            for end_seq, transcript in batches:
                if not transcript.strip():
                    store.apply_live_state_ops(
                        [],
                        source_thread_id=thread_id,
                        source_event_seq=end_seq,
                        max_items=max_items,
                    )
                    continue

                client = self._get_llm_client()
                if client is None:
                    break

                existing_items = store.list_live_state()
                now_local = datetime.now(ZoneInfo(tz_name)).strftime(
                    "%Y-%m-%d %H:%M (%A)"
                )
                user_prompt = build_live_state_extraction_prompt(
                    existing_items,
                    thread_title=meta.title or thread_id[:10],
                    thread_kind=meta.kind,
                    transcript=transcript,
                    now_local_str=now_local,
                )
                try:
                    resp = await client.chat(
                        messages=[{"role": "user", "content": user_prompt}],
                        system_message=LIVE_STATE_SYSTEM_PROMPT,
                    )
                    ops = parse_live_state_ops_json(resp.content or "")
                except Exception as exc:
                    logger.warning(
                        "LiveStateWorker: extraction failed owner=%s thread=%s seq<=%d: %s",
                        store.owner_ref,
                        thread_id,
                        end_seq,
                        exc,
                    )
                    # Do NOT advance state_synced_seq so next trigger retries cleanly
                    break

                _ver, applied = store.apply_live_state_ops(
                    ops,
                    source_thread_id=thread_id,
                    source_event_seq=end_seq,
                    max_items=max_items,
                )
                total_applied += applied

            self._unsynced_turns.pop((store.owner_ref, thread_id), None)
            logger.info(
                "LiveStateWorker: synced owner=%s thread=%s applied=%d version=%d",
                store.owner_ref,
                thread_id,
                total_applied,
                store.live_state_version(),
            )
            if total_applied > 0 and export_md:
                try:
                    export_live_state_markdown(
                        store, resolved_mem_dir, tz_name=tz_name
                    )
                except Exception as exc:
                    logger.warning(
                        "LiveStateWorker: export LIVE_STATE.md failed owner=%s: %s",
                        store.owner_ref,
                        exc,
                    )
            return total_applied

    async def close(self) -> None:
        self._closed = True
        for task in list(self._debounce_tasks.values()):
            if not task.done():
                task.cancel()
        self._debounce_tasks.clear()
        for bg in list(self._bg_tasks):
            if not bg.done():
                bg.cancel()
        self._bg_tasks.clear()


_global_live_state_worker: Optional[LiveStateWorker] = None


def get_live_state_worker() -> Optional[LiveStateWorker]:
    return _global_live_state_worker


def set_live_state_worker(worker: Optional[LiveStateWorker]) -> None:
    global _global_live_state_worker
    _global_live_state_worker = worker
