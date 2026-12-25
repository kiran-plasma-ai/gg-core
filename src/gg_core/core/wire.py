from __future__ import annotations

import hashlib
import json
import logging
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


def _get_working_dir_hash(working_dir: str) -> str:
    return hashlib.sha256(working_dir.encode()).hexdigest()[:12]


def find_kimi_wire_path(project: str, *, working_dir: str | None = None) -> Path | None:
    home = str(Path.home())
    project_dir = Path(working_dir) if working_dir else default_project_dir(project)
    wd_hash = _get_working_dir_hash(str(project_dir))
    base = Path(home) / ".kimi-code" / "sessions"
    if not base.exists():
        return None
    try:
        candidates = [d for d in base.iterdir() if d.is_dir() and d.name.endswith(f"_{wd_hash}")]
    except OSError:
        return None
    if not candidates:
        return None
    sessions_dir = candidates[0]
    session_dirs = [d for d in sessions_dir.iterdir() if d.is_dir()]
    if not session_dirs:
        return None
    latest = max(session_dirs, key=lambda d: d.stat().st_mtime)
    wire = latest / "agents" / "main" / "wire.jsonl"
    return wire if wire.exists() else None


def is_kimi_code_session(project: str) -> bool:
    p = find_kimi_wire_path(project)
    if p is None:
        return False
    try:
        return time.time() - p.stat().st_mtime < 3600
    except OSError:
        return False


def read_wire_events(wire_path: Path) -> list[dict]:
    events: list[dict] = []
    try:
        with open(wire_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    logger.debug(f"Skipping malformed wire line: {line[:80]}")
    except OSError as e:
        logger.warning(f"Failed to read wire.jsonl: {e}")
    return events


def extract_wire_text(wire_path: Path) -> list[str]:
    events = read_wire_events(wire_path)
    if not events:
        return []
    last_user_idx = -1
    for i, event in enumerate(events):
        t = event.get("type")
        if t == "context.append_message" and event.get("message", {}).get("role") == "user" or t == "turn.prompt":
            last_user_idx = i
    start_idx = last_user_idx if last_user_idx >= 0 else 0
    live_parts: list[str] = []
    finalized: list[str] = []
    for event in events[start_idx:]:
        t = event.get("type")
        if t == "context.append_loop_event":
            evt = event.get("event", {})
            if evt.get("type") == "content.part":
                part = evt.get("part", {})
                if part.get("type") == "text":
                    text = part.get("text", "")
                    if text:
                        live_parts.append(text)
        elif t == "context.append_message":
            msg = event.get("message", {})
            if msg.get("role") == "assistant":
                for item in msg.get("content", []):
                    if item.get("type") == "text":
                        text = item.get("text", "")
                        if text:
                            finalized.append(text)
    return finalized if finalized else live_parts


def detect_wire_state(wire_path: Path) -> AgentState:
    events = read_wire_events(wire_path)
    if not events:
        return AgentState.UNKNOWN
    step_events = []
    for event in reversed(events):
        if event.get("type") != "context.append_loop_event":
            continue
        evt = event.get("event", {})
        et = evt.get("type")
        if et in ("step.begin", "step.end"):
            step_events.append((et, evt.get("uuid")))
    if not step_events:
        return AgentState.IDLE
    seen: set[str] = set()
    for et, uuid in step_events:
        if uuid in seen:
            continue
        seen.add(uuid)
        if et == "step.begin":
            return AgentState.WORKING
        if et == "step.end":
            return AgentState.IDLE
    return AgentState.IDLE


def _wire_answered_call_ids(events: list[dict]) -> set[str]:
    answered: set[str] = set()
    for event in events:
        if event.get("type") != "context.append_loop_event":
            continue
        evt = event.get("event", {})
        if evt.get("type") == "tool.result":
            for cid in (evt.get("toolCallId"), evt.get("parentUuid")):
                if cid:
                    answered.add(str(cid))
    return answered


def _wire_ask_calls(events: list[dict]) -> list[dict]:
    calls = []
    for event in events:
        if event.get("type") != "context.append_loop_event":
            continue
        evt = event.get("event", {})
        if evt.get("type") == "tool.call" and evt.get("name") == "AskUserQuestion":
            calls.append(evt)
    return calls


def _wire_last_unanswered_ask(events: list[dict]) -> dict | None:
    calls = _wire_ask_calls(events)
    if not calls:
        return None
    latest = calls[-1]
    call_id = str(latest.get("uuid") or latest.get("toolCallId") or "")
    if not call_id or call_id in _wire_answered_call_ids(events):
        return None
    return latest


def _build_pending_question(call: dict, source: str) -> PendingQuestion | None:
    args = call.get("args") or call.get("arguments") or {}
    raw_questions = args.get("questions", []) if isinstance(args, dict) else []
    questions: list[AgentQuestion] = []
    for q in raw_questions:
        text = str(q.get("question") or q.get("header") or "").strip()
        options = [
            QuestionOption(label=str(o.get("label") or "").strip(), description=str(o.get("description") or "").strip())
            for o in q.get("options", [])
            if isinstance(o, dict) and str(o.get("label") or "").strip()
        ]
        questions.append(AgentQuestion(text=text, options=options))
    call_id = str(call.get("uuid") or call.get("id") or call.get("toolCallId") or "")
    if not questions or not call_id:
        return None
    return PendingQuestion(questions=questions, source=source, call_id=call_id)


def find_wire_pending_question(wire_path: Path) -> PendingQuestion | None:
    events = read_wire_events(wire_path)
    if not events:
        return None
    call = _wire_last_unanswered_ask(events)
    return _build_pending_question(call, "wire") if call is not None else None


def detect_wire_full_state(wire_path: Path) -> SessionState:
    events = read_wire_events(wire_path)
    if not events:
        return SessionState.UNKNOWN
    for event in reversed(events):
        if event.get("type") == "turn.ended":
            if event.get("reason") == "failed":
                return SessionState.FAILED
            break
    if _wire_last_unanswered_ask(events) is not None:
        return SessionState.AWAITING_INPUT
    last_step_idx = -1
    last_step_type = ""
    for idx, event in enumerate(events):
        if event.get("type") != "context.append_loop_event":
            continue
        evt = event.get("event", {})
        if evt.get("type") in ("step.begin", "step.end"):
            last_step_idx, last_step_type = idx, evt["type"]
    if last_step_idx >= 0:
        if last_step_type == "step.begin":
            return SessionState.WORKING
        for event in events[last_step_idx + 1:]:
            if event.get("type") == "turn.prompt":
                items = event.get("input") or []
                first = items[0].get("text") if items else None
                if first is not None and not str(first).lstrip().startswith("<system"):
                    return SessionState.WORKING
            elif event.get("type") == "context.append_message" and event.get("message", {}).get("role") == "user":
                content = event.get("message", {}).get("content") or []
                first = content[0].get("text") if content else None
                if first is not None and not str(first).lstrip().startswith("<system"):
                    return SessionState.WORKING
        return SessionState.IDLE
    return SessionState.IDLE
