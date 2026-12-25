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
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

from .._config import (
    ANSI_ESCAPE,
    DATA_DIR,
    DEFAULT_AGENT,
    LOGS_DEFAULT_LINES,
    default_project_dir,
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
    remote_dir_expr,
)
from ..core.jcode import jcode_home
from ..core.memory import memory_brief, memory_recall
from ..core.session import (
    RESTART_WAIT_TIMEOUT,
    _use_direct_tmux,
    agent_preference,
    list_sessions,
    prepare_restart,
    prune_stale_dropin_dirs,
    resolve_agent,
    resolve_project_agent,
    send_command,
    set_agent_preference,
    stale_dropin_dirs,
    stale_dropin_max_age_days,
    start_session,
    stop_session,
    systemd_user_dir,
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
from ..core.worktree import remove_worktree as remove_project_worktree
from .parser import create_parser

_JOB_LINE_PREFIX = " \t\u00a0│┃╎╏║|╰╭╯╮─━┄┈├┤┌┐└┘┬┴┼>"
_JOB_REPLY_MARKER = re.compile(r"\[reply\]\s*", re.IGNORECASE)
SEND_WAIT_GRACE = 30.0
SEND_WAIT_ANSWER_GRACE = 15.0
SEND_WAIT_TIMEOUT = 900.0
SEND_WAIT_INTERVAL = 1.0
SEND_WAIT_PANE_CHECK = 5.0
SEND_WAIT_TIMEOUT_EXIT = 124
SEND_WAIT_FAIL_CONFIRM = 5.0
WAIT_JOB_LINES = 5000
JOB_ID_PATTERN = "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
MEMORY_SNIPPET_MAX = 160
_SNIPPET_ESCAPE_RE = re.compile(r"\\[nrtbf]")
_SESSION_ISO_RE = re.compile(
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"T(?P<hour>\d{2})-(?P<minute>\d{2})-\d{2}(?:-\d+)?Z"
)
_JCODE_EPOCH_RE = re.compile(r"^session_(?P<name>[^_]+)_(?P<ms>\d{10,13})_")
_KIMI_BUCKET_RE = re.compile(r"^wd_(?P<name>.+)_(?P<hash>[0-9a-f]{12})$")
_KIMI_LOG_PREFIX = 64 * 1024
_KIMI_LOG_ISO_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
)
_SINCE_RE = re.compile(r"^(\d+)([smhd])$")
_SINCE_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
NON_ANSWER_CHROME = re.compile(
    r"^\s*(?:What's New|Tip:|HINT|Press\s+[←→↑↓]|⇧⇥)", re.IGNORECASE
)
INTERRUPT_KEYS: dict[str, str] = {"omp": "Escape", "jcode": "C-c"}
INTERRUPT_VERIFY_TIMEOUT = 8.0


def run() -> int:
    args = create_parser().parse_args()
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
    handlers: dict[str, Callable[[], int]] = {
        "start": lambda: cmd_start(
            args.project, args.agent, model=args.model, yolo=args.yolo,
            auto=args.auto, worktree=args.worktree,
        ),
        "stop": lambda: cmd_stop(
            args.project, remove_worktree=args.remove_worktree, force=args.force
        ),
        "agent": lambda: cmd_agent(args.project, args.agent),
        "restart": lambda: cmd_restart(
            list(args.projects), all_sessions=args.all_sessions,
            force=args.force, timeout=args.timeout,
        ),
        "ps": lambda: cmd_ps(as_json=args.json, all_hosts=args.all),
        "sessions": lambda: cmd_ps(as_json=args.json, all_hosts=args.all),
        "hosts": lambda: cmd_hosts(as_json=args.json),
        "wait": lambda: cmd_wait(
            args.project, mode=args.mode, timeout=args.timeout, job=args.job
        ),
        "send": lambda: cmd_send(
            args.project, args.message, reply=args.reply, no_queue=args.no_queue,
            wait=args.wait, wait_timeout=args.wait_timeout, reply_to=args.reply_to,
            use_stdin=args.stdin, file_path=args.file, job=args.job,
        ),
        "answer": lambda: cmd_answer(args.project, list(args.answers)),
        "logs": lambda: cmd_logs(
            args.project, args.lines, raw=args.raw, agent=args.agent, ts=args.ts,
            since=args.since, follow=args.follow, as_json=args.json,
            recall=args.recall, brief=args.brief, no_pane=args.no_pane,
        ),
        "interrupt": lambda: cmd_interrupt(
            args.project, key=args.key, timeout=args.timeout
        ),
        "attach": lambda: cmd_attach(args.project),
        "connect": lambda: cmd_connect(
            args.project, args.agent, model=args.model, yolo=args.yolo,
            auto=args.auto, worktree=args.worktree,
        ),
        "doctor": lambda: cmd_doctor(fix=args.fix),
    }
    command = getattr(args, "command", None)
    handler = handlers.get(command) if isinstance(command, str) else None
    if handler is None:
        print(f"Unknown command: {getattr(args, 'command', None)}", file=sys.stderr)
        return 1
    return handler()


def _warn_unsupported_agent_flags(
    agent: str, model: str | None, yolo: bool, auto: bool
) -> None:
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
    if branch is None:
        return None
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
    resolved_agent = resolve_project_agent(project, agent)
    _warn_unsupported_agent_flags(resolved_agent, model, yolo, auto)
    model_str = f" ({model})" if model else ""
    mode_str = " [auto]" if auto else (" [yolo]" if yolo else "")
    record = _prepare_worktree(project, worktree)
    session_dir = Path(record.path) if record is not None else None
    print(f"Starting session '{project}' with {resolved_agent}{model_str}{mode_str}...")
    start_session(
        project, resolved_agent, model=model, yolo=yolo, auto=auto,
        session_dir=session_dir,
    )
    print(f"✓ Started session '{project}'")
    return 0


def cmd_stop(
    project: str, *, remove_worktree: bool = False, force: bool = False
) -> int:
    validate_project(project)
    if force and not remove_worktree:
        print("error: --force only applies with --remove-worktree", file=sys.stderr)
        return 2
    record = recorded_worktree(project)
    running = get_pane(project) is not None
    if remove_worktree and record is not None and not force and worktree_dirty(record):
        consequence = "the session was not stopped" if running else "nothing was removed"
        raise SessionError(
            f"{record.path} has uncommitted or untracked changes; refusing "
            f"to remove it ({consequence}). Commit/stash them, or pass --force."
        )
    if running:
        print(f"Stopping session '{project}'...")
        stop_session(project)
        print(f"✓ Stopped session '{project}'")
    elif not (remove_worktree and record is not None):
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
            print(f"✓ '{project}': already running (started concurrently)")
            continue
        except GGError as e:
            print(f"✗ '{project}': {e}", file=sys.stderr)
            failures += 1
            continue
        print(f"✓ Restarted '{project}'")
    return 1 if failures else 0


def _fmt_duration(seconds: int | None) -> str:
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
            active = bool(cwd) and os.path.realpath(str(cwd)) == os.path.realpath(record.path)
            row["worktree"] = {
                "path": record.path,
                "branch": record.branch,
                "active": active,
            }
        rows.append(row)
    return rows


def cmd_ps(as_json: bool = False, all_hosts: bool = False) -> int:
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


def _format_table(headers: tuple[str, ...], table: list[tuple[str, ...]]) -> None:
    widths = [max(len(h), *(len(row[i]) for row in table)) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * w for w in widths))
    for row in table:
        print("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))))


def _print_ps_table(rows: list[dict]) -> None:
    headers = ("HOST", "PROJECT", "AGENT", "STATE", "IDLE", "AGE", "DIR")
    table: list[tuple[str, ...]] = [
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
    _format_table(headers, table)


def cmd_hosts(as_json: bool = False) -> int:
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
    table: list[tuple[str, ...]] = []
    for h in hosts:
        if not h.enabled:
            table.append((h.name, h.ssh or "(local)", h.dir, "no", "-"))
            continue
        ok, detail = check_host(h)
        table.append(
            (
                h.name, h.ssh or "(local)", h.dir, "yes",
                "yes" if ok else f"no ({detail})",
            )
        )
    _format_table(headers, table)
    return 0


def _queue_dir() -> Path:
    d = DATA_DIR / "send-queue"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _queue_path(project: str) -> Path:
    return _queue_dir() / f"{project}.json"


def _queue_load(project: str) -> list[str]:
    try:
        data = json.loads(_queue_path(project).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [str(m) for m in data]


def _queue_write(project: str, messages: list[str]) -> None:
    if not messages:
        _queue_clear(project)
        return
    _queue_path(project).write_text(
        json.dumps(messages, ensure_ascii=False), encoding="utf-8"
    )


def _queue_append(project: str, message: str) -> int:
    messages = _queue_load(project)
    messages.append(message)
    _queue_write(project, messages)
    return len(messages)


def _queue_clear(project: str) -> None:
    with contextlib.suppress(OSError):
        _queue_path(project).unlink()


def _deliver_queued(project: str) -> int:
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
    try:
        return detect_full_state(project)
    except Exception as e:
        print(f"warning: state detection failed ({e}); sending blind", file=sys.stderr)
        return SessionState.UNKNOWN


def _parse_reply_target(spec: str) -> tuple[HostConfig | None, str]:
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


def _reply_command(target: str) -> tuple[str, str]:
    host, project = _parse_reply_target(target)
    remote_cmd = f"gg send {project} --reply --stdin"
    if host is None:
        return remote_cmd, project
    if host.dir:
        remote_cmd = f"cd {remote_dir_expr(host.dir)} && {remote_cmd}"
    ssh_cmd = f"ssh -o BatchMode=yes {shlex.quote(host.ssh)} {shlex.quote(remote_cmd)}"
    return ssh_cmd, f"{host.name}:{project}"


def _new_job_id() -> str:
    return f"job-{secrets.token_hex(4)}"


def _validate_job_id(job_id: str) -> str:
    if not re.match(JOB_ID_PATTERN, job_id):
        raise ValidationError(
            f"invalid job id {job_id!r}: use letters, digits, '.', '_', '-' "
            f"(starting alphanumeric, max 64 chars)"
        )
    return job_id


def _job_wait_hint(target: str, job_id: str | None) -> str:
    if not job_id:
        return "gg wait <caller> --job <id>"
    host, project = _parse_reply_target(target)
    command = f"gg wait {project} --job {job_id}"
    if host is None:
        return command
    return f"ssh -o BatchMode=yes {shlex.quote(host.ssh)} {shlex.quote(command)}"


def _normalize_job_line(line: str) -> str:
    plain = ANSI_ESCAPE.sub("", line).lstrip(_JOB_LINE_PREFIX)
    marker = _JOB_REPLY_MARKER.match(plain)
    if marker:
        plain = plain[marker.end():]
    return plain


def _job_status(project: str, job_id: str) -> str | None:
    pattern = re.compile(
        rf"JOB\s+{re.escape(job_id)}\s*:\s*(DONE|BLOCKED|ESCALATE)(?![|<])",
        re.IGNORECASE,
    )
    try:
        lines = capture_pane(project, lines=WAIT_JOB_LINES)
    except Exception:
        return None
    for line in reversed(lines):
        match = pattern.match(_normalize_job_line(line))
        if match:
            return match.group(1).upper()
    return None


def _last_pane_line(project: str) -> str:
    try:
        lines = capture_pane(project, lines=50)
    except Exception:
        return ""
    for line in reversed(lines):
        plain = ANSI_ESCAPE.sub("", line).strip()
        if plain:
            return plain
    return ""


def _callback_instruction(target: str, job: str) -> str:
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
        raise ValidationError(f"conflicting message sources: {', '.join(sources)} (use one)")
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
    if os.environ.get("GG_HINTS") == "1" or not sys.stderr.isatty():
        print(f"hint: {text}", file=sys.stderr)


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
    validate_project(project)
    message = _resolve_message(message, use_stdin=use_stdin, file_path=file_path)
    if reply:
        message = f"[Reply] {message}"
    job_id: str | None = None
    if job is not None and not reply_to:
        raise ValidationError("--job needs --reply-to (it names the report)")
    if reply_to:
        job_id = _validate_job_id(job) if job is not None else _new_job_id()
        message = f"{message}\n\n{_callback_instruction(reply_to, job_id)}"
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


def _normalize(text: str) -> str:
    return " ".join(text.split())


def _is_echo(text: str, sent: str) -> bool:
    normalized_sent = _normalize(sent)
    return bool(normalized_sent) and _normalize(text) == normalized_sent


def _new_answer(project: str, baseline: list[str] | None, sent: str) -> list[str]:
    lines = _safe_latest_response(project)
    kept = [line for line in lines if line.strip() and not NON_ANSWER_CHROME.match(line)]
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
        except Exception as e:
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
            if answer_changed or now - failed_since >= SEND_WAIT_FAIL_CONFIRM:
                settled = True
        elif state == SessionState.IDLE:
            if saw_working or answer_changed:
                settled = True
            elif now - start >= grace and pane_error:
                print(f"{project}: failed")
                print(pane_error)
                return 1
        if settled:
            if state != SessionState.FAILED and saw_working and not answer_changed:
                _await_answer_change(
                    project, baseline, sent,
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
    try:
        return [line for line in get_latest_response(project) if line.strip()]
    except Exception:
        return []


def _pane_quota_error(project: str) -> str | None:
    try:
        return detect_quota_error(capture_pane(project, lines=200))
    except Exception:
        return None


def _await_answer_change(
    project: str, baseline: list[str], sent: str, budget: float, interval: float
) -> None:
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
        error = pane_error if pane_error is not None else _pane_quota_error(project)
        if error:
            print(error)
    for line in lines:
        print(line)
    return 1 if state == SessionState.FAILED else 0


def _resolve_answer(question: AgentQuestion, answer: str) -> str:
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
    for i, question in enumerate(pending.questions, start=1):
        header = question.text or "(no question text)"
        print(f"Q{i}: {header}")
        for j, option in enumerate(question.options, start=1):
            desc = f" — {option.description}" if option.description else ""
            print(f"  {j}) {option.label}{desc}")
        if not question.options:
            print("  (free-text answer)")


def cmd_answer(project: str, answers: list[str]) -> int:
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
    time.sleep(1.0)
    delivered = _deliver_queued(project)
    if delivered:
        print(f"✓ Delivered {delivered} queued message(s) to {project}")
    print(f"✓ Answered {project}")
    return 0


def _parse_since(since: str) -> str:
    m = _SINCE_RE.match(since.strip().lower())
    if not m:
        raise ValidationError(f"invalid --since {since!r}: expected e.g. 30s, 5m, 2h, 1d")
    return f"-{m.group(1)}{m.group(2)}"


def _since_seconds(since: str) -> int:
    m = _SINCE_RE.match(since.strip().lower())
    assert m is not None
    return int(m.group(1)) * _SINCE_UNIT_SECONDS[m.group(2)]


def _since_empty_warning(pane: object, since_seconds: int) -> str:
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
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _visible_lines(lines_data: list[str], agent: str, raw: bool) -> list[str]:
    if raw:
        return [ANSI_ESCAPE.sub("", line).rstrip() for line in lines_data]
    try:
        validate_agent(agent)
    except ValidationError:
        agent = "generic"
    cleaner = TmuxCleaner(agent)
    cleaned_lines = cleaner.clean_batch(lines_data)
    out: list[str] = []
    empty_line_count = 0
    for cleaned in cleaned_lines:
        if cleaned.line_type in {LineType.SEPARATOR, LineType.STATUS_BAR}:
            empty_line_count = 0
            continue
        if not cleaned.is_visible:
            continue
        if cleaned.line_type == LineType.PROMPT_MARKER:
            out.extend(["", "", cleaned.cleaned])
            empty_line_count = 0
        elif cleaned.cleaned:
            out.extend([""] * min(empty_line_count, 2))
            out.append(cleaned.cleaned)
            empty_line_count = 0
        else:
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
    except Exception:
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
    prev: list[str] = []
    print(f"Following {project} (Ctrl-C to stop)", file=sys.stderr)
    try:
        while True:
            current = capture()
            new = current[len(prev):] if current[:len(prev)] == prev else current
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


def _kimi_timestamp(value: object) -> datetime | None:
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


def _kimi_buckets(parts: tuple[str, ...]) -> Iterator[tuple[int, re.Match[str]]]:
    for index, part in enumerate(parts):
        match = _KIMI_BUCKET_RE.match(part)
        if match and index >= 2 and parts[index - 1] == "sessions" and parts[index - 2] == ".kimi-code":
            yield index, match


def _kimi_log_label(session: Path) -> str | None:
    if session.suffix != ".log" or session.parent.name != "logs":
        return None
    parts = session.parts
    for index, match in _kimi_buckets(parts):
        if (
            index + 2 >= len(parts)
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
        return _kimi_state_label(session.parent.parent / "state.json")
    return None


def _kimi_state_label(session: Path) -> str | None:
    if session.name != "state.json":
        return None
    parts = session.parts
    for index, match in _kimi_buckets(parts):
        if index + 1 >= len(parts) or not parts[index + 1].startswith("session_"):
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
    session = Path(path)
    parts = session.parts
    for index in range(len(parts) - 1, -1, -1):
        match = _SESSION_ISO_RE.search(parts[index])
        if not match:
            continue
        if index == len(parts) - 1:
            name = session.parent.name or session.name
        elif index == len(parts) - 2:
            name = Path(*parts[:index]).name or session.parent.name
        else:
            name = session.parent.name or session.name
        if name.startswith("-") and len(name) > 1:
            name = name[1:]
        return (
            f"{match['year']}-{match['month']}-{match['day']} "
            f"{match['hour']}:{match['minute']}  {name}"
        )
    kimi = _kimi_state_label(session) or _kimi_log_label(session)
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
    text = ANSI_ESCAPE.sub("", snippet)
    text = _SNIPPET_ESCAPE_RE.sub(" ", text)
    text = text.replace('\\"', '"')
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = " ".join(text.split())
    if len(text) > MEMORY_SNIPPET_MAX:
        text = text[: MEMORY_SNIPPET_MAX - 1].rstrip() + "…"
    return text


def _print_memory_sections(memory: dict) -> None:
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
    return default_project_dir(project).is_dir()


def _missing_project(project: str, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"project": project, "error": "session not found"}))
    else:
        print(f"Session not found: {project}", file=sys.stderr)
    return 3


def _collect_memory(
    project: str, recall: str | None, brief: bool
) -> tuple[dict | None, bool]:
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
        assert memory is not None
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
    validate_project(project)
    if os.environ.get("TMUX"):
        print(f"Switching to {project}...")
        os.execlp("tmux", "tmux", "switch-client", "-t", project)
    else:
        print(f"Attaching to {project}...")
        os.execlp("tmux", "tmux", "attach", "-t", project)


def cmd_attach(project: str) -> int:
    _attach_to_session(project)
    return 0


def cmd_connect(
    project: str,
    agent: str | None,
    model: str | None = None,
    yolo: bool = False,
    auto: bool = False,
    worktree: str | None = None,
) -> int:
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
        mode_str = " [auto]" if auto else (" [yolo]" if yolo else "")
        record = _prepare_worktree(project, worktree)
        session_dir: Path | None
        if record is not None:
            session_dir = Path(record.path)
        else:
            session_dir = recorded_session_dir(project)
        print(
            f"Starting session '{project}' with {resolved_agent}{model_str}{mode_str}..."
        )
        start_session(
            project, resolved_agent, model=model, yolo=yolo, auto=auto,
            session_dir=session_dir,
        )
        print(f"✓ Started session '{project}'")
    _attach_to_session(project)
    return 0


def _pane_fingerprint(project: str) -> str:
    lines = capture_pane(project, lines=50)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _wait_for_job(
    project: str, job_id: str, *, timeout: float | None, interval: float = 1.0
) -> int:
    start = time.monotonic()
    while True:
        status = _job_status(project, job_id)
        if status is not None:
            print(f"{project}: JOB {job_id}: {status}")
            return {"DONE": 0, "BLOCKED": 3, "ESCALATE": 4}[status]
        if get_pane(project) is None:
            print(
                f"Session not found: {project} "
                f"(the caller session ended before JOB {job_id} reported)",
                file=sys.stderr,
            )
            return 1
        if timeout is not None and time.monotonic() - start >= timeout:
            try:
                state = detect_full_state(project).value
            except Exception:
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
        return 1 if mode == "job" else 3
    if mode == "job":
        if job is None:
            print("job mode needs --job ID", file=sys.stderr)
            return 2
        return _wait_for_job(project, job, timeout=timeout, interval=interval)

    def condition_met() -> tuple[bool, str]:
        if mode == "changed":
            return _pane_fingerprint(project) != baseline, "pane changed"
        state = detect_full_state(project)
        if mode == "idle":
            return state == SessionState.IDLE, state.value
        return state in (SessionState.AWAITING_INPUT, SessionState.FAILED), state.value

    baseline = _pane_fingerprint(project)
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


def cmd_interrupt(
    project: str, *, key: str | None = None, timeout: float = INTERRUPT_VERIFY_TIMEOUT
) -> int:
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
    issues: list[str] = []
    fixes: list[str] = []
    print("gg-core doctor")
    print("=" * 50)
    print(f"version: {version_string()}")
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
                [gg_path, "--version"], capture_output=True, text=True,
                timeout=15, check=False,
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
    if _use_direct_tmux():
        print("✓ session backend: direct tmux (macOS)")
    else:
        service_path = Path.home() / ".config" / "systemd" / "user" / "gg@.service"
        if service_path.exists():
            print(f"✓ systemd service: {service_path}")
        else:
            print("✗ systemd service: not installed")
            fixed_unit = False
            if fix:
                service_path.parent.mkdir(parents=True, exist_ok=True)
                src = Path(__file__).parent.parent.parent.parent / "systemd" / "gg@.service"
                if src.exists() and shutil.which("systemctl"):
                    shutil.copy2(src, service_path)
                    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
                    fixes.append(f"Installed systemd service to {service_path}")
                    print("  → Fixed: installed systemd service")
                    fixed_unit = True
            if not fixed_unit:
                issues.append("systemd service not installed")
        if systemd_user_dir().is_dir():
            if fix:
                pruned = prune_stale_dropin_dirs()
                if pruned:
                    fixes.append(f"pruned {len(pruned)} stale gg@ drop-in(s): {', '.join(pruned)}")
                    print(f"  → Fixed: pruned {len(pruned)} stale gg@ drop-in(s)")
                else:
                    print("✓ systemd units: no stale gg@ drop-ins")
            else:
                stale_dropins = stale_dropin_dirs()
                if stale_dropins:
                    names = ", ".join(project for project, _ in stale_dropins)
                    age = stale_dropin_max_age_days()
                    print(
                        f"✗ systemd units: {len(stale_dropins)} stale gg@ drop-in(s) "
                        f"older than {age:g}d ({names})"
                    )
                    issues.append(
                        f"{len(stale_dropins)} stale gg@ systemd drop-in(s) older than {age:g}d "
                        f"({names}); run gg doctor --fix"
                    )
                else:
                    print("✓ systemd units: no stale gg@ drop-ins")
    tmux_path = shutil.which("tmux")
    if tmux_path:
        print(f"✓ tmux: {tmux_path}")
    else:
        print("✗ tmux: not found")
        issues.append("tmux not installed")

    def _which(name: str) -> Path | None:
        found = shutil.which(name)
        return Path(found) if found else None

    agent_binaries: dict[str, list[Path | None]] = {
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
    try:
        import gg_core  # type: ignore[import-untyped]
        print(f"✓ gg-core module: {gg_core.__version__}")
    except ImportError as e:
        print(f"✗ gg-core module: import failed ({e})")
        issues.append(f"gg-core import failed: {e}")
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
