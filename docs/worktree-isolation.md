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

`${GG_WORKTREE_ROOT:-~/gg-worktrees}/<project>/<branch-slug>`.

- `<project>` is the session's project name, so one command
  (`ls ~/gg-worktrees/<project>`) answers "which checkouts does this project
  own".
- `<branch-slug>` is the branch with every character outside `[A-Za-z0-9._-]`
  replaced by `-`; a trailing hash of the raw branch keeps slugs unique when
  two branch names collapse to one slug.
- Keeping them out of `~` (instead of `~/<project>-<branch>`) avoids polluting
  the home directory and gives `git worktree prune` and `gg doctor` one root to
  inspect. It also avoids colliding with a real `~/<project>-<branch>`
  directory the user made by hand.

### Branch semantics

| Input | Behaviour |
|-------|-----------|
| branch exists in the repo | `git worktree add <path> <branch>` (checkout) |
| branch does not exist | `git worktree add -b <branch> <path> <repo HEAD>` (create) |
| name is a commit-ish but no branch | `git worktree add --detach <path> <commit-ish>` (documented, no new branch) |
| worktree already exists at the path | reuse when it is registered to the same branch, otherwise refuse |
| registered but the directory was deleted | prune the stale registration and recreate |
| detached worktree at the path, same commit requested | reuse (compared by commit, not by branch name) |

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
  stops, then runs `git worktree prune`. It refuses when the worktree is dirty
  (uncommitted changes or untracked files) unless `--force` is given, and it
  never touches the branch itself.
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
- The documented manual recipe keeps working: a project named
  `<project>-<branch>` whose directory is a hand-made worktree is just a plain
  session, and `gg ps` shows it as before.
- No project renames, no forced migrations, no worktree is ever removed
  without an explicit `--remove-worktree`.
