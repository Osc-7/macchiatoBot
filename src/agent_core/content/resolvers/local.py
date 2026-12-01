"""本地文件 ContentResolver。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from agent_core.utils.media import resolve_media_to_content_item

from ..models import ContentReference
from ..resolver import ContentResolver


class LocalContentResolver(ContentResolver):
    """将本地路径解析为 media_ref content item。"""

    source = "local"

    async def resolve(self, ref: ContentReference) -> Optional[Dict[str, Any]]:
        item, err = resolve_media_to_content_item(ref.key)
        if err or not item:
            return None
        path_str = str(item.get("path") or "").strip()
        if path_str and not Path(path_str).is_file():
            return None
        return item
