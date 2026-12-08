"""Background small-model auto-naming for chat Threads.

Reuses the lightweight ``config.memory.live_state_provider`` (falling back to
``config.llm.summary_model`` or the active provider) to name new / placeholder
Threads asynchronously after a turn commits, adding zero latency to the turn.

Manual renames set ``meta["title_locked"] = True`` on the Thread, which is
checked both before scheduling and atomically inside ``ThreadStore.rename_thread``
so user-chosen titles are never overwritten.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any, Optional, Sequence

if TYPE_CHECKING:
    from agent_core.config import Config
    from agent_core.llm.client import LLMClient
    from agent_core.thread.store import ThreadStore

logger = logging.getLogger(__name__)

_PLACEHOLDER_EXACT = frozenset(
    {
        "新会话",
        "新对话",
        "untitled",
        "new session",
        "new chat",
        "chat",
        "dsh",
        "web",
        "default",
    }
)
_DSH_AUTO_RE = re.compile(r"^dsh-[0-9a-f]{6,}$", re.IGNORECASE)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CHANNEL_PREFIX_RE = re.compile(r"^\[(?:飞书|feishu|cli|dsh|web|mcp|水源)\]\s*", re.IGNORECASE)
_LEADING_MD_RE = re.compile(r"^[#>*\-•·\d.、\s]+")
_WRAP_QUOTES = "\"'“”‘’「」『』《》`*"
_TRAILING_PUNCT = "。！？.!?,，:：;；—-·~ "
_ANY_BADGE_RE = re.compile(r"\s+@[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_TITLE_SYSTEM_PROMPT = (
    "你是对话标题生成器。根据给定的前几轮对话，生成一个简短、准确、自然的主题标题。\n"
    "要求：\n"
    "1. 中文优先，长度控制在 6-14 个汉字（英文主题控制在 2-6 个词）。\n"
    "2. 只输出标题本身，不要加引号、书名号、序号、前缀（如[飞书]/[CLI]）或结尾标点。\n"
    "3. 提炼核心意图或话题；如果首条只是打招呼，请结合助手回复或后续消息提炼。"
)

_DEFAULT_TIMEOUT_SECONDS = 45.0
_MAX_MESSAGES_FOR_TITLE = 4
_MAX_CHARS_PER_MESSAGE = 240
_MAX_TOTAL_TRANSCRIPT_CHARS = 1000
_MAX_TITLE_CHARS = 24


def is_auto_title_placeholder(title: Optional[str]) -> bool:
    """Return True when ``title`` is empty or an auto-generated placeholder."""
    clean = str(title or "").strip()
    if not clean:
        return True
    if clean.lower() in _PLACEHOLDER_EXACT:
        return True
    if _DSH_AUTO_RE.match(clean):
        return True
    return False


def strip_remote_workspace_badge(
    title: str,
    *,
    active_login: Optional[str] = None,
    strip_any: bool = False,
) -> str:
    """Strip display-only trailing `` @<login>`` remote workspace badge from a title.

    Never strips a title down to empty string (e.g. if the user literally typed ``@macbook``).
    """
    clean = str(title or "").strip()
    if not clean:
        return ""
    login = str(active_login or "").strip()
    if login:
        pattern = re.compile(rf"\s+@{re.escape(login)}$")
        stripped = pattern.sub("", clean).strip()
        if stripped:
            return stripped
    if strip_any:
        stripped = _ANY_BADGE_RE.sub("", clean).strip()
        if stripped:
            return stripped
    return clean


def sanitize_generated_title(raw: str, *, max_chars: int = _MAX_TITLE_CHARS) -> str:
    """Normalize LLM output into a clean single-line concise title."""
    text = _THINK_BLOCK_RE.sub("", str(raw or "")).strip()
    if not text:
        return ""
    line = ""
    for candidate in text.splitlines():
        stripped = candidate.strip()
        if stripped:
            line = stripped
            break
    if not line:
        return ""
    line = _LEADING_MD_RE.sub("", line).strip()
    line = _CHANNEL_PREFIX_RE.sub("", line).strip()
    # Strip balanced or stray surrounding quotes/backticks/asterisks
    prev = None
    while line and line != prev:
        prev = line
        line = line.strip(_WRAP_QUOTES).strip()
    line = _CHANNEL_PREFIX_RE.sub("", line).strip()
    line = re.sub(r"\s+", " ", line).rstrip(_TRAILING_PUNCT).strip()
    if not line:
        return ""
    if len(line) > max_chars:
        line = line[:max_chars].rstrip(_TRAILING_PUNCT).strip()
    return line


def fallback_title_from_text(user_text: str, *, max_chars: int = 18) -> str:
    """Derive a clean fallback title from the first visible user message."""
    text = str(user_text or "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        clean = re.sub(r"\s+", " ", line).strip()
        if not clean:
            continue
        clean = _LEADING_MD_RE.sub("", clean).strip()
        if not clean:
            continue
        if len(clean) > max_chars:
            return clean[:max_chars].rstrip() + "…"
        return clean
    return ""


def collect_title_messages(
    store: "ThreadStore",
    thread_id: str,
    *,
    max_messages: int = _MAX_MESSAGES_FOR_TITLE,
) -> list[tuple[str, str]]:
    """Collect the earliest visible user/assistant turns for topic naming."""
    from system.automation.thread_session import is_internal_inbox_wake_event

    events = store.events_after(thread_id, 0)
    collected: list[tuple[str, str]] = []
    for ev in events:
        if ev.kind in ("user_input", "user_message"):
            if is_internal_inbox_wake_event(ev):
                continue
            role = "user"
        elif ev.kind == "assistant_message":
            role = "assistant"
        else:
            continue
        text = str(
            ev.text
            or (ev.payload or {}).get("text")
            or (ev.payload or {}).get("content")
            or ""
        ).strip()
        if not text:
            continue
        collected.append((role, text))
        if len(collected) >= max_messages:
            break
    return collected


def _build_title_prompt(messages: Sequence[tuple[str, str]]) -> str:
    lines: list[str] = []
    budget = _MAX_TOTAL_TRANSCRIPT_CHARS
    for role, text in messages:
        snippet = re.sub(r"\s+", " ", str(text or "")).strip()
        if not snippet:
            continue
        if len(snippet) > _MAX_CHARS_PER_MESSAGE:
            snippet = snippet[:_MAX_CHARS_PER_MESSAGE] + "…"
        label = "用户" if role == "user" else "助手"
        row = f"{label}: {snippet}"
        if budget - len(row) < 0 and lines:
            break
        lines.append(row)
        budget -= len(row)
    return "请为以下对话生成一个简洁标题：\n\n" + "\n".join(lines)


class ThreadTitler:
    """Asynchronous small-model Thread title generator (single daemon instance)."""

    def __init__(
        self,
        *,
        config: Optional["Config"] = None,
        llm_client: Optional["LLMClient"] = None,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._config = config
        self._injected_llm = llm_client
        self._cached_llm: Optional["LLMClient"] = None
        self._cached_provider_key: Optional[str] = None
        self._timeout_seconds = max(2.0, float(timeout_seconds))
        self._in_flight: dict[str, asyncio.Task[Optional[str]]] = {}
        self._closed = False

    def _cfg(self) -> "Config":
        if self._config is not None:
            return self._config
        from agent_core.config import get_config

        return get_config()

    def _get_llm_client(self) -> Optional["LLMClient"]:
        if self._injected_llm is not None:
            return self._injected_llm
        cfg = self._cfg()
        desired = str(
            getattr(getattr(cfg, "memory", None), "live_state_provider", "")
            or getattr(getattr(cfg, "llm", None), "summary_model", "")
            or ""
        ).strip()
        if self._cached_llm is not None and self._cached_provider_key == desired:
            return self._cached_llm
        try:
            from agent_core.llm.client import LLMClient

            self._cached_llm = LLMClient(
                config=cfg,
                model_override=desired if desired else None,
            )
            self._cached_provider_key = desired
            return self._cached_llm
        except Exception as exc:
            logger.warning("ThreadTitler: failed to init LLMClient: %s", exc)
            return None

    async def generate_title(
        self,
        messages: Sequence[tuple[str, str]],
    ) -> str:
        """Generate a concise title from visible ``(role, text)`` pairs."""
        first_user = next((text for role, text in messages if role == "user" and text.strip()), "")
        first_any = first_user or next((text for _role, text in messages if text.strip()), "")
        if not messages:
            return ""
        client = self._get_llm_client()
        if client is not None:
            prompt = _build_title_prompt(messages)
            try:
                resp = await asyncio.wait_for(
                    client.chat(
                        messages=[{"role": "user", "content": prompt}],
                        system_message=_TITLE_SYSTEM_PROMPT,
                    ),
                    timeout=self._timeout_seconds,
                )
                candidate = sanitize_generated_title(getattr(resp, "content", "") or "")
                if candidate and not is_auto_title_placeholder(candidate):
                    return candidate
            except Exception as exc:
                logger.warning("ThreadTitler: small-model naming failed, using fallback: %r", exc)
        return fallback_title_from_text(first_any)

    async def title_thread_now(
        self,
        store: "ThreadStore",
        thread_id: str,
        *,
        force: bool = False,
    ) -> Optional[str]:
        """Generate and atomically persist a title for ``thread_id`` if eligible."""
        if self._closed:
            return None
        meta = store.get_thread(thread_id)
        if meta is None or meta.status != "open":
            return None
        if not force:
            if meta.kind != "chat":
                return None
            if bool((meta.meta or {}).get("title_locked")) or bool((meta.meta or {}).get("is_main")):
                return None
            if not is_auto_title_placeholder(meta.title):
                return None
        messages = collect_title_messages(store, thread_id)
        if not messages:
            return None
        generated = await self.generate_title(messages)
        if not generated:
            return None
        if self._closed:
            return None
        try:
            updated = store.rename_thread(
                thread_id,
                generated,
                lock=False if force else None,
                touch_updated_at=False,
                only_if_unlocked=not force,
            )
            if not force and bool((updated.meta or {}).get("title_locked")):
                return None
            return updated.title
        except Exception as exc:
            logger.warning(
                "ThreadTitler: failed to persist title thread=%s: %s",
                thread_id,
                exc,
            )
            return None

    def notify_turn_committed(
        self,
        store: "ThreadStore",
        thread_id: str,
    ) -> Optional[asyncio.Task[Optional[str]]]:
        """Schedule asynchronous naming if ``thread_id`` still has an unlocked placeholder title."""
        if self._closed:
            return None
        key = f"{store.owner_ref}:{thread_id}"
        existing = self._in_flight.get(key)
        if existing is not None and not existing.done():
            return existing
        try:
            meta = store.get_thread(thread_id)
        except Exception:
            return None
        if meta is None or meta.status != "open" or meta.kind != "chat":
            return None
        if bool((meta.meta or {}).get("title_locked")) or bool((meta.meta or {}).get("is_main")):
            return None
        if not is_auto_title_placeholder(meta.title):
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        async def _run() -> Optional[str]:
            try:
                return await self.title_thread_now(store, thread_id, force=False)
            finally:
                self._in_flight.pop(key, None)

        task = loop.create_task(_run(), name=f"thread-auto-title-{thread_id}")
        self._in_flight[key] = task
        return task

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._in_flight.values())
        self._in_flight.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


_global_thread_titler: Optional[ThreadTitler] = None


def get_thread_titler() -> Optional[ThreadTitler]:
    return _global_thread_titler


def set_thread_titler(titler: Optional[ThreadTitler]) -> None:
    global _global_thread_titler
    _global_thread_titler = titler
