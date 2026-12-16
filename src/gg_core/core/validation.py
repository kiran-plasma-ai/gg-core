from __future__ import annotations

import re

import libtmux

from .._config import DEFAULT_AGENT, MAX_PROJECT_NAME_LENGTH, VALID_PROJECT_PATTERN
from .._errors import ValidationError

AGENT_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bdsh\b|dsh-tui", re.I), "dsh"),
    (re.compile(r"\bjcode\b", re.I), "jcode"),
    (re.compile(r"\bomp\b|oh-my-pi", re.I), "omp"),
    (re.compile(r"kimi", re.I), "kimi"),
    (re.compile(r"coder", re.I), "coder"),
    (re.compile(r"grok", re.I), "grok"),
    (re.compile(r"gemini", re.I), "gemini"),
    (re.compile(r"minimax", re.I), "minimax"),
    (re.compile(r"opencode", re.I), "opencode"),
]

_VALID_AGENTS = frozenset({
    "dsh", "jcode", "omp", "kimi", "coder", "grok", "minimax", "gemini", "opencode", "custom",
})


def validate_project(name: str) -> None:
    if not name:
        raise ValidationError("Project name cannot be empty")
    if len(name) > MAX_PROJECT_NAME_LENGTH:
        raise ValidationError(f"Project name too long (max {MAX_PROJECT_NAME_LENGTH})")
    if not re.match(VALID_PROJECT_PATTERN, name):
        raise ValidationError(
            f"Invalid project name: {name!r}. "
            "Use only letters, numbers, underscores, and hyphens. "
            "Must start with a letter or number."
        )


def match_agent_in_window(window_name: str) -> str | None:
    for pattern, agent in AGENT_PATTERNS:
        if pattern.search(window_name):
            return agent
    return None


def infer_agent_from_window(window_name: str) -> str:
    return match_agent_in_window(window_name) or DEFAULT_AGENT


def window_agent_hint(session_name: str) -> str | None:
    try:
        server = libtmux.Server()
        for s in server.sessions:
            if s.session_name == session_name:
                if s.active_window and s.active_window.name:
                    return match_agent_in_window(s.active_window.name)
                break
    except Exception:
        pass
    return None


def infer_agent(session_name: str) -> str:
    hint = window_agent_hint(session_name)
    if hint:
        return hint
    name_lower = session_name.lower()
    for pattern, agent in AGENT_PATTERNS:
        if pattern.match(name_lower):
            return agent
    return DEFAULT_AGENT


_AGENT_ALIASES: dict[str, str] = {
    "dsh": "dsh", "dsh-tui": "dsh", "dsh_tui": "dsh", "dst": "dsh",
    "jcode": "jcode",
    "omp": "omp", "oh-my-pi": "omp", "oh_my_pi": "omp",
    "kimi": "kimi", "kimi-cli": "kimi", "kimi-for-coding": "kimi",
    "coder": "coder", "coder.rs": "coder", "coder-rs": "coder",
    "grok": "grok", "grok-2": "grok", "grok-3": "grok",
    "gemini": "gemini", "gemini-pro": "gemini", "gemini-2": "gemini",
    "minimax": "minimax", "minimax-chat": "minimax",
    "opencode": "opencode", "open-code": "opencode",
}


def normalize_agent(agent: str) -> str:
    if not agent:
        return ""
    agent_lower = agent.lower().strip()
    if agent_lower in _AGENT_ALIASES:
        return _AGENT_ALIASES[agent_lower]
    for pattern, result in AGENT_PATTERNS:
        if pattern.match(agent_lower):
            return result
    return agent_lower


def validate_agent(agent: str) -> str:
    normalized = normalize_agent(agent)
    if not normalized or normalized not in _VALID_AGENTS:
        valid = ", ".join(sorted(_VALID_AGENTS))
        raise ValidationError(f"Unknown agent: {agent!r}. Valid agents: {valid}")
    return normalized
