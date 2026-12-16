from __future__ import annotations

import logging
import time
from pathlib import Path

from .._errors import TmuxError, ValidationError
from .._types import AgentState, PendingQuestion, ProjectStatus, SessionState
from .extraction import detect_state_from_lines, get_latest_response
from .jcode import detect_jcode_full_state, find_jcode_session_path
from .omp import detect_omp_full_state, find_omp_pending_question, find_omp_session_path
from .session import detect_state, get_session_info, resolve_agent
from .tmux import capture_pane
from .validation import validate_project
from .wire import (
    detect_wire_full_state,
    find_kimi_wire_path,
    find_wire_pending_question,
)

logger = logging.getLogger(__name__)


def get_project_status(project: str, *, agent: str | None = None, include_response: bool = True) -> ProjectStatus:
    validate_project(project)
    info = get_session_info(project)
    resolved_agent = agent or resolve_agent(project)
    state = detect_state(project) if info.exists else AgentState.UNKNOWN
    latest_response: list[str] = []
    if include_response and info.exists:
        try:
            latest_response = get_latest_response(project, resolved_agent)
        except (TmuxError, OSError) as e:
            logger.warning(
                f"Failed to read latest response for {project}: {e}",
                extra={"project": project, "agent": resolved_agent},
            )
    return ProjectStatus(
        name=project, exists=info.exists, active=info.active, state=state,
        agent=resolved_agent, latest_response=latest_response,
        log_path=info.log_path, log_size=info.log_size,
        wire_path=find_kimi_wire_path(project),
    )


def get_projects_status(projects: list[str], *, include_response: bool = True) -> list[ProjectStatus]:
    results: list[ProjectStatus] = []
    for project in projects:
        try:
            results.append(get_project_status(project, include_response=include_response))
        except ValidationError as e:
            logger.warning(f"Skipping invalid project name {project!r}: {e}")
        except (TmuxError, OSError) as e:
            logger.warning(f"Skipping status for {project}: {e}", extra={"project": project})
    return results


def wait_for_state(project: str, state: AgentState, *, timeout: float | None = None, interval: float = 1.0) -> bool:
    validate_project(project)
    if interval <= 0:
        raise ValueError(f"interval must be positive, got {interval}")
    if timeout is not None and timeout < 0:
        raise ValueError(f"timeout must be non-negative, got {timeout}")
    start = time.monotonic()
    while True:
        if detect_state(project) == state:
            return True
        if timeout is not None and (time.monotonic() - start) >= timeout:
            return False
        time.sleep(interval)


def discover_projects(base_dir: Path | str | None = None, *, marker: str | None = None) -> list[str]:
    base_dir = Path.home() if base_dir is None else Path(base_dir)
    if not base_dir.is_dir():
        logger.warning(f" discover_projects: {base_dir} is not a directory")
        return []
    projects: list[str] = []
    for entry in base_dir.iterdir():
        if entry.is_dir() and not entry.name.startswith("."):
            try:
                if not any(entry.iterdir()):
                    continue
                if marker is not None and not (entry / marker).exists():
                    continue
                projects.append(entry.name)
            except OSError:
                continue
    projects.sort()
    return projects


_FALLBACK_TRANSCRIPT_MAX_AGE = 3600.0


def _is_fresh_transcript(path: Path) -> bool:
    try:
        return (time.time() - path.stat().st_mtime) < _FALLBACK_TRANSCRIPT_MAX_AGE
    except OSError:
        return False


def _project_transcript(project: str) -> tuple[str, Path] | None:
    agent = resolve_agent(project)
    primary: list[tuple[str, Path | None]] = []
    fallback: list[tuple[str, Path | None]] = []
    if agent == "kimi":
        primary.append(("wire", find_kimi_wire_path(project)))
        fallback.extend([("omp-session", find_omp_session_path(project)), ("jcode", find_jcode_session_path(project))])
    elif agent == "jcode":
        primary.append(("jcode", find_jcode_session_path(project)))
        fallback.extend([("omp-session", find_omp_session_path(project)), ("wire", find_kimi_wire_path(project))])
    elif agent == "omp":
        primary.append(("omp-session", find_omp_session_path(project)))
        fallback.extend([("wire", find_kimi_wire_path(project)), ("jcode", find_jcode_session_path(project))])
    else:
        fallback.extend([
            ("omp-session", find_omp_session_path(project)),
            ("wire", find_kimi_wire_path(project)),
            ("jcode", find_jcode_session_path(project)),
        ])
    for kind, path in primary:
        if path is not None and path.exists():
            return kind, path
    for kind, path in fallback:
        if path is not None and path.exists() and _is_fresh_transcript(path):
            return kind, path
    return None


def detect_full_state(project: str) -> SessionState:
    validate_project(project)
    agent = resolve_agent(project)
    if agent == "dsh":
        from .dsh import detect_dsh_full_state
        dsh_state = detect_dsh_full_state(project)
        if dsh_state != SessionState.UNKNOWN:
            return dsh_state
    transcript = _project_transcript(project)
    if transcript is not None:
        kind, path = transcript
        try:
            if kind == "wire":
                return detect_wire_full_state(path)
            if kind == "jcode":
                state = detect_jcode_full_state(path)
                if state == SessionState.FAILED:
                    return state
                try:
                    pane_state = detect_state_from_lines(capture_pane(project, lines=50))
                except Exception:
                    return state
                if pane_state == AgentState.WORKING:
                    return SessionState.WORKING
                if pane_state == AgentState.IDLE:
                    return SessionState.IDLE
                return state
            return detect_omp_full_state(path)
        except OSError:
            logger.debug("transcript unreadable for %s, using pane", project)
    try:
        lines = capture_pane(project, lines=50)
    except Exception:
        return SessionState.UNKNOWN
    pane_state = detect_state_from_lines(lines)
    if pane_state == AgentState.WORKING:
        return SessionState.WORKING
    if pane_state == AgentState.IDLE:
        return SessionState.IDLE
    return SessionState.UNKNOWN


def get_pending_question(project: str) -> PendingQuestion | None:
    validate_project(project)
    transcript = _project_transcript(project)
    if transcript is None:
        return None
    kind, path = transcript
    try:
        if kind == "wire":
            return find_wire_pending_question(path)
        if kind == "jcode":
            return None
        return find_omp_pending_question(path)
    except OSError:
        return None
