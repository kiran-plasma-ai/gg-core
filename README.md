# gg-core

![python](https://img.shields.io/badge/python-3.10%2B-blue)
![tests](https://img.shields.io/badge/tests-500%20passing-success)
![license](https://img.shields.io/badge/license-MIT-green)

**One CLI to run a fleet of AI coding agents in tmux — start, steer, observe, and resume
sessions for jcode, omp, kimi, dsh, and more, from scripts or from your phone.**

GitGantt session-management core: a thin, tested wrapper around libtmux that treats each
AI agent session as a managed unit with state detection (WORKING/IDLE), clean output
extraction, deduplication, and per-project agent memory. Pair it with
[gg-channels](https://github.com/kiran-plasma-ai/gg-channels) to drive sessions from
Telegram or voice.

## Install

```bash
uv sync
```

### Installing the `gg` command (Linux and macOS)

```bash
make install
gg doctor
```

On Linux this also installs the user systemd units (`gg@.service`, `gg-tmux.service`).
On macOS (Apple Silicon and Intel, with `tmux` and `uv` installed, e.g. via
`brew install tmux uv`), `make install` skips systemd and sessions run directly in
tmux. The wrapper is copied to `~/.local/bin/gg`, records the checkout path in
`~/.config/gg-core/source-dir` (override with `GG_CORE_DIR`), and adds a PATH block
to `~/.zshenv` and `~/.profile`. `make uninstall` removes the wrapper and those
per-platform units.

By default projects live in `$HOME/<project>`. Set `GG_PROJECTS_ROOT` (e.g.
`export GG_PROJECTS_ROOT="$HOME/ai"` in `~/.zshenv` and `~/.profile`) when your
project checkouts share a parent directory; session cwd, worktree base-repo
lookup (`--worktree`), worktree fallback paths, and transcript/memory project
matching all use it. Individual sessions can still override with `session_dir`
(or `--worktree`).

## CLI Usage

```bash
# Start a session
gg start myproject kimi

# Start with specific model
gg start myproject kimi -m minimax-m27-highspeed
gg start myproject coder -m grok-2
gg start myproject opencode -m gpt-4

# Connect (start + attach)
gg connect myproject

# omp: resumes the project's newest session automatically
gg connect myproject omp
# ...and after `gg stop`, this remembers omp and resumes the same project:
gg connect myproject

# Send a command
gg send myproject "fix the bug"

# View logs
gg logs myproject

# Search prior sessions / show docs and recent-session pointers (memory library)
gg logs myproject --recall "auth token rotation"
gg logs myproject --brief
gg logs myproject --recall "auth token rotation" --no-pane   # memory only

# Cancel the running turn, keep the session (Escape for omp, C-c for jcode)
gg interrupt myproject

# List sessions (alias: gg sessions)
gg ps

# Stop session
gg stop myproject
```

**Supported agents:** `omp` (default), `jcode`, `dsh`, `kimi`, `coder`, `grok`, `minimax`, `gemini`, `opencode`

`gg start` / `gg connect` use the project's last-used agent when the agent
argument is omitted, so a project started with `dsh` keeps resuming dsh after
a `gg stop`. An explicit agent still overrides it.

### Isolation (`--worktree`) and other hosts

One checkout per session, first class:

```bash
gg start myrepo --worktree feat/x   # path from wt (Worktrunk) or ~/myrepo.feat-x without wt
gg ps                              # DIR shows the worktree, --json adds worktree{path,branch}
gg stop myrepo                     # worktree and its work stay
gg stop myrepo --remove-worktree   # remove it (refused when dirty unless --force)
```

The worktree is created from the repo (`new branch` if the name is unknown,
`checkout` if it exists, `detached` for a commit-ish) and reused on the next
start, so a second session never shares an index. Without `--worktree` a
session runs in `~/<project>` exactly as before. Naming, branch rules, failure
modes and the lifecycle are specified in `docs/worktree-isolation.md`.

`gg interrupt <project>` cancels a running turn and keeps the session
(`gg stop` destroys it).

`send`, `logs`, `wait`, `answer` and `stop` are host-local; `gg ps --all` /
`gg hosts` are the only cluster-wide commands. Run one over ssh
(`ssh <host> 'gg logs <p> 40'`), or delegate with
`gg send <p> --reply-to <host>:<caller>` so the target reports back itself.

### Delegating work to another session

`gg send` is the transport between sessions, but a bare "review and publish X"
makes the sender poll: check pickup, check response, re-check, wait, re-check.
Three commands replace that loop.

**1. Write one self-contained brief.** The target session cannot see the
sender's conversation, its files, or its assumptions. Put everything in the
message:

```text
Task: <one line, imperative>
Inputs: <repo/dir, branch, commit, file paths>
Done when: <observable acceptance criteria: command, exit code, artifact>
Gates: <tests/lint/audit the work must pass, and who runs them>
Do not: <scope limits, files to leave alone, actions needing approval>
Report: <what to send back: commit range, ledger row, blockers>
```

Keep it under ~200 lines; if it needs more, the task is probably two tasks.

**2. Send. Block for the answer only if you need it.**

```bash
gg send target "<brief>"                  # returns as soon as it is delivered
gg send target --stdin < brief.txt        # same, quotes and newlines intact
gg send target "<brief>" --wait           # optional: block, then print the answer
gg send target "<brief>" --reply-to caller  # the target reports back itself; no polling
gg send target "<brief>" --reply-to ima64:caller  # ...on another host (hosts.toml)

# The report is keyed by a job id, so waiting does not guess from idle:
gg send target "<brief>" --reply-to caller --job build-42
gg wait caller --job build-42      # 0 DONE, 3 BLOCKED, 4 ESCALATE, 124 timeout
```

A message longer than a one-liner, or one containing quotes, `$`, backticks or
newlines, goes through `--stdin` (or `--file PATH`) instead of the argument:
the shell never sees the text, so nothing is mangled. There is no length
limit: long briefs go through a tmux paste buffer in one operation, then the
submit is a separate Enter whose effect is verified. A paste that lands in a
composer without starting the turn is retried and, if it still fails, reported
as an error instead of a false success.

One caveat, measured rather than assumed: the newlines reach the terminal
intact and `omp` and `kimi` store them unchanged (verified against their
session transcripts), but jcode's composer is single-line and concatenates
pasted lines on submit. A brief that depends on line structure for jcode
should be written as numbered sentences, or saved to a file and named in the
message for the target to read.

With `--reply-to caller`, the message carries an explicit instruction for the
target to report back (success or failure) by piping the report through
`--stdin` (`gg send caller --reply --stdin`), so the caller does not poll and
the report keeps its quotes and newlines. `--reply-to ima64:caller` addresses a
caller on another host: the name is resolved through `hosts.toml` (the registry
`gg ps --all` uses) and the emitted instruction becomes
`ssh -o BatchMode=yes <alias> 'gg send caller --reply --stdin'`, so the report
travels on stdin and no shell quoting is involved. An unknown host is an error
listing the configured names; it is never guessed. The `Report:` line in the
brief is the report template: it means "send it to the caller itself".

The report's first line is an envelope, `JOB <id>: DONE|BLOCKED|ESCALATE`, and
`gg send --reply-to` prints the id it used (override with `--job <id>`). Waiting
for a delegation therefore keys on the report, not on a turn going idle:

| exit | meaning |
|------|---------|
| 0 | DONE |
| 3 | BLOCKED (the target cannot proceed) |
| 4 | ESCALATE (a decision is needed) |
| 124 | timeout: no report. Printed with the session state and last log line |

A timeout means no report arrived, not that the work failed. A target that dies
hard cannot call back, so the timeout is the signal; there is no supervisor.

`--wait` is **optional**. Sending is the delegation; waiting is a convenience
for callers that want the answer in the same call. It blocks until the turn
ends, prints the answer, and exits `0` finished, `1` failed, `3` no such
session, `124` timeout.

Evidence, not appearance: an idle pane is not a finished turn. The wait needs
the turn to have run (WORKING observed, or a real answer after the send), and
it ignores the pane echoing the brief, the startup banner and TUI chrome. On
timeout it prints the session state and the last pane line, because "no
evidence the turn ended" is a different fact from "the turn failed".

A long-running sender can skip `--wait` and check in later, or a one-shot
sender can use the two-step form:

```bash
gg send target "<brief>"            # ask-aware: queues if the target is in a form
gg ps --json                        # is it waiting, working, done?
gg wait target --idle --timeout 900 # 0 done, 1 timeout, 3 no such session
gg logs target 40                   # the answer, cleaned for the target's agent
```

`gg wait --idle` watches the agent's own state (transcript or pane), so it does
not depend on output volume. Prefer it over polling `gg logs` in a loop, and
over `--changed`: a fullscreen TUI repaints its spinner continuously, so
`--changed` returns almost immediately and tells you nothing.

`gg logs <project> --recall "<query>"` searches the project's prior sessions
through the local [`memory`](https://github.com/kiran-plasma-ai/agent-memory)
library (imported from `~/memory`, or `$GG_MEMORY_ROOT`/`$MEMORY_ROOT`); only
sessions whose workspace matches the project (including a recorded worktree)
are returned. `--brief` appends the project's memory docs/recent-session
pointers. Both are pull-only and one-shot: they work even when the session is
stopped (no pane), appear in `--json` under `memory`, and degrade to a warning
if the memory library is absent; `--follow` cannot be combined with them.
`--no-pane` (with either flag) skips the capture, the `Project:` banner and
the footer, leaving only the memory section; text hit lines use a compact
`YYYY-MM-DD HH:MM  name` label (the full path stays in `--json`). In memory
mode a project is known only if its `~/<project>` directory exists, so a typo
exits 3 instead of looking like an empty handoff.

**3. Handle the two exits that are not success.**

| What happened | Command | Notes |
|---|---|---|
| Target asks a question (`awaiting_input`) | `gg answer target` to print the form, `gg answer target 2` (index), `gg answer target "label"`, or free text | `gg wait --blocked` returns as soon as this state is reached |
| Target failed | `gg ps`, then `gg logs target --raw` | `SessionState.FAILED` comes from the transcript, not the pane |
| Timeout | one `gg ps --json` + one `gg logs target 40` | decide: wait longer, answer, or take the work back; do not re-send the same brief (it queues a second copy) |

**Polling pattern that scales:** for N sessions, one call beats N loops.

```bash
gg ps --json                      # state, agent, idle seconds for every session
gg wait a --idle --timeout 900 &  # or fan out in parallel
gg wait b --blocked --timeout 900 &
wait
```

From Python, the same primitives are `send_command`, `detect_full_state`,
`get_pending_question`, `get_project_status`, and `wait_for_state`.

`gg send --help` prints this recipe, and a scripted (piped) `gg send` adds a
one-line hint that `--wait` exists and is optional (`GG_HINTS=1` shows hints at
a terminal too).

**Anti-patterns**

- Sending a second brief while the first is running: both are typed, in order,
  and the target only sees the second after it finishes the first.
- Re-reading the pane with `tmux capture-pane` between waits: `gg logs` already
  strips spinners, tool rows and the typing region.
- Treating "sent" as "accepted": only the target's report closes the loop.

### Supported harnesses

`omp` is the default; pick another with `gg start <project> <agent>` or change the
default for the whole installation with `GG_DEFAULT_AGENT`. Override any launch command
with `GG_<AGENT>_CMD` (for example `GG_KIMI_CMD`, `GG_CUSTOM_CMD`), using `{project}`
and `{model}` placeholders where the command needs them.

| agent | harness | upstream |
|---|---|---|
| `omp` (default) | oh-my-pi | [can1357/oh-my-pi](https://github.com/can1357/oh-my-pi) |
| `jcode` | jcode | [1jehuang/jcode](https://github.com/1jehuang/jcode) |
| `dsh` | DeepSeek Harness TUI (`dsh-tui`) | [ccch1mneyyy/dsh-TUI](https://github.com/ccch1mneyyy/dsh-TUI) |
| `kimi` | kimi-code | [whitesmith/kimi-code](https://github.com/whitesmith/kimi-code) |
| `coder`, `grok`, `minimax` | coder.rs, model variants (`-m kimi` / `grok` / `minimax`) | no public upstream link found |
| `gemini` | Gemini CLI | [google-gemini/gemini-cli](https://github.com/google-gemini/gemini-cli) |
| `opencode` | opencode | [sst/opencode](https://github.com/sst/opencode) |
| `custom` | your own command | requires `GG_CUSTOM_CMD` |

## Library Usage

```python
import gg_core

# Start a session (with optional model)
gg_core.start_session("myproject", "kimi")
gg_core.start_session("myproject", "kimi", model="minimax-m27-highspeed")

# Send a command
gg_core.send_command("myproject", "ls -la")

# List sessions
print(gg_core.list_sessions())

# Check if agent is working
if gg_core.is_working("myproject"):
    print("Agent is processing...")

# Stop session
gg_core.stop_session("myproject")
```

### Extraction & Cleaning

Extract and clean agent output from tmux pane captures:

```python
from gg_core.core.extraction import extract_since_last_input, detect_state_from_lines
from gg_core.core.dedup import get_dedup

# Capture tmux output (via libtmux or gg_core.core.tmux)
lines = [...]  # tmux pane lines

# Detect agent state (WORKING / IDLE)
state = detect_state_from_lines(lines)

# Extract agent output after last user message
output = extract_since_last_input(lines, agent="kimi")

# Deduplicate across poll cycles
dedup = get_dedup()
new_lines = dedup.get_new_lines("myproject", output)
```

The extraction pipeline includes:
- **Agent-aware cleaning**: Removes spinners, status bars, ANSI escapes
- **Typing-region filter**: Prevents user typing text from leaking into output
- **Styled line filtering**: Removes grey/italic internal agent notes (`Thinking...`, etc.)
- **State detection**: Detects WORKING/IDLE via unicode braille spinners and tool calls

## License

[MIT](LICENSE)
