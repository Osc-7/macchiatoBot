"""Authoritative owner identity namespace normalization."""

from __future__ import annotations

from typing import Optional, Tuple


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
