# Spec: first-class git-worktree isolation for gg sessions

Status: proposed (this document is committed before any implementation).
Scope: `gg start <project> --worktree <branch>` (and `gg connect`), `gg stop
--remove-worktree`, `gg ps`, `gg doctor`.

## Problem

An orchestrated delegation needs one checkout per session: two agents editing
one working tree corrupt each other's index, locks and test runs. Today a
session's cwd is `~/<project>`, fixed in `gg@.service` (`ExecStart` does
`cd "%h/%i"` and `tmux new-session -c "%h/%i"`), so the documented workaround
is a manual `git worktree add ~/<project>-<branch>` plus a *differently named*
project. That leaks the workaround into every consumer: the project name is
not the repo name, `gg ps` cannot tell you which branch a session holds, and
nothing cleans up.

## Decisions

### Where worktrees live

gg does not calculate a default path when Worktrunk is installed. Backend
selection is `GG_WORKTREE_BACKEND=auto|worktrunk|git` (default `auto`):
`auto` uses `wt` when it is on `PATH`, otherwise the git fallback.

- **Worktrunk backend (`wt`):** gg delegates path selection and creation to
  `wt switch` and records the `path` from its `--format json` output. The user's
  Worktrunk `worktree-path` configuration is therefore authoritative, and `wt`
  sees worktrees gg creates (and vice versa: path-independent reuse reads
  `git worktree list`, so externally created worktrees are reused too).
- **Git fallback (no `wt`, or explicit `GG_WORKTREE_BACKEND=git`):** the
  default is the Worktrunk-compatible sibling path
  `~/<repo>.<sanitized-branch>`, where `/` and other path-unsafe characters in
  the branch become `-` (for example `~/myrepo.feat-x`). On hosts without `wt`
  (e.g. the gateway) this needs no configuration.
- **Explicit legacy override (`GG_WORKTREE_ROOT`):** setting it restores
  `${GG_WORKTREE_ROOT}/<project>/<branch-slug>` (old hash-suffix scheme) for
  the git fallback and passes an explicit `--path` to `wt switch`. It is the
  only path calculation gg performs, and is opt-in.
- Detached commit-ish checkouts are created with git (`--detach`) at the
  fallback/legacy path because `wt switch` operates on branches; a worktree
  already detected at a path outside gg's fallback is still reused by
  `git worktree list` lookup.

### Branch semantics

| Input | Behaviour |
|-------|-----------|
| branch exists in the repo | `wt switch <branch>` when wt is active; else `git worktree add <path> <branch>` |
| branch does not exist | `wt switch --create --base HEAD <branch>` when wt is active; else `git worktree add -b <branch> <path>` |
| name is a commit-ish but no branch | `git worktree add --detach <path> <commit-ish>` (documented, no new branch; git fallback even when wt is active) |
| branch already has a worktree (any path) | reuse it: lookup is path-independent via `git worktree list`; the recorded path is authoritative |
| branch is checked out in the primary repo (e.g. `main`) | refuse `SessionError` ("already used by worktree") |
| target path exists and is not a worktree of this repo | refuse `SessionError` (wt reports it, or git pre-check) |
| registered but the directory was deleted | prune the stale registration and recreate |
| detached worktree same commit requested | reuse (compared by commit, not by branch name) |

`wt switch` is always invoked with `--no-cd` and `--no-hooks` (gg runs
non-interactively from systemd/tmux, where unapproved project hooks abort) and
never with `--yes`. Set `GG_WORKTREE_WT_HOOKS=1` to opt into project hooks;
approval handling remains the user's responsibility.

Branch names are validated with `git check-ref-format --branch` before use, so
a branch name can never smuggle shell syntax or a path traversal into the path.

### Idempotent re-start

`gg start <p> --worktree <branch>` twice in a row:

1. first call creates the worktree and starts the session;
2. second call finds the session already running and fails exactly like a
   plain `gg start` (`SessionExists`), without touching the worktree;
3. after `gg stop`, a second `gg start ... --worktree <branch>` reuses the
   recorded worktree (same path, same branch, its uncommitted work intact) and
   starts a fresh session in it.

A plain `gg start` (no `--worktree`) always runs in `~/<project>`; it does not
adopt a record. Two commands do keep the checkout, because moving them would
silently split a session's work:

- `gg restart` restarts the session in the checkout it was running in;
- `gg connect` resumes the project's recorded worktree when no `--worktree` is
  given (it means "this project's session", not "a fresh session").

Reuse is deliberate: the worktree is the session's own state, so discarding it
implicitly would lose work. Refusal is reserved for cases where continuing
would silently mix two branches.

### How the session cwd is set (mechanism choice)

Chosen: **a one-line unit change plus the existing per-service drop-in
convention**.

- `gg@.service` `ExecStart` changes `-c "%h/%i"` to
  `-c "${GG_SESSION_DIR:-%h/%i}"`. With no drop-in, the expansion is
  byte-identical to today, so every existing session, `gg start` without
  `--worktree`, and every consumer that assumes `~/<project>` keeps working.
- `start_session` writes `Environment="GG_SESSION_DIR=<path>"` into
  `~/.config/systemd/user/gg@<project>.service.d/gg-worktree.conf`, next to the
  existing `agent.conf`. The gg-specific filename means a user-authored drop-in
  in the same directory is never deleted. A plain start removes that file (and
  reloads), so it does not inherit a worktree; `gg stop` does the same.

Rejected alternatives:

- **`systemctl --user set-property`**: it can only set manager-known
  properties (`WorkingDirectory` among them), cannot change the `tmux -c`
  argument inside `ExecStart`, and is user-*global* state that races when two
  sessions start concurrently - the same reason `AGENT_CMD` moved to a
  drop-in.
- **`AGENT_CMD_WRAPPER` with `cd`**: needs no unit change but leaves
  `tmux`'s pane cwd at `~/<project>`, so `gg ps` (which reads the pane path)
  and anything else inspecting the pane would report the wrong checkout while
  the agent ran elsewhere. Two sources of truth is exactly the bug class this
  repo keeps fixing.
- **Duplicate `ExecStart` in the drop-in**: an opaque copy of the unit's shell
  line that silently drifts from `gg@.service`.

### Lifecycle

- `gg stop <project>` stops the session and **leaves the worktree** (it holds
  the uncommitted work of that turn). The recorded worktree stays discoverable
  for the next `--worktree` start.
- `gg stop <project> --remove-worktree` removes the worktree after the session
  stops via `git worktree remove` (works for both wt-created and git-created
  worktrees), then runs `git worktree prune`. It refuses when the worktree is
  dirty (uncommitted changes or untracked files) unless `--force` is given, and
  it never touches the branch itself. Empty legacy parent directories are
  cleaned only strictly below the old `~/gg-worktrees` root or an explicit
  `GG_WORKTREE_ROOT` — never `$HOME` or its ancestors; default sibling paths
  leave their parent alone.
- `git worktree prune` runs after every successful removal, and `gg doctor`
  reports recorded worktrees whose path is gone or that the repo no longer
  registers (stale), so they can be pruned deliberately.
- `gg ps` keeps its columns and table shape; `DIR` already shows the real cwd
  (the worktree, once the unit reads `GG_SESSION_DIR`), and `--json` gains
  `worktree: {path, branch}` when the session was started with one, plus the
  project's recorded worktree when it is not running.
- Worktrees are **host-local**: nothing in `hosts.toml` or `gg ps --all`
  transports them, and a worktree path is meaningless on another host. The
  callback path (`--reply-to [host:]project`) is unaffected.

### Failure modes

| Case | Result |
|------|--------|
| branch already checked out in another worktree | refuse, surface git's message (no `--force`) |
| target path exists and is not this repo's worktree | refuse |
| target path exists as this repo's worktree for another branch | refuse |
| repo `~/<project>` missing | refuse: "not a git repository" |
| `~/<project>` is a non-git directory | refuse with the same message |
| `--worktree` inside another worktree (repo root is a linked worktree) | allowed; the new worktree belongs to the same main repository, resolved with `git rev-parse --path-format=absolute --git-common-dir` |
| `--remove-worktree` while the session is still running | the session is stopped first, then the worktree is removed (a dirty refusal happens before anything stops, so a refusal never leaves the session down) |
| `--remove-worktree` on a dirty worktree | refuse unless `--force`; `--force` without `--remove-worktree` is a usage error |
| `gg doctor --fix` with a stale record | prunes the registration and clears the record |
| invalid branch name / path traversal | refuse via `git check-ref-format --branch` |

### Migration and compatibility

- No `--worktree` argument: identical behaviour, no drop-in written.
- Sessions started before this change have no `worktree.conf`; they keep
  running in `~/<project>`.
- Existing records created by older gg versions keep working: reuse is
  path-independent through `git worktree list`, and the record's path stays
  the session directory. New worktree creations follow the wt/fallback scheme
  unless `GG_WORKTREE_ROOT` is set.
- The documented manual recipe keeps working: a project named
  `<project>-<branch>` whose directory is a hand-made worktree is just a plain
  session, and `gg ps` shows it as before.
- No project renames, no forced migrations, no worktree is ever removed
  without an explicit `--remove-worktree`.
