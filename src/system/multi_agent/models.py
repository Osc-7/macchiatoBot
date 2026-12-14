"""Data models for Thread-native subagents and pluggable external runners (ACP / A2A)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional

RunnerKind = Literal["native", "acp", "a2a"]
RunStatus = Literal["running", "waiting_input", "completed", "failed", "cancelled"]
AccessMode = Literal["read_only", "workspace_write", "full"]

TERMINAL_RUN_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})
WAITABLE_DONE_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "cancelled", "waiting_input"}
)


@dataclass
class SubagentArtifact:
    """Structured deliverable returned by a subagent or external agent."""

    name: str = ""
    mime_type: str = "text/plain"
    text: Optional[str] = None
    data: Optional[Any] = None
    uri: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "mime_type": self.mime_type,
        }
        if self.text is not None:
            out["text"] = self.text
        if self.data is not None:
            out["data"] = self.data
        if self.uri is not None:
            out["uri"] = self.uri
        return out

    @classmethod
    def from_dict(cls, raw: Any) -> "SubagentArtifact":
        if not isinstance(raw, dict):
            return cls(text=str(raw))
        return cls(
            name=str(raw.get("name") or ""),
            mime_type=str(raw.get("mime_type") or "text/plain"),
            text=raw.get("text") if raw.get("text") is not None else None,
            data=raw.get("data"),
            uri=str(raw.get("uri")) if raw.get("uri") is not None else None,
        )


@dataclass
class SubagentSpec:
    """Normalized launch specification for a child Thread task."""

    task: str
    runner: RunnerKind = "native"
    agent_name: Optional[str] = None
    context: Optional[str] = None
    allowed_tools: Optional[list[str]] = None
    max_iterations: Optional[int] = None
    cwd: Optional[str] = None
    timeout_seconds: Optional[float] = None
    wake_on_complete: bool = True
    title: Optional[str] = None
    access_mode: Optional[AccessMode] = None
    batch_id: Optional[str] = None


@dataclass
class SubagentHandle:
    """Non-blocking handle returned immediately upon spawning a child Thread task."""

    thread_id: str
    session_id: str
    parent_thread_id: str
    parent_session_id: str
    owner_ref: str
    runner: RunnerKind
    agent_name: Optional[str] = None
    status: RunStatus = "running"
    access_mode: Optional[AccessMode] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "thread_id": self.thread_id,
            "subagent_id": self.thread_id,
            "session_id": self.session_id,
            "parent_thread_id": self.parent_thread_id,
            "runner": self.runner,
            "status": self.status,
        }
        if self.agent_name:
            out["agent"] = self.agent_name
        if self.access_mode:
            out["access_mode"] = self.access_mode
        return out


@dataclass
class SubagentOutcome:
    """Result of a single execution turn (initial run or follow-up) by a runner."""

    status: RunStatus
    output_text: str = ""
    error: Optional[str] = None
    artifacts: list[SubagentArtifact] = field(default_factory=list)
    external_session_id: Optional[str] = None
    external_task_id: Optional[str] = None
    external_endpoint: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExternalAgentInfo:
    """Discoverable metadata about a configured ACP or A2A external agent."""

    name: str
    runner: RunnerKind
    description: str = ""
    enabled: bool = True
    allowed_roles: list[str] = field(default_factory=lambda: ["admin"])
    endpoint: str = ""
    skills: list[dict[str, Any]] = field(default_factory=list)
    capabilities: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "runner": self.runner,
            "description": self.description,
            "enabled": self.enabled,
            "endpoint": self.endpoint,
        }
        if self.skills:
            out["skills"] = self.skills
        if self.capabilities:
            out["capabilities"] = self.capabilities
        return out
