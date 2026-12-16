from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class AgentState(Enum):
    WORKING = "working"
    IDLE = "idle"
    UNKNOWN = "unknown"


class SessionState(str, Enum):
    WORKING = "working"
    IDLE = "idle"
    AWAITING_INPUT = "awaiting_input"
    FAILED = "failed"
    UNKNOWN = "unknown"


@dataclass
class QuestionOption:
    label: str
    description: str = ""


@dataclass
class AgentQuestion:
    text: str
    options: list[QuestionOption]


@dataclass
class PendingQuestion:
    questions: list[AgentQuestion]
    source: str
    call_id: str


@dataclass
class SessionInfo:
    name: str
    exists: bool
    active: bool
    log_path: Path
    log_size: int | None = None


@dataclass
class ProjectStatus:
    name: str
    exists: bool
    active: bool
    state: AgentState
    agent: str
    latest_response: list[str]
    log_path: Path
    log_size: int | None = None
    wire_path: Path | None = None
