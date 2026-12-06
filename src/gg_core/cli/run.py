"""CLI main entry point."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from .._config import (
    ANSI_ESCAPE,
    DATA_DIR,
    DEFAULT_AGENT,
    LOGS_DEFAULT_LINES,
    find_dsh_binary,
    find_jcode_binary,
    find_omp_binary,
)
from .._errors import (
    GGError,
    SessionError,
    SessionExists,
    SessionNotFound,
    ValidationError,
)
from .._types import AgentQuestion, PendingQuestion, SessionState
from .._version import version_string
from ..cleaning import LineType, TmuxCleaner
from ..core.extraction import detect_quota_error, get_latest_response
from ..core.hosts import (
    HostConfig,
    check_host,
    collect_all_ps,
    ensure_hosts_config,
    find_host,
    host_names,
    load_hosts,
)
from ..core.jcode import jcode_home
from ..core.memory import memory_brief, memory_recall
from ..core.session import (
    RESTART_WAIT_TIMEOUT,
    agent_preference,
    list_sessions,
    prepare_restart,
    resolve_agent,
    resolve_project_agent,
    send_command,
    set_agent_preference,
    start_session,
    stop_session,
)
from ..core.status import detect_full_state, get_pending_question
from ..core.tmux import capture_pane, get_pane, get_tmux, send_keys
from ..core.validation import validate_agent, validate_project
from ..core.worktree import (
    WorktreeRecord,
    clear_worktree_record,
    ensure_worktree,
    prune_repo,
    recorded_session_dir,
    recorded_worktree,
    stale_records,
    worktree_dirty,
)
from ..core.worktree import (
    remove_worktree as remove_project_worktree,
)
from .parser import create_parser


def run() -> int:
    """Main CLI entry point."""
    parser = create_parser()
    args = parser.parse_args()

    try:
        return _dispatch(args)
    except ValidationError as e:
        print(f"Validation error: {e}", file=sys.stderr)
        return 2
    except SessionNotFound as e:
        print(f"Session not found: {e}", file=sys.stderr)
        return 3
    except SessionError as e:
        print(f"Session error: {e}", file=sys.stderr)
        return 4
    except GGError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace) -> int:
    """Dispatch to command handler."""
    command = args.command

    dispatch_table: dict[str, Callable[[], int]] = {
        "start": lambda: cmd_start(
            args.project,
            args.agent,
            model=args.model,
            yolo=args.yolo,
            auto=args.auto,
            worktree=args.worktree,
        ),
        "stop": lambda: cmd_stop(
            args.project,
            remove_worktree=args.remove_worktree,
            force=args.force,
        ),
        "agent": lambda: cmd_agent(args.project, args.agent),
        "restart": lambda: cmd_restart(
            list(args.projects),
            all_sessions=args.all_sessions,
            force=args.force,
            timeout=args.timeout,
        ),
        "ps": lambda: cmd_ps(as_json=args.json, all_hosts=args.all),
        "hosts": lambda: cmd_hosts(as_json=args.json),
        "wait": lambda: cmd_wait(
            args.project,
            mode=args.mode,
            timeout=args.timeout,
            job=args.job,
        ),
        "send": lambda: cmd_send(
            args.project,
            args.message,
            reply=args.reply,
            no_queue=args.no_queue,
            wait=args.wait,
            wait_timeout=args.wait_timeout,
            reply_to=args.reply_to,
            use_stdin=args.stdin,
            file_path=args.file,
            job=args.job,
        ),
        "answer": lambda: cmd_answer(args.project, list(args.answers)),
        "logs": lambda: cmd_logs(
            args.project,
            args.lines,
            raw=args.raw,
            agent=args.agent,
            ts=args.ts,
            since=args.since,
            follow=args.follow,
            as_json=args.json,
            recall=args.recall,
            brief=args.brief,
            no_pane=args.no_pane,
        ),
        "interrupt": lambda: cmd_interrupt(
            args.project, key=args.key, timeout=args.timeout
        ),
        "attach": lambda: cmd_attach(args.project),
        "connect": lambda: cmd_connect(
            args.project,
            args.agent,
            model=args.model,
            yolo=args.yolo,
            auto=args.auto,
            worktree=args.worktree,
        ),
        "doctor": lambda: cmd_doctor(fix=args.fix),
    }

    handler = dispatch_table.get(command)
    if handler is None:
        print(f"Unknown command: {command}", file=sys.stderr)
        return 1
    return handler()


def _warn_unsupported_agent_flags(
    agent: str, model: str | None, yolo: bool, auto: bool
) -> None:
    """Tell the user which gg flags the selected agent does not accept."""
    if agent == "jcode":
        if model:
            print(
                "note: jcode takes -m for the model; provider profiles are "
                "configured in jcode (see --provider-profile)",
                file=sys.stderr,
            )
        if yolo or auto:
            print(
                "note: jcode has no --yolo/--auto flag; jcode manages approvals itself",
                file=sys.stderr,
            )
        return
    if agent != "dsh":
        return
    if model:
        print(
            "note: dsh has no launcher model flag; use /model inside dsh-tui",
            file=sys.stderr,
        )
    if yolo or auto:
        print(
            "note: dsh has no --yolo/--auto flag; use /permission inside dsh-tui",
            file=sys.stderr,
        )


def _prepare_worktree(project: str, branch: str | None) -> WorktreeRecord | None:
    """Create or reuse the project's worktree for a ``--worktree`` start."""
    if branch is None:
        return None
    # Fail before creating anything: a session that is already running owns
    # the checkout, so a second start must not touch the worktree at all.
    if get_tmux().has_session(project):
        raise SessionExists(f"Session already running: {project}")
    record = ensure_worktree(project, branch)
    print(f"worktree: {record.path} (branch {record.branch})")
    return record


def cmd_start(
    project: str,
    agent: str | None,
    model: str | None = None,
    yolo: bool = False,
    auto: bool = False,
    worktree: str | None = None,
) -> int:
    """Start a new session, optionally in a git worktree of the project repo."""
    resolved_agent = resolve_project_agent(project, agent)
    _warn_unsupported_agent_flags(resolved_agent, model, yolo, auto)
    model_str = f" ({model})" if model else ""
    mode_str = ""
    if auto:
        mode_str = " [auto]"
    elif yolo:
        mode_str = " [yolo]"
    record = _prepare_worktree(project, worktree)
    session_dir = Path(record.path) if record is not None else None
    print(f"Starting session '{project}' with {resolved_agent}{model_str}{mode_str}...")
    start_session(
        project,
        resolved_agent,
        model=model,
        yolo=yolo,
        auto=auto,
        session_dir=session_dir,
    )
    print(f"✓ Started session '{project}'")
    return 0


def cmd_stop(
    project: str, *, remove_worktree: bool = False, force: bool = False
) -> int:
    """Stop a session; optionally remove its worktree afterwards.

    Without ``--remove-worktree`` the worktree (and the work in it) stays.
    With it, a dirty worktree is refused *before* the session is stopped, so a
    refusal never leaves the session down; the worktree is then removed and
    stale registrations are pruned. The branch is always kept.
    """
    validate_project(project)
    if force and not remove_worktree:
        print(
            "error: --force only applies with --remove-worktree",
            file=sys.stderr,
        )
        return 2
    record = recorded_worktree(project)
    running = get_pane(project) is not None

    if remove_worktree and record is not None and not force and worktree_dirty(record):
        consequence = (
            "the session was not stopped" if running else "nothing was removed"
        )
        raise SessionError(
            f"{record.path} has uncommitted or untracked changes; refusing "
            f"to remove it ({consequence}). Commit/stash them, or pass "
            f"--force."
        )

    if running:
        print(f"Stopping session '{project}'...")
        stop_session(project)
        print(f"✓ Stopped session '{project}'")
    elif not (remove_worktree and record is not None):
        # Preserve the historical behaviour: stopping what is not running is
        # an error, unless the only remaining act is worktree cleanup.
        stop_session(project)

    if record is None:
        if remove_worktree:
            print(
                f"note: {project} has no recorded worktree to remove",
                file=sys.stderr,
            )
        return 0
    if not remove_worktree:
        print(f"worktree kept: {record.path} (branch {record.branch})")
        return 0
    remove_project_worktree(record, force=force)
    print(f"✓ Removed worktree {record.path} (branch {record.branch} kept)")
    return 0


def cmd_agent(project: str, agent: str | None = None) -> int:
    """Show or set the project's remembered agent (without starting it).

    The stored preference is what ``gg start``/``gg connect`` use when no
    agent argument is given; it outranks ``DEFAULT_AGENT``. Setting it takes
    effect on the next start (a running session keeps its current agent until
    it is restarted).
    """
    validate_project(project)

    if agent is None:
        stored = agent_preference(project)
        live = resolve_agent(project) if get_tmux().has_session(project) else None
        resolved = resolve_project_agent(project, None)
        print(f"project:    {project}")
        print(f"stored:     {stored or '(none)'}")
        print(f"running:    {live or '(not running)'}")
        print(f"next start: {resolved}")
        return 0

    resolved_agent = validate_agent(agent)
    set_agent_preference(project, resolved_agent)
    print(f"✓ '{project}' will use {resolved_agent} on the next start")
    if get_tmux().has_session(project):
        running = resolve_agent(project)
        if running != resolved_agent:
            print(
                f"  note: it is running with {running}; "
                f"`gg stop {project} && gg start {project}` to switch",
                file=sys.stderr,
            )
    return 0


def cmd_restart(
    projects: list[str],
    *,
    all_sessions: bool = False,
    force: bool = False,
    timeout: float | None = None,
) -> int:
    """Restart session(s), waiting for idle agents where needed.

    Two-phase: every target is waited-on and stopped first, then all are
    started. tmux panes share one server cgroup owned by the oldest session,
    so stopping that session kills panes of sessions restarted earlier in a
    start-as-you-go loop.

    Exit code 0 when every target was restarted, 1 when any were skipped
    (still working after the timeout) or failed.
    """
    targets = list(dict.fromkeys(projects))
    if all_sessions:
        if targets:
            print("error: --all cannot be combined with project names", file=sys.stderr)
            return 2
        targets = list_sessions()
        if not targets:
            print("No running sessions.")
            return 0
    if not targets:
        print("error: give at least one project or use --all", file=sys.stderr)
        return 2

    wait = RESTART_WAIT_TIMEOUT if timeout is None else timeout
    # Validate every name before touching anything: phase 1 stops sessions,
    # so bailing out mid-loop would leave already-stopped sessions down.
    for project in targets:
        validate_project(project)

    failures = 0
    pending: list[tuple[str, str]] = []
    for project in targets:
        print(f"Restarting session '{project}'...", flush=True)
        try:
            agent = prepare_restart(project, timeout=wait, force=force)
        except GGError as e:
            print(f"✗ '{project}': {e}", file=sys.stderr)
            failures += 1
            continue
        if agent is None:
            print(
                f"… '{project}': skipped, still working after {wait:.0f}s",
                file=sys.stderr,
            )
            failures += 1
            continue
        pending.append((project, agent))
    for project, agent in pending:
        try:
            start_session(project, agent, session_dir=recorded_session_dir(project))
        except SessionExists:
            # A parallel gg restart/start beat us to it: the session is up
            # on a fresh process either way, which is the point of a restart.
            print(f"✓ '{project}': already running (started concurrently)")
            continue
        except GGError as e:
            print(f"✗ '{project}': {e}", file=sys.stderr)
            failures += 1
            continue
        print(f"✓ Restarted '{project}'")
    return 1 if failures else 0


def _fmt_duration(seconds: int | None) -> str:
    """Compact human duration: 45s, 12m, 3h, 2d, or '?' when unknown."""
    if seconds is None:
        return "?"
    if seconds < 90:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 90:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def _session_metadata(name: str) -> tuple[int | None, int | None, str | None]:
    """Return (idle_seconds, age_seconds, cwd) for a session.

    idle_seconds derives from tmux's window_activity (last pane output or
    input); age from session_created. Both best-effort: None when tmux
    cannot provide them.
    """
    idle: int | None = None
    age: int | None = None
    cwd: str | None = None
    try:
        session = get_tmux().get_session(name)
        if session is not None:
            created = getattr(session, "session_created", None)
            if created:
                age = max(0, int(time.time()) - int(created))
            window = None
            try:
                window = session.active_window
            except Exception:
                windows = getattr(session, "windows", None) or []
                window = windows[0] if windows else None
            if window is not None:
                activity = getattr(window, "window_activity", None)
                if activity:
                    idle = max(0, int(time.time()) - int(activity))
    except Exception:
        pass
    try:
        pane = get_pane(name)
        if pane is not None:
            path = getattr(pane, "pane_current_path", None)
            if path:
                cwd = str(path)
    except Exception:
        pass
    return idle, age, cwd


def _ps_rows(sessions: list[str]) -> list[dict]:
    """Build the status rows for a list of session names."""
    host = socket.gethostname()
    rows = []
    for name in sessions:
        try:
            agent = resolve_agent(name)
        except Exception:
            agent = DEFAULT_AGENT
        state = _safe_full_state(name)
        idle, age, cwd = _session_metadata(name)
        row: dict[str, object] = {
            "project": name,
            "host": host,
            "agent": agent,
            "state": state.value,
            "idle_seconds": idle,
            "age_seconds": age,
            "dir": cwd,
        }
        record = recorded_worktree(name)
        if record is not None:
            # The record outlives a plain start (the drop-in is removed, the
            # record is not), so only claim it when the pane really runs there.
            active = bool(cwd) and os.path.realpath(str(cwd)) == os.path.realpath(
                record.path
            )
            row["worktree"] = {
                "path": record.path,
                "branch": record.branch,
                "active": active,
            }
        rows.append(row)
    return rows


def cmd_ps(as_json: bool = False, all_hosts: bool = False) -> int:
    """List all sessions with state, activity age, and workspace.

    Columns: HOST, PROJECT, AGENT, STATE (working/idle/awaiting_input/
    failed/unknown), IDLE (seconds since last pane activity), AGE (session
    age), DIR (agent working directory). With --all, merges every enabled
    host from the hosts config (gg hosts shows it); one unreachable host
    is reported and skipped, never fatal.
    """
    sessions = list_sessions()
    rows = _ps_rows(sessions)

    if all_hosts:
        try:
            load_hosts(enabled_only=True)
        except ValidationError:
            path = ensure_hosts_config()
            print(f"Created hosts config: {path}", file=sys.stderr)
        merged = collect_all_ps(rows)
        if as_json:
            print(json.dumps({"hosts": merged}, ensure_ascii=False))
            return 0
        all_rows: list[dict] = []
        for host in merged:
            if "error" in host:
                print(
                    f"! {host['name']}: unreachable ({host['error']})",
                    file=sys.stderr,
                )
                continue
            for row in host["sessions"]:
                row = dict(row)
                row["host"] = host["name"]
                all_rows.append(row)
        if not all_rows:
            print("No sessions on any reachable host")
            return 0
        _print_ps_table(all_rows)
        return 0

    if as_json:
        print(
            json.dumps(
                {
                    "host": socket.gethostname(),
                    "now": int(time.time()),
                    "sessions": rows,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if not rows:
        print("No active sessions")
        return 0

    _print_ps_table(rows)
    return 0


def _print_ps_table(rows: list[dict]) -> None:
    """Render ps rows as an aligned text table."""
    headers = ("HOST", "PROJECT", "AGENT", "STATE", "IDLE", "AGE", "DIR")
    table = [
        (
            str(r["host"]),
            str(r["project"]),
            str(r["agent"]),
            str(r["state"]),
            _fmt_duration(r.get("idle_seconds")),
            _fmt_duration(r.get("age_seconds")),
            str(r.get("dir") or "?"),
        )
        for r in rows
    ]
    widths = [
        max(len(h), *(len(row[i]) for row in table)) for i, h in enumerate(headers)
    ]
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * w for w in widths))
    for row in table:
        print("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))))


def cmd_hosts(as_json: bool = False) -> int:
    """List configured hosts and their reachability.

    Creates ~/.config/gg-core/hosts.toml (local host plus commented
    examples) on first run; override the location with GG_HOSTS.
    """
    path = ensure_hosts_config()
    try:
        hosts = load_hosts()
    except ValidationError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2

    if as_json:
        payload = {
            "config": str(path),
            "hosts": [
                {
                    "name": h.name,
                    "ssh": h.ssh,
                    "dir": h.dir,
                    "enabled": h.enabled,
                    "reachable": check_host(h) if h.enabled else None,
                }
                for h in hosts
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 0

    print(f"Hosts config: {path}")
    headers = ("NAME", "SSH", "DIR", "ENABLED", "REACHABLE")
    table = []
    for h in hosts:
        if not h.enabled:
            table.append((h.name, h.ssh or "(local)", h.dir, "no", "-"))
            continue
        ok, detail = check_host(h)
        table.append(
            (
                h.name,
                h.ssh or "(local)",
                h.dir,
                "yes",
                "yes" if ok else f"no ({detail})",
            )
        )
    widths = [
        max(len(h), *(len(row[i]) for row in table)) for i, h in enumerate(headers)
    ]
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * w for w in widths))
    for row in table:
        print("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))))
    return 0


def _queue_dir() -> Path:
    d = DATA_DIR / "send-queue"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _queue_path(project: str) -> Path:
    return _queue_dir() / f"{project}.json"


def _queue_load(project: str) -> list[str]:
    """Return queued messages for a project (oldest first)."""
    try:
        data = json.loads(_queue_path(project).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [str(m) for m in data]


def _queue_write(project: str, messages: list[str]) -> None:
    """Persist the queue, or remove it when nothing remains."""
    if not messages:
        _queue_clear(project)
        return
    _queue_path(project).write_text(
        json.dumps(messages, ensure_ascii=False), encoding="utf-8"
    )


def _queue_append(project: str, message: str) -> int:
    """Append a message to the project queue; return the pending count."""
    messages = _queue_load(project)
    messages.append(message)
    _queue_write(project, messages)
    return len(messages)


def _queue_clear(project: str) -> None:
    with contextlib.suppress(OSError):
        _queue_path(project).unlink()


def _deliver_queued(project: str) -> int:
    """Deliver queued messages in order; return how many were sent.

    Progress is persisted after each success, so a failure leaves the failed
    message and everything after it on disk. The failed message may still be
    in the target's composer; clear that before the next flush.
    """
    remaining = _queue_load(project)
    if not remaining:
        return 0

    delivered = 0
    while remaining:
        send_command(project, remaining[0])
        remaining.pop(0)
        delivered += 1
        if remaining:
            _queue_write(project, remaining)
    _queue_clear(project)
    return delivered


def _safe_full_state(project: str) -> SessionState:
    """Best-effort full state; UNKNOWN when detection itself fails."""
    try:
        return detect_full_state(project)
    except Exception as e:
        print(f"warning: state detection failed ({e}); sending blind", file=sys.stderr)
        return SessionState.UNKNOWN


def _parse_reply_target(spec: str) -> tuple[HostConfig | None, str]:
    """Split ``[host:]project`` and resolve the host via hosts.toml.

    A bare project means this host (unchanged behaviour). A host name is
    looked up in the registry ``gg ps --all`` uses; an unknown name is an
    error, never a guess.

    Raises:
        ValidationError: bad spec, invalid project, or unknown host
    """
    host_name, sep, project = spec.partition(":")
    if not sep:
        validate_project(spec)
        return None, spec

    host_name = host_name.strip()
    project = project.strip()
    if not host_name or not project:
        raise ValidationError(f"invalid --reply-to {spec!r}: expected [host:]project")
    validate_project(project)
    host = find_host(host_name)
    if host is None:
        known = ", ".join(host_names()) or "none configured"
        raise ValidationError(
            f"unknown host {host_name!r} in --reply-to {spec!r} "
            f"(known hosts: {known}; see gg hosts)"
        )
    if host.is_local:
        return None, project
    return host, project


def _remote_dir_expr(directory: str) -> str:
    """Quote a remote working directory so ``~`` still expands.

    ``shlex.quote("~/gg-core")`` yields ``'~/gg-core'``, and a tilde inside
    single quotes is not expanded - the remote ``cd`` would fail. A leading
    ``~/`` becomes ``"$HOME"/...``, the rest is quoted as usual.
    """
    if directory == "~":
        return '"$HOME"'
    if directory.startswith("~/"):
        return '"$HOME"/' + shlex.quote(directory[2:])
    return shlex.quote(directory)


def _reply_command(target: str) -> tuple[str, str]:
    """Build the report-back command and the display name for ``target``.

    The report travels on stdin (heredoc), never inline, so quotes, ``$`` and
    newlines reach the caller unchanged. A remote caller is reached with the
    registry's BatchMode ssh alias.

    Returns:
        (command line, display name such as ``ima64:proj``)
    """
    host, project = _parse_reply_target(target)
    remote_cmd = f"gg send {project} --reply --stdin"
    if host is None:
        return remote_cmd, project
    if host.dir:
        remote_cmd = f"cd {_remote_dir_expr(host.dir)} && {remote_cmd}"
    ssh_cmd = f"ssh -o BatchMode=yes {shlex.quote(host.ssh)} {shlex.quote(remote_cmd)}"
    return ssh_cmd, f"{host.name}:{project}"


def _new_job_id() -> str:
    """Generate a short, shell-safe job id for a delegated turn."""
    return f"job-{secrets.token_hex(4)}"


def _validate_job_id(job_id: str) -> str:
    """Validate a job id used in the JOB envelope and ``gg wait --job``."""
    if not re.match(JOB_ID_PATTERN, job_id):
        raise ValidationError(
            f"invalid job id {job_id!r}: use letters, digits, '.', '_', '-' "
            f"(starting alphanumeric, max 64 chars)"
        )
    return job_id


def _job_wait_hint(target: str, job_id: str | None) -> str:
    """The command that waits for this job's report, on its own host."""
    if not job_id:
        return "gg wait <caller> --job <id>"
    host, project = _parse_reply_target(target)
    command = f"gg wait {project} --job {job_id}"
    if host is None:
        return command
    return f"ssh -o BatchMode=yes {shlex.quote(host.ssh)} {shlex.quote(command)}"


#: Decoration a TUI puts in front of a report: whitespace and box drawing.
_JOB_LINE_PREFIX = " \t\u00a0│┃╎╏║|╰╭╯╮─━┄┈├┤┌┐└┘┬┴┼>"
#: ``[Reply] `` marker gg prepends to a --reply message.
_JOB_REPLY_MARKER = re.compile(r"\[reply\]\s*", re.IGNORECASE)


def _normalize_job_line(line: str) -> str:
    """Strip ANSI, box-drawing/whitespace padding, and a ``[Reply]`` marker.

    The caller's pane interleaves the brief it sent, the waiter's own output
    and the report itself, so the envelope has to be anchored to the start of
    a (normalized) line; a substring anywhere in a line is not a report.
    """
    plain = ANSI_ESCAPE.sub("", line).lstrip(_JOB_LINE_PREFIX)
    marker = _JOB_REPLY_MARKER.match(plain)
    if marker:
        plain = plain[marker.end() :]
    return plain


def _job_status(project: str, job_id: str) -> str | None:
    """Latest ``JOB <id>: STATUS`` report line visible in the pane, if any.

    The report arrives as typed input in the caller's session and then
    scrolls up, so the search covers a wide scrollback window rather than the
    usual handful of lines. The last match wins (a later report supersedes).

    Only a line that *starts* with the envelope counts, and the status must
    not be followed by ``|`` or ``<``: that rejects the brief's template
    (``JOB <id>: DONE|BLOCKED|ESCALATE``, ``JOB <id>: DONE<the report>``) and
    the waiter's own ``<project>: JOB <id>: DONE`` output, which a substring
    search turned into an instant false DONE.
    """
    pattern = re.compile(
        rf"JOB\s+{re.escape(job_id)}\s*:\s*(DONE|BLOCKED|ESCALATE)(?![|<])",
        re.IGNORECASE,
    )
    try:
        lines = capture_pane(project, lines=WAIT_JOB_LINES)
    except Exception:  # noqa: BLE001 - a capture failure is not fatal to waiting
        return None
    for line in reversed(lines):
        match = pattern.match(_normalize_job_line(line))
        if match:
            return match.group(1).upper()
    return None


def _last_pane_line(project: str) -> str:
    """Last non-empty pane line, stripped of ANSI, for timeout diagnostics."""
    try:
        lines = capture_pane(project, lines=50)
    except Exception:  # noqa: BLE001 - best-effort diagnosis
        return ""
    for line in reversed(lines):
        plain = ANSI_ESCAPE.sub("", line).strip()
        if plain:
            return plain
    return ""


def _callback_instruction(target: str, job: str) -> str:
    """Instruction appended to a delegated message: report back, no polling.

    The first line of the report is the envelope ``JOB <id>: DONE|BLOCKED|
    ESCALATE`` so ``gg wait --job <id>`` can key on the report itself instead
    of guessing from an idle turn.
    """
    command, display = _reply_command(target)
    return (
        f"When done or failed, report back to {display} by running this "
        f"(stdin keeps quotes and newlines intact):\n"
        f"\n"
        f"{command} <<'GGREPORT'\n"
        f"JOB {job}: DONE\n"
        f"<the Report line from this brief, plus the evidence>\n"
        f"GGREPORT\n"
        f"\n"
        f"Use exactly one of: 'JOB {job}: DONE', 'JOB {job}: BLOCKED' "
        f"(cannot proceed) or 'JOB {job}: ESCALATE' (a decision is needed). "
        f"Put any explanation after that line. Send it whether the task "
        f"succeeded or failed. Do not poll or read the harness for the "
        f"result; send the report and stop."
    )


def _resolve_message(
    message: str | None, *, use_stdin: bool, file_path: str | None
) -> str:
    """Resolve the message text from the argument, stdin, or a file.

    Exactly one source is required. A single trailing newline is dropped
    (heredocs and editors add one); the rest of the text is preserved. There
    is no length limit: ``send_command`` pastes the text through a tmux
    buffer, so long briefs arrive intact.

    Raises:
        ValidationError: no source, several sources, an unreadable file, or
            an empty message
    """
    sources = [
        name
        for name, given in (
            ("message argument", message is not None),
            ("--stdin", use_stdin),
            ("--file", file_path is not None),
        )
        if given
    ]
    if not sources:
        raise ValidationError("no message: pass text, or --stdin, or --file PATH")
    if len(sources) > 1:
        raise ValidationError(
            f"conflicting message sources: {', '.join(sources)} (use one)"
        )

    if use_stdin:
        text = sys.stdin.read() if sys.stdin is not None else ""
    elif file_path is not None:
        path = Path(file_path).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise ValidationError(f"cannot read --file {path}: {e}") from e
    else:
        text = message or ""

    if text.endswith("\n"):
        text = text[:-1]
    if not text.strip():
        raise ValidationError("empty message; nothing sent")
    return text


def _hint(text: str) -> None:
    """Agent-facing guidance on stderr; interactive shells stay quiet.

    Piped/scripted callers (agents) get the next step on the first call;
    a human at a terminal does not see repeated hints. ``GG_HINTS=1`` forces
    them on.
    """
    if os.environ.get("GG_HINTS") == "1" or not sys.stderr.isatty():
        print(f"hint: {text}", file=sys.stderr)


#: A turn that never reports WORKING and produces no new text still settles
#: after this grace period (an agent can act without emitting a message).
SEND_WAIT_GRACE = 30.0
#: How long to wait for a lagging transcript after the turn looked finished.
SEND_WAIT_ANSWER_GRACE = 15.0
#: Default budget for ``gg send --wait``.
SEND_WAIT_TIMEOUT = 900.0
#: Seconds between state polls while waiting.
SEND_WAIT_INTERVAL = 1.0
#: How often to sample the pane for a provider error. The line is diagnostic
#: only: providers return 429s a retry can clear, so seeing one while the agent
#: works must never end the wait early.
SEND_WAIT_PANE_CHECK = 5.0
#: Exit code for a ``--wait`` timeout: no evidence the turn ended (the same
#: vocabulary ``gg wait --job`` uses, and what timeout(1) uses).
SEND_WAIT_TIMEOUT_EXIT = 124
#: A FAILED state must persist this long, with no new output, before the wait
#: reports failure. A transient error that the agent retries past flips the
#: state back to WORKING/IDLE well inside this window.
SEND_WAIT_FAIL_CONFIRM = 5.0
#: Scrollback scanned when looking for a JOB token (the report is typed into
#: the pane, then scrolls up; the default capture window is far too small).
WAIT_JOB_LINES = 5000
#: ``JOB <id>: DONE|BLOCKED|ESCALATE`` - the envelope of a delegated report.
JOB_ID_PATTERN = "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"


def cmd_send(
    project: str,
    message: str | None = None,
    reply: bool = False,
    no_queue: bool = False,
    wait: bool = False,
    wait_timeout: float = SEND_WAIT_TIMEOUT,
    reply_to: str | None = None,
    use_stdin: bool = False,
    file_path: str | None = None,
    job: str | None = None,
) -> int:
    """Send a command to a session, without typing into a modal form.

    The message comes from the positional argument, ``--stdin``, or
    ``--file`` (exactly one). Standard input and files avoid the shell
    quoting trap and carry newlines and quotes unchanged. Long messages are
    pasted through a tmux buffer rather than typed with send-keys, so there
    is no truncation and no 10k limit.

    When the session is awaiting input (an unanswered ask/approval form is
    up), typing would be swallowed by the form: the message is queued
    instead and delivered by the next ``gg send``/``gg answer`` once the
    form clears. ``--no-queue`` refuses instead.

    With ``wait``, blocks until the target finishes the turn (idle, or
    awaiting input / failed) and prints the answer, so a delegating session
    does not poll.

    With ``reply_to``, the message carries an explicit instruction to report
    back to that project (``gg send <caller> --reply --stdin``) when the
    turn is done, so the caller does not need to poll after ``gg send``. The
    report starts with ``JOB <id>: DONE|BLOCKED|ESCALATE`` so
    ``gg wait <caller> --job <id>`` can key on it; ``job`` supplies the id
    (one is generated otherwise).
    """
    validate_project(project)
    message = _resolve_message(message, use_stdin=use_stdin, file_path=file_path)
    if reply:
        message = f"[Reply] {message}"
    job_id: str | None = None
    if job is not None and not reply_to:
        raise ValidationError("--job needs --reply-to (it names the report)")
    if reply_to:
        job_id = _validate_job_id(job) if job is not None else _new_job_id()
        instruction = _callback_instruction(reply_to, job_id)
        message = f"{message}\n\n{instruction}"

    state = _safe_full_state(project)
    if state == SessionState.AWAITING_INPUT:
        if no_queue:
            print(
                f"Session '{project}' is awaiting input (unanswered question). "
                f"Nothing sent. Answer with: gg answer {project} "
                f"(or dismiss the form with Escape, then resend)",
                file=sys.stderr,
            )
            return 1
        pending = get_pending_question(project)
        question_text = ""
        if pending and pending.questions:
            question_text = pending.questions[0].text
        count = _queue_append(project, message)
        print(f"Session '{project}' is awaiting input: {question_text}")
        print(
            f"Queued message ({count} pending). It delivers on the next "
            f"gg send/answer once the form clears."
        )
        if job_id:
            print(f"job: {job_id}")
        print(f"Answer now with: gg answer {project}")
        return 0

    delivered = _deliver_queued(project)
    if delivered:
        print(f"✓ Delivered {delivered} queued message(s) to {project}")

    baseline = _safe_latest_response(project) if wait else []
    send_command(project, message)
    print(f"✓ Sent to {project}")
    if job_id:
        print(f"job: {job_id}")
    if wait:
        return _wait_after_send(
            project, timeout=wait_timeout, baseline=baseline, sent=message
        )
    if reply_to:
        _hint(
            f"delivered. the target will report back to {reply_to} itself "
            f"(gg send {reply_to} --reply --stdin); no polling needed. "
            f"wait for the report with: {_job_wait_hint(reply_to, job_id)} "
            f"(see gg send --help)"
        )
    else:
        _hint(
            f"delivered. optional: --wait blocks and prints the answer; "
            f"without it, read later with gg logs {project} 40 "
            f"(see gg send --help)"
        )
    return 0


#: Pane chrome that is never an answer to a sent message (startup banner,
#: tip line, key hints). A TUI repaints these while a turn is still running.
NON_ANSWER_CHROME = re.compile(
    r"^\s*(?:What's New|Tip:|HINT|Press\s+[←→↑↓]|⇧⇥)", re.IGNORECASE
)


def _normalize(text: str) -> str:
    """Collapse whitespace so wrapped and joined echoes compare equal."""
    return " ".join(text.split())


def _is_echo(text: str, sent: str) -> bool:
    """True when ``text`` is the pane echoing the message we just sent.

    Only exact (whitespace-normalized) equality counts: an answer that happens
    to be a substring of the brief ("Reply with exactly: ACK") must survive.
    """
    normalized_sent = _normalize(sent)
    return bool(normalized_sent) and _normalize(text) == normalized_sent


def _new_answer(project: str, baseline: list[str] | None, sent: str) -> list[str]:
    """Lines the target produced *after* the send, or [] when there is none.

    This is the only evidence that a turn finished:
    - the transcript ending at the user message yields no text (not an answer),
    - a fallback pane read can echo the brief verbatim (not an answer),
    - chrome (banner, tips) is not an answer,
    - output identical to the pre-send baseline is not new.
    """
    lines = _safe_latest_response(project)
    kept = [
        line for line in lines if line.strip() and not NON_ANSWER_CHROME.match(line)
    ]
    if not kept:
        return []
    if _is_echo(" ".join(kept), sent):
        return []
    if baseline is not None and lines == baseline:
        return []
    return kept


def _wait_after_send(
    project: str,
    *,
    timeout: float,
    baseline: list[str] | None = None,
    sent: str = "",
    interval: float = SEND_WAIT_INTERVAL,
    grace: float = SEND_WAIT_GRACE,
) -> int:
    """Wait for a just-sent turn to finish, then print the answer.

    ``baseline`` is the target's output before the send and ``sent`` is the
    message; both exist to reject non-evidence. An idle state alone is not
    proof the turn ran: a TUI shows idle until the agent picks the message up,
    a fallback pane read echoes the brief, and the startup banner is chrome.
    The wait therefore requires a state transition (WORKING observed) or a
    genuine new answer (see ``_new_answer``), and settles at ``grace`` only
    after WORKING was seen (a silent turn that really ran).

    A provider error line in the pane is diagnostic only. Quota/429 errors are
    frequently transient (the agent retries and finishes), so the wait ends
    only on a settled state: IDLE/AWAITING_INPUT, or FAILED that persists for
    ``SEND_WAIT_FAIL_CONFIRM`` without a new answer. The timeout bounds it.

    Returns 0 when the session settles (idle or awaiting input), 1 when the
    turn failed, 124 on timeout (no evidence the turn ended), 3 when the
    session disappeared. A timeout prints the state and the last pane line.
    """
    baseline = baseline or []
    start = time.monotonic()
    deadline = start + max(timeout, 0.0)
    saw_working = False
    failed_since: float | None = None
    pane_error: str | None = None
    next_pane_check = start
    while True:
        if get_pane(project) is None:
            print(f"Session not found: {project}", file=sys.stderr)
            return 3
        try:
            state = detect_full_state(project)
        except Exception as e:  # noqa: BLE001 - detection failure is not fatal
            print(f"warning: state detection failed ({e})", file=sys.stderr)
            state = SessionState.UNKNOWN

        now = time.monotonic()
        if now >= next_pane_check:
            next_pane_check = now + SEND_WAIT_PANE_CHECK
            pane_error = _pane_quota_error(project)

        answer = _new_answer(project, baseline, sent)
        answer_changed = bool(answer)
        if state == SessionState.WORKING:
            saw_working = True
        if state != SessionState.FAILED:
            failed_since = None

        settled = state == SessionState.AWAITING_INPUT
        if state == SessionState.FAILED:
            if failed_since is None:
                failed_since = now
            # FAILED that persists without a new answer is a real failure: a
            # running turn does not stay FAILED for the confirm window. A new
            # answer ends it at once (the agent reported its own error).
            if answer_changed or now - failed_since >= SEND_WAIT_FAIL_CONFIRM:
                settled = True
        elif state == SessionState.IDLE:
            if saw_working or answer_changed:
                settled = True
            elif now - start >= grace and pane_error:
                # Idle with no evidence it ever ran: the message may not have
                # reached the agent (echo, banner, provider hiccup). Only a
                # pane error lets us call it failed here; otherwise keep
                # waiting to the timeout instead of inventing a finish.
                print(f"{project}: failed")
                print(pane_error)
                return 1
        if settled:
            # A failed turn is not going to publish an answer; do not sit
            # through the transcript grace for it.
            if state != SessionState.FAILED and saw_working and not answer_changed:
                _await_answer_change(
                    project,
                    baseline,
                    sent,
                    min(SEND_WAIT_ANSWER_GRACE, max(deadline - time.monotonic(), 0.0)),
                    interval,
                )
            return _report_send_outcome(project, state, baseline, pane_error, sent)
        if now >= deadline:
            last_line = _last_pane_line(project) or "(no output)"
            print(
                f"Timeout ({timeout:.0f}s) waiting for {project}: session "
                f"{state.value}, last line: {last_line}",
                file=sys.stderr,
            )
            if pane_error:
                print(f"provider error seen in the pane: {pane_error}", file=sys.stderr)
            _hint(
                f"sending timed out (exit {SEND_WAIT_TIMEOUT_EXIT}) - no evidence "
                f"the turn ended. Inspect once: gg ps --json && gg logs "
                f"{project} 40; answer a form with: gg answer {project}; "
                f"do not re-send (it queues a second copy)"
            )
            return SEND_WAIT_TIMEOUT_EXIT
        time.sleep(interval)


def _safe_latest_response(project: str) -> list[str]:
    """Latest answer lines, or ``[]`` when the read fails."""
    try:
        return [line for line in get_latest_response(project) if line.strip()]
    except Exception:  # noqa: BLE001 - a failed read is not fatal here
        return []


def _pane_quota_error(project: str) -> str | None:
    """Provider usage-limit line visible in the pane, if any."""
    try:
        return detect_quota_error(capture_pane(project, lines=200))
    except Exception:  # noqa: BLE001 - best-effort diagnosis
        return None


def _await_answer_change(
    project: str, baseline: list[str], sent: str, budget: float, interval: float
) -> None:
    """Give a batch-flushed transcript time to publish the reply."""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if _new_answer(project, baseline, sent):
            return
        time.sleep(interval)


def _report_send_outcome(
    project: str,
    state: SessionState,
    baseline: list[str] | None = None,
    pane_error: str | None = None,
    sent: str = "",
) -> int:
    """Print the settled state and the target's answer."""
    print(f"{project}: {state.value}")
    lines = _new_answer(project, baseline, sent)
    if not lines and baseline:
        print(
            f"warning: no new output from {project}; the turn did not produce "
            f"a message (check gg logs {project} 40)",
            file=sys.stderr,
        )
        lines = []
    if state == SessionState.FAILED and not lines:
        # A failed transcript often carries no answer text, only a provider
        # error in the pane (quota, auth). Report it so the sender does not
        # have to go digging on the first call.
        error = pane_error if pane_error is not None else _pane_quota_error(project)
        if error:
            print(error)
    for line in lines:
        print(line)
    return 1 if state == SessionState.FAILED else 0


def _resolve_answer(question: AgentQuestion, answer: str) -> str:
    """Map one answer arg to the text to type: option index, label, or free text."""
    stripped = answer.strip()
    if stripped.isdigit():
        idx = int(stripped)
        if not 1 <= idx <= len(question.options):
            raise ValidationError(
                f"option {idx} out of range (1..{len(question.options)}) "
                f"for: {question.text or '(no text)'}"
            )
        return question.options[idx - 1].label
    for option in question.options:
        if option.label.lower() == stripped.lower():
            return option.label
    return answer


def _print_pending_question(pending: PendingQuestion) -> None:
    """Render a pending question form for the terminal."""
    for i, question in enumerate(pending.questions, start=1):
        header = question.text or "(no question text)"
        print(f"Q{i}: {header}")
        for j, option in enumerate(question.options, start=1):
            desc = f" — {option.description}" if option.description else ""
            print(f"  {j}) {option.label}{desc}")
        if not question.options:
            print("  (free-text answer)")


def cmd_answer(project: str, answers: list[str]) -> int:
    """Answer the agent's pending question, then deliver queued messages.

    With no answers, prints the pending form. Otherwise expects one answer
    per question: a 1-based option index, an option label, or free text.
    """
    validate_project(project)
    if get_pane(project) is None:
        print(f"Session not found: {project}", file=sys.stderr)
        return 3

    pending = get_pending_question(project)
    if pending is None:
        state = _safe_full_state(project)
        print(
            f"No pending question in '{project}' (state: {state.value})",
            file=sys.stderr,
        )
        return 1

    if not answers:
        _print_pending_question(pending)
        print(
            "\nAnswer with: gg answer <project> <option...> "
            "(1-based index, label, or free text — one per question)"
        )
        return 0

    if len(answers) != len(pending.questions):
        _print_pending_question(pending)
        print(
            f"\nThis form has {len(pending.questions)} question(s); "
            f"got {len(answers)} answer(s).",
            file=sys.stderr,
        )
        return 2

    resolved = [
        _resolve_answer(question, answer)
        for question, answer in zip(pending.questions, answers, strict=False)
    ]
    for text in resolved:
        send_command(project, text)

    # The answered form may have been blocking queued messages.
    time.sleep(1.0)
    delivered = _deliver_queued(project)
    if delivered:
        print(f"✓ Delivered {delivered} queued message(s) to {project}")

    print(f"✓ Answered {project}")
    return 0


_SINCE_RE = re.compile(r"^(\d+)([smhd])$")


def _parse_since(since: str) -> str:
    """Validate a ``--since`` duration and return tmux start syntax.

    Accepts e.g. ``30s``, ``5m``, ``2h``, ``1d`` (tmux >= 3.2 time syntax).
    """
    m = _SINCE_RE.match(since.strip().lower())
    if not m:
        raise ValidationError(
            f"invalid --since {since!r}: expected e.g. 30s, 5m, 2h, 1d"
        )
    return f"-{m.group(1)}{m.group(2)}"


_SINCE_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _since_seconds(since: str) -> int:
    """Return the --since duration in seconds."""
    m = _SINCE_RE.match(since.strip().lower())
    assert m is not None  # callers validate via _parse_since first
    return int(m.group(1)) * _SINCE_UNIT_SECONDS[m.group(2)]


def _since_empty_warning(pane: object, since_seconds: int) -> str:
    """Explain an empty --since result instead of implying silence.

    tmux timestamps scrollback lines when they are created; a TUI that
    redraws in place creates no new lines, so a busy session can have zero
    lines "newer than 2m" while its screen changes constantly.
    """
    window = getattr(pane, "window", None)
    activity = getattr(window, "window_activity", None)
    hint = "Use --follow to watch live output."
    if activity:
        age = int(time.time()) - int(activity)
        if age <= since_seconds:
            return (
                f"pane was active {age}s ago, but tmux has no scrollback "
                f"lines newer than the requested window: TUI redraws in "
                f"place do not create new lines. {hint}"
            )
    return (
        "no pane lines newer than the requested window (tmux timestamps "
        f"lines when they are created; in-place TUI output matches "
        f"nothing). {hint}"
    )


def _ts_now() -> str:
    """Local timestamp for ``--ts`` prefixes."""
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _visible_lines(lines_data: list[str], agent: str, raw: bool) -> list[str]:
    """Return the printable lines for a capture (raw or agent-cleaned)."""
    if raw:
        return [ANSI_ESCAPE.sub("", line).rstrip() for line in lines_data]

    try:
        validate_agent(agent)
    except ValidationError:
        agent = "generic"

    cleaner = TmuxCleaner(agent)
    # Use clean_batch so the typing-region filter is applied.
    cleaned_lines = cleaner.clean_batch(lines_data)

    out: list[str] = []
    empty_line_count = 0
    for cleaned in cleaned_lines:
        # Skip separators and status bars
        if cleaned.line_type in {LineType.SEPARATOR, LineType.STATUS_BAR}:
            empty_line_count = 0
            continue

        if not cleaned.is_visible:
            continue

        if cleaned.line_type == LineType.PROMPT_MARKER:
            out.extend(["", "", cleaned.cleaned])
            empty_line_count = 0
        elif cleaned.cleaned:
            # Regular content - emit pending empty lines first (max 2)
            out.extend([""] * min(empty_line_count, 2))
            out.append(cleaned.cleaned)
            empty_line_count = 0
        else:
            # Empty line - count but don't emit yet
            empty_line_count += 1
    return out


def _logs_json(
    project: str,
    visible: list[str],
    ts: bool,
    raw: bool,
    warning: str | None = None,
    *,
    since: str | None = None,
    memory: dict | None = None,
) -> str:
    """Serialize one capture batch as a stable JSON object.

    tmux records no per-line timestamps, so ``ts`` is the time of this
    capture and ``ts_kind`` says so. A null timestamp was useless to a
    caller that had to decide whether a session had done anything, so the
    field is always populated (``--ts`` only affects text output).
    """
    captured_at = _ts_now()
    payload: dict = {
        "project": project,
        "captured_at": captured_at,
        "raw": raw,
        "ts_kind": "capture",
        "lines": [{"text": line, "ts": captured_at} for line in visible],
    }
    if since is not None:
        payload["since"] = since
    if warning:
        payload["warning"] = warning
    if memory is not None:
        payload["memory"] = memory
    return json.dumps(payload, ensure_ascii=False)


def _since_window_ineffective(pane: object, start: int | str, raw: bool) -> bool:
    """True when ``--since`` returned the visible screen unchanged.

    A TUI on the alternate screen has no scrollback at all: ``-S -10m``
    returns exactly the screen, so a caller cannot tell old output from new.
    Comparing the windowed capture with the plain screen capture detects it
    without relying on tmux format internals.
    """
    try:
        windowed = (
            pane.capture_pane(  # type: ignore[attr-defined]
                start=start, join_wrapped=not raw, escape_sequences=True
            )
            or []
        )
        screen = (
            pane.capture_pane(  # type: ignore[attr-defined]
                join_wrapped=not raw, escape_sequences=True
            )
            or []
        )
    except Exception:  # noqa: BLE001 - a failed probe must not hide the capture
        return False
    return bool(screen) and windowed == screen


def _logs_follow(
    project: str,
    capture: Callable[[], list[str]],
    *,
    raw: bool,
    agent: str,
    ts: bool,
    as_json: bool,
) -> int:
    """Stream new pane output until Ctrl-C."""
    prev: list[str] = []
    print(f"Following {project} (Ctrl-C to stop)", file=sys.stderr)
    try:
        while True:
            current = capture()
            new = current[len(prev) :] if current[: len(prev)] == prev else current
            prev = current
            if new:
                visible = _visible_lines(new, agent, raw)
                if visible:
                    if as_json:
                        print(_logs_json(project, visible, ts, raw), flush=True)
                    else:
                        stamp = f"{_ts_now()} " if ts else ""
                        for line in visible:
                            print(f"{stamp}{line}")
                        sys.stdout.flush()
            time.sleep(1.0)
    except KeyboardInterrupt:
        return 0


def _print_logs_header(project: str) -> None:
    print(f"\n{'=' * 60}")
    print(f"Project: {project}")
    print(f"{'=' * 60}\n")


#: Text-mode recall snippets are for reading; JSON keeps memory's full value.
MEMORY_SNIPPET_MAX = 160
#: Escaped control characters inside JSON/tool-output snippets.
_SNIPPET_ESCAPE_RE = re.compile(r"\\[nrtbf]")
#: omp/agent session timestamps, e.g. 2026-12-06T13-07-48-935Z.
_SESSION_ISO_RE = re.compile(
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"T(?P<hour>\d{2})-(?P<minute>\d{2})-\d{2}(?:-\d+)?Z"
)
#: jcode session files, e.g. session_vole_1796565610772_7c40.jsonl.
_JCODE_EPOCH_RE = re.compile(r"^session_(?P<name>[^_]+)_(?P<ms>\d{10,13})_")
#: kimi workspace buckets, e.g. wd_gg-voice_b684af0ced28.
_KIMI_BUCKET_RE = re.compile(r"^wd_(?P<name>.+)_(?P<hash>[0-9a-f]{12})$")


def _kimi_timestamp(value: object) -> datetime | None:
    """A state timestamp as local time: epoch ms or an ISO string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value) / 1000)
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdigit():
            try:
                return datetime.fromtimestamp(int(text) / 1000)
            except (ValueError, OSError, OverflowError):
                return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone()
        except ValueError:
            return None
    return None


#: Only the head of a kimi log is scanned; the first timestamp is at the top.
_KIMI_LOG_PREFIX = 64 * 1024
_KIMI_LOG_ISO_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
)


def _kimi_log_label(session: Path) -> str | None:
    """Label a kimi ``.../session_<id>/logs/*.log`` from its first ISO time.

    Reads at most 64 KiB. Missing/unreadable/timestamp-less logs fall back to
    the sibling ``state.json`` when possible, then to the caller's path label.
    Only the documented ``.kimi-code/sessions/wd_<project>_<hash>/session_<id>/
    logs/*.log`` layout is read.
    """
    if session.suffix != ".log" or session.parent.name != "logs":
        return None

    parts = session.parts
    for index, part in enumerate(parts):
        match = _KIMI_BUCKET_RE.match(part)
        if not match:
            continue
        if (
            index < 2
            or parts[index - 1] != "sessions"
            or parts[index - 2] != ".kimi-code"
            or index + 2 >= len(parts)
            or not parts[index + 1].startswith("session_")
            or parts[index + 2] != "logs"
        ):
            continue

        try:
            with session.open("rb") as handle:
                prefix = handle.read(_KIMI_LOG_PREFIX)
        except OSError:
            prefix = b""

        if prefix:
            text = prefix.decode("utf-8", "replace")
            found = _KIMI_LOG_ISO_RE.search(text)
            if found is not None:
                stamp = _kimi_timestamp(found.group(0))
                if stamp is not None:
                    return f"{stamp:%Y-%m-%d %H:%M}  {match['name']}"

        # No usable log timestamp: the session state may still have one.
        return _kimi_state_label(session.parent.parent / "state.json")
    return None


def _kimi_state_label(session: Path) -> str | None:
    """Label a kimi ``state.json`` from its updatedAt/createdAt timestamp.

    Only the documented layout ``.../.kimi-code/sessions/wd_<project>_<hash>/
    session_<id>/state.json`` is read. Missing, unreadable, malformed, or
    timestamp-less JSON returns None so the caller keeps the path label.
    """
    if session.name != "state.json":
        return None

    parts = session.parts
    for index, part in enumerate(parts):
        match = _KIMI_BUCKET_RE.match(part)
        if not match:
            continue
        if (
            index < 2
            or parts[index - 1] != "sessions"
            or parts[index - 2] != ".kimi-code"
            or index + 1 >= len(parts)
            or not parts[index + 1].startswith("session_")
        ):
            continue
        try:
            data = json.loads(session.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        for key in ("updatedAt", "createdAt"):
            stamp = _kimi_timestamp(data.get(key))
            if stamp is not None:
                return f"{stamp:%Y-%m-%d %H:%M}  {match['name']}"
        return None
    return None


def _hit_label(path: str) -> str:
    """A compact ``YYYY-MM-DD HH:MM  name`` label, or the full path.

    The timestamp comes from the nearest path component (omp file names or a
    timestamped session directory); ``name`` is the containing directory, so
    ``.../-gg-core/2026-...jsonl`` becomes ``gg-core`` and
    ``.../2026-.../local/2.log`` becomes ``local``. jcode's epoch filename is
    parsed too; layouts without a parseable timestamp (kimi ``wd_*``) keep the
    full path. JSON always keeps the original path.
    """
    session = Path(path)
    parts = session.parts
    for index in range(len(parts) - 1, -1, -1):
        match = _SESSION_ISO_RE.search(parts[index])
        if not match:
            continue
        if index == len(parts) - 1:
            # Timestamp in the file name: the containing bucket/project.
            name = session.parent.name or session.name
        elif index == len(parts) - 2:
            # A file directly inside a timestamped session directory: use the
            # directory above it (e.g. -gg-core), not the long session id.
            name = Path(*parts[:index]).name or session.parent.name
        else:
            # Deeper under a timestamped directory (e.g. .../local/2.log).
            name = session.parent.name or session.name
        if name.startswith("-") and len(name) > 1:
            name = name[1:]
        return (
            f"{match['year']}-{match['month']}-{match['day']} "
            f"{match['hour']}:{match['minute']}  {name}"
        )

    kimi = _kimi_state_label(session)
    if kimi is None:
        kimi = _kimi_log_label(session)
    if kimi is not None:
        return kimi

    epoch = _JCODE_EPOCH_RE.match(session.name)
    if epoch:
        try:
            stamp = datetime.fromtimestamp(int(epoch["ms"]) / 1000)
        except (ValueError, OSError, OverflowError):
            return path
        return f"{stamp:%Y-%m-%d %H:%M}  {epoch['name']}"
    return path


def _text_snippet(snippet: str) -> str:
    """One readable line for a raw transcript snippet.

    Memory already bounds snippets to ~300 bytes, but they are often raw JSONL
    or escaped tool output. Collapse whitespace/escapes, strip ANSI/control
    bytes, and cap the result; the JSON output keeps the original.
    """
    text = ANSI_ESCAPE.sub("", snippet)
    text = _SNIPPET_ESCAPE_RE.sub(" ", text)
    text = text.replace('\\"', '"')
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = " ".join(text.split())
    if len(text) > MEMORY_SNIPPET_MAX:
        text = text[: MEMORY_SNIPPET_MAX - 1].rstrip() + "…"
    return text


def _print_memory_sections(memory: dict) -> None:
    """Print the on-demand memory additions under the pane log."""
    if "recall" in memory:
        print(f"\n--- Prior sessions (memory: {memory.get('query', '')}) ---")
        hits = memory["recall"]
        if memory.get("recall_warning"):
            print("(memory unavailable - see warning)")
        elif hits:
            for hit in hits:
                print(f"{_hit_label(hit['path'])}\t{_text_snippet(hit['snippet'])}")
        else:
            print("(no prior-session hits for this project)")
    if "brief" in memory:
        print("\n--- Memory brief ---")
        text = memory.get("brief")
        if text is not None:
            print(text or "(empty)")
            if memory.get("brief_warning"):
                print("(brief is not project-scoped - see warning)")
        else:
            print("(memory unavailable - see warning)")


def _known_project(project: str) -> bool:
    """Whether the project's workspace exists (not whether a pane is live)."""
    return (Path.home() / project).is_dir()


def _missing_project(project: str, as_json: bool) -> int:
    """The shared session-not-found shape/exit for logs."""
    if as_json:
        print(json.dumps({"project": project, "error": "session not found"}))
    else:
        print(f"Session not found: {project}", file=sys.stderr)
    return 3


def _collect_memory(
    project: str, recall: str | None, brief: bool
) -> tuple[dict | None, bool]:
    """Fetch memory sections, print each distinct warning once.

    Returns the payload and whether a requested section actually failed.
    An unscoped-brief fallback carries text and a warning, so it is a
    degradation, not a failure.
    """
    if recall is None and not brief:
        return None, False

    memory: dict = {}
    warnings: list[str] = []
    failed = False

    def add_warning(message: str) -> None:
        if message not in warnings:
            warnings.append(message)

    if recall is not None:
        hits, warning = memory_recall(project, recall)
        memory["query"] = recall
        memory["recall"] = [{"path": hit.path, "snippet": hit.snippet} for hit in hits]
        if warning:
            memory["recall_warning"] = warning
            add_warning(warning)
            failed = True
    if brief:
        text, warning = memory_brief(project)
        memory["brief"] = text
        if warning:
            memory["brief_warning"] = warning
            add_warning(warning)
            if text is None:
                failed = True
    if warnings:
        memory["warnings"] = warnings
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return memory, failed


def cmd_logs(
    project: str,
    lines: int = LOGS_DEFAULT_LINES,
    raw: bool = False,
    agent: str | None = None,
    ts: bool = False,
    since: str | None = None,
    follow: bool = False,
    as_json: bool = False,
    recall: str | None = None,
    brief: bool = False,
    no_pane: bool = False,
) -> int:
    """Show session logs using direct tmux capture.

    Args:
        project: Project name
        lines: Number of lines to capture (ignored with ``--since``)
        raw: If True, show raw output without cleaning
        agent: Agent type for cleaning; None resolves the session's
            recorded agent (falling back to DEFAULT_AGENT)
        ts: Prefix lines with the capture timestamp
        since: Only capture output newer than this (e.g. ``5m``, ``2h``)
        follow: Stream new output until Ctrl-C
        as_json: Emit one JSON object per capture batch instead of text
        recall: Query the memory library for prior sessions of this project
        brief: Append the project-scoped memory brief
        no_pane: With recall/brief, print only the memory section (no pane,
            banner, or footer)
    """
    validate_project(project)
    if follow and (recall is not None or brief):
        print(
            "--recall/--brief are one-shot and cannot be combined with --follow",
            file=sys.stderr,
        )
        return 2
    if recall is not None and not recall.strip():
        print("--recall requires a non-empty query", file=sys.stderr)
        return 2
    if no_pane and recall is None and not brief:
        print("--no-pane requires --recall or --brief", file=sys.stderr)
        return 2

    if no_pane:
        if not _known_project(project):
            return _missing_project(project, as_json)
        memory, memory_failed = _collect_memory(project, recall, brief)
        assert memory is not None  # the guard above requires recall/brief
        if as_json:
            print(_logs_json(project, [], ts, raw, since=since, memory=memory))
        else:
            _print_memory_sections(memory)
        return 1 if memory_failed else 0

    if agent is None:
        agent = resolve_agent(project)

    start: int | str = _parse_since(since) if since is not None else -lines

    pane = get_pane(project)

    if not pane:
        if recall is None and not brief:
            return _missing_project(project, as_json)
        # A stopped session has no pane, but its native transcript is exactly
        # what --recall/--brief are for; a directory is the existence signal.
        if not _known_project(project):
            return _missing_project(project, as_json)
        memory, memory_failed = _collect_memory(project, recall, brief)
        assert memory is not None
        if as_json:
            print(_logs_json(project, [], ts, raw, since=since, memory=memory))
        else:
            _print_logs_header(project)
            _print_memory_sections(memory)
            print(f"\n{'=' * 60}\n")
        return 1 if memory_failed else 0

    memory = None
    if recall is not None or brief:
        memory, _ = _collect_memory(project, recall, brief)

    def capture() -> list[str]:
        try:
            # The libtmux stub types `start` as int | "-", but tmux >= 3.2
            # also accepts relative time strings ("-5m"), which libtmux
            # passes through verbatim.
            data = pane.capture_pane(
                start=start,  # type: ignore[arg-type]
                join_wrapped=not raw,
                escape_sequences=True,
            )
        except Exception as e:
            raise GGError(f"Failed to capture pane: {e}") from e
        return data or []

    if follow:
        return _logs_follow(
            project, capture, raw=raw, agent=agent, ts=ts, as_json=as_json
        )

    lines_data = capture()
    warning: str | None = None
    if not lines_data:
        if since is not None:
            warning = _since_empty_warning(pane, _since_seconds(since))
        if as_json:
            print(
                _logs_json(
                    project, [], ts, raw, warning=warning, since=since, memory=memory
                )
            )
        else:
            if warning:
                print(f"warning: {warning}", file=sys.stderr)
            age = f" in the last {since}" if since else ""
            print(f"No output for {project}{age}")
            if memory is not None:
                _print_memory_sections(memory)
                print(f"\n{'=' * 60}\n")
        return 0

    visible = _visible_lines(lines_data, agent, raw)
    if since is not None and not visible:
        warning = (
            f"{len(lines_data)} captured line(s) within the window were "
            f"all filtered out by cleaning (agent={agent}); "
            f"try --raw or -a <agent>"
        )
    elif since is not None and _since_window_ineffective(pane, start, raw):
        warning = (
            f"--since {since} did not narrow the capture: this pane has no "
            f"scrollback in that window (alternate-screen TUI or in-place "
            f"redraws), so the visible screen is returned unfiltered. A line "
            f"here is not evidence that it is newer than {since}."
        )
    if as_json:
        print(
            _logs_json(
                project, visible, ts, raw, warning=warning, since=since, memory=memory
            )
        )
        return 0
    if warning:
        print(f"warning: {warning}", file=sys.stderr)

    _print_logs_header(project)

    stamp = f"{_ts_now()} " if ts else ""
    for line in visible:
        print(f"{stamp}{line}")

    if memory is not None:
        _print_memory_sections(memory)

    print(f"\n{'=' * 60}\n")
    return 0


def _attach_to_session(project: str) -> None:
    """Attach/switch to a tmux session.

    If the current process is already running inside a tmux client
    (``TMUX`` environment variable is set), use ``switch-client`` so we
    reuse the existing client instead of creating a nested attach. This
    avoids detaching the client from other sessions and making them look
    like they were closed.
    """
    validate_project(project)  # Security: validate project name before passing to tmux
    if os.environ.get("TMUX"):
        print(f"Switching to {project}...")
        os.execlp("tmux", "tmux", "switch-client", "-t", project)
    else:
        print(f"Attaching to {project}...")
        os.execlp("tmux", "tmux", "attach", "-t", project)


def cmd_attach(project: str) -> int:
    """Attach to a session."""
    _attach_to_session(project)
    return 0  # Never reached


def cmd_connect(
    project: str,
    agent: str | None,
    model: str | None = None,
    yolo: bool = False,
    auto: bool = False,
    worktree: str | None = None,
) -> int:
    """Start and attach to a session, optionally in a git worktree."""
    sessions = list_sessions()

    if project in sessions:
        print(f"Session '{project}' already running, attaching...")
        if agent:
            running_agent = resolve_agent(project)
            requested = validate_agent(agent)
            if running_agent != requested:
                print(
                    f"note: the session runs {running_agent}; '{agent}' only "
                    f"applies to a new start (gg stop {project} first, or "
                    f"gg restart {project} after `gg agent {project} {agent}`)",
                    file=sys.stderr,
                )
    else:
        resolved_agent = resolve_project_agent(project, agent)
        _warn_unsupported_agent_flags(resolved_agent, model, yolo, auto)
        model_str = f" ({model})" if model else ""
        mode_str = ""
        if auto:
            mode_str = " [auto]"
        elif yolo:
            mode_str = " [yolo]"
        record = _prepare_worktree(project, worktree)
        if record is not None:
            session_dir: Path | None = Path(record.path)
        else:
            # connect means "this project's session": resume the worktree the
            # project was last started in rather than silently switching
            # checkouts. A plain `gg start` stays on ~/<project>.
            session_dir = recorded_session_dir(project)
        print(
            f"Starting session '{project}' with {resolved_agent}{model_str}{mode_str}..."
        )
        start_session(
            project,
            resolved_agent,
            model=model,
            yolo=yolo,
            auto=auto,
            session_dir=session_dir,
        )
        print(f"✓ Started session '{project}'")

    _attach_to_session(project)
    return 0  # Never reached


def _pane_fingerprint(project: str) -> str:
    """Content hash of the session's current pane (for --changed)."""
    lines = capture_pane(project, lines=50)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _wait_for_job(
    project: str, job_id: str, *, timeout: float | None, interval: float = 1.0
) -> int:
    """Wait for a ``JOB <id>: DONE|BLOCKED|ESCALATE`` report to appear.

    Exit codes follow the job vocabulary: 0 DONE, 3 BLOCKED, 4 ESCALATE,
    124 on timeout. A target that died before reporting yields 124, not a
    callback: there is no supervisor here, so timeout plus state is the
    boundary.
    """
    start = time.time()
    while True:
        status = _job_status(project, job_id)
        if status is not None:
            print(f"{project}: JOB {job_id}: {status}")
            return {"DONE": 0, "BLOCKED": 3, "ESCALATE": 4}[status]
        if timeout is not None and time.time() - start >= timeout:
            try:
                state = detect_full_state(project).value
            except Exception:  # noqa: BLE001 - diagnosis must not raise
                state = SessionState.UNKNOWN.value
            last = _last_pane_line(project) or "(no output)"
            print(
                f"Timeout ({timeout}s) waiting for JOB {job_id}: "
                f"session {state}, last line: {last}",
                file=sys.stderr,
            )
            _hint(
                f"no JOB {job_id} report arrived. Inspect with: "
                f"gg ps --json && gg logs {project} 40; a target that died "
                f"before reporting cannot call back, so this timeout is the "
                f"signal"
            )
            return 124
        time.sleep(interval)


def cmd_wait(
    project: str,
    *,
    mode: str | None,
    timeout: float | None = None,
    interval: float = 1.0,
    job: str | None = None,
) -> int:
    """Block until a session reaches a state (or its pane changes).

    Modes:
        --idle:      state becomes idle
        --blocked:   state becomes awaiting_input or failed
        --changed:   the pane content differs from the start of the wait
        --job ID:    a ``JOB ID: DONE|BLOCKED|ESCALATE`` report appears

    ``--job`` keys on the report itself, not on an idle turn: a target that
    died before sending one makes the wait time out (124) rather than
    pretending the work finished. The timeout prints the session state and
    the last log line, so a timeout is diagnosable without a second call.

    Args:
        project: Project name (the session that receives the report)
        mode: one of "idle", "blocked", "changed", "job"
        timeout: give up after this many seconds (default: wait forever)
        interval: poll interval in seconds
        job: job id for "job" mode (implies mode="job")

    Returns:
        State modes: 0 condition met, 1 timeout, 3 no session.
        Job mode: 0 DONE, 3 BLOCKED, 4 ESCALATE, 124 timeout, 1 no session.
    """
    validate_project(project)
    if job is not None:
        if mode is not None:
            print(
                "--job cannot be combined with --idle/--blocked/--changed",
                file=sys.stderr,
            )
            return 2
        _validate_job_id(job)
        mode = "job"
    if mode not in ("idle", "blocked", "changed", "job"):
        print(f"Unknown wait mode: {mode}", file=sys.stderr)
        return 2
    if get_pane(project) is None:
        print(f"Session not found: {project}", file=sys.stderr)
        # 3 means BLOCKED in job mode, so a missing session cannot use it.
        return 1 if mode == "job" else 3
    if mode == "job":
        if job is None:  # unreachable: --job sets both, kept explicit for -O
            print("job mode needs --job ID", file=sys.stderr)
            return 2
        return _wait_for_job(project, job, timeout=timeout, interval=interval)

    def condition_met() -> tuple[bool, str]:
        if mode == "changed":
            return _pane_fingerprint(project) != baseline, "pane changed"
        state = detect_full_state(project)
        if mode == "idle":
            return state == SessionState.IDLE, state.value
        return state in (
            SessionState.AWAITING_INPUT,
            SessionState.FAILED,
        ), state.value

    baseline = _pane_fingerprint(project)
    # Settle before comparing so a live TUI's constant redraw does not
    # trip --changed on the two baseline captures taken microseconds apart.
    time.sleep(interval)
    start = time.time()
    while True:
        met, detail = condition_met()
        if met:
            print(f"{project}: {detail}")
            return 0
        if timeout is not None and time.time() - start >= timeout:
            print(
                f"Timeout ({timeout}s) waiting for {project} to become "
                f"{mode} (last: {detail})",
                file=sys.stderr,
            )
            return 1
        time.sleep(interval)


#: Cancel key per agent, verified by probe (see AGENTS.md "Interrupt"):
#: omp turns end on Escape, jcode on Ctrl-C, both without losing the session.
INTERRUPT_KEYS: dict[str, str] = {"omp": "Escape", "jcode": "C-c"}
#: How long to wait for the cancelled turn to leave WORKING.
INTERRUPT_VERIFY_TIMEOUT = 8.0


def cmd_interrupt(
    project: str, *, key: str | None = None, timeout: float = INTERRUPT_VERIFY_TIMEOUT
) -> int:
    """Cancel the running turn without destroying the session.

    The key is per agent and only shipped where a probe confirmed it leaves
    the session usable (omp: Escape, jcode: Ctrl-C). Any other agent needs an
    explicit ``--key``; ``gg stop`` remains the destructive fallback.

    Returns:
        0 when interrupted (or nothing was running), 1 when the cancel key
        did not take effect, 2 for an agent without a verified key, 3 when
        the session does not exist.
    """
    validate_project(project)
    if get_pane(project) is None:
        print(f"Session not found: {project}", file=sys.stderr)
        return 3
    agent = resolve_agent(project)
    cancel_key = key or INTERRUPT_KEYS.get(agent)
    if not cancel_key:
        print(
            f"no verified cancel key for agent '{agent}'. Pass --key (e.g. "
            f"'Escape' or 'C-c') to try one; gg stop destroys the session.",
            file=sys.stderr,
        )
        return 2

    state = _safe_full_state(project)
    if state != SessionState.WORKING:
        print(f"{project}: {state.value}; nothing to interrupt")
        return 0

    if not send_keys(project, cancel_key, literal=False):
        print(f"{project}: could not send '{cancel_key}'", file=sys.stderr)
        return 1
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.5)
        state = _safe_full_state(project)
        if state != SessionState.WORKING:
            print(f"{project}: interrupted ({state.value}, key '{cancel_key}')")
            return 0
    print(
        f"{project}: still working after {timeout:.0f}s; '{cancel_key}' did not "
        f"cancel the turn (session kept)",
        file=sys.stderr,
    )
    return 1


def _path_mechanism(home: Path, symlink: Path | None = None) -> tuple[str, list[Path]]:
    """Return (description, missing-rc-files) for how gg gets on PATH.

    Mechanism is 'symlink' when /usr/local/bin/gg exists, 'rc block' when a
    marker-commented block is present in ~/.zshenv or ~/.profile, else
    'neither'.
    """
    if symlink is None:
        symlink = Path("/usr/local/bin/gg")
    if symlink.is_symlink() or symlink.exists():
        target = os.readlink(symlink) if symlink.is_symlink() else str(symlink)
        return f"symlink ({symlink} -> {target})", []
    rc_files = [home / ".zshenv", home / ".profile"]
    present = []
    for rc in rc_files:
        try:
            if "gg-core PATH" in rc.read_text(encoding="utf-8", errors="ignore"):
                present.append(rc)
        except OSError:
            continue
    if present:
        return "rc block (" + ", ".join(str(p) for p in present) + ")", []
    return "neither", rc_files


def cmd_doctor(fix: bool = False) -> int:
    """Check gg-core installation health.

    Verifies:
    - gg wrapper is installed and executable
    - systemd service template exists
    - tmux is available
    - kimi-code is available (for kimi agent)
    - config files are valid
    - gg-core module can be imported

    Args:
        fix: If True, attempt to fix detected issues

    Returns:
        0 if healthy, 1 if issues found
    """
    issues: list[str] = []
    fixes: list[str] = []

    print("gg-core doctor")
    print("=" * 50)
    print(f"version: {version_string()}")

    # 1. Check gg wrapper
    gg_path = shutil.which("gg")
    if gg_path:
        print(f"✓ gg wrapper: {gg_path}")
    else:
        print("✗ gg wrapper: not found in PATH")
        issues.append("gg wrapper not in PATH")
        if fix:
            local_bin = Path.home() / ".local" / "bin"
            local_bin.mkdir(parents=True, exist_ok=True)
            src = Path(__file__).parent.parent.parent.parent / "bin" / "gg"
            if src.exists():
                dst = local_bin / "gg"
                shutil.copy2(src, dst)
                dst.chmod(0o755)
                fixes.append(f"Installed gg wrapper to {dst}")
                print("  → Fixed: installed gg wrapper")
            else:
                fixes.append("Could not find gg wrapper source")
                print("  → Could not fix: source not found")

    # 1b. Report how gg gets on PATH (rc block / symlink / neither) and the
    # resolved wrapper's version, so drift between hosts is visible.
    mech, missing_rc = _path_mechanism(Path.home())
    mech_ok = mech != "neither"
    print(f"{'✓' if mech_ok else '✗'} PATH mechanism: {mech}")
    if not mech_ok:
        issues.append("gg not on PATH (no /usr/local/bin symlink, no rc block)")
        print(f"  (no gg-core PATH block in: {', '.join(str(p) for p in missing_rc)})")
        if fix:
            print("  → Run: make install   (appends a marker-commented PATH block)")
    if gg_path:
        try:
            out = subprocess.run(
                [gg_path, "--version"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            reported = (out.stdout or out.stderr).strip()
            if out.returncode == 0 and reported:
                print(f"✓ wrapper version: {reported}")
            else:
                print(f"✗ wrapper version: 'gg --version' failed: {reported}")
                issues.append("wrapper --version failed")
        except (OSError, subprocess.SubprocessError) as e:
            print(f"✗ wrapper version: unreadable ({e})")
            issues.append(f"wrapper version unreadable: {e}")

    # 2. Check systemd service
    service_path = Path.home() / ".config" / "systemd" / "user" / "gg@.service"
    if service_path.exists():
        print(f"✓ systemd service: {service_path}")
    else:
        print("✗ systemd service: not installed")
        issues.append("systemd service not installed")
        if fix:
            service_path.parent.mkdir(parents=True, exist_ok=True)
            src = Path(__file__).parent.parent.parent.parent / "systemd" / "gg@.service"
            if src.exists():
                shutil.copy2(src, service_path)
                subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
                fixes.append(f"Installed systemd service to {service_path}")
                print("  → Fixed: installed systemd service")
            else:
                fixes.append("Could not find service template source")
                print("  → Could not fix: source not found")

    # 3. Check tmux
    tmux_path = shutil.which("tmux")
    if tmux_path:
        print(f"✓ tmux: {tmux_path}")
    else:
        print("✗ tmux: not found")
        issues.append("tmux not installed")

    # 4. Check agent binaries. The configured default agent is required;
    # other agents are optional.
    def _which(name: str) -> Path | None:
        found = shutil.which(name)
        return Path(found) if found else None

    agent_binaries: dict[str, list[Path | None]] = {
        # find_omp_binary/find_dsh_binary cover both install layouts and PATH,
        # so doctor agrees with the command the sessions actually run.
        "omp": [find_omp_binary()],
        "dsh": [find_dsh_binary()],
        "jcode": [find_jcode_binary()],
        "kimi": [_which("kimi"), Path.home() / ".kimi-code" / "bin" / "kimi"],
    }
    for agent, candidates in agent_binaries.items():
        found = next((c for c in candidates if c and c.exists()), None)
        if found:
            print(f"✓ {agent}: {found}")
        elif agent == DEFAULT_AGENT:
            print(f"✗ {agent} (default agent): not found")
            issues.append(f"{agent} (default agent) not installed")
        else:
            print(f"- {agent}: not found (optional)")

    # 5. Check gg-core module import
    try:
        import gg_core  # type: ignore[import-untyped]

        print(f"✓ gg-core module: {gg_core.__version__}")
    except ImportError as e:
        print(f"✗ gg-core module: import failed ({e})")
        issues.append(f"gg-core import failed: {e}")

    # 6. Check the default agent's config (only agents with a known file)
    config_paths: dict[str, Path] = {
        "omp": Path.home() / ".omp" / "agent" / "config.yml",
        "jcode": jcode_home() / "config.toml",
        "kimi": Path.home() / ".kimi-code" / "config.toml",
    }
    config_path = config_paths.get(DEFAULT_AGENT)
    if config_path is not None:
        if config_path.exists():
            print(f"✓ {DEFAULT_AGENT} config: {config_path}")
        else:
            print(f"- {DEFAULT_AGENT} config: not found ({config_path})")

    # 7. Recorded worktrees: report the stale ones (path gone or no longer
    # registered by git) so they can be pruned deliberately.
    try:
        projects = sorted(p.stem for p in (DATA_DIR / "worktrees").glob("*.json"))
    except OSError:
        projects = []
    stale = stale_records(projects) if projects else []
    if not projects:
        pass
    elif not stale:
        print(f"✓ worktrees: {len(projects)} recorded, all present")
    else:
        for project, record, reason in stale:
            print(f"✗ worktree {project}: {reason} ({record.path})")
            if fix:
                prune_repo(Path(record.repo))
                clear_worktree_record(project)
                fixes.append(f"pruned stale worktree record for {project}")
                print("  → Fixed: pruned the stale registration")
            else:
                issues.append(
                    f"stale worktree record for {project} ({reason}); "
                    f"run gg doctor --fix or git worktree prune in {record.repo}"
                )

    # Summary
    print("=" * 50)
    if not issues:
        print("All checks passed!")
        return 0

    print(f"Found {len(issues)} issue(s):")
    for issue in issues:
        print(f"  - {issue}")

    if fixes:
        print(f"\nApplied {len(fixes)} fix(es):")
        for fix_msg in fixes:
            print(f"  - {fix_msg}")

    return 1
