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
from typing import Any

from .._config import DATA_DIR, default_project_dir
from .._errors import SessionError, ValidationError
from .validation import validate_project

WORKTREE_ROOT_ENV = "GG_WORKTREE_ROOT"
WORKTREE_BACKEND_ENV = "GG_WORKTREE_BACKEND"
WORKTREE_WT_HOOKS_ENV = "GG_WORKTREE_WT_HOOKS"
_SLUG_SAFE = re.compile(r"[^A-Za-z0-9._-]")
_FALLBACK_SAFE = re.compile(r"[^A-Za-z0-9._+@-]")
_SLUG_HASH_LEN = 8


@dataclass(frozen=True)
class WorktreeRecord:
    project: str
    repo: str
    path: str
    branch: str
    created_at: int


def _legacy_root() -> Path | None:
    override = os.environ.get(WORKTREE_ROOT_ENV)
    if not override:
        return None
    return Path(override).expanduser().resolve()


def branch_slug(branch: str) -> str:
    """Legacy slug (only used with the explicit GG_WORKTREE_ROOT override)."""
    slug = _SLUG_SAFE.sub("-", branch).strip("-.") or "branch"
    digest = hashlib.sha1(branch.encode("utf-8"), usedforsecurity=False).hexdigest()[:_SLUG_HASH_LEN]
    return f"{slug}-{digest}"


def sanitize_branch(branch: str) -> str:
    """Worktrunk-compatible fallback path component: branch `/` segments -> `-`."""
    safe = _FALLBACK_SAFE.sub("-", branch).strip("-.") or "branch"
    return "branch" if safe in {".", ".."} else safe


def fallback_worktree_path(project: str, branch: str, repo: Path | None = None) -> Path:
    """Path for the git fallback (and explicit GG_WORKTREE_ROOT legacy override).

    When `wt` is available it decides the path; this is only used when gg
    creates a worktree itself (git backend or detached commit-ish).
    """
    override = _legacy_root()
    if override is not None:
        return override / project / branch_slug(branch)
    target = repo if repo is not None else project_dir(project)
    return target.parent / f"{target.name}.{sanitize_branch(branch)}"


def worktree_path(project: str, branch: str) -> Path:
    """Fallback path helper; wt-selected paths are always read from wt JSON."""
    return fallback_worktree_path(project, branch)


def _record_path(project: str) -> Path:
    return DATA_DIR / "worktrees" / f"{project}.json"


def record_worktree(record: WorktreeRecord) -> None:
    path = _record_path(record.project)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "project": record.project, "repo": record.repo, "path": record.path,
            "branch": record.branch, "created_at": record.created_at,
        }) + "\n", encoding="utf-8")
    except OSError:
        return


def clear_worktree_record(project: str) -> None:
    try:
        _record_path(project).unlink()
    except OSError:
        return


def recorded_worktree(project: str) -> WorktreeRecord | None:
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
            project=str(data["project"]), repo=str(data["repo"]), path=str(data["path"]),
            branch=str(data["branch"]), created_at=int(data.get("created_at") or 0),
        )
    except (KeyError, TypeError, ValueError):
        return None


def recorded_session_dir(project: str) -> Path | None:
    record = recorded_worktree(project)
    if record is None:
        return None
    path = Path(record.path)
    return path if path.is_dir() else None


def project_dir(project: str) -> Path:
    return default_project_dir(project)


def worktree_backend() -> str:
    """Resolve the worktree backend: `worktrunk` (wt) or `git`."""
    raw = (os.environ.get(WORKTREE_BACKEND_ENV) or "auto").strip().lower()
    if raw in ("", "auto"):
        return "worktrunk" if shutil.which("wt") is not None else "git"
    if raw in ("worktrunk", "wt"):
        if shutil.which("wt") is None:
            raise ValidationError(
                f"{WORKTREE_BACKEND_ENV}={raw}: worktrunk (wt) is not on PATH"
            )
        return "worktrunk"
    if raw == "git":
        return "git"
    raise ValidationError(
        f"invalid {WORKTREE_BACKEND_ENV}={raw!r}; expected auto, worktrunk, or git"
    )


def _wt_hooks_enabled() -> bool:
    raw = (os.environ.get(WORKTREE_WT_HOOKS_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _git(*args: str, cwd: Path) -> tuple[bool, str]:
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return result.returncode == 0, ((result.stdout or "") + (result.stderr or "")).strip()


def _git_stdout(*args: str, cwd: Path) -> tuple[bool, str]:
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return result.returncode == 0, (result.stdout or "")


def _require_repo(project: str) -> Path:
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
    ok, out = _git_stdout("worktree", "list", "--porcelain", cwd=repo)
    if not ok:
        raise SessionError(f"git worktree list failed: {out}")
    mapping: dict[str, str] = {}
    current: str | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            current = os.path.realpath(line[len("worktree "):])
            mapping[current] = ""
        elif line.startswith("branch ") and current:
            ref = line[len("branch "):]
            mapping[current] = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        elif line.startswith("detached") and current:
            mapping[current] = "(detached)"
    return mapping


def validate_branch(branch: str, *, repo: Path) -> str:
    candidate = branch.strip()
    if not candidate:
        raise ValidationError("--worktree needs a branch name")
    ok, out = _git("check-ref-format", "--branch", candidate, cwd=repo)
    if ok:
        return candidate
    exists, _ = _git("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", cwd=repo)
    if exists:
        return candidate
    raise ValidationError(f"invalid branch name {branch!r}: {out}")


def _branch_exists(branch: str, *, repo: Path) -> bool:
    ok, _ = _git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=repo)
    return ok


def _dirty(path: Path) -> bool:
    ok, out = _git_stdout("status", "--porcelain", cwd=path)
    return bool(out.strip()) if ok else True


def _same_commit(repo: Path, worktree: Path, rev: str) -> bool:
    head_ok, head = _git("rev-parse", "HEAD", cwd=worktree)
    rev_ok, target = _git("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", cwd=repo)
    return head_ok and rev_ok and head == target


def _prune_missing(repo: Path, existing: dict[str, str]) -> dict[str, str]:
    if any(not Path(path).is_dir() for path in existing):
        prune_repo(repo)
        return _repo_worktrees(repo)
    return existing


def _find_branch_path(existing: dict[str, str], branch: str) -> str | None:
    for real_path, found_branch in existing.items():
        if found_branch == branch:
            return real_path
    return None


def _find_detached_path(repo: Path, existing: dict[str, str], rev: str) -> str | None:
    repo_real = os.path.realpath(repo)
    for real_path, found_branch in existing.items():
        if real_path == repo_real or found_branch != "(detached)":
            continue
        if not Path(real_path).is_dir():
            continue
        if _same_commit(repo, Path(real_path), rev):
            return real_path
    return None


def _reuse_record(project: str, repo: Path, path_string: str, branch: str) -> WorktreeRecord:
    previous = recorded_worktree(project)
    chosen = path_string
    if previous is not None and os.path.realpath(previous.path) == os.path.realpath(path_string):
        chosen = previous.path
    created_at = (
        previous.created_at
        if previous is not None
        and os.path.realpath(previous.path) == os.path.realpath(chosen)
        else int(time.time())
    )
    record = WorktreeRecord(
        project=project, repo=str(repo), path=chosen,
        branch=branch, created_at=created_at,
    )
    record_worktree(record)
    return record


def _new_record(project: str, repo: Path, path: Path, branch: str) -> WorktreeRecord:
    record = WorktreeRecord(
        project=project, repo=str(repo), path=str(path),
        branch=branch, created_at=int(time.time()),
    )
    record_worktree(record)
    return record


def _check_target_conflict(repo: Path, path: Path, existing: dict[str, str], branch: str) -> None:
    real = os.path.realpath(path)
    if real == os.path.realpath(repo):
        raise SessionError(f"branch '{branch}' is already used by worktree at {repo}")
    if real in existing:
        found = existing[real] or "(detached)"
        raise SessionError(
            f"{path} is already a worktree of {repo} for '{found}', not '{branch}'. "
            f"Remove it first (gg stop <project> --remove-worktree) or pick the branch that is already there."
        )
    if path.exists():
        raise SessionError(
            f"{path} exists and is not a worktree of {repo}. Move it aside or "
            f"pick another branch."
        )


def _parse_wt_switch_output(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        raise SessionError("wt switch produced no JSON output")
    payload: Any = None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            candidate = line.strip()
            if not candidate.startswith("{"):
                continue
            try:
                payload = json.loads(candidate)
                break
            except json.JSONDecodeError:
                continue
    if not isinstance(payload, dict):
        raise SessionError(f"wt switch returned invalid JSON: {text[:200]}")
    return payload


def _wt_switch(
    repo: Path,
    branch: str,
    *,
    create: bool,
    explicit_path: Path | None,
    existing: dict[str, str],
) -> Path:
    wt_bin = shutil.which("wt")
    if wt_bin is None:
        raise ValidationError("worktrunk (wt) is not on PATH")
    if explicit_path is not None:
        _check_target_conflict(repo, explicit_path, existing, branch)
        try:
            explicit_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise ValidationError(f"cannot create worktree directory {explicit_path.parent}: {e}") from e
    cmd = [wt_bin, "-C", str(repo), "switch"]
    if create:
        cmd += ["--create", "--base", "HEAD"]
    if explicit_path is not None:
        cmd += ["--path", str(explicit_path)]
    cmd += ["--no-cd"]
    if not _wt_hooks_enabled():
        cmd += ["--no-hooks"]
    cmd += ["--format", "json", branch]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        raise SessionError(f"wt switch failed for '{branch}': {e}") from e
    if result.returncode != 0:
        detail = ((result.stderr or "") + (result.stdout or "")).strip()
        last = detail.splitlines()[-1] if detail else f"exit {result.returncode}"
        raise SessionError(f"wt switch failed for '{branch}': {last}")
    payload = _parse_wt_switch_output(result.stdout or "")
    raw_path = payload.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        detail = (result.stderr or "").strip()
        suffix = f" ({detail})" if detail else ""
        raise SessionError(f"wt switch returned no worktree path for '{branch}'{suffix}")
    path = Path(raw_path.strip())
    if not path.is_absolute():
        path = (repo / path).resolve()
    if not path.is_dir():
        raise SessionError(f"wt switch reported missing worktree path: {path}")
    if os.path.realpath(path) == os.path.realpath(repo):
        raise SessionError(f"branch '{branch}' is already used by worktree at {repo}")
    return path


def ensure_worktree(project: str, branch: str) -> WorktreeRecord:
    validate_project(project)
    repo = _require_repo(project)
    branch = validate_branch(branch, repo=repo)
    backend = worktree_backend()
    existing = _prune_missing(repo, _repo_worktrees(repo))

    branch_is_local = _branch_exists(branch, repo=repo)
    if branch_is_local:
        found = _find_branch_path(existing, branch)
        if found is not None:
            if os.path.realpath(found) == os.path.realpath(repo):
                raise SessionError(f"branch '{branch}' is already used by worktree at {repo}")
            return _reuse_record(project, repo, found, branch)
        explicit = fallback_worktree_path(project, branch, repo) if _legacy_root() is not None else None
        if backend == "worktrunk":
            path = _wt_switch(
                repo, branch, create=False, explicit_path=explicit, existing=existing,
            )
            return _new_record(project, repo, path, branch)
        path = fallback_worktree_path(project, branch, repo)
        _check_target_conflict(repo, path, existing, branch)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise ValidationError(f"cannot create worktree directory {path.parent}: {e}") from e
        ok, out = _git("worktree", "add", "--", str(path), branch, cwd=repo)
        if not ok:
            raise SessionError(f"git worktree add failed for '{branch}': {out}")
        return _new_record(project, repo, path, branch)

    commit_ish, _ = _git("rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}", cwd=repo)
    if commit_ish:
        found = _find_detached_path(repo, existing, branch)
        if found is not None:
            return _reuse_record(project, repo, found, "(detached)")
        path = fallback_worktree_path(project, branch, repo)
        _check_target_conflict(repo, path, existing, branch)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise ValidationError(f"cannot create worktree directory {path.parent}: {e}") from e
        ok, out = _git("worktree", "add", "--detach", "--", str(path), branch, cwd=repo)
        if not ok:
            raise SessionError(f"git worktree add --detach failed for '{branch}': {out}")
        return _new_record(project, repo, path, "(detached)")

    explicit = fallback_worktree_path(project, branch, repo) if _legacy_root() is not None else None
    if backend == "worktrunk":
        path = _wt_switch(
            repo, branch, create=True, explicit_path=explicit, existing=existing,
        )
        return _new_record(project, repo, path, branch)
    path = fallback_worktree_path(project, branch, repo)
    _check_target_conflict(repo, path, existing, branch)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise ValidationError(f"cannot create worktree directory {path.parent}: {e}") from e
    ok, out = _git("worktree", "add", "-b", branch, "--", str(path), cwd=repo)
    if not ok:
        raise SessionError(f"git worktree add failed for '{branch}': {out}")
    return _new_record(project, repo, path, branch)


def worktree_dirty(record: WorktreeRecord) -> bool:
    path = Path(record.path)
    return path.exists() and _dirty(path)


def remove_worktree(record: WorktreeRecord, *, force: bool = False) -> None:
    path = Path(record.path)
    if not path.exists():
        clear_worktree_record(record.project)
        prune_repo(Path(record.repo))
        return
    if not force and _dirty(path):
        raise SessionError(
            f"{path} has uncommitted or untracked changes; refusing to remove "
            f"it. Commit/stash them, or pass --force (the worktree is deleted, the branch is kept)."
        )
    ok, out = _git("worktree", "remove", *(["--force"] if force else []), str(path), cwd=Path(record.repo))
    if not ok:
        prune_repo(Path(record.repo))
        raise SessionError(f"git worktree remove failed for {path}: {out}")
    clear_worktree_record(record.project)
    prune_repo(Path(record.repo))
    _remove_legacy_empty_parents(path)


def _legacy_roots() -> list[Path]:
    """Paths from the old default layout and explicit GG_WORKTREE_ROOT."""
    roots: list[Path] = []
    candidates = [Path.home() / "gg-worktrees", _legacy_root()]
    for candidate in candidates:
        if candidate is None:
            continue
        resolved = candidate.resolve()
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _remove_legacy_empty_parents(path: Path) -> None:
    """Remove empty parents below legacy worktree roots, never HOME/ancestors."""
    home = Path.home().resolve()
    try:
        target = path.resolve()
    except OSError:
        return
    for root in _legacy_roots():
        if root == home or root == Path(root.anchor) or root in home.parents:
            continue
        if target == root or root not in target.parents:
            continue
        parent = target.parent
        while parent != root and root in parent.parents:
            if parent == home or parent in home.parents:
                return
            try:
                parent.rmdir()
            except OSError:
                return
            parent = parent.parent
        return


def prune_repo(repo: Path) -> None:
    _git("worktree", "prune", cwd=repo)


def stale_records(projects: list[str]) -> list[tuple[str, WorktreeRecord, str]]:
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
