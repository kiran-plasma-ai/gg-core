"""Core extraction module.

Agent output extraction and state detection from tmux pane lines.
Uses gg-core cleaning for output, raw lines for state detection.
"""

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


def extract_agent_output(
    lines: list[str],
    agent: str = "kimi",
) -> list[CleanedLine]:
    """Extract agent output after the last user input marker.

    Args:
        lines: Raw lines from tmux capture
        agent: Agent type (kimi, coder, gemini, etc.)

    Returns:
        List of CleanedLine objects after last ✨ marker
    """
    cleaner = TmuxCleaner(agent)
    cleaned = cleaner.clean_batch(lines)

    last_input_idx = -1
    for i, line in enumerate(cleaned):
        if line.line_type == LineType.INPUT_MARKER:
            last_input_idx = i

    if last_input_idx >= 0:
        # There is at least one INPUT_MARKER in the capture.
        # Return only the lines that come *after* the last one.
        result_lines = [
            CleanedLine(
                original=c.original,
                cleaned=ANSI_ESCAPE.sub("", c.cleaned),
                line_type=c.line_type,
                agent=c.agent,
            )
            for c in cleaned[last_input_idx + 1 :]
        ]
    else:
        # No INPUT_MARKER at all — return all visible lines as a fallback.
        result_lines = [
            CleanedLine(
                original=c.original,
                cleaned=ANSI_ESCAPE.sub("", c.cleaned),
                line_type=c.line_type,
                agent=c.agent,
            )
            for c in cleaned
            if c.is_visible
        ]

    result_lines = _filter_styled_lines(result_lines)

    # Safety net: filter any CONTENT/CONTINUATION lines that appear after
    # the last input header.  This catches typing text that clean_batch's
    # state tracking might have missed (e.g. because an intermediate line
    # broke the filter_wrapped state).
    last_header_idx = -1
    for i, line in enumerate(result_lines):
        original = ANSI_ESCAPE.sub("", line.original)
        if _INPUT_HEADER_RE.match(original):
            last_header_idx = i

    if last_header_idx >= 0:
        result_lines = [
            CleanedLine(
                original=line.original,
                cleaned="",
                line_type=LineType.EMPTY,
                agent=line.agent,
            )
            if i > last_header_idx
            and line.line_type in (LineType.CONTENT, LineType.CONTINUATION)
            else line
            for i, line in enumerate(result_lines)
        ]

    return result_lines


_STYLE_RE = _re.compile(
    r"\x1b\[[0-9;]*[23]m"  # italic, dim
    r"|\x1b\[38;5;244m"  # grey color
)
_LEADING_RESET = _re.compile(r"^\x1b\[0m")


def _filter_styled_lines(
    lines: list[CleanedLine],
) -> list[CleanedLine]:
    """Remove styled (grey/italic/dim) lines that represent internal agent notes.

    Lines with ANSI italic (3), dim (2), or grey (38;5;244) codes are filtered out.
    Reset codes (0) at line start are ignored since they don't style the line itself.
    This removes grey italic "thinking" lines from voice output.
    """
    filtered = []
    for c in lines:
        original = _LEADING_RESET.sub("", c.original)
        if _STYLE_RE.search(original):
            continue
        filtered.append(c)
    return filtered


def extract_since_last_input(
    lines: list[str],
    agent: str = "kimi",
) -> list[str]:
    """Extract cleaned text after last user input marker.

    Args:
        lines: Raw lines from tmux capture
        agent: Agent type

    Returns:
        List of cleaned text lines (excludes prompt markers and styled lines)
    """
    cleaned = extract_agent_output(lines, agent)
    result = []
    for c in cleaned:
        if c.line_type == LineType.PROMPT_MARKER:
            continue
        if c.cleaned and c.is_visible:
            result.append(c.cleaned)
    return result


def get_latest_response(
    project: str,
    agent: str | None = None,
) -> list[str]:
    """Get the latest agent response for a project.

    Uses the structured transcript (kimi-code wire.jsonl or omp session
    JSONL) when available, otherwise falls back to tmux pane capture and
    cleaning.

    Args:
        project: Project name
        agent: Agent type. When None, the agent recorded for (or inferred
            from) the running session is used via ``resolve_agent``.

    Returns:
        List of response text strings
    """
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
            # The journal is batch-flushed (observed up to ~1 min after a
            # turn); until the assistant message lands, fall through to the
            # pane so the caller still sees the finished answer.

    # Fallback: tmux capture + cleaning
    from .tmux import get_tmux

    tmux = get_tmux()
    try:
        lines = tmux.capture_pane(project, lines=50)
    except (TmuxError, OSError) as e:
        logger.warning(f"Failed to capture pane for {project}: {e}")
        return []
    return extract_since_last_input(lines, normalized)


def detect_state_from_lines(lines: list[str]) -> AgentState:
    """Detect agent state from tmux pane lines.

    Strips ANSI first, then checks for spinners and tool calls.

    Args:
        lines: Raw lines from tmux capture

    Returns:
        AgentState: WORKING, IDLE, or UNKNOWN
    """
    if not lines:
        return AgentState.UNKNOWN

    state_check_window = 25
    recent = lines[-state_check_window:] if len(lines) >= state_check_window else lines
    stripped = [ANSI_ESCAPE.sub("", line) for line in recent]

    for line in stripped:
        if _STATE_SPINNER_RE.search(line):
            return AgentState.WORKING

    for line in stripped:
        if _STATE_TOOL_RE.search(line):
            return AgentState.WORKING

    return AgentState.IDLE


_STATE_SPINNER_RE = _re.compile(
    rf"[{''.join(_SPINNER_UNION)}]"  # Unicode braille spinners (union)
)
_STATE_TOOL_RE = _re.compile(
    r"\b(Used Shell|Used WriteFile|Used ReadFile|Used Edit|Used Grep|Used Glob|"
    r"Using Shell|Using WriteFile|Using ReadFile|Using Edit|Using Grep|Using Glob|"
    r"Tool:)"
)


def is_working_from_lines(lines: list[str]) -> bool:
    """Quick check if agent is currently working.

    Args:
        lines: Raw lines from tmux capture

    Returns:
        True if agent is working
    """
    return detect_state_from_lines(lines) == AgentState.WORKING


def is_idle_from_lines(lines: list[str]) -> bool:
    """Quick check if agent is idle.

    Args:
        lines: Raw lines from tmux capture

    Returns:
        True if agent is at prompt
    """
    return detect_state_from_lines(lines) == AgentState.IDLE


# Quota / usage-limit detection. kimi reports these as
# "[provider.auth_error] 403 You've reached your weekly (7-day) usage limit..."
# or "[provider.api_error] 403 You've reached your usage limit for this
# billing cycle..." — the `.*` between "your" and "usage limit" covers the
# "weekly (7-day)" / "monthly" qualifier, and the provider tag may be
# api_error or auth_error.
_QUOTA_PATTERNS: list[_re.Pattern[str]] = [
    _re.compile(r"usage limit for this billing cycle", _re.IGNORECASE),
    _re.compile(r"quota will be refreshed", _re.IGNORECASE),
    _re.compile(r"quota will reset", _re.IGNORECASE),
    _re.compile(r"you'?ve reached your .*usage limit", _re.IGNORECASE),
    _re.compile(r"\[provider\.[a-z_]*error\].*\b403\b", _re.IGNORECASE),
]


def detect_quota_error(lines: list[str]) -> str | None:
    """Detect provider quota or usage-limit errors in captured output.

    Args:
        lines: Raw lines from tmux capture or wire text.

    Returns:
        The first matching line if a quota error is found, otherwise None.
    """
    for line in lines:
        text = ANSI_ESCAPE.sub("", line)
        for pattern in _QUOTA_PATTERNS:
            if pattern.search(text):
                return text.strip()
    return None


def check_quota_error(lines: list[str]) -> None:
    """Raise QuotaExceeded if a quota error is present in the output.

    Args:
        lines: Raw lines from tmux capture or wire text.

    Raises:
        QuotaExceeded: If a quota/usage-limit error is detected.
    """
    match = detect_quota_error(lines)
    if match:
        raise QuotaExceeded(match)


def check_project_quota_error(project: str, lines: int = 200) -> None:
    """Capture a project pane and raise QuotaExceeded if quota error is found.

    This is a convenience wrapper for consumers that want to check the live
    session output without calling capture_pane themselves.

    Args:
        project: Project name.
        lines: Number of pane lines to capture.

    Raises:
        ValidationError: If the project name is invalid.
        QuotaExceeded: If a quota/usage-limit error is detected.
        TmuxError: If pane capture fails.
    """
    check_quota_error(capture_pane(project, lines=lines))


__all__ = [
    "AgentState",
    "CleanedLine",
    "LineType",
    "extract_agent_output",
    "extract_since_last_input",
    "get_latest_response",
    "detect_state_from_lines",
    "is_working_from_lines",
    "is_idle_from_lines",
    "detect_quota_error",
    "check_quota_error",
    "check_project_quota_error",
]
