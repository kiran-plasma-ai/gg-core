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
    p = argparse.ArgumentParser(
        prog="gg",
        description="GitGantt session management - tmux-based AI agent sessions",
    )
    p.add_argument(
        "--version",
        action="version",
        version=version_string(),
        help="Show gg-core version and git commit, then exit",
    )
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser(
        "start",
        help="Start a new session",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "one checkout per session (delegation isolation):\n"
            "  gg start <project> --worktree <branch> runs the session in a\n"
            "  linked worktree of ~/<project> (created if missing, reused if\n"
            "  present), so a second session never shares an index:\n"
            "\n"
            "    gg start myrepo --worktree feat/x     # path chosen by wt (Worktrunk)\n"
            "                                         # or ~/myrepo.feat-x without wt\n"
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
    s.add_argument("project", help="Project name")
    s.add_argument(
        "agent",
        nargs="?",
        default=None,
        help=(
            "Agent to use (default: the project's last-used agent, then "
            "$GG_DEFAULT_AGENT or omp; e.g. omp, dsh, kimi, coder)"
        ),
    )
    s.add_argument(
        "--model", "-m", dest="model",
        help="Model to use (e.g., deepseek/deepseek-v4-pro) - omp, jcode, kimi, coder, opencode",
    )
    s.add_argument("--yolo", action="store_true", help="Enable YOLO mode")
    s.add_argument(
        "--worktree", metavar="BRANCH", default=None,
        help=(
            "Run the session in a linked git worktree of ~/<project> instead "
            "of the repo itself (created or reused via Worktrunk if installed, "
            "else git fallback; see docs/worktree-isolation.md)"
        ),
    )
    s.add_argument(
        "--auto", action="store_true",
        help="Start in auto permission mode (kimi --auto / omp --auto-approve)",
    )

    s = sub.add_parser("stop", help="Stop a session")
    s.add_argument("project", help="Project name")
    s.add_argument(
        "--remove-worktree", action="store_true",
        help=(
            "Also remove the session's git worktree (refused when it has "
            "uncommitted or untracked changes unless --force)"
        ),
    )
    s.add_argument("--force", action="store_true", help="Remove a dirty worktree anyway")

    s = sub.add_parser(
        "agent", help="Show or set a project's remembered agent (no session start)"
    )
    s.add_argument("project", help="Project name")
    s.add_argument(
        "agent", nargs="?", default=None,
        help=(
            "Agent to remember for this project (used by start/connect when "
            "no agent argument is given; e.g. omp, jcode, dsh, kimi)"
        ),
    )

    s = sub.add_parser(
        "restart",
        help="Restart session(s), waiting for idle agents (e.g. agent update rollout)",
    )
    s.add_argument(
        "projects", nargs="*",
        help="Project names (restarts sessions that are not running too)",
    )
    s.add_argument(
        "--all", dest="all_sessions", action="store_true",
        help="Restart all running sessions",
    )
    s.add_argument(
        "--force", action="store_true",
        help="Restart immediately even if the agent is working",
    )
    s.add_argument(
        "--timeout", type=float, default=None, metavar="N",
        help="Seconds to wait per session for idle before skipping (default 600)",
    )

    s = sub.add_parser(
        "ps", aliases=["sessions"],
        help="List all sessions with state and activity",
    )
    s.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    s.add_argument(
        "--all", action="store_true",
        help="Merge sessions from every enabled host in the hosts config",
    )

    s = sub.add_parser(
        "hosts", help="List configured hosts (creates the config on first run)"
    )
    s.add_argument("--json", action="store_true", help="Emit JSON instead of a table")

    s = sub.add_parser(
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
    s.add_argument("project", help="Project name")
    s.add_argument(
        "message", nargs="?", default=None,
        help="Message to send (or use --stdin / --file PATH)",
    )
    s.add_argument(
        "--stdin", action="store_true",
        help="Read the message from standard input (quotes and newlines survive)",
    )
    s.add_argument(
        "--file", metavar="PATH", default=None,
        help="Read the message from PATH (quotes and newlines survive)",
    )
    s.add_argument("--reply", action="store_true", help="Mark as reply to a question")
    s.add_argument(
        "--no-queue", action="store_true",
        help="Refuse instead of queueing when the session awaits input",
    )
    s.add_argument(
        "--wait", action="store_true",
        help="Optional: block until the target finishes the turn, then print its answer",
    )
    s.add_argument(
        "--reply-to", metavar="[HOST:]PROJECT", default=None,
        help=(
            "Append an instruction telling the target to report back to "
            "PROJECT when done (host resolved via hosts.toml), so the "
            "caller does not need to poll"
        ),
    )
    s.add_argument(
        "--job", metavar="ID", default=None,
        help=(
            "Job id used in the report envelope (default: generated). "
            "Needs --reply-to; wait for it with: gg wait <caller> --job ID"
        ),
    )
    s.add_argument(
        "--wait-timeout", type=float, default=900.0,
        help="Seconds to wait with --wait (default: 900)",
    )

    s = sub.add_parser(
        "answer", help="Answer the agent's pending question (or show it)"
    )
    s.add_argument("project", help="Project name")
    s.add_argument(
        "answers", nargs="*",
        help="Option index, option label, or free text — one per question",
    )

    s = sub.add_parser("logs", help="Show session logs")
    s.add_argument("project", help="Project name")
    s.add_argument(
        "lines", nargs="?", type=int, default=LOGS_DEFAULT_LINES, help="Number of lines"
    )
    s.add_argument("--raw", action="store_true", help="Show raw output")
    s.add_argument(
        "--agent", "-a", default=None,
        help=(
            "Agent type for cleaning (default: the session's recorded agent, "
            "then $GG_DEFAULT_AGENT; e.g. omp, jcode, kimi, coder)"
        ),
    )
    s.add_argument(
        "--ts", action="store_true", help="Prefix lines with capture timestamp"
    )
    s.add_argument(
        "--since",
        help=(
            "Only capture output newer than this (e.g. 30s, 5m, 2h, 1d). An "
            "alternate-screen TUI has no scrollback, so the window cannot "
            "narrow the capture there and a warning says so"
        ),
    )
    s.add_argument(
        "--follow", "-f", action="store_true",
        help="Stream new output until Ctrl-C",
    )
    s.add_argument(
        "--json", action="store_true",
        help=(
            "Emit JSON instead of text; every line carries a ts (the capture "
            "time, ts_kind=capture - tmux has no per-line timestamps)"
        ),
    )
    s.add_argument("--recall", metavar="QUERY", default=None, help=RECALL_HELP)
    s.add_argument(
        "--brief", action="store_true",
        help="Append the memory brief (docs + recent sessions) for the project",
    )
    s.add_argument(
        "--no-pane", action="store_true",
        help=(
            "With --recall/--brief, print only the memory section: no pane "
            "capture, Project banner, or footer"
        ),
    )

    s = sub.add_parser(
        "wait", help="Block until a session is idle/blocked or its pane changes"
    )
    s.add_argument("project", help="Project name")
    modes = s.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--idle", action="store_const", const="idle", dest="mode",
        help="Wait until the session is idle",
    )
    modes.add_argument(
        "--blocked", action="store_const", const="blocked", dest="mode",
        help="Wait until awaiting_input or failed",
    )
    modes.add_argument(
        "--changed", action="store_const", const="changed", dest="mode",
        help="Wait until the pane content changes",
    )
    modes.add_argument(
        "--job", metavar="ID", default=None,
        help=(
            "Wait for a 'JOB ID: DONE|BLOCKED|ESCALATE' report "
            "(exit 0 DONE, 3 BLOCKED, 4 ESCALATE, 124 timeout)"
        ),
    )
    s.add_argument(
        "--timeout", type=float, default=None, help="Give up after N seconds"
    )

    s = sub.add_parser(
        "interrupt", help="Cancel the running turn and keep the session"
    )
    s.add_argument("project", help="Project name")
    s.add_argument(
        "--key", default=None,
        help=(
            "tmux key to send (default: per agent - Escape for omp, C-c for "
            "jcode; other agents need this flag)"
        ),
    )
    s.add_argument(
        "--timeout", type=float, default=8.0,
        help="Seconds to wait for the turn to end (default: 8)",
    )

    s = sub.add_parser("attach", help="Attach to a session")
    s.add_argument("project", help="Project name")

    s = sub.add_parser("connect", help="Start and attach to a session")
    s.add_argument("project", help="Project name")
    s.add_argument(
        "agent", nargs="?", default=None,
        help=(
            "Agent to use (default: the project's last-used agent, then "
            "$GG_DEFAULT_AGENT or omp; e.g. omp, dsh, kimi, coder)"
        ),
    )
    s.add_argument(
        "--model", "-m", dest="model",
        help="Model to use (e.g., deepseek/deepseek-v4-pro) - omp, jcode, kimi, coder, opencode",
    )
    s.add_argument("--yolo", action="store_true", help="Enable YOLO mode")
    s.add_argument(
        "--worktree", metavar="BRANCH", default=None,
        help=(
            "Start in a linked git worktree of ~/<project> (created or "
            "reused via Worktrunk when installed, else git fallback). "
            "Without it, connect resumes the project's recorded "
            "worktree if it still exists"
        ),
    )
    s.add_argument(
        "--auto", action="store_true",
        help="Start in auto permission mode (kimi --auto / omp --auto-approve)",
    )

    s = sub.add_parser("doctor", help="Check gg-core installation health")
    s.add_argument(
        "--fix", action="store_true", help="Attempt to fix detected issues"
    )
    return p
