from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from .._config import default_project_dir
from .._types import AgentState, SessionState

logger = logging.getLogger(__name__)
_SESSION_FRESHNESS_SECONDS = 3600


def jcode_home() -> Path:
    override = os.environ.get("JCODE_HOME")
    return Path(override).expanduser() if override else Path.home() / ".jcode"


def session_root() -> Path:
    return jcode_home() / "sessions"


def _candidate_cwds(project: str, working_dir: str | None) -> list[Path]:
    raw = Path(working_dir) if working_dir else default_project_dir(project)
    out: list[Path] = []
    for p in (raw, Path(raw).resolve()):
        if p not in out:
            out.append(p)
    return out


def _journal_path(checkpoint: Path) -> Path:
    return checkpoint.with_suffix(".journal.jsonl")


def _activity_mtime(checkpoint: Path) -> float:
    newest = 0.0
    for path in (checkpoint, _journal_path(checkpoint)):
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return newest


def read_jcode_checkpoint(session_path: Path) -> dict | None:
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.debug(f"Unreadable jcode session {session_path}: {e}")
        return None
    return data if isinstance(data, dict) else None


def read_jcode_journal(session_path: Path) -> list[dict]:
    messages: list[dict] = []
    try:
        with open(_journal_path(session_path), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug(f"Skipping malformed jcode journal line: {line[:80]}")
                    continue
                if isinstance(entry, dict):
                    appended = entry.get("append_messages") or []
                    if isinstance(appended, list):
                        messages.extend(m for m in appended if isinstance(m, dict))
    except (OSError, UnicodeDecodeError):
        return []
    return messages


_MESSAGES_CACHE: dict[tuple[str, int, int, int, int], list[dict]] = {}
_MESSAGES_CACHE_MAX = 256


def _stat_pair(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
    except OSError:
        return 0, 0
    return st.st_mtime_ns, st.st_size


def read_jcode_messages(session_path: Path) -> list[dict]:
    key = (str(session_path), *_stat_pair(session_path), *_stat_pair(_journal_path(session_path)))
    cached = _MESSAGES_CACHE.get(key)
    if cached is not None:
        return list(cached)
    checkpoint = read_jcode_checkpoint(session_path) or {}
    base = checkpoint.get("messages") or []
    merged: list[dict] = [m for m in base if isinstance(m, dict)]
    seen = {m.get("id") for m in merged if m.get("id")}
    for message in read_jcode_journal(session_path):
        mid = message.get("id")
        if mid and mid in seen:
            continue
        merged.append(message)
        if mid:
            seen.add(mid)
    if len(_MESSAGES_CACHE) >= _MESSAGES_CACHE_MAX:
        _MESSAGES_CACHE.clear()
    _MESSAGES_CACHE[key] = merged
    return list(merged)


_HEADER_CACHE: dict[tuple[str, int, int], tuple[str | None, bool]] = {}
_HEADER_CACHE_MAX = 512


def _session_header(path: Path) -> tuple[str | None, bool]:
    try:
        st = path.stat()
    except OSError:
        return None, False
    key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _HEADER_CACHE.get(key)
    if cached is not None:
        return cached
    checkpoint = read_jcode_checkpoint(path)
    if checkpoint is None:
        result: tuple[str | None, bool] = (None, False)
    else:
        recorded = checkpoint.get("working_dir")
        result = (str(recorded) if recorded else None, bool(checkpoint.get("parent_id")))
    if len(_HEADER_CACHE) >= _HEADER_CACHE_MAX:
        _HEADER_CACHE.clear()
    _HEADER_CACHE[key] = result
    return result


def find_jcode_session_path(project: str, *, working_dir: str | None = None) -> Path | None:
    root = session_root()
    if not root.is_dir():
        return None
    targets = _candidate_cwds(project, working_dir)
    best: Path | None = None
    best_mtime = -1.0
    for path in root.glob("session_*.json"):
        recorded, is_child = _session_header(path)
        if recorded is None or is_child:
            continue
        try:
            recorded_path = Path(recorded)
        except (TypeError, ValueError):
            continue
        matched = recorded_path in targets
        if not matched:
            try:
                matched = recorded_path.resolve() in targets
            except (OSError, RuntimeError):
                matched = False
        if not matched:
            continue
        mtime = _activity_mtime(path)
        if mtime > best_mtime:
            best, best_mtime = path, mtime
    return best


def latest_jcode_session_id(project: str, *, working_dir: str | None = None) -> str | None:
    path = find_jcode_session_path(project, working_dir=working_dir)
    if path is None:
        return None
    checkpoint = read_jcode_checkpoint(path) or {}
    session_id = checkpoint.get("id")
    return str(session_id) if session_id else None


def is_jcode_session(project: str, *, working_dir: str | None = None) -> bool:
    path = find_jcode_session_path(project, working_dir=working_dir)
    if path is None:
        return False
    return (time.time() - _activity_mtime(path)) < _SESSION_FRESHNESS_SECONDS


def _text_blocks(message: dict) -> list[str]:
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return []
    return [
        str(b.get("text"))
        for b in blocks
        if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
    ]


_INJECTED_DISPLAY_ROLES = frozenset({"system", "background_task", "file_activity"})


def _is_system_injection(message: dict) -> bool:
    return message.get("display_role") in _INJECTED_DISPLAY_ROLES


def _wants_tool(message: dict) -> bool:
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return False
    return any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks)


def conversational_messages(messages: list[dict]) -> list[dict]:
    return [m for m in messages if not _is_system_injection(m)]


def extract_jcode_text(session_path: Path) -> list[str]:
    messages = conversational_messages(read_jcode_messages(session_path))
    last_user = -1
    for index, message in enumerate(messages):
        if message.get("role") == "user":
            last_user = index
    latest: list[str] = []
    for message in messages[last_user + 1:]:
        if message.get("role") != "assistant":
            continue
        text = _text_blocks(message)
        if text and not _wants_tool(message):
            latest = text
    return latest


def status_variant(status: object) -> str | None:
    if isinstance(status, str):
        return status.strip() or None
    if isinstance(status, dict) and len(status) == 1:
        key = next(iter(status))
        return str(key) if isinstance(key, str) else None
    return None


_TERMINAL_STATUSES = {"Crashed": "failed", "Error": "failed", "RateLimited": "failed", "Closed": "idle"}


def _terminal(status: object) -> str | None:
    variant = status_variant(status)
    return _TERMINAL_STATUSES.get(variant) if variant else None


def _turn_state(messages: list[dict]) -> AgentState:
    for message in reversed(messages):
        role = message.get("role")
        if role == "assistant":
            return AgentState.WORKING if _wants_tool(message) else AgentState.IDLE
        if role == "user":
            return AgentState.WORKING
    return AgentState.UNKNOWN


def detect_jcode_state(session_path: Path) -> AgentState:
    checkpoint = read_jcode_checkpoint(session_path) or {}
    if _terminal(checkpoint.get("status")) is not None:
        return AgentState.IDLE
    return _turn_state(conversational_messages(read_jcode_messages(session_path)))


def detect_jcode_full_state(session_path: Path) -> SessionState:
    checkpoint = read_jcode_checkpoint(session_path) or {}
    terminal = _terminal(checkpoint.get("status"))
    if terminal == "failed":
        return SessionState.FAILED
    if terminal == "idle":
        return SessionState.IDLE
    state = _turn_state(conversational_messages(read_jcode_messages(session_path)))
    if state == AgentState.WORKING:
        return SessionState.WORKING
    if state == AgentState.IDLE:
        return SessionState.IDLE
    return SessionState.UNKNOWN


def latest_jcode_model(session_path: Path) -> str | None:
    last_line = ""
    try:
        with open(_journal_path(session_path), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    last_line = line
    except (OSError, UnicodeDecodeError):
        return None
    if not last_line:
        return None
    try:
        entry = json.loads(last_line)
    except json.JSONDecodeError:
        return None
    meta = entry.get("meta") if isinstance(entry, dict) else None
    model = meta.get("model") if isinstance(meta, dict) else None
    return str(model) if model else None
