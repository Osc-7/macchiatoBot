"""
记忆系统共享数据类型
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List


@dataclass
class MemoryEntry:
    """长期记忆条目。"""

    id: str
    created_at: str
    source_session_ids: List[str] = field(default_factory=list)
    content: str = ""
    category: str = "general"
    tags: List[str] = field(default_factory=list)
    confidence: float = 1.0
    owner_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "source_session_ids": self.source_session_ids,
            "content": self.content,
            "category": self.category,
            "tags": self.tags,
            "confidence": self.confidence,
            "owner_id": self.owner_id,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "MemoryEntry":
        return cls(
            id=d["id"],
            created_at=d["created_at"],
            source_session_ids=d.get("source_session_ids", []),
            content=d.get("content", ""),
            category=d.get("category", "general"),
            tags=d.get("tags", []),
            confidence=d.get("confidence", 1.0),
            owner_id=d.get("owner_id"),
        )

    def to_markdown(self) -> str:
        lines = [
            f"# {self.category}: {self.id}",
            f"**创建时间**: {self.created_at}",
            f"**来源会话**: {', '.join(self.source_session_ids)}",
            "",
            self.content,
        ]
        if self.tags:
            lines.append("")
            lines.append(f"**标签**: {', '.join(self.tags)}")
        return "\n".join(lines)
