"""jcode session transcript extraction.

Reads jcode's structured session store instead of parsing the tmux TUI.
Used when a jcode session is detected as the running agent.

Storage layout::

    ~/.jcode/sessions/session_<name>_<epoch_ms>_<hash>.json
    ~/.jcode/sessions/session_<name>_<epoch_ms>_<hash>.journal.jsonl

The ``.json`` file is a checkpoint (id, ``working_dir``, ``status``,
``messages``); the ``.journal.jsonl`` sidecar holds append-only deltas with
``{"meta": {...}, "append_messages": [...]}`` lines. A TUI session keeps its
latest assistant reply in the journal until the next checkpoint, so the
readers here merge checkpoint + journal (deduped by message id).

Message shape (both files; verified against jcode 1.1.8 journals)::

    {"id": ..., "role": "user"|"assistant",
     "content": [{"type": "text"|"reasoning"|"tool_use"|"tool_result",
                  ...}, ...],
     "timestamp": ..., "display_role": "system" (injected rows only)}

A turn is persisted as alternating messages: ``assistant`` rows carrying
``reasoning`` + ``tool_use``, then ``user`` rows carrying ``tool_result``,
until the final ``assistant`` row with ``text`` (+``reasoning``). So a
trailing assistant message is only "idle" when it does NOT request a tool;
an assistant ``tool_use`` row means the turn continues (a build can run for
minutes).

``status`` is a unit string or a single-key dict: ``"Active"``,
``"Closed"``, ``{"Crashed": {"message": ...}}``, plus ``"Compacted"``,
``{"RateLimited": ...}`` and ``{"Error": ...}`` in the 1.1.8 enum.
Terminal statuses are ``Crashed``/``Error``/``RateLimited`` (failed) and
``Closed`` (idle); ``Active``/``Compacted`` fall back to message state.

Note: the journal appends per message (~50 ms apart); only the final
assistant reply can lag (observed ~1 min until the next persistence
checkpoint). Live WORKING/IDLE detection therefore uses the tmux pane for
``gg ps``-style polling; the transcript is authoritative for response text
and for ``gg ps`` evidence once the turn is persisted.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from .._types import AgentState, SessionState

logger = logging.getLogger(__name__)

#: How long a session may be untouched before it counts as stale.
_SESSION_FRESHNESS_SECONDS = 3600


def jcode_home() -> Path:
    """Return the jcode state directory (``JCODE_HOME`` overrides)."""
    override = os.environ.get("JCODE_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".jcode"


def session_root() -> Path:
    """Return the directory holding session checkpoints and journals."""
    return jcode_home() / "sessions"


def _candidate_cwds(project: str, working_dir: str | None) -> list[Path]:
    """Return candidate workspace paths for a project, canonicalized first."""
    raw = Path(working_dir) if working_dir else Path.home() / project
    candidates: list[Path] = []
    for path in (raw, Path(raw).resolve()):
        if path not in candidates:
            candidates.append(path)
    return candidates


def _journal_path(checkpoint: Path) -> Path:
    """Return the journal sidecar path for a checkpoint file."""
    return checkpoint.with_suffix(".journal.jsonl")


def _activity_mtime(checkpoint: Path) -> float:
    """Return the newest mtime of a checkpoint and its journal sidecar."""
    newest = 0.0
    for path in (checkpoint, _journal_path(checkpoint)):
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return newest


def read_jcode_checkpoint(session_path: Path) -> dict | None:
    """Read a jcode session checkpoint (``.json``), or None when unreadable."""
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.debug(f"Unreadable jcode session {session_path}: {e}")
        return None
    return data if isinstance(data, dict) else None


def read_jcode_journal(session_path: Path) -> list[dict]:
    """Read appended messages from the session's journal sidecar.

    Each journal line is ``{"meta": ..., "append_messages": [...]}``.
    Malformed lines are skipped; a missing journal yields an empty list.
    """
    journal = _journal_path(session_path)
    messages: list[dict] = []
    try:
        with open(journal, encoding="utf-8") as f:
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


#: Parsed conversation per (path, checkpoint stat, journal stat). Bots poll
#: ``get_latest_response``/``detect_full_state`` every ~2 s and the journal
#: grows with the conversation (real sample: 50 messages / 98 KB after
#: ~18 min, including tool results), so re-parsing it per poll is wasteful.
_MESSAGES_CACHE: dict[tuple[str, int, int, int, int], list[dict]] = {}
_MESSAGES_CACHE_MAX = 256


def _stat_pair(path: Path) -> tuple[int, int]:
    """Return (mtime_ns, size) for a file, or (0, 0) when missing."""
    try:
        stat = path.stat()
    except OSError:
        return 0, 0
    return stat.st_mtime_ns, stat.st_size


def read_jcode_messages(session_path: Path) -> list[dict]:
    """Return the full conversation for a session (checkpoint + journal).

    Messages are deduplicated by id, preserving order: the checkpoint first,
    then journal-appended messages. Entries without an id are kept as-is.
    Results are cached against both files' stat (mtime_ns + size), so an
    appended journal or rewritten checkpoint invalidates the cache. A shallow
    copy is returned so a caller cannot mutate the cached conversation.
    """
    ckpt_key = _stat_pair(session_path)
    journal_key = _stat_pair(_journal_path(session_path))
    key = (str(session_path), *ckpt_key, *journal_key)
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


#: Cache of (working_dir, is_swarm_child) per (path, mtime_ns, size).
#: Discovery runs on every ``detect_state``/``get_latest_response`` poll and
#: session checkpoints can carry large message arrays; re-parsing them all
#: each time is wasteful when only the header is needed.
_HEADER_CACHE: dict[tuple[str, int, int], tuple[str | None, bool]] = {}
_HEADER_CACHE_MAX = 512


def _session_header(path: Path) -> tuple[str | None, bool]:
    """Return (working_dir, is_swarm_child) for a checkpoint, cached by stat."""
    try:
        stat = path.stat()
    except OSError:
        return None, False
    key = (str(path), stat.st_mtime_ns, stat.st_size)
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


def find_jcode_session_path(
    project: str, *, working_dir: str | None = None
) -> Path | None:
    """Find the newest root jcode session for a project's workspace.

    Sessions are matched on their recorded ``working_dir`` (logical or
    resolved path), swarm child sessions (``parent_id`` set) are skipped, and
    the newest by checkpoint/journal mtime wins.

    Args:
        project: Project name (default workspace ``~/<project>``).
        working_dir: Optional absolute workspace path when it differs.

    Returns:
        Path to the session ``.json`` checkpoint, or None.
    """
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
                # Broken symlink / permission loop: not one of our workspaces.
                matched = False
        if not matched:
            continue
        mtime = _activity_mtime(path)
        if mtime > best_mtime:
            best, best_mtime = path, mtime
    return best


def latest_jcode_session_id(
    project: str, *, working_dir: str | None = None
) -> str | None:
    """Return the project's newest session id (for ``--resume``), if any."""
    path = find_jcode_session_path(project, working_dir=working_dir)
    if path is None:
        return None
    checkpoint = read_jcode_checkpoint(path) or {}
    session_id = checkpoint.get("id")
    return str(session_id) if session_id else None


def is_jcode_session(project: str, *, working_dir: str | None = None) -> bool:
    """Return True if a fresh jcode session transcript exists for a project."""
    path = find_jcode_session_path(project, working_dir=working_dir)
    if path is None:
        return False
    return (time.time() - _activity_mtime(path)) < _SESSION_FRESHNESS_SECONDS


def _text_blocks(message: dict) -> list[str]:
    """Return non-empty text blocks of a message (reasoning excluded)."""
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return []
    return [
        str(block.get("text"))
        for block in blocks
        if isinstance(block, dict)
        and block.get("type") == "text"
        and block.get("text")
    ]


#: display_role values that mark injected, non-conversational rows. jcode
#: emits user-visible prompts without a display_role and system reminders
#: with "system"; background/file activity rows are telemetry-ish and must
#: not flip the turn state to WORKING.
_INJECTED_DISPLAY_ROLES = frozenset({"system", "background_task", "file_activity"})


def _is_system_injection(message: dict) -> bool:
    """Return True for display-only injected messages (reminders, activity)."""
    return message.get("display_role") in _INJECTED_DISPLAY_ROLES


def _wants_tool(message: dict) -> bool:
    """Return True when an assistant message still requests a tool call.

    The turn continues while a ``tool_use`` block is the last conversational
    entry; the following ``tool_result`` arrives as a user-role message.
    """
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return False
    return any(
        isinstance(block, dict) and block.get("type") == "tool_use"
        for block in blocks
    )


def conversational_messages(messages: list[dict]) -> list[dict]:
    """Drop injected display-only messages from a conversation."""
    return [m for m in messages if not _is_system_injection(m)]


def extract_jcode_text(session_path: Path) -> list[str]:
    """Extract the latest assistant response text from a jcode session.

    Returns the text blocks of the final assistant message after the last
    user message, matching what the user sees as the turn's answer.
    """
    messages = conversational_messages(read_jcode_messages(session_path))
    last_user = -1
    for index, message in enumerate(messages):
        if message.get("role") == "user":
            last_user = index
    latest: list[str] = []
    for message in messages[last_user + 1 :]:
        if message.get("role") != "assistant":
            continue
        text = _text_blocks(message)
        # Narration that precedes a tool call is not the turn's answer.
        if text and not _wants_tool(message):
            latest = text
    return latest


def status_variant(status: object) -> str | None:
    """Return the jcode status variant name (``"Active"``, ``"Crashed"``…).

    jcode serialises unit variants as strings and struct variants as
    single-key dicts (``{"Crashed": {"message": ...}}``).
    """
    if isinstance(status, str):
        return status.strip() or None
    if isinstance(status, dict) and len(status) == 1:
        key = next(iter(status))
        return str(key) if isinstance(key, str) else None
    return None


#: Terminal statuses that are not "working" and need no message heuristic.
#: ``failed`` maps to SessionState.FAILED; ``idle`` to SessionState.IDLE.
_TERMINAL_STATUSES: dict[str, str] = {
    "Crashed": "failed",
    "Error": "failed",
    "RateLimited": "failed",
    "Closed": "idle",
}


def _terminal(status: object) -> str | None:
    """Return 'failed'/'idle' for a terminal jcode status, else None."""
    variant = status_variant(status)
    return _TERMINAL_STATUSES.get(variant) if variant else None


def _turn_state(messages: list[dict]) -> AgentState:
    """Turn state implied by the newest conversational message."""
    for message in reversed(messages):
        role = message.get("role")
        if role == "assistant":
            return AgentState.WORKING if _wants_tool(message) else AgentState.IDLE
        if role == "user":
            return AgentState.WORKING
    return AgentState.UNKNOWN


def detect_jcode_state(session_path: Path) -> AgentState:
    """Return the turn state encoded in a jcode session transcript.

    An assistant message is the last conversational entry once a turn
    completed; a trailing user message means the agent has not answered.
    A crashed session is not working.
    """
    checkpoint = read_jcode_checkpoint(session_path) or {}
    if _terminal(checkpoint.get("status")) is not None:
        return AgentState.IDLE
    messages = conversational_messages(read_jcode_messages(session_path))
    return _turn_state(messages)


def detect_jcode_full_state(session_path: Path) -> SessionState:
    """Evidence-based session state for ``gg ps``.

    Only ``working``, ``idle`` and ``failed`` can be derived; jcode's TUI
    approvals are not readable, so this never reports ``awaiting_input``.
    """
    checkpoint = read_jcode_checkpoint(session_path) or {}
    terminal = _terminal(checkpoint.get("status"))
    if terminal == "failed":
        return SessionState.FAILED
    if terminal == "idle":
        return SessionState.IDLE
    messages = conversational_messages(read_jcode_messages(session_path))
    state = _turn_state(messages)
    if state == AgentState.WORKING:
        return SessionState.WORKING
    if state == AgentState.IDLE:
        return SessionState.IDLE
    return SessionState.UNKNOWN


def latest_jcode_model(session_path: Path) -> str | None:
    """Model the session last ran with, as recorded in the journal meta.

    jcode appends ``{"meta": {... "model": ..., "provider_key": ...},
    "append_messages": [...]}`` per persistence flush; the newest line is the
    active turn's model. Returns None when no journal/meta/model is available.
    """
    journal = _journal_path(session_path)
    last_line = ""
    try:
        with open(journal, encoding="utf-8") as f:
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
