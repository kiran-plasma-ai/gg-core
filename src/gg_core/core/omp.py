from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

from .._config import default_project_dir
from .._types import (
    AgentQuestion,
    AgentState,
    PendingQuestion,
    QuestionOption,
    SessionState,
)

logger = logging.getLogger(__name__)
_SESSION_FRESHNESS_SECONDS = 3600
_NON_DECISIVE_TYPES = frozenset({
    "title", "session", "model_change", "thinking_level_change", "service_tier_change",
    "model_usage", "title_change", "compaction", "branch_summary", "reset_boundary",
    "ttsr_injection", "credential_pin", "session_init", "mode_change", "label",
    "custom_message",
})


def _agent_home() -> Path:
    override = os.environ.get("PI_CODING_AGENT_DIR")
    return Path(override).expanduser() if override else Path.home() / ".omp" / "agent"


def _encode_cwd(cwd: Path) -> str:
    def rel(base: Path) -> str | None:
        try:
            return cwd.relative_to(base).as_posix().replace("/", "-")
        except ValueError:
            return None
    r = rel(Path.home())
    if r is not None:
        return f"-{r}"
    r = rel(Path(tempfile.gettempdir()))
    if r is not None:
        return f"-tmp-{r}"
    return "--" + cwd.as_posix().strip("/").replace("/", "-") + "--"


def _candidate_cwds(project: str, working_dir: str | None) -> list[Path]:
    raw = Path(working_dir) if working_dir else default_project_dir(project)
    out: list[Path] = []
    for p in (raw, Path(raw).resolve()):
        if p not in out:
            out.append(p)
    return out


def _session_bucket(project: str, working_dir: str | None) -> Path | None:
    sessions_root = _agent_home() / "sessions"
    if not sessions_root.is_dir():
        return None
    best: Path | None = None
    best_mtime = -1.0
    for cwd in _candidate_cwds(project, working_dir):
        bucket = sessions_root / _encode_cwd(cwd)
        if not bucket.is_dir():
            continue
        try:
            mtime = bucket.stat().st_mtime
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = bucket, mtime
    return best


def find_omp_session_path(project: str, *, working_dir: str | None = None) -> Path | None:
    bucket = _session_bucket(project, working_dir)
    if bucket is None:
        return None
    try:
        files = [f for f in bucket.iterdir() if f.is_file() and f.suffix == ".jsonl"]
    except OSError:
        return None
    if not files:
        return None
    try:
        return max(files, key=lambda f: f.stat().st_mtime)
    except OSError:
        return None


def is_omp_session(project: str, *, working_dir: str | None = None) -> bool:
    p = find_omp_session_path(project, working_dir=working_dir)
    if p is None:
        return False
    try:
        return (time.time() - p.stat().st_mtime) < _SESSION_FRESHNESS_SECONDS
    except OSError:
        return False


def read_omp_entries(session_path: Path) -> list[dict]:
    entries: list[dict] = []
    try:
        with open(session_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug(f"Skipping malformed omp entry: {line[:80]}")
                    continue
                if entry.get("type") == "title" and "id" not in entry:
                    continue
                entries.append(entry)
    except OSError as e:
        logger.warning(f"Failed to read omp session file: {e}")
    return entries


def _assistant_text(message: dict) -> list[str]:
    return [
        b.get("text", "")
        for b in message.get("content", [])
        if b.get("type") == "text" and b.get("text")
    ]


def extract_omp_text(session_path: Path) -> list[str]:
    entries = read_omp_entries(session_path)
    if not entries:
        return []
    last_user_idx = -1
    for i, entry in enumerate(entries):
        if entry.get("type") == "message" and entry.get("message", {}).get("role") == "user":
            last_user_idx = i
    start = last_user_idx if last_user_idx >= 0 else 0
    latest: list[str] = []
    for entry in entries[start:]:
        if entry.get("type") != "message":
            continue
        msg = entry.get("message", {})
        if msg.get("role") != "assistant":
            continue
        text = _assistant_text(msg)
        if text:
            latest = text
    return latest


def _state_of_entry(entry: dict) -> AgentState | None:
    t = entry.get("type")
    if t == "message":
        msg = entry.get("message", {})
        role = msg.get("role")
        if role in ("user", "toolResult", "bashExecution", "pythonExecution"):
            return AgentState.WORKING
        if role == "assistant":
            return AgentState.WORKING if msg.get("stopReason") == "toolUse" else AgentState.IDLE
        return None
    if t == "custom":
        ct = entry.get("customType")
        if ct == "tool_execution_start":
            return AgentState.WORKING
        if ct == "session_exit":
            return AgentState.IDLE
        return None
    if t in _NON_DECISIVE_TYPES:
        return None
    return None


def detect_omp_state(session_path: Path) -> AgentState:
    entries = read_omp_entries(session_path)
    if not entries:
        return AgentState.UNKNOWN
    for entry in reversed(entries):
        st = _state_of_entry(entry)
        if st is not None:
            return st
    return AgentState.UNKNOWN


def _omp_ask_calls(entries: list[dict]) -> list[dict]:
    calls = []
    for entry in entries:
        if entry.get("type") != "message":
            continue
        msg = entry.get("message", {})
        if msg.get("role") != "assistant":
            continue
        for block in msg.get("content", []):
            if block.get("type") == "toolCall" and block.get("name") == "ask":
                calls.append(block)
    return calls


def _omp_answered_call_ids(entries: list[dict]) -> set[str]:
    answered: set[str] = set()
    for entry in entries:
        if entry.get("type") != "message":
            continue
        msg = entry.get("message", {})
        if msg.get("role") == "toolResult" and msg.get("toolCallId"):
            answered.add(str(msg["toolCallId"]))
    return answered


def _omp_last_unanswered_ask(entries: list[dict]) -> dict | None:
    calls = _omp_ask_calls(entries)
    if not calls:
        return None
    latest = calls[-1]
    call_id = str(latest.get("id") or "")
    if not call_id or call_id in _omp_answered_call_ids(entries):
        return None
    return latest


def _omp_build_pending_question(call: dict) -> PendingQuestion | None:
    arguments = call.get("arguments")
    raw_questions = arguments.get("questions", []) if isinstance(arguments, dict) else []
    questions: list[AgentQuestion] = []
    for q in raw_questions:
        text = str(q.get("question") or q.get("header") or "").strip()
        options = [
            QuestionOption(label=str(o.get("label") or "").strip(), description=str(o.get("description") or "").strip())
            for o in q.get("options", [])
            if isinstance(o, dict) and str(o.get("label") or "").strip()
        ]
        questions.append(AgentQuestion(text=text, options=options))
    call_id = str(call.get("id") or "")
    if not questions or not call_id:
        return None
    return PendingQuestion(questions=questions, source="omp-session", call_id=call_id)


def find_omp_pending_question(session_path: Path) -> PendingQuestion | None:
    entries = read_omp_entries(session_path)
    if not entries:
        return None
    call = _omp_last_unanswered_ask(entries)
    return _omp_build_pending_question(call) if call is not None else None


def detect_omp_full_state(session_path: Path) -> SessionState:
    entries = read_omp_entries(session_path)
    if not entries:
        return SessionState.UNKNOWN
    for entry in reversed(entries):
        if entry.get("type") != "message":
            continue
        msg = entry.get("message", {})
        if msg.get("role") == "assistant" and msg.get("stopReason"):
            if msg.get("errorMessage"):
                return SessionState.FAILED
            break
    if _omp_last_unanswered_ask(entries) is not None:
        return SessionState.AWAITING_INPUT
    for entry in reversed(entries):
        st = _state_of_entry(entry)
        if st is None:
            continue
        return SessionState.WORKING if st == AgentState.WORKING else SessionState.IDLE
    return SessionState.UNKNOWN
