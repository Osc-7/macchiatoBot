"""Authoritative, immutable owner identity and path context."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional, Tuple

OwnerKind = Literal["principal", "space", "system"]


def canonical_owner_namespace(
    source: str,
    user_id: str,
    *,
    owner_ref: Optional[str] = None,
) -> Tuple[str, str]:
    """Normalize owner identity to a channel-independent ``(namespace, id)`` pair.

    For Principal (``p_*``) and Space (``s_*``) owners, always returns
    ``("principal", owner_ref)`` or ``("space", owner_ref)`` regardless of which
    channel (cli / feishu / dsh / web / shuiyuan) initiated the current turn.
    """
    ref = (owner_ref or "").strip()
    if not ref:
        uid_candidate = (user_id or "").strip()
        if uid_candidate.startswith(("p_", "s_")):
            ref = uid_candidate
    if ref.startswith("p_"):
        return "principal", ref
    if ref.startswith("s_"):
        return "space", ref
    src = (source or "").strip() or "cli"
    uid = (user_id or "").strip() or "root"
    return src, uid


@dataclass(frozen=True)
class OwnerContext:
    """Single source of truth for owner identity, role, and resolved local roots."""

    owner_ref: str
    owner_kind: OwnerKind = "principal"
    role: str = "user"
    is_admin: bool = False
    os_user: str = ""
    memory_dir: str = ""
    workspace_dir: str = ""
    acl_dir: str = ""
    tmp_dir: str = ""

    @property
    def canonical_source(self) -> str:
        if self.owner_kind == "space" or self.owner_ref.startswith("s_"):
            return "space"
        if self.owner_kind == "principal" or self.owner_ref.startswith("p_"):
            return "principal"
        return "system"
