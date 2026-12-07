"""Git-worktree isolation for sessions (spec: docs/worktree-isolation.md).

A session normally runs in ``~/<project>``. With ``--worktree <branch>`` it
runs in a linked worktree of that repo instead, so two delegated agents never
share an index. The cwd reaches the session through a per-service systemd
drop-in (``GG_SESSION_DIR``), which ``gg@.service`` reads with ``%h/%i`` as the
fallback, so nothing changes for a plain start.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .._config import DATA_DIR
from .._errors import SessionError, ValidationError
from .validation import validate_project

#: Base directory for worktrees; override with ``GG_WORKTREE_ROOT``.
WORKTREE_ROOT_ENV = "GG_WORKTREE_ROOT"
#: Branch characters kept verbatim in a worktree directory name.
_SLUG_SAFE = re.compile(r"[^A-Za-z0-9._-]")
#: Suffix that keeps two branches with the same slug apart.
_SLUG_HASH_LEN = 8


@dataclass(frozen=True)
class WorktreeRecord:
    """A worktree gg created or adopted for a project.

    Attributes:
        project: Session/project name the worktree belongs to
        repo: Path of the repository the worktree was created from
        path: Worktree path (the session's working directory)
        branch: Branch checked out in the worktree
        created_at: Unix timestamp of the first ``--worktree`` start
    """

    project: str
    repo: str
    path: str
    branch: str
    created_at: int


def worktree_root() -> Path:
    """Base directory that holds every gg worktree."""
    override = os.environ.get(WORKTREE_ROOT_ENV)
    if override:
        # Resolve: git runs from ~/<project>, systemd from %h/%i, so a
        # relative override would mean different directories in each.
        return Path(override).expanduser().resolve()
    return Path.home() / "gg-worktrees"


def branch_slug(branch: str) -> str:
    """Directory name for a branch, unique per branch name.

    ``feat/x`` and ``feat-x`` would both slug to ``feat-x``, so a short hash
    of the raw name is appended: the directory never collides silently.
    """
    slug = _SLUG_SAFE.sub("-", branch).strip("-.") or "branch"
    digest = hashlib.sha1(branch.encode("utf-8"), usedforsecurity=False).hexdigest()[:_SLUG_HASH_LEN]
    return f"{slug}-{digest}"


def worktree_path(project: str, branch: str) -> Path:
    """Absolute path of the worktree a ``--worktree`` start would use."""
    return worktree_root() / project / branch_slug(branch)


def _record_path(project: str) -> Path:
    return DATA_DIR / "worktrees" / f"{project}.json"


def record_worktree(record: WorktreeRecord) -> None:
    """Persist the project's worktree record (best effort, never fatal)."""
    path = _record_path(record.project)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "project": record.project,
                    "repo": record.repo,
                    "path": record.path,
                    "branch": record.branch,
                    "created_at": record.created_at,
                }
            )
            + "\n",
            encoding="utf-8",
        )
    except OSError:
        # A missing record only costs `gg ps` a hint and `gg doctor` a check.
        return


def clear_worktree_record(project: str) -> None:
    """Forget the project's worktree (used after removal)."""
    try:
        _record_path(project).unlink()
    except OSError:
        return


def recorded_worktree(project: str) -> WorktreeRecord | None:
    """The project's worktree record, or None when it never had one."""
    path = _record_path(project)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    try:
        return WorktreeRecord(
            project=str(data["project"]),
            repo=str(data["repo"]),
            path=str(data["path"]),
            branch=str(data["branch"]),
            created_at=int(data.get("created_at") or 0),
        )
    except (KeyError, TypeError, ValueError):
        return None


def recorded_session_dir(project: str) -> Path | None:
    """The recorded worktree path when it still exists, else None.

    Used where a restart or a ``gg connect`` must keep the session in the
    checkout it already used, instead of silently falling back to the repo.
    """
    record = recorded_worktree(project)
    if record is None:
        return None
    path = Path(record.path)
    return path if path.is_dir() else None


def project_dir(project: str) -> Path:
    """The repository a project start operates on (``~/<project>``)."""
    return Path.home() / project


def _git(*args: str, cwd: Path) -> tuple[bool, str]:
    """Run git in ``cwd``; return (ok, output) with stderr merged."""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode == 0, output.strip()


def _git_stdout(*args: str, cwd: Path) -> tuple[bool, str]:
    """Run git and return (ok, stdout only), so warnings never look like data."""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return result.returncode == 0, (result.stdout or "")


def _require_repo(project: str) -> Path:
    """Return the project's repository root or raise ValidationError."""
    if shutil.which("git") is None:
        raise ValidationError("git is not installed")
    repo = project_dir(project)
    if not repo.is_dir():
        raise ValidationError(
            f"--worktree needs a git repository at {repo}: not found. "
            f"Clone or create it first, or drop --worktree."
        )
    ok, out = _git("rev-parse", "--show-toplevel", cwd=repo)
    if not ok:
        raise ValidationError(f"--worktree needs a git repository at {repo}: {out}")
    return repo


def _repo_worktrees(repo: Path) -> dict[str, str]:
    """Map worktree path -> branch for every worktree of ``repo``."""
    ok, out = _git_stdout("worktree", "list", "--porcelain", cwd=repo)
    if not ok:
        raise SessionError(f"git worktree list failed: {out}")
    mapping: dict[str, str] = {}
    current: str | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            current = os.path.realpath(line[len("worktree ") :])
            mapping[current] = ""
        elif line.startswith("branch ") and current:
            ref = line[len("branch ") :]
            mapping[current] = (
                ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
            )
        elif line.startswith("detached") and current:
            mapping[current] = "(detached)"
    return mapping


def validate_branch(branch: str, *, repo: Path) -> str:
    """Validate a branch/commit name with git's own rules."""
    candidate = branch.strip()
    if not candidate:
        raise ValidationError("--worktree needs a branch name")
    ok, out = _git("check-ref-format", "--branch", candidate, cwd=repo)
    if ok:
        return candidate
    # A commit-ish (sha, tag) is allowed but cannot become a branch name.
    exists, _ = _git(
        "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", cwd=repo
    )
    if exists:
        return candidate
    raise ValidationError(f"invalid branch name {branch!r}: {out}")


def _branch_exists(branch: str, *, repo: Path) -> bool:
    ok, _ = _git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=repo)
    return ok


def _dirty(path: Path) -> bool:
    """True when the checkout has staged, unstaged or untracked changes."""
    ok, out = _git_stdout("status", "--porcelain", cwd=path)
    return bool(out.strip()) if ok else True


def _same_commit(repo: Path, worktree: Path, rev: str) -> bool:
    """True when ``worktree`` HEAD is the commit ``rev`` resolves to."""
    head_ok, head = _git("rev-parse", "HEAD", cwd=worktree)
    rev_ok, target = _git(
        "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", cwd=repo
    )
    return head_ok and rev_ok and head == target


def ensure_worktree(project: str, branch: str) -> WorktreeRecord:
    """Create or adopt the project's worktree for ``branch``.

    Idempotent: an existing worktree registered to the same branch is reused
    with its working state intact. Anything ambiguous (a path that is not this
    repo's worktree, another branch, a branch checked out elsewhere) is
    refused instead of guessed.

    Args:
        project: Project (session) name; the repo is ``~/<project>``
        branch: Branch to check out, or a commit-ish for a detached worktree

    Returns:
        The record for the worktree that was created or reused

    Raises:
        ValidationError: the repo or branch is unusable
        SessionError: git refused the operation (branch in use, path exists)
    """
    validate_project(project)
    repo = _require_repo(project)
    branch = validate_branch(branch, repo=repo)
    path = worktree_path(project, branch)

    existing = _repo_worktrees(repo)
    real = os.path.realpath(path)

    if real in existing and not path.is_dir():
        # A registration whose directory was deleted by hand: prune it and
        # recreate, instead of "reusing" a path that is not there (which used
        # to leave --worktree unrecoverable).
        prune_repo(repo)
        existing = _repo_worktrees(repo)

    if real in existing:
        found = existing[real] or "(detached)"
        if found != branch:
            if found == "(detached)" and _same_commit(repo, path, branch):
                pass  # detached at exactly the requested commit: reuse
            else:
                raise SessionError(
                    f"{path} is already a worktree of {repo} for "
                    f"'{found}', not '{branch}'. Remove it first "
                    f"(gg stop <project> --remove-worktree) or pick the "
                    f"branch that is already there."
                )
        previous = recorded_worktree(project)
        record = WorktreeRecord(
            project=project,
            repo=str(repo),
            path=str(path),
            branch=found if found == "(detached)" else branch,
            # Adoption must not restamp this worktree's first start.
            created_at=(
                previous.created_at
                if previous is not None and previous.path == str(path)
                else int(time.time())
            ),
        )
        record_worktree(record)
        return record

    if path.exists():
        raise SessionError(
            f"{path} exists and is not a worktree of {repo}. Move it aside or "
            f"pick another branch (the path is derived from the branch name)."
        )

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise ValidationError(
            f"cannot create worktree directory {path.parent}: {e}"
        ) from e
    if _branch_exists(branch, repo=repo):
        ok, out = _git("worktree", "add", "--", str(path), branch, cwd=repo)
    else:
        exists, _ = _git(
            "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}", cwd=repo
        )
        if exists:
            # A commit-ish that is not a branch: detached, no new branch.
            ok, out = _git(
                "worktree", "add", "--detach", "--", str(path), branch, cwd=repo
            )
            branch = "(detached)"
        else:
            ok, out = _git("worktree", "add", "-b", branch, "--", str(path), cwd=repo)
    if not ok:
        raise SessionError(f"git worktree add failed for '{branch}': {out}")

    record = WorktreeRecord(
        project=project,
        repo=str(repo),
        path=str(path),
        branch=branch,
        created_at=int(time.time()),
    )
    record_worktree(record)
    return record


def worktree_dirty(record: WorktreeRecord) -> bool:
    """True when the worktree has staged, unstaged or untracked changes."""
    path = Path(record.path)
    return path.exists() and _dirty(path)


def remove_worktree(record: WorktreeRecord, *, force: bool = False) -> None:
    """Remove a worktree, refusing a dirty one unless ``force``.

    The branch itself is never deleted: only the checkout goes away.

    Raises:
        SessionError: the worktree is dirty without ``force``, or git refused
    """
    path = Path(record.path)
    if not path.exists():
        clear_worktree_record(record.project)
        prune_repo(Path(record.repo))
        return
    if not force and _dirty(path):
        raise SessionError(
            f"{path} has uncommitted or untracked changes; refusing to remove "
            f"it. Commit/stash them, or pass --force (the worktree is deleted, "
            f"the branch is kept)."
        )
    ok, out = _git(
        "worktree",
        "remove",
        *(["--force"] if force else []),
        str(path),
        cwd=Path(record.repo),
    )
    if not ok:
        # A stale registration (path gone from disk) is cleaned by prune.
        prune_repo(Path(record.repo))
        raise SessionError(f"git worktree remove failed for {path}: {out}")
    clear_worktree_record(record.project)
    prune_repo(Path(record.repo))
    _remove_empty_parents(path)


def _remove_empty_parents(path: Path) -> None:
    """Drop the now-empty per-project worktree directory (never above the root)."""
    root = worktree_root()
    parent = path.parent
    while parent != root and root in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def prune_repo(repo: Path) -> None:
    """Drop stale worktree administrative entries (never touches a live one)."""
    _git("worktree", "prune", cwd=repo)


def stale_records(projects: list[str]) -> list[tuple[str, WorktreeRecord, str]]:
    """Recorded worktrees that no longer exist or are no longer registered.

    Returns:
        (project, record, reason) triples for ``gg doctor``
    """
    stale: list[tuple[str, WorktreeRecord, str]] = []
    for project in projects:
        record = recorded_worktree(project)
        if record is None:
            continue
        path = Path(record.path)
        if not path.exists():
            stale.append((project, record, "path is gone"))
            continue
        repo = Path(record.repo)
        if not repo.is_dir():
            stale.append((project, record, "repository is gone"))
            continue
        try:
            registered = _repo_worktrees(repo)
        except SessionError as e:
            stale.append((project, record, f"cannot read worktrees: {e}"))
            continue
        if os.path.realpath(path) not in registered:
            stale.append((project, record, "no longer registered by git"))
    return stale
