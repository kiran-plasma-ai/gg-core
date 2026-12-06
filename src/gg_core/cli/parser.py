"""CLI parser setup."""

from __future__ import annotations

import argparse

from .._config import LOGS_DEFAULT_LINES
from .._version import version_string

RECALL_HELP = (
    "Search prior sessions via the local memory package (on demand, "
    "at most 20 hits). A missing library warns; with --no-pane it "
    "exits 1."
)


def create_parser() -> argparse.ArgumentParser:
    """Create the argument parser."""
    parser = argparse.ArgumentParser(
        prog="gg",
        description="GitGantt session management - tmux-based AI agent sessions",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=version_string(),
        help="Show gg-core version and git commit, then exit",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # start command
    start_parser = subparsers.add_parser(
        "start",
        help="Start a new session",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "one checkout per session (delegation isolation):\n"
            "  gg start <project> --worktree <branch> runs the session in a\n"
            "  linked worktree of ~/<project> (created if missing, reused if\n"
            "  present), so a second session never shares an index:\n"
            "\n"
            "    gg start myrepo --worktree feat/x     # ~/gg-worktrees/myrepo/feat-x-<hash>\n"
            "    gg ps                                 # DIR shows the worktree\n"
            "    gg stop myrepo                        # worktree and its work stay\n"
            "    gg stop myrepo --remove-worktree      # remove it (dirty: --force)\n"
            "\n"
            "  Without --worktree the session runs in ~/<project> exactly as\n"
            "  before. Naming, branch rules, failure modes and lifecycle:\n"
            "  docs/worktree-isolation.md.\n"
            "\n"
            "other hosts: send/logs/wait/answer/stop are host-local. Run them\n"
            "  over ssh (ssh <host> 'gg logs <p> 40'), or delegate with\n"
            "  gg send <p> --reply-to <host>:<caller> so the target reports back.\n"
        ),
    )
    start_parser.add_argument("project", help="Project name")
    start_parser.add_argument(
        "agent",
        nargs="?",
        default=None,
        help=(
            "Agent to use (default: the project's last-used agent, then "
            "$GG_DEFAULT_AGENT or omp; e.g. omp, dsh, kimi, coder)"
        ),
    )
    start_parser.add_argument(
        "--model",
        "-m",
        dest="model",
        help="Model to use (e.g., deepseek/deepseek-v4-pro) - omp, jcode, kimi, coder, opencode",
    )
    start_parser.add_argument("--yolo", action="store_true", help="Enable YOLO mode")
    start_parser.add_argument(
        "--worktree",
        metavar="BRANCH",
        default=None,
        help=(
            "Run the session in a linked git worktree of ~/<project> instead "
            "of the repo itself (created or reused; see docs/worktree-isolation.md)"
        ),
    )
    start_parser.add_argument(
        "--auto",
        action="store_true",
        help="Start in auto permission mode (kimi --auto / omp --auto-approve)",
    )

    # stop command
    stop_parser = subparsers.add_parser(
        "stop",
        help="Stop a session",
    )
    stop_parser.add_argument("project", help="Project name")
    stop_parser.add_argument(
        "--remove-worktree",
        action="store_true",
        help=(
            "Also remove the session's git worktree (refused when it has "
            "uncommitted or untracked changes unless --force)"
        ),
    )
    stop_parser.add_argument(
        "--force", action="store_true", help="Remove a dirty worktree anyway"
    )

    # agent command
    agent_parser = subparsers.add_parser(
        "agent",
        help="Show or set a project's remembered agent (no session start)",
    )
    agent_parser.add_argument("project", help="Project name")
    agent_parser.add_argument(
        "agent",
        nargs="?",
        default=None,
        help=(
            "Agent to remember for this project (used by start/connect when "
            "no agent argument is given; e.g. omp, jcode, dsh, kimi)"
        ),
    )

    # restart command
    restart_parser = subparsers.add_parser(
        "restart",
        help="Restart session(s), waiting for idle agents (e.g. agent update rollout)",
    )
    restart_parser.add_argument(
        "projects",
        nargs="*",
        help="Project names (restarts sessions that are not running too)",
    )
    restart_parser.add_argument(
        "--all",
        dest="all_sessions",
        action="store_true",
        help="Restart all running sessions",
    )
    restart_parser.add_argument(
        "--force",
        action="store_true",
        help="Restart immediately even if the agent is working",
    )
    restart_parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        metavar="N",
        help="Seconds to wait per session for idle before skipping (default 600)",
    )

    # ps command
    ps_parser = subparsers.add_parser(
        "ps",
        help="List all sessions with state and activity",
    )
    ps_parser.add_argument(
        "--json", action="store_true", help="Emit JSON instead of a table"
    )
    ps_parser.add_argument(
        "--all",
        action="store_true",
        help="Merge sessions from every enabled host in the hosts config",
    )

    # hosts command
    hosts_parser = subparsers.add_parser(
        "hosts",
        help="List configured hosts (creates the config on first run)",
    )
    hosts_parser.add_argument(
        "--json", action="store_true", help="Emit JSON instead of a table"
    )

    # send command
    send_parser = subparsers.add_parser(
        "send",
        help="Send a command to a session",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "delegating a task:\n"
            '  gg send <project> "<brief>"            # returns once delivered\n'
            '  gg send <project> "<brief>" --wait     # optional: block, then print the answer\n'
            "\n"
            "  --wait is optional. Sending is the delegation; waiting is a\n"
            "  convenience for one-shot callers. A long-running caller can send and\n"
            "  check in later with: gg ps --json / gg logs <project> 40 / gg wait.\n"
            "\n"
            "  --reply-to [host:]project makes the target report back itself:\n"
            "  gg send <project> --reply --stdin <<'GGREPORT' ... (over ssh for\n"
            "  a remote host); the caller then does not poll at all.\n"
            "\n"
            "  message source (exactly one): text, --stdin, or --file PATH.\n"
            "  stdin and files keep quotes and newlines intact; there is no\n"
            "  length limit (long briefs are pasted, never truncated).\n"
            "\n"
            "  Write the brief self-contained, because the target cannot see your\n"
            "  conversation or files:\n"
            "    Task:     one line, imperative\n"
            "    Inputs:   repo/dir, branch, commit, paths\n"
            "    Done when: observable acceptance check (command, exit code, artifact)\n"
            "    Gates:    tests/lint/audit that must pass, and who runs them\n"
            "    Do not:   scope limits, files to leave alone, actions needing approval\n"
            "    Report:   what to send back (commit range, ledger row, blockers)\n"
            "    (with --reply-to, Report means: send it to the caller itself)\n"
            "\n"
            "  With --wait: 0 = the turn finished (answer printed), 1 = the turn\n"
            "  failed, 3 = no session, 124 = timeout (no evidence the turn\n"
            "  ended; the state and last pane line are printed).\n"
            "  --reply-to prints the job id; wait for that report with\n"
            "  gg wait <caller> --job <id> (0 DONE, 3 BLOCKED, 4 ESCALATE,\n"
            "  124 timeout - a dead target cannot call back).\n"
            "\n"
            "  target asks a question -> gg answer <project>   (gg send queues while\n"
            "  a form is up instead of typing into it)\n"
            "  re-check -> gg ps --json     read again -> gg logs <project> 40\n"
            "  do not re-send while it works: the second copy runs after the first\n"
        ),
    )
    send_parser.add_argument("project", help="Project name")
    send_parser.add_argument(
        "message",
        nargs="?",
        default=None,
        help="Message to send (or use --stdin / --file PATH)",
    )
    send_parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read the message from standard input (quotes and newlines survive)",
    )
    send_parser.add_argument(
        "--file",
        metavar="PATH",
        default=None,
        help="Read the message from PATH (quotes and newlines survive)",
    )
    send_parser.add_argument(
        "--reply", action="store_true", help="Mark as reply to a question"
    )
    send_parser.add_argument(
        "--no-queue",
        action="store_true",
        help="Refuse instead of queueing when the session awaits input",
    )
    send_parser.add_argument(
        "--wait",
        action="store_true",
        help="Optional: block until the target finishes the turn, then print its answer",
    )
    send_parser.add_argument(
        "--reply-to",
        metavar="[HOST:]PROJECT",
        default=None,
        help=(
            "Append an instruction telling the target to report back to "
            "PROJECT when done (host resolved via hosts.toml), so the "
            "caller does not need to poll"
        ),
    )
    send_parser.add_argument(
        "--job",
        metavar="ID",
        default=None,
        help=(
            "Job id used in the report envelope (default: generated). "
            "Needs --reply-to; wait for it with: gg wait <caller> --job ID"
        ),
    )
    send_parser.add_argument(
        "--wait-timeout",
        type=float,
        default=900.0,
        help="Seconds to wait with --wait (default: 900)",
    )

    # answer command
    answer_parser = subparsers.add_parser(
        "answer",
        help="Answer the agent's pending question (or show it)",
    )
    answer_parser.add_argument("project", help="Project name")
    answer_parser.add_argument(
        "answers",
        nargs="*",
        help="Option index, option label, or free text — one per question",
    )

    # logs command
    logs_parser = subparsers.add_parser(
        "logs",
        help="Show session logs",
    )
    logs_parser.add_argument("project", help="Project name")
    logs_parser.add_argument(
        "lines", nargs="?", type=int, default=LOGS_DEFAULT_LINES, help="Number of lines"
    )
    logs_parser.add_argument("--raw", action="store_true", help="Show raw output")
    logs_parser.add_argument(
        "--agent",
        "-a",
        default=None,
        help=(
            "Agent type for cleaning (default: the session's recorded agent, "
            "then $GG_DEFAULT_AGENT; e.g. omp, jcode, kimi, coder)"
        ),
    )
    logs_parser.add_argument(
        "--ts", action="store_true", help="Prefix lines with capture timestamp"
    )
    logs_parser.add_argument(
        "--since",
        help=(
            "Only capture output newer than this (e.g. 30s, 5m, 2h, 1d). An "
            "alternate-screen TUI has no scrollback, so the window cannot "
            "narrow the capture there and a warning says so"
        ),
    )
    logs_parser.add_argument(
        "--follow",
        "-f",
        action="store_true",
        help="Stream new output until Ctrl-C",
    )
    logs_parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "Emit JSON instead of text; every line carries a ts (the capture "
            "time, ts_kind=capture - tmux has no per-line timestamps)"
        ),
    )
    logs_parser.add_argument(
        "--recall",
        metavar="QUERY",
        default=None,
        help=RECALL_HELP,
    )
    logs_parser.add_argument(
        "--brief",
        action="store_true",
        help="Append the memory brief (docs + recent sessions) for the project",
    )
    logs_parser.add_argument(
        "--no-pane",
        action="store_true",
        help=(
            "With --recall/--brief, print only the memory section: no pane "
            "capture, Project banner, or footer"
        ),
    )

    # wait command
    wait_parser = subparsers.add_parser(
        "wait",
        help="Block until a session is idle/blocked or its pane changes",
    )
    wait_parser.add_argument("project", help="Project name")
    wait_modes = wait_parser.add_mutually_exclusive_group(required=True)
    wait_modes.add_argument(
        "--idle",
        action="store_const",
        const="idle",
        dest="mode",
        help="Wait until the session is idle",
    )
    wait_modes.add_argument(
        "--blocked",
        action="store_const",
        const="blocked",
        dest="mode",
        help="Wait until awaiting_input or failed",
    )
    wait_modes.add_argument(
        "--changed",
        action="store_const",
        const="changed",
        dest="mode",
        help="Wait until the pane content changes",
    )
    wait_modes.add_argument(
        "--job",
        metavar="ID",
        default=None,
        help=(
            "Wait for a 'JOB ID: DONE|BLOCKED|ESCALATE' report "
            "(exit 0 DONE, 3 BLOCKED, 4 ESCALATE, 124 timeout)"
        ),
    )
    wait_parser.add_argument(
        "--timeout", type=float, default=None, help="Give up after N seconds"
    )

    # interrupt command
    interrupt_parser = subparsers.add_parser(
        "interrupt",
        help="Cancel the running turn and keep the session",
    )
    interrupt_parser.add_argument("project", help="Project name")
    interrupt_parser.add_argument(
        "--key",
        default=None,
        help=(
            "tmux key to send (default: per agent - Escape for omp, C-c for "
            "jcode; other agents need this flag)"
        ),
    )
    interrupt_parser.add_argument(
        "--timeout",
        type=float,
        default=8.0,
        help="Seconds to wait for the turn to end (default: 8)",
    )

    # attach command
    attach_parser = subparsers.add_parser(
        "attach",
        help="Attach to a session",
    )
    attach_parser.add_argument("project", help="Project name")

    # connect command
    connect_parser = subparsers.add_parser(
        "connect",
        help="Start and attach to a session",
    )
    connect_parser.add_argument("project", help="Project name")
    connect_parser.add_argument(
        "agent",
        nargs="?",
        default=None,
        help=(
            "Agent to use (default: the project's last-used agent, then "
            "$GG_DEFAULT_AGENT or omp; e.g. omp, dsh, kimi, coder)"
        ),
    )
    connect_parser.add_argument(
        "--model",
        "-m",
        dest="model",
        help="Model to use (e.g., deepseek/deepseek-v4-pro) - omp, jcode, kimi, coder, opencode",
    )
    connect_parser.add_argument("--yolo", action="store_true", help="Enable YOLO mode")
    connect_parser.add_argument(
        "--worktree",
        metavar="BRANCH",
        default=None,
        help=(
            "Start in a linked git worktree of ~/<project> (created or "
            "reused). Without it, connect resumes the project's recorded "
            "worktree if it still exists"
        ),
    )
    connect_parser.add_argument(
        "--auto",
        action="store_true",
        help="Start in auto permission mode (kimi --auto / omp --auto-approve)",
    )

    # doctor command
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Check gg-core installation health",
    )
    doctor_parser.add_argument(
        "--fix",
        action="store_true",
        help="Attempt to fix detected issues",
    )

    return parser
