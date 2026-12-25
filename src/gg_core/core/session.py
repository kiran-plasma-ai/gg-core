from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tmux import Tmux

from .._config import (
    ANSI_ESCAPE,
    DATA_DIR,
    DEFAULT_AGENT,
    LOG_DIR,
    LOG_PREFIX,
    SYSTEMD_SERVICE_TEMPLATE,
    TIMEOUT_DEFAULT,
    TIMEOUT_SYSTEMD,
    TIMEOUT_TMUX,
    WAIT_FOR_INTERVAL,
    WAIT_FOR_SESSION_INTERVAL,
    WAIT_FOR_TIMEOUT,
    default_project_dir,
    get_agent_command,
    projects_root,
)
from .._errors import (
    SessionError,
    SessionExists,
    SessionNotFound,
    TmuxError,
    ValidationError,
)
from .._types import AgentState, SessionInfo
from .dsh import latest_dsh_session_id as dsh_latest_session_id
from .dsh import live_tui as dsh_live_tui
from .extraction import detect_state_from_lines
from .jcode import latest_jcode_session_id as jcode_latest_session_id
from .tmux import capture_pane, get_tmux, paste_text, send_enter
from .validation import infer_agent, validate_agent, validate_project

logger = logging.getLogger(__name__)


def _use_direct_tmux() -> bool:
    return sys.platform == "darwin"


_AGENT_MARKER_SUFFIX = ".agent"


def agent_marker_path(project: str) -> Path:
    return LOG_DIR / f"{LOG_PREFIX}{project}{_AGENT_MARKER_SUFFIX}"


def record_agent(project: str, agent: str) -> None:
    try:
        agent_marker_path(project).write_text(agent, encoding="utf-8")
    except OSError as e:
        logger.debug(f"Could not record agent for {project}: {e}")


def recorded_agent(project: str) -> str | None:
    try:
        agent = agent_marker_path(project).read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return agent or None


def _clear_recorded_agent(project: str) -> None:
    try:
        agent_marker_path(project).unlink(missing_ok=True)
    except OSError as e:
        logger.debug(f"Could not clear agent marker for {project}: {e}")


def resolve_agent(project: str) -> str:
    validate_project(project)
    return recorded_agent(project) or infer_agent(project)


_AGENT_PREF_DIRNAME = "agent-prefs"


def agent_pref_path(project: str) -> Path:
    validate_project(project)
    return DATA_DIR / _AGENT_PREF_DIRNAME / f"{project}.agent"


def set_agent_preference(project: str, agent: str) -> None:
    agent = validate_agent(agent)
    try:
        path = agent_pref_path(project)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(agent, encoding="utf-8")
    except OSError as e:
        logger.debug(f"Could not record agent preference for {project}: {e}")


def agent_preference(project: str) -> str | None:
    try:
        agent = agent_pref_path(project).read_text(encoding="utf-8").strip().lower()
    except (OSError, UnicodeDecodeError):
        return None
    return agent or None


def resolve_project_agent(project: str, explicit: str | None = None) -> str:
    validate_project(project)
    if explicit:
        return validate_agent(explicit)
    preference = agent_preference(project)
    if preference:
        try:
            return validate_agent(preference)
        except ValidationError as e:
            logger.warning(f"Ignoring invalid agent preference for {project}: {e}")
    return DEFAULT_AGENT


def _has_yolo_flag(cmd: str) -> bool:
    try:
        args = shlex.split(cmd)
        return any(arg in ("--yolo", "-y", "--yes") for arg in args)
    except ValueError:
        return "--yolo" in cmd


def _pinned_agent_cmd(text: str) -> str | None:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        match = re.search(r"\bAGENT_CMD=(\S.*)$", stripped)
        if match:
            return match.group(1).strip()
    return None


def _build_agent_command(project: str, agent: str, *, model: str | None = None, yolo: bool = False, auto: bool = False) -> str:
    agent_cmd = get_agent_command(agent, project, model=model, auto=auto)
    if not agent_cmd:
        raise SessionError(f"No command configured for agent: {agent}")
    if agent == "dsh":
        session_id = dsh_latest_session_id(project)
        if session_id is not None:
            parts = shlex.split(agent_cmd)
            has_resume = any(
                part in ("--resume", "-c", "--continue") or part.startswith("--resume=")
                for part in parts
            )
            if not has_resume:
                agent_cmd += f" --resume {shlex.quote(session_id)}"
        if yolo or auto:
            logger.warning(
                "dsh has no --yolo/--auto flag; ignoring it "
                "(use /permission inside dsh-tui)"
            )
    elif agent == "jcode":
        session_id = jcode_latest_session_id(project)
        if session_id is not None:
            parts = shlex.split(agent_cmd)
            if not any(part.startswith("--resume") for part in parts):
                agent_cmd += f" --resume {shlex.quote(session_id)}"
        if yolo or auto:
            logger.warning(
                "jcode has no --yolo/--auto flag; ignoring it "
                "(jcode manages approvals itself)"
            )
    elif yolo and not _has_yolo_flag(agent_cmd):
        agent_cmd += " --yolo"
    return agent_cmd


def _darwin_env() -> dict[str, str]:
    existing = os.environ.get("PATH", "").split(os.pathsep)
    priority = [
        "/opt/homebrew/bin",
        str(Path.home() / ".local" / "bin"),
        str(Path.home() / ".kimi-code" / "bin"),
        str(Path.home() / ".bun" / "bin"),
        *existing,
        "/usr/local/bin",
    ]
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join(dict.fromkeys(p for p in priority if p))
    return env


def _start_session_darwin(project: str, agent_cmd: str, tmux: Tmux, session_dir: Path | None = None) -> None:
    env = _darwin_env()
    project_dir = str(default_project_dir(project))
    run_dir = str(session_dir) if session_dir is not None else project_dir
    run_cmd(["mkdir", "-p", run_dir], check=True, env=env)
    run_cmd(["tmux", "kill-session", "-t", project], check=False, env=env)
    run_cmd(
        [
            "tmux", "new-session", "-d", "-s", project, "-c", run_dir,
            "-e", f"PATH={env['PATH']}", agent_cmd,
        ],
        timeout=TIMEOUT_SYSTEMD, check=True, env=env,
    )
    if not wait_for(lambda: tmux.has_session(project), timeout=WAIT_FOR_TIMEOUT, interval=WAIT_FOR_SESSION_INTERVAL):
        raise SessionError(f"Tmux session for '{project}' did not start. Agent command: {agent_cmd}")
    time.sleep(0.5)
    if not tmux.has_session(project):
        raise SessionError(
            f"Tmux session for '{project}' exited immediately. Agent command: {agent_cmd}."
        )


def _stop_session_darwin(project: str) -> None:
    ok, _, err = run_cmd(
        ["tmux", "kill-session", "-t", project],
        timeout=TIMEOUT_TMUX, check=False, env=_darwin_env(),
    )
    if not ok:
        raise SessionError(f"Failed to stop tmux session '{project}': {err}")


def run_cmd(cmd: list[str], timeout: int = TIMEOUT_DEFAULT, check: bool = False, *, env: dict[str, str] | None = None) -> tuple[bool, str, str]:
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            shell=False, check=False, env=env,
        )
        success = result.returncode == 0
        if check and not success:
            raise SessionError(f"Command failed: {' '.join(cmd)}\nstderr: {result.stderr}")
        return success, result.stdout, result.stderr
    except subprocess.TimeoutExpired as e:
        logger.error(f"Command timed out: {' '.join(cmd)}")
        if check:
            raise SessionError(f"Command timed out: {' '.join(cmd)}") from e
        return False, "", "Timeout"
    except FileNotFoundError as e:
        if check:
            raise SessionError(f"Command not found: {cmd[0]}") from e
        return False, "", f"Command not found: {cmd[0]}"


def wait_for(condition: Callable[[], bool], timeout: float = WAIT_FOR_TIMEOUT, interval: float = WAIT_FOR_INTERVAL) -> bool:
    try:
        old_handler = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (OSError, ValueError):
        old_handler = None
    try:
        start = time.time()
        while time.time() - start < timeout:
            if condition():
                return True
            time.sleep(interval)
        return False
    finally:
        if old_handler is not None:
            try:
                signal.signal(signal.SIGINT, old_handler)
            except (OSError, ValueError) as e:
                logger.error(f"Failed to restore SIGINT handler: {e}")


_KIMI_TRUST_SCOPE_DIR = "workspace-trust"
_KIMI_SLUG_MAX = 40


def _kimi_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", name.lower())
    slug = re.sub(r"^-+|-+$", "", slug)
    slug = slug[:_KIMI_SLUG_MAX]
    slug = re.sub(r"^-+|-+$", "", slug)
    return slug if slug not in ("", ".", "..") else "workspace"


def kimi_workspace_trust_key(root: str) -> str:
    normalized = os.path.normpath(root)
    name = os.path.basename(normalized) or "workspace"
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
    return f"wd_{_kimi_slug(name)}_{digest}"


def kimi_trust_dir() -> Path:
    return (
        Path(os.environ.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code")
        / _KIMI_TRUST_SCOPE_DIR
    )


def ensure_kimi_workspace_trust(project: str, session_dir: Path | None = None) -> None:
    root = os.path.normpath(str(session_dir if session_dir is not None else default_project_dir(project)))
    trust_dir = kimi_trust_dir()
    key = kimi_workspace_trust_key(root)
    record = trust_dir / key
    if record.exists():
        return
    try:
        trust_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        record.write_text(
            json.dumps({"root": root, "trustedAt": int(time.time() * 1000)}),
            encoding="utf-8",
        )
        os.chmod(record, 0o600)
        logger.info("Seeded kimi-code workspace trust for %s (%s)", root, key)
    except OSError as e:
        logger.warning(f"Could not seed kimi-code workspace trust for {root}: {e}")


def start_session(
    project: str,
    agent: str | None = None,
    *,
    model: str | None = None,
    yolo: bool = False,
    auto: bool = False,
    session_dir: Path | None = None,
) -> None:
    validate_project(project)
    if session_dir is not None and not Path(session_dir).is_dir():
        raise ValidationError(f"session directory does not exist: {session_dir}")
    agent = resolve_project_agent(project, agent)
    tmux = get_tmux()
    if tmux.has_session(project):
        raise SessionExists(f"Session already running: {project}")
    if agent == "dsh":
        tui = dsh_live_tui(project)
        if tui is not None:
            raise SessionError(
                f"A dsh-tui is already running for ~/{project} outside tmux "
                f"(pid {tui.pid}, session {tui.session_id}). Close it or use "
                f"that terminal; gg cannot attach to a TUI it did not start."
            )
    if agent == "kimi":
        ensure_kimi_workspace_trust(project, session_dir=session_dir)
    agent_cmd = _build_agent_command(project, agent, model=model, yolo=yolo, auto=auto)

    if _use_direct_tmux():
        _start_session_darwin(project, agent_cmd, tmux=tmux, session_dir=session_dir)
        record_agent(project, agent)
        set_agent_preference(project, agent)
        logger.info(f"Started session '{project}' with {agent} (direct tmux)")
        return

    try:
        pruned = prune_stale_dropin_dirs()
    except Exception as e:
        logger.debug(f"Could not prune stale systemd drop-ins: {e}")
    else:
        if pruned:
            logger.info(f"Pruned {len(pruned)} stale systemd drop-in(s): {', '.join(pruned)}")

    log_path = LOG_DIR / f"{LOG_PREFIX}{project}.log"
    try:
        log_path.write_text("")
    except OSError as e:
        raise SessionError(f"Cannot write to log: {e}") from e

    service = SYSTEMD_SERVICE_TEMPLATE.format(project=project)
    success, stdout, stderr = run_cmd(["systemctl", "--user", "reset-failed", service], check=False)
    if not success:
        if "not loaded" in (stderr or ""):
            logger.debug(f"reset-failed skipped for {service}: unit not loaded")
        else:
            logger.warning(f"Failed to reset-failed {service}: {stderr}")

    success, stdout, stderr = run_cmd(["systemctl", "--user", "stop", service], check=False)
    if not success:
        logger.warning(f"Failed to stop {service}: {stderr}")

    systemd_dir = Path.home() / ".config" / "systemd" / "user"
    override_dir = systemd_dir / f"{service}.d"
    try:
        override_dir.mkdir(parents=True, exist_ok=True)
        (override_dir / "agent.conf").write_text(
            f"[Service]\nEnvironment=AGENT_CMD={shlex.quote(agent_cmd)}\n"
        )
        worktree_conf = override_dir / "gg-worktree.conf"
        target_dir = session_dir
        if target_dir is None and projects_root() != Path.home():
            target_dir = default_project_dir(project)
            target_dir.mkdir(parents=True, exist_ok=True)
        if target_dir is not None:
            worktree_conf.write_text(
                "[Service]\n"
                f"Environment=GG_SESSION_DIR={shlex.quote(str(target_dir))}\n"
            )
        elif worktree_conf.exists():
            worktree_conf.unlink()
        for other in override_dir.glob("*.conf"):
            if other.name <= "agent.conf":
                continue
            try:
                text = other.read_text(encoding="utf-8")
            except OSError:
                continue
            pinned = _pinned_agent_cmd(text)
            if pinned is None:
                continue
            logger.warning(
                "drop-in %s pins AGENT_CMD (%s), overriding agent.conf; "
                "session '%s' records '%s' but may run what the drop-in pins",
                other, pinned[:160], project, agent,
            )
    except OSError:
        logger.debug(
            "Cannot create systemd override dir for %s, falling back to set-environment", service
        )
        run_cmd(["systemctl", "--user", "set-environment", f"AGENT_CMD={agent_cmd}"], check=True)
    else:
        run_cmd(["systemctl", "--user", "daemon-reload"], timeout=TIMEOUT_SYSTEMD, check=True)

    service = SYSTEMD_SERVICE_TEMPLATE.format(project=project)
    run_cmd(["systemctl", "--user", "start", service], timeout=TIMEOUT_SYSTEMD, check=True)

    if not wait_for(lambda: tmux.has_session(project), timeout=WAIT_FOR_TIMEOUT, interval=WAIT_FOR_SESSION_INTERVAL):
        run_cmd(["systemctl", "--user", "stop", service], check=False)
        raise SessionError(
            f"Service started but tmux session not found. Check: systemctl --user status {service}"
        )
    time.sleep(0.5)
    if not tmux.has_session(project):
        run_cmd(["systemctl", "--user", "stop", service], check=False)
        raise SessionError(
            f"Tmux session for '{project}' exited immediately. "
            f"Agent command: {agent_cmd}. Check: systemctl --user status {service}"
        )
    record_agent(project, agent)
    set_agent_preference(project, agent)
    logger.info(f"Started session '{project}' with {agent}")


def session_dir_dropin(project: str) -> Path:
    service = SYSTEMD_SERVICE_TEMPLATE.format(project=project)
    return Path.home() / ".config" / "systemd" / "user" / f"{service}.d" / "gg-worktree.conf"


def _clear_session_dir_dropin(project: str) -> None:
    path = session_dir_dropin(project)
    if not path.exists():
        return
    try:
        path.unlink()
    except OSError as e:
        raise SessionError(
            f"cannot remove {path}: {e}. A later start would keep using the "
            f"worktree; remove the file manually."
        ) from e
    run_cmd(["systemctl", "--user", "daemon-reload"], timeout=TIMEOUT_SYSTEMD, check=False)


def stop_session(project: str) -> None:
    validate_project(project)
    tmux = get_tmux()
    if not tmux.has_session(project):
        raise SessionNotFound(f"Session not running: {project}")
    if _use_direct_tmux():
        _stop_session_darwin(project)
        _clear_recorded_agent(project)
        logger.info(f"Stopped session '{project}'")
        return

    service = SYSTEMD_SERVICE_TEMPLATE.format(project=project)
    run_cmd(["systemctl", "--user", "stop", service], timeout=TIMEOUT_SYSTEMD, check=False)
    run_cmd(["tmux", "kill-session", "-t", project], timeout=TIMEOUT_TMUX, check=False)
    _clear_session_dir_dropin(project)
    run_cmd(["systemctl", "--user", "reset-failed", service], timeout=TIMEOUT_SYSTEMD, check=False)

    override_dir = Path.home() / ".config" / "systemd" / "user" / f"{service}.d"
    try:
        if override_dir.exists():
            (override_dir / "agent.conf").unlink(missing_ok=True)
            override_dir.rmdir()
    except OSError as e:
        logger.debug(f"Could not remove override dir for {service}: {e}")

    _clear_recorded_agent(project)
    logger.info(f"Stopped session '{project}'")


_STALE_DROPIN_DEFAULT_DAYS = 7.0
_STALE_DROPIN_ENV = "GG_STALE_UNIT_DAYS"
_MANAGED_DROPIN_FILES = frozenset({"agent.conf", "gg-worktree.conf"})
_DROPIN_DIR_RE = re.compile(r"^gg@(?P<project>[A-Za-z0-9][A-Za-z0-9_-]{0,63})\.service\.d$")


def systemd_user_dir() -> Path:
    return Path.home() / ".config" / "systemd" / "user"


def stale_dropin_max_age_days() -> float:
    """Age threshold for pruning stale gg@ instance drop-ins (days)."""
    raw = (os.environ.get(_STALE_DROPIN_ENV) or "").strip()
    if not raw:
        return _STALE_DROPIN_DEFAULT_DAYS
    try:
        value = float(raw)
    except ValueError:
        logger.warning(f"Ignoring invalid {_STALE_DROPIN_ENV}={raw!r}; using {_STALE_DROPIN_DEFAULT_DAYS:g} days")
        return _STALE_DROPIN_DEFAULT_DAYS
    if value < 0:
        logger.warning(f"Ignoring negative {_STALE_DROPIN_ENV}={raw!r}; using {_STALE_DROPIN_DEFAULT_DAYS:g} days")
        return _STALE_DROPIN_DEFAULT_DAYS
    return value


def _running_tmux_projects() -> set[str] | None:
    """Projects with a live tmux session; None when tmux cannot be listed."""
    try:
        return set(list_sessions())
    except Exception:
        return None


def _systemd_unit_states() -> dict[str, str] | None:
    """Map gg@<project>.service instance units to their ACTIVE column."""
    ok, stdout, _ = run_cmd(
        ["systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "gg@*.service"],
        timeout=TIMEOUT_SYSTEMD,
        check=False,
    )
    if not ok:
        return None
    states: dict[str, str] = {}
    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[0].startswith("gg@") or not parts[0].endswith(".service"):
            continue
        project = parts[0][3:-len(".service")]
        if project:
            states[project] = parts[2]
    return states


def stale_dropin_dirs(
    *,
    max_age_days: float | None = None,
    now: float | None = None,
    running: set[str] | None = None,
) -> list[tuple[str, Path]]:
    """Return stale, gg-managed, old gg@<project>.service.d drop-in dirs.

    A directory is only a candidate when it belongs to a valid project, the
    project has no live tmux session, every entry is a gg-managed drop-in file
    (a bwrapped/custom drop-in directory is never touched), and the directory
    is older than the threshold. An active systemd unit whose tmux session is
    gone (RemainAfterExit leftover) is treated as stale and stopped by prune.
    """
    base = systemd_user_dir()
    if not base.is_dir():
        return []
    if running is None:
        running = _running_tmux_projects()
        if running is None:
            return []
    age_days = stale_dropin_max_age_days() if max_age_days is None else max_age_days
    cutoff = (time.time() if now is None else now) - max(age_days, 0.0) * 86400.0
    stale: list[tuple[str, Path]] = []
    for path in sorted(base.glob("gg@*.service.d")):
        match = _DROPIN_DIR_RE.match(path.name)
        if not match or not path.is_dir():
            continue
        project = match.group("project")
        if project in running:
            continue
        try:
            entries = list(path.iterdir())
        except OSError:
            continue
        if any(entry.name not in _MANAGED_DROPIN_FILES or not entry.is_file() for entry in entries):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime > cutoff:
            continue
        stale.append((project, path))
    return stale


def prune_stale_dropin_dirs(
    *,
    max_age_days: float | None = None,
    now: float | None = None,
    running: set[str] | None = None,
) -> list[str]:
    """Remove stale gg@ instance drop-ins and reload/reset systemd units.

    Returns the pruned project names. Unknown drop-in files are never deleted;
    the directory is left alone instead.
    """
    if running is None:
        live = _running_tmux_projects()
        if live is None:
            return []
    else:
        live = running
    candidates = stale_dropin_dirs(max_age_days=max_age_days, now=now, running=live)
    if not candidates:
        return []
    states = _systemd_unit_states()
    if states is None:
        return []
    pruned: list[str] = []
    for project, path in candidates:
        if project in live:
            continue
        state = states.get(project, "")
        if state in ("activating", "reloading", "deactivating"):
            continue
        service = SYSTEMD_SERVICE_TEMPLATE.format(project=project)
        if state == "active":
            ok, _, _ = run_cmd(
                ["systemctl", "--user", "stop", service],
                timeout=TIMEOUT_SYSTEMD,
                check=False,
            )
            if not ok:
                logger.debug(f"Could not stop stale active unit {service}")
                continue
        try:
            for name in _MANAGED_DROPIN_FILES:
                (path / name).unlink(missing_ok=True)
            path.rmdir()
        except OSError as e:
            logger.debug(f"Could not prune stale drop-in {path}: {e}")
            continue
        pruned.append(project)
    if pruned:
        for project in pruned:
            service = SYSTEMD_SERVICE_TEMPLATE.format(project=project)
            run_cmd(
                ["systemctl", "--user", "reset-failed", service],
                timeout=TIMEOUT_SYSTEMD,
                check=False,
            )
        run_cmd(["systemctl", "--user", "daemon-reload"], timeout=TIMEOUT_SYSTEMD, check=False)
    return pruned


RESTART_WAIT_TIMEOUT = 600.0
RESTART_WAIT_INTERVAL = 2.0


def prepare_restart(project: str, *, timeout: float = RESTART_WAIT_TIMEOUT, force: bool = False) -> str | None:
    validate_project(project)
    if timeout < 0:
        raise ValidationError(f"timeout must be >= 0, got {timeout}")
    running = get_tmux().has_session(project)
    agent = resolve_agent(project) if running else resolve_project_agent(project, None)
    if running and not force:
        deadline = time.monotonic() + timeout
        try:
            while detect_state(project) == AgentState.WORKING:
                if time.monotonic() >= deadline:
                    return None
                time.sleep(RESTART_WAIT_INTERVAL)
        except SessionNotFound:
            pass
    if running:
        with contextlib.suppress(SessionNotFound):
            stop_session(project)
    return agent


def _recorded_session_dir(project: str) -> Path | None:
    from .worktree import recorded_session_dir
    return recorded_session_dir(project)


def restart_session(project: str, *, timeout: float = RESTART_WAIT_TIMEOUT, force: bool = False) -> bool:
    agent = prepare_restart(project, timeout=timeout, force=force)
    if agent is None:
        return False
    start_session(project, agent, session_dir=_recorded_session_dir(project))
    return True


SUBMIT_SETTLE_BASE = 0.5
SUBMIT_SETTLE_PER_KB = 0.3
SUBMIT_SETTLE_MAX = 3.0
SUBMIT_VERIFY_TIMEOUT = 5.0
SUBMIT_ENTER_RETRIES = 2
COMPOSER_ROWS = 6


def _normalize_text(text: str) -> str:
    return " ".join(text.split())


def _composer_still_holds(project: str, message: str) -> bool | None:
    tail = _normalize_text(message)[-40:]
    if not tail:
        return False
    try:
        rows = capture_pane(project, lines=COMPOSER_ROWS)
    except Exception:
        return None
    visible = _normalize_text(" ".join(ANSI_ESCAPE.sub("", row) for row in rows))
    return tail in visible


def _latest_answer(project: str) -> list[str]:
    try:
        from .extraction import get_latest_response
        return get_latest_response(project)
    except Exception:
        return []


def _turn_started(project: str) -> bool:
    try:
        return is_working(project)
    except Exception:
        return False


def _pending_question_id(project: str) -> str | None:
    try:
        from .status import get_pending_question
        pending = get_pending_question(project)
        return pending.call_id if pending is not None else None
    except Exception:
        return None


def _submit_message(project: str, message: str) -> bool:
    settle = min(
        SUBMIT_SETTLE_BASE + len(message) / 1024 * SUBMIT_SETTLE_PER_KB,
        SUBMIT_SETTLE_MAX,
    )
    time.sleep(settle)
    was_working = _turn_started(project)
    pending_call = _pending_question_id(project)
    baseline = _latest_answer(project)

    for _attempt in range(SUBMIT_ENTER_RETRIES + 1):
        if not send_enter(project):
            return False
        deadline = time.monotonic() + SUBMIT_VERIFY_TIMEOUT
        while time.monotonic() < deadline:
            if pending_call is not None:
                if _pending_question_id(project) != pending_call:
                    return True
            elif was_working:
                holds = _composer_still_holds(project, message)
                if holds is False:
                    return True
                if holds is None:
                    return False
            elif _turn_started(project):
                return True
            time.sleep(0.1)

        if pending_call is not None:
            if _pending_question_id(project) != pending_call:
                return True
            continue
        if was_working:
            holds = _composer_still_holds(project, message)
            if holds is False:
                return True
            if holds is None:
                return False
            continue
        if _latest_answer(project) != baseline:
            return True
        holds = _composer_still_holds(project, message)
        if holds is False:
            return True
        if holds is None:
            return False
    return False


def send_command(project: str, message: str) -> None:
    validate_project(project)
    tmux = get_tmux()
    if not tmux.has_session(project):
        raise SessionNotFound(f"Session not running: {project}")
    text = ANSI_ESCAPE.sub("", message).rstrip("\r\n")
    if not text.strip():
        raise ValidationError("empty message; nothing sent")
    if not paste_text(project, text):
        raise SessionError(f"could not paste into {project}")
    if not _submit_message(project, text):
        raise SessionError(
            f"message not submitted: the text is in {project}'s composer but the "
            f"turn did not start after {SUBMIT_ENTER_RETRIES + 1} Enter attempt(s). "
            f"Press Enter in the session (gg attach {project}) to submit it; if "
            f"you resend, clear the composer first so the brief is not pasted "
            f"twice."
        )


def list_sessions() -> list[str]:
    return get_tmux().list_sessions()


def get_session_info(project: str) -> SessionInfo:
    validate_project(project)
    return get_tmux().get_session_info(project, LOG_DIR)


def detect_state(project: str) -> AgentState:
    validate_project(project)
    tmux = get_tmux()
    if not tmux.has_session(project):
        raise SessionNotFound(f"Session not running: {project}")
    from .omp import detect_omp_state, find_omp_session_path, is_omp_session
    from .wire import detect_wire_state, find_kimi_wire_path, is_kimi_code_session

    agent = resolve_agent(project)
    if agent == "kimi" and is_kimi_code_session(project):
        wire_path = find_kimi_wire_path(project)
        if wire_path is not None:
            state = detect_wire_state(wire_path)
            logger.debug(f"Detected wire state for {project}: {state.value}")
            return state
    if agent == "omp" and is_omp_session(project):
        session_path = find_omp_session_path(project)
        if session_path is not None:
            state = detect_omp_state(session_path)
            logger.debug(f"Detected omp session state for {project}: {state.value}")
            return state
    try:
        lines = tmux.capture_pane(project, lines=50)
    except TmuxError:
        logger.debug(f"Failed to capture pane for {project}")
        return AgentState.UNKNOWN
    state = detect_state_from_lines(lines)
    logger.debug(f"Detected tmux state for {project}: {state.value}")
    return state


def is_working(project: str) -> bool:
    try:
        return detect_state(project) == AgentState.WORKING
    except SessionNotFound:
        return False


def is_idle(project: str) -> bool:
    try:
        return detect_state(project) == AgentState.IDLE
    except SessionNotFound:
        return False
