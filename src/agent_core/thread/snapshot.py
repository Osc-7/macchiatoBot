"""Checkpoint helpers shared by AgentCore and ThreadCoordinator."""

from __future__ import annotations

from typing import Any

from .models import ThreadCheckpoint

_REASONING_KEYS = ("reasoning_content", "thinking", "reasoning")


def strip_reasoning(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop hidden reasoning before a checkpoint is committed."""
    cleaned: list[dict[str, Any]] = []
    for message in messages:
        item = dict(message)
        for key in _REASONING_KEYS:
            item.pop(key, None)
        cleaned.append(item)
    return cleaned


def checkpoint_from_mapping(
    thread_id: str,
    *,
    messages: list[dict[str, Any]] | None = None,
    turn_count: int = 0,
    compression_round: int = 0,
    running_summary: str | None = None,
    active_goals: list[dict[str, Any]] | None = None,
    decisions: list[str] | None = None,
    open_questions: list[str] | None = None,
    artifact_refs: list[dict[str, Any]] | None = None,
    jobs: dict[str, dict[str, Any]] | None = None,
    preferred_llm_provider: str | None = None,
    token_usage: dict[str, int] | None = None,
    upto_seq: int = 0,
) -> ThreadCheckpoint:
    return ThreadCheckpoint(
        thread_id=thread_id,
        upto_seq=upto_seq,
        turn_count=int(turn_count),
        compression_round=int(compression_round),
        running_summary=running_summary,
        recent_messages=strip_reasoning(list(messages or [])),
        active_goals=list(active_goals or []),
        decisions=list(decisions or []),
        open_questions=list(open_questions or []),
        artifact_refs=list(artifact_refs or []),
        jobs=dict(jobs or {}),
        preferred_llm_provider=preferred_llm_provider,
        token_usage=dict(token_usage or {}),
    )
