"""The Kiro session of a witch on a task, kept between runs so she resumes it (standard library and config only)."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config

try:
    import fcntl
except ImportError:  # not on Windows; the thread lock still holds within one process
    fcntl = None  # type: ignore[assignment]

SESSIONS_FILE = "sessions.json"
SESSION_DAYS = 7         # a witch's session for a task is resumed for this long after its last run
THREAD_PREFIX = "thread#"
THREAD_DAYS = 2          # a chat thread's session is resumed for this long
THREAD_MAX = 20          # and at most this many thread sessions are kept (the newest)

_LOCK = threading.Lock()


def _sessions(root: Path) -> dict:
    try:
        data = json.loads((config.state_dir(root) / SESSIONS_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _days(key: str) -> int:
    return THREAD_DAYS if key.startswith(THREAD_PREFIX) else SESSION_DAYS


def _at(value) -> float:
    try:
        return float((value or {}).get("at") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    """The thread lock, and a lock file so two host processes do not overwrite each other."""
    with _LOCK:
        handle = None
        try:
            if fcntl is not None:
                try:
                    path = config.state_dir(root) / (SESSIONS_FILE + ".lock")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    handle = open(path, "a")
                    fcntl.flock(handle, fcntl.LOCK_EX)
                except OSError:
                    if handle:
                        handle.close()
                    handle = None
            yield
        finally:
            if handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                finally:
                    handle.close()


def _write(root: Path, data: dict) -> None:
    path = config.state_dir(root) / SESSIONS_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        temporary.replace(path)
    except OSError:
        pass


def session_for(root: Path, ref: str, agent: str) -> str | None:
    """The Kiro session of `agent`'s last run on `ref`, to resume (the witch remembers the task across runs and restarts)."""
    key = f"{ref}|{agent}"
    seen = _sessions(root).get(key) or {}
    if not seen.get("id") or time.time() - _at(seen) > _days(key) * 86400:
        return None
    return str(seen["id"])


def remember_session(root: Path, ref: str, agent: str, sid: str | None) -> None:
    """Keep the run's session for the next run of this witch on this task or `thread#` key. `chat#` keys store nothing."""
    if not sid or not ref or ref.startswith("chat#"):
        return
    now = time.time()
    with _locked(root):
        data = _sessions(root)
        data[f"{ref}|{agent}"] = {"id": sid, "at": now}
        data = {k: v for k, v in data.items() if _at(v) >= now - _days(k) * 86400}
        threads = sorted((k for k in data if k.startswith(THREAD_PREFIX)), key=lambda k: _at(data[k]), reverse=True)
        for k in threads[THREAD_MAX:]:
            del data[k]
        _write(root, data)


def forget_sessions(root: Path, ref: str) -> None:
    """A finished task's sessions are not resumed again."""
    with _locked(root):
        data = _sessions(root)
        keep = {k: v for k, v in data.items() if not k.startswith(f"{ref}|")}
        if keep != data:
            _write(root, keep)
