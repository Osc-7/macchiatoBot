"""Data models for durable Thread state.

The models intentionally contain only serializable state. Runtime coordination
and SQLite transactions belong to :mod:`agent_core.thread.store`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

TurnStatus = Literal["pending", "running", "committed", "interrupted", "failed"]


@dataclass(frozen=True)
class ThreadMeta:
    thread_id: str
    owner_ref: str
    kind: str = "chat"
    parent_thread_id: str | None = None
    title: str | None = None
    head_seq: int = 0
    last_turn_id: int = 0
    status: str = "open"
    legacy_session_id: str | None = None
    created_at: str = ""
    updated_at: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ThreadSummary:
    thread_id: str
    owner_ref: str
    kind: str
    title: str | None
    head_seq: int
    last_turn_id: int
    status: str
    updated_at: str
    parent_thread_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ThreadEvent:
    thread_id: str
    seq: int
    turn_id: int | None
    kind: str
    role: str | None
    text: str
    payload: dict[str, Any]
    channel_id: str | None
    endpoint_id: str | None
    author_ref: str | None
    created_at: str


@dataclass(frozen=True)
class NewEvent:
    kind: str
    role: str | None = None
    text: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    channel_id: str | None = None
    endpoint_id: str | None = None
    author_ref: str | None = None


@dataclass(frozen=True)
class TurnInput:
    text: str = ""
    content_refs: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "content_refs": list(self.content_refs),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "TurnInput":
        if not isinstance(raw, dict):
            return cls()
        refs = raw.get("content_refs")
        metadata = raw.get("metadata")
        return cls(
            text=str(raw.get("text", "")),
            content_refs=(
                [dict(item) for item in refs if isinstance(item, dict)]
                if isinstance(refs, list)
                else []
            ),
            metadata=dict(metadata) if isinstance(metadata, dict) else {},
        )


@dataclass(frozen=True)
class TurnRecord:
    thread_id: str
    turn_id: int
    kind: str
    status: TurnStatus
    base_seq: int | None
    input: TurnInput
    channel_id: str | None = None
    endpoint_id: str | None = None
    author_ref: str | None = None
    error: str | None = None
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None


@dataclass(frozen=True)
class ThreadCheckpoint:
    thread_id: str
    upto_seq: int = 0
    turn_count: int = 0
    compression_round: int = 0
    running_summary: str | None = None
    recent_messages: list[dict[str, Any]] = field(default_factory=list)
    active_goals: list[dict[str, Any]] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    artifact_refs: list[dict[str, Any]] = field(default_factory=list)
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    preferred_llm_provider: str | None = None
    token_usage: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class InboxItem:
    thread_id: str
    inbox_id: int
    kind: str
    payload: dict[str, Any]
    wake: bool
    consumed_turn_id: int | None
    created_at: str


@dataclass(frozen=True)
class ThreadState:
    thread: ThreadMeta
    checkpoint: ThreadCheckpoint
    tail_events: list[ThreadEvent] = field(default_factory=list)
    pending_inbox: list[InboxItem] = field(default_factory=list)


@dataclass(frozen=True)
class JournalKey:
    thread_id: str
    turn_id: int
    call_index: int


@dataclass(frozen=True)
class JournalEntry:
    key: JournalKey
    tool_name: str
    args_hash: str
    side_effect: bool
    status: str
    result_summary: str | None = None
    result_ref: str | None = None
    created_at: str = ""
    finished_at: str | None = None


@dataclass(frozen=True)
class SearchHit:
    thread_id: str
    event_seq: int
    created_at: str
    channel_id: str | None
    role: str | None
    kind: str
    snippet: str
    thread_title: str | None = None


@dataclass(frozen=True)
class LiveStateItem:
    """Principal/Space-scoped shared working memory entry across Threads."""

    owner_ref: str
    item_key: str
    category: str
    status: str
    summary: str
    source_thread_id: str
    source_event_seq: int
    version: int
    updated_at: str
    expires_at: str | None = None


@dataclass(frozen=True)
class RecoveryReport:
    requeued_turns: list[TurnRecord] = field(default_factory=list)
    interrupted_turns: list[TurnRecord] = field(default_factory=list)


class ThreadConflict(RuntimeError):
    """Raised when a stale turn attempts to commit against a changed head."""
