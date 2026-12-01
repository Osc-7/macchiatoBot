"""Owner-scoped locks and atomic file writes for shared memory.

Long-term memory belongs to a Principal or Space and can be reached by more
than one Thread. SQLite serializes Thread events, but JSON/Markdown memory
files need their own process-safe write boundary.
"""

from __future__ import annotations

import os
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None


_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_STATE = threading.local()


def owner_lock_path(path: str | Path) -> Path:
    """Return the stable lock file for one owner memory tree."""
    target = Path(path)
    resolved = target.resolve()
    parts = resolved.parts
    # Match the deepest (last) memory-tree marker so parent directories named
    # "content"/"corpus"/"long_term" cannot pull .memory.lock outside the tree.
    last_idx = -1
    for i, part in enumerate(parts):
        if part in ("long_term", "corpus", "content"):
            last_idx = i
    if last_idx > 0:
        return Path(*parts[:last_idx]) / ".memory.lock"
    return (
        resolved / ".memory.lock"
        if resolved.suffix == ""
        else resolved.parent / ".memory.lock"
    )


def _process_lock(lock_path: Path) -> threading.RLock:
    key = str(lock_path)
    with _LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def memory_write_lock(path: str | Path) -> Iterator[None]:
    """Serialize writes within a process (re-entrantly) and across processes on POSIX.

    On POSIX, ``fcntl.flock`` locks are associated with open file descriptions
    rather than PIDs/threads; opening a second fd on the same path while the
    same thread already holds ``LOCK_EX`` would self-deadlock. Track per-thread
    re-entrancy depth so ``flock`` is acquired only on depth 0 -> 1 and
    released on depth 1 -> 0.
    """
    lock_path = owner_lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    key = str(lock_path)
    process_lock = _process_lock(lock_path)
    with process_lock:
        depths: dict[str, int] = getattr(_THREAD_LOCK_STATE, "depths", None)
        if depths is None:
            depths = {}
            _THREAD_LOCK_STATE.depths = depths
        depth = depths.get(key, 0)
        if depth > 0:
            depths[key] = depth + 1
            try:
                yield
            finally:
                depths[key] = depth
            return
        with lock_path.open("a+", encoding="utf-8") as lock_file:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            depths[key] = 1
            try:
                yield
            finally:
                depths.pop(key, None)
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def atomic_write_text(
    path: str | Path, content: str, *, encoding: str = "utf-8"
) -> None:
    """Replace a memory file without exposing a partial document."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding=encoding) as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
