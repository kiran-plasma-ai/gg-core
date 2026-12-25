from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .._config import default_project_dir
from .._types import SessionState

logger = logging.getLogger(__name__)
_SAFE_CHAR = re.compile(r"[A-Za-z0-9._-]")
_MAX_PROJECT_KEY = 251


@dataclass(frozen=True)
class DshTui:
    pid: int
    session_id: str
    cwd: str
    socket_path: str
    started_at: int | None = None


@dataclass(frozen=True)
class DshSession:
    session_id: str
    path: Path
    last_prompt_at: int | None = None
    created_at: int | None = None
    cwd: str | None = None
    agent_preset: str | None = None
    has_projection: bool = False
    mtime_ns: int = 0


def dsh_home() -> Path:
    override = os.environ.get("DSH_HOME")
    return Path(override) if override else Path.home() / ".dsh"


def project_dir(project: str) -> Path:
    return default_project_dir(project)


def _project_dirs(project: str) -> list[Path]:
    logical = project_dir(project)
    directories = [logical]
    try:
        resolved = logical.resolve()
    except OSError:
        resolved = logical
    if resolved != logical:
        directories.append(resolved)
    return directories


def _utf16_units(text: str) -> list[int]:
    encoded = text.encode("utf-16-le")
    return [int.from_bytes(encoded[i:i + 2], "little") for i in range(0, len(encoded), 2)]


def project_key(cwd: str) -> str:
    parts: list[str] = []
    separator = False
    for cu in _utf16_units(cwd):
        char = chr(cu)
        if char in "/\\:":
            if not separator:
                parts.append("-")
            separator = True
        elif char != "~" and _SAFE_CHAR.fullmatch(char):
            parts.append(char)
            separator = False
        else:
            parts.append(f"~{cu:04X}")
            separator = False
    readable = "".join(parts).lstrip("-") or "root"
    return f"--{readable[:_MAX_PROJECT_KEY]}--"


def session_root() -> Path:
    override = os.environ.get("DSH_TUI_SESSION_ROOT")
    return Path(override) if override else dsh_home() / "sessions"


def projection_path(session_id: str) -> Path:
    return dsh_home() / "storages" / "session_projcache" / "sessions" / f"{session_id}.json"


def read_projection(session_id: str) -> dict[str, Any] | None:
    try:
        data = json.loads(projection_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    record = data.get("record")
    if not isinstance(record, dict):
        return None
    rows = record.get("rows")
    if not isinstance(rows, dict):
        return None
    values: dict[str, Any] = {}
    for key, row in rows.items():
        if isinstance(row, dict) and "val" in row:
            values[key] = row["val"]
    identity = record.get("identity")
    if isinstance(identity, dict):
        values["_identity"] = identity
    return values


def _directory_mtime_ns(path: Path) -> int:
    newest = 0
    try:
        for child in path.iterdir():
            if not child.is_file():
                continue
            try:
                newest = max(newest, child.stat().st_mtime_ns)
            except OSError:
                continue
    except OSError:
        return 0
    return newest


def _session_from_dir(path: Path) -> DshSession | None:
    rows = read_projection(path.name)
    last_prompt_at: int | None = None
    created_at: int | None = None
    session_cwd: str | None = None
    agent_preset: str | None = None
    if rows is not None:
        metadata = rows.get("sessionListMetadata")
        if isinstance(metadata, dict):
            raw = metadata.get("lastPromptAt")
            if isinstance(raw, (int, float)):
                last_prompt_at = int(raw)
        identity = rows.get("_identity")
        if isinstance(identity, dict):
            raw_created = identity.get("createdAt")
            if isinstance(raw_created, (int, float)):
                created_at = int(raw_created)
            raw_cwd = identity.get("cwd")
            session_cwd = raw_cwd if isinstance(raw_cwd, str) else None
        preset = rows.get("agentPreset")
        agent_preset = preset if isinstance(preset, str) else None
    return DshSession(
        session_id=path.name, path=path, last_prompt_at=last_prompt_at,
        created_at=created_at, cwd=session_cwd, agent_preset=agent_preset,
        has_projection=rows is not None, mtime_ns=_directory_mtime_ns(path),
    )


def candidate_sessions(project: str) -> list[DshSession]:
    root = session_root()
    seen: set[str] = set()
    sessions: list[DshSession] = []
    targets: set[str] = set()
    for cwd in _project_dirs(project):
        targets.add(str(cwd))
        targets.add(os.path.realpath(str(cwd)))
    for cwd in _project_dirs(project):
        directory = root / project_key(str(cwd))
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir() or entry.name in seen:
                continue
            seen.add(entry.name)
            if entry.name.startswith("session-"):
                continue
            session = _session_from_dir(entry)
            if session is None:
                continue
            if session.has_projection and session.agent_preset is None:
                continue
            if session.cwd and os.path.realpath(session.cwd) not in targets:
                continue
            sessions.append(session)
    sessions.sort(key=lambda i: (max(i.last_prompt_at or 0, i.created_at or 0), i.mtime_ns), reverse=True)
    return sessions


def latest_dsh_session_id(project: str) -> str | None:
    sessions = candidate_sessions(project)
    return sessions[0].session_id if sessions else None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _servers_path() -> Path:
    return Path.home() / ".dsh-tui" / "inject" / "servers.json"


def live_tui(project: str) -> DshTui | None:
    try:
        data = json.loads(_servers_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    targets: set[str] = set()
    for directory in _project_dirs(project):
        targets.add(str(directory))
        try:
            targets.add(str(directory.resolve()))
        except OSError:
            continue
    best: DshTui | None = None
    for entry in data:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        session_id = entry.get("sessionId")
        cwd = entry.get("cwd")
        socket_path = entry.get("socketPath")
        if (
            not isinstance(pid, int) or not isinstance(session_id, str)
            or not isinstance(cwd, str) or not isinstance(socket_path, str)
            or not _pid_alive(pid)
        ):
            continue
        try:
            resolved_cwd = str(Path(cwd).resolve())
        except OSError:
            resolved_cwd = cwd
        if cwd not in targets and resolved_cwd not in targets:
            continue
        started_at = entry.get("startedAt")
        candidate = DshTui(
            pid=pid, session_id=session_id, cwd=cwd, socket_path=socket_path,
            started_at=started_at if isinstance(started_at, int) else None,
        )
        if best is None or (candidate.started_at or 0) > (best.started_at or 0):
            best = candidate
    return best


def detect_dsh_full_state(project: str) -> SessionState:
    tui = live_tui(project)
    session_id = tui.session_id if tui is not None else latest_dsh_session_id(project)
    if session_id is None:
        return SessionState.UNKNOWN
    rows = read_projection(session_id)
    if rows is None:
        return SessionState.UNKNOWN
    phase: str | None = None
    activity = rows.get("workingActivity")
    if isinstance(activity, dict):
        tracker = activity.get("tracker")
        if isinstance(tracker, dict):
            raw_phase = tracker.get("phase")
            phase = raw_phase if isinstance(raw_phase, str) else None
    boundary = rows.get("turnBoundary")
    open_turn = isinstance(boundary, dict) and boundary.get("openTurnStartSeq") is not None
    if open_turn or phase in ("thinking", "tool"):
        return SessionState.WORKING
    if phase in ("idle", "done"):
        return SessionState.IDLE
    return SessionState.UNKNOWN
