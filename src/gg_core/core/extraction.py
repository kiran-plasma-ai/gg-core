from __future__ import annotations

import logging
import re as _re

from .._config import ANSI_ESCAPE
from .._errors import QuotaExceeded, TmuxError
from .._types import AgentState
from ..cleaning import (
    _INPUT_HEADER_RE,
    _SPINNER_UNION,
    CleanedLine,
    LineType,
    TmuxCleaner,
)
from .tmux import capture_pane

logger = logging.getLogger(__name__)


def extract_agent_output(lines: list[str], agent: str = "kimi") -> list[CleanedLine]:
    cleaned = TmuxCleaner(agent).clean_batch(lines)
    last_input_idx = -1
    for i, line in enumerate(cleaned):
        if line.line_type == LineType.INPUT_MARKER:
            last_input_idx = i
    if last_input_idx >= 0:
        result_lines = [
            CleanedLine(c.original, ANSI_ESCAPE.sub("", c.cleaned), c.line_type, c.agent)
            for c in cleaned[last_input_idx + 1:]
        ]
    else:
        result_lines = [
            CleanedLine(c.original, ANSI_ESCAPE.sub("", c.cleaned), c.line_type, c.agent)
            for c in cleaned
            if c.is_visible
        ]
    result_lines = _filter_styled_lines(result_lines)
    last_header_idx = -1
    for i, line in enumerate(result_lines):
        if _INPUT_HEADER_RE.match(ANSI_ESCAPE.sub("", line.original)):
            last_header_idx = i
    if last_header_idx >= 0:
        result_lines = [
            CleanedLine(line.original, "", LineType.EMPTY, line.agent)
            if i > last_header_idx and line.line_type in (LineType.CONTENT, LineType.CONTINUATION)
            else line
            for i, line in enumerate(result_lines)
        ]
    return result_lines


_STYLE_RE = _re.compile(r"\x1b\[[0-9;]*[23]m|\x1b\[38;5;244m")
_LEADING_RESET = _re.compile(r"^\x1b\[0m")


def _filter_styled_lines(lines: list[CleanedLine]) -> list[CleanedLine]:
    filtered = []
    for c in lines:
        original = _LEADING_RESET.sub("", c.original)
        if _STYLE_RE.search(original):
            continue
        filtered.append(c)
    return filtered


def extract_since_last_input(lines: list[str], agent: str = "kimi") -> list[str]:
    result = []
    for c in extract_agent_output(lines, agent):
        if c.line_type == LineType.PROMPT_MARKER:
            continue
        if c.cleaned and c.is_visible:
            result.append(c.cleaned)
    return result


def get_latest_response(project: str, agent: str | None = None) -> list[str]:
    from .jcode import extract_jcode_text, find_jcode_session_path
    from .omp import extract_omp_text, find_omp_session_path
    from .session import resolve_agent
    from .validation import normalize_agent, validate_project
    from .wire import extract_wire_text, find_kimi_wire_path

    validate_project(project)
    normalized = normalize_agent(agent or resolve_agent(project))

    if normalized == "kimi":
        wire_path = find_kimi_wire_path(project)
        if wire_path is not None:
            try:
                return extract_wire_text(wire_path)
            except OSError as e:
                logger.warning(f"Wire read failed for {project}: {e}")

    if normalized == "omp":
        session_path = find_omp_session_path(project)
        if session_path is not None:
            try:
                return extract_omp_text(session_path)
            except OSError as e:
                logger.warning(f"omp session read failed for {project}: {e}")

    if normalized == "jcode":
        session_path = find_jcode_session_path(project)
        if session_path is not None:
            try:
                text = extract_jcode_text(session_path)
            except OSError as e:
                logger.warning(f"jcode session read failed for {project}: {e}")
            else:
                if text:
                    return text

    from .tmux import get_tmux
    tmux = get_tmux()
    try:
        lines = tmux.capture_pane(project, lines=50)
    except (TmuxError, OSError) as e:
        logger.warning(f"Failed to capture pane for {project}: {e}")
        return []
    return extract_since_last_input(lines, normalized)


def detect_state_from_lines(lines: list[str]) -> AgentState:
    if not lines:
        return AgentState.UNKNOWN
    window = 25
    recent = lines[-window:] if len(lines) >= window else lines
    stripped = [ANSI_ESCAPE.sub("", line) for line in recent]
    for line in stripped:
        if _STATE_SPINNER_RE.search(line):
            return AgentState.WORKING
    for line in stripped:
        if _STATE_TOOL_RE.search(line):
            return AgentState.WORKING
    return AgentState.IDLE


_STATE_SPINNER_RE = _re.compile(rf"[{''.join(_SPINNER_UNION)}]")
_STATE_TOOL_RE = _re.compile(
    r"\b(Used Shell|Used WriteFile|Used ReadFile|Used Edit|Used Grep|Used Glob|"
    r"Using Shell|Using WriteFile|Using ReadFile|Using Edit|Using Grep|Using Glob|Tool:)"
)


def is_working_from_lines(lines: list[str]) -> bool:
    return detect_state_from_lines(lines) == AgentState.WORKING


def is_idle_from_lines(lines: list[str]) -> bool:
    return detect_state_from_lines(lines) == AgentState.IDLE


_QUOTA_PATTERNS: list[_re.Pattern[str]] = [
    _re.compile(r"usage limit for this billing cycle", _re.IGNORECASE),
    _re.compile(r"quota will be refreshed", _re.IGNORECASE),
    _re.compile(r"quota will reset", _re.IGNORECASE),
    _re.compile(r"you'?ve reached your .*usage limit", _re.IGNORECASE),
    _re.compile(r"\[provider\.[a-z_]*error\].*\b403\b", _re.IGNORECASE),
]


def detect_quota_error(lines: list[str]) -> str | None:
    for line in lines:
        text = ANSI_ESCAPE.sub("", line)
        for pattern in _QUOTA_PATTERNS:
            if pattern.search(text):
                return text.strip()
    return None


def check_quota_error(lines: list[str]) -> None:
    match = detect_quota_error(lines)
    if match:
        raise QuotaExceeded(match)


def check_project_quota_error(project: str, lines: int = 200) -> None:
    check_quota_error(capture_pane(project, lines=lines))


__all__ = [
    "AgentState", "CleanedLine", "LineType",
    "extract_agent_output", "extract_since_last_input", "get_latest_response",
    "detect_state_from_lines", "is_working_from_lines", "is_idle_from_lines",
    "detect_quota_error", "check_quota_error", "check_project_quota_error",
]
