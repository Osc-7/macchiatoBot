"""Authentication models for AgentEndpoint."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Principal:
    principal_id: str
    display_name: str
    role: str
    os_user: str | None
    memory_dir: str
    status: str = "active"
    merged_into: str | None = None
    legacy_key: str | None = None


@dataclass(frozen=True)
class Space:
    space_id: str
    channel_id: str
    external_id: str
    memory_dir: str
    os_user: str = ""

    def __post_init__(self) -> None:
        if not (self.os_user or "").strip():
            from agent_core.bash_os_user import logic_os_user_name

            object.__setattr__(
                self,
                "os_user",
                logic_os_user_name(self.channel_id, self.external_id),
            )


@dataclass(frozen=True)
class LoginBinding:
    binding_id: str
    principal_id: str
    channel_id: str
    external_id: str
    revoked_at: str | None = None


@dataclass(frozen=True)
class ChannelHello:
    channel_id: str
    channel_token: str | None = None
    peer_uid: int | None = None
    host_id: str = "local"
    endpoint_id: str = ""
    client_version: str = ""


@dataclass(frozen=True)
class ChannelSession:
    channel_id: str
    peer_uid: int | None = None
    host_id: str = "local"
    endpoint_id: str = ""
    authenticated_channel: bool = True


@dataclass(frozen=True)
class AuthContext:
    principal_id: str
    owner_ref: str
    channel_id: str
    endpoint_id: str
    binding_id: str
    role: str
    author_ref: str | None = None
    os_user: str | None = None
    memory_dir: str | None = None
    # Stable key for endpoint_overrides / per-entry home Thread.
    # Distinct from endpoint_id (live connection id, e.g. CLI client_id).
    thread_scope_id: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "principal_id": self.principal_id,
            "owner_ref": self.owner_ref,
            "channel_id": self.channel_id,
            "endpoint_id": self.endpoint_id,
            "binding_id": self.binding_id,
            "role": self.role,
            "author_ref": self.author_ref,
            "os_user": self.os_user,
            "memory_dir": self.memory_dir,
            "thread_scope_id": self.thread_scope_id or self.endpoint_id,
        }


@dataclass(frozen=True)
class ExternalIdentity:
    channel_id: str
    external_id: str
    chat_id: str | None = None
    chat_type: str = "p2p"
    endpoint_id: str = ""
    metadata: dict[str, str] = field(default_factory=dict)


class AuthError(RuntimeError):
    """Raised when a channel or principal credential is rejected."""


class AuthRequired(AuthError):
    """Raised when the caller has no LoginBinding."""
