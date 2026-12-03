"""
记忆检索策略（Recall Policy）

支持三路按需轻量检索（在准备本轮用户输入时按意图触发，结果随当前 user 消息前置注入、
按 dedup_key 会话内去重，不再修改 system_prompt 以保护前缀缓存）：
1. MemoryCorpus（{memory_dir}/corpus/ 下的笔记、文档、经验教训）
2. 同 Principal/Space 的跨 Thread 历史对话（threads.db events_fts）
3. 当前活跃工作区（本机或远程 worker）下的 .macchiato/journal/*.md 日记
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Iterable, List, Optional
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from agent_core.thread.store import ThreadStore

    from .memory_corpus import MemoryCorpus

_FORCE_RECALL_PATTERNS = [
    re.compile(r"(上次|之前|以前|过去|历史|之前我们|上回)", re.IGNORECASE),
    re.compile(r"(记得|还记得|你还记得)", re.IGNORECASE),
    re.compile(r"(经验|教训|惯例|偏好|习惯)", re.IGNORECASE),
    re.compile(r"(延续|继续|接着|根据上次)", re.IGNORECASE),
    re.compile(r"(笔记|文档|讲义|会议记录|日记)", re.IGNORECASE),
    re.compile(r"(排好了?吗?|约好了?吗?|定好了?吗?|进展|确认过|说到哪|聊到哪)", re.IGNORECASE),
]

_STOP_PHRASES_RE = re.compile(
    r"(你还记得|还记得|记得|之前我们|上次我们|上次|上回|之前|以前|过去|"
    r"帮我看看|帮我查查|帮我看下|请问|告诉我|我想知道|确认一下|"
    r"排好了吗|约好了吗|定好了吗|是什么|怎么样|来着|对吧|是吧)",
    re.IGNORECASE,
)
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_CJK_SPLIT_PARTICLES_RE = re.compile(
    r"[的了和与在是把给对里中上下吗呢吧啊呀么再也就都还又去到说看想问查有没有]"
)


def extract_recall_keywords(query: str, *, max_terms: int = 10) -> list[str]:
    """Extract compact ASCII + CJK content terms from a natural-language user query."""
    raw = str(query or "").strip()
    if not raw:
        return []

    cleaned = _STOP_PHRASES_RE.sub(" ", raw)
    terms: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip(" ._-")
        if len(t) < 2:
            return
        low = t.lower()
        if low in seen:
            return
        seen.add(low)
        terms.append(t)

    for m in _ASCII_TOKEN_RE.finditer(cleaned):
        _add(m.group(0))

    for m in _CJK_RUN_RE.finditer(cleaned):
        chunk = m.group(0)
        parts = [p for p in _CJK_SPLIT_PARTICLES_RE.split(chunk) if len(p) >= 2]
        if not parts and len(chunk) >= 2:
            parts = [chunk]
        for p in parts:
            if len(p) <= 6:
                _add(p)
            else:
                # Sliding 3-char windows on long unsegmented CJK clauses
                for i in range(0, len(p) - 2, 2):
                    _add(p[i : i + 3])

    if not terms:
        # Fallback to whitespace tokens (e.g. short 2-char word like "下午")
        for tok in raw.split():
            if tok.strip():
                _add(tok.strip())
        if not terms and raw:
            terms.append(raw[:24])

    return terms[:max_terms]


def _format_hit_ts(iso_ts: str, tz_name: str = "Asia/Shanghai") -> str:
    if not iso_ts:
        return ""
    try:
        dt = datetime.fromisoformat(iso_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(ZoneInfo(tz_name))
        now = datetime.now(ZoneInfo(tz_name))
        if local.year != now.year:
            return local.strftime("%Y-%m-%d %H:%M")
        return local.strftime("%m-%d %H:%M")
    except Exception:
        return iso_ts[:16]


def _hit_dedup_key(hit: dict[str, Any]) -> str:
    explicit = str(hit.get("dedup_key") or "").strip()
    if explicit:
        return explicit
    src = str(hit.get("source") or "corpus")
    path = str(hit.get("path") or "")
    return f"{src}:{path}"


@dataclass
class RecallResult:
    """记忆检索结果。"""

    hits: List[dict[str, Any]] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not self.hits

    @property
    def long_term(self) -> list:
        """兼容旧测试/调用方。"""
        return []

    @property
    def content(self) -> list:
        """兼容旧测试/调用方。"""
        return [(h.get("path", ""), h.get("snippet", "")) for h in self.hits]

    def filter_unseen(self, seen_keys: Iterable[str]) -> "RecallResult":
        """Return a new ``RecallResult`` keeping only hits not yet in ``seen_keys``."""
        seen = set(seen_keys)
        unseen: List[dict[str, Any]] = []
        batch_seen: set[str] = set()
        for hit in self.hits:
            k = _hit_dedup_key(hit)
            if k in seen or k in batch_seen:
                continue
            batch_seen.add(k)
            unseen.append(hit)
        return RecallResult(hits=unseen)

    def to_context_string(self, *, max_chars: int = 1200) -> str:
        text, _keys = self._render_lines(max_chars=max_chars, wrap_xml=False)
        return text

    def to_user_preface(self, *, max_chars: int = 1000) -> tuple[str, list[str]]:
        """Render ``<memory-recall>`` block for user message preface + actually rendered dedup keys."""
        return self._render_lines(max_chars=max_chars, wrap_xml=True)

    def _render_lines(
        self, *, max_chars: int = 1000, wrap_xml: bool = False
    ) -> tuple[str, list[str]]:
        if not self.hits:
            return "", []
        header = (
            "<memory-recall>\n## 相关记忆检索"
            if wrap_xml
            else "## 相关记忆检索"
        )
        footer = "\n</memory-recall>" if wrap_xml else ""
        budget = max(160, int(max_chars)) - len(header) - len(footer) - 2
        lines: list[str] = []
        rendered_keys: list[str] = []
        used = 0
        for hit in self.hits:
            path = str(hit.get("path") or "").strip()
            snippet = " ".join(str(hit.get("snippet") or "").split())[:180]
            if not snippet:
                continue
            line = f"- {path}: {snippet}" if path else f"- {snippet}"
            if used + len(line) + 1 > budget:
                if not lines:
                    lines.append(line[: max(40, budget - 1)] + "…")
                    rendered_keys.append(_hit_dedup_key(hit))
                break
            lines.append(line)
            rendered_keys.append(_hit_dedup_key(hit))
            used += len(line) + 1
        if not lines:
            return "", []
        return f"{header}\n" + "\n".join(lines) + footer, rendered_keys


class RecallPolicy:
    """记忆检索策略管理器。"""

    def __init__(
        self,
        force_recall: bool = True,
        top_n: int = 5,
        score_threshold: float = 0.3,
    ):
        self._force_recall = force_recall
        self._top_n = top_n
        self._score_threshold = score_threshold

    def should_recall(self, user_input: str) -> bool:
        if self._force_recall:
            return True
        return any(p.search(user_input) for p in _FORCE_RECALL_PATTERNS)

    def recall(
        self,
        query: str,
        corpus: "MemoryCorpus | None" = None,
        *,
        thread_store: "ThreadStore | None" = None,
        exclude_thread_id: Optional[str] = None,
        journal_hits: Optional[List[dict[str, Any]]] = None,
        tz_name: str = "Asia/Shanghai",
        long_term_memory=None,
        content_memory=None,
    ) -> RecallResult:
        """执行多路记忆检索（corpus + 同 owner 跨 Thread 对话 + 工作区 journal）。"""
        _ = long_term_memory
        _ = content_memory
        hits: List[dict[str, Any]] = []
        terms = extract_recall_keywords(query)
        search_q = " ".join(terms) if terms else str(query or "").strip()

        # 1. MemoryCorpus（优先用提取后的关键词检索，无命中时回退原始 query）
        if corpus is not None and search_q:
            corpus_limit = min(max(2, self._top_n), 4)
            raw_hits = corpus.search(search_q, corpus_limit)
            if not raw_hits and search_q != query.strip():
                raw_hits = corpus.search(query.strip(), corpus_limit)
            for ch in raw_hits:
                cpath = str(ch.get("path") or "")
                hits.append(
                    {
                        "dedup_key": f"corpus:{cpath}",
                        "path": cpath,
                        "snippet": str(ch.get("snippet") or ""),
                        "source": ch.get("source") or "corpus",
                    }
                )

        # 2. Cross-Thread events_fts（仅限同 owner_ref、排除当前 Thread、仅取 user/assistant 对话）
        if thread_store is not None and search_q:
            try:
                from agent_core.memory.live_state import strip_transient_context_blocks

                t_hits = thread_store.search(
                    search_q,
                    exclude_thread_id=exclude_thread_id,
                    kinds=("user_input", "assistant_message"),
                    top_k=3,
                )
                for th in t_hits:
                    clean_snip = strip_transient_context_blocks(th.snippet)
                    if not clean_snip:
                        continue
                    ts = _format_hit_ts(th.created_at, tz_name)
                    title = th.thread_title or th.thread_id[:10]
                    role_label = "用户" if th.kind == "user_input" else "助手"
                    hits.append(
                        {
                            "dedup_key": f"thread:{th.thread_id}:{th.event_seq}",
                            "path": f"[跨会话 {ts} | {title}] {role_label}",
                            "snippet": clean_snip,
                            "source": "thread",
                        }
                    )
            except Exception:
                pass

        # 3. 当前工作区 journal（由调用方异步扫描传入，支持本机与远程 worker）
        if journal_hits:
            hits.extend(journal_hits)

        return RecallResult(hits=hits)
