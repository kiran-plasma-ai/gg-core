"""On-demand bridge to the ``memory`` library.

``memory`` (https://github.com/kiran-plasma-ai/agent-memory) is a local,
file-first search library over project documents and raw agent-session
stores. gg never indexes or copies anything: ``gg logs --recall`` and
``--brief`` import the user's existing ``memory`` package and read its
results. The package lives at ``~/memory/memory`` and needs no install
step; ``GG_MEMORY_ROOT`` (then ``MEMORY_ROOT``) can point elsewhere.

A retrieval failure must not block the session log itself, so this module
returns ``(result, warning)`` instead of raising: the caller prints the
warning and still shows the pane.

The library also filters sessions by workspace, so gg passes the project's
logical/resolved directories plus any recorded worktree and lets
``Memory.sessions(..., working_dirs=...)`` choose the omp/kimi/jcode hits.
"""

from __future__ import annotations

import importlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from .worktree import recorded_worktree

#: memory's default and current maximum for session hits.
MEMORY_RECALL_LIMIT = 20


@dataclass(frozen=True)
class MemoryHit:
    """One prior-session hit: a transcript path and its bounded snippet."""

    path: str
    snippet: str


def find_memory_root() -> Path:
    """Root of the memory checkout (the directory containing ``memory/``)."""
    for name in ("GG_MEMORY_ROOT", "MEMORY_ROOT"):
        value = os.environ.get(name)
        if value:
            return Path(value).expanduser()
    return Path.home() / "memory"


def _load_api() -> ModuleType | None:
    """Import the memory package, or None when it is not installed.

    A configured checkout (``GG_MEMORY_ROOT``/``MEMORY_ROOT``/``~/memory``)
    is put at the front of ``sys.path`` so a stale path entry cannot shadow
    it; when no checkout exists, an already-installed package is used.
    Missing dependencies or a partial checkout degrade to the caller's
    warning instead of crashing ``gg logs``.
    """
    root = find_memory_root()
    if (root / "memory" / "__init__.py").is_file():
        entry = str(root)
        if entry in sys.path:
            sys.path.remove(entry)
        sys.path.insert(0, entry)

    try:
        module = importlib.import_module("memory")
    except ImportError:
        return None
    if not all(hasattr(module, name) for name in ("Memory", "MemoryError")):
        return None
    return module


def missing_memory_warning() -> str:
    return (
        f"memory library not found under {find_memory_root()} "
        "(set GG_MEMORY_ROOT/MEMORY_ROOT; expected 'from memory import Memory')"
    )


def _project_dirs(project: str) -> list[Path]:
    """The project's logical and resolved workspaces, including a worktree."""
    raw: list[Path] = [Path.home() / project]
    record = recorded_worktree(project)
    if record is not None:
        raw.append(Path(record.path))

    dirs: list[Path] = []
    for path in raw:
        for candidate in (path, path.resolve()):
            if candidate not in dirs:
                dirs.append(candidate)
    return dirs


def _failure_warning(action: str, exc: BaseException) -> str:
    detail = str(exc).strip() or exc.__class__.__name__
    return f"memory {action} failed: {detail}"


def memory_recall(
    project: str,
    query: str,
    *,
    limit: int = MEMORY_RECALL_LIMIT,
) -> tuple[list[MemoryHit], str | None]:
    """Search prior sessions for ``project``; never raises.

    Returns:
        ``(hits, warning)``; the warning is non-fatal and the caller still
        prints the pane log. Both are empty/None when memory is absent.
    """
    module = _load_api()
    if module is None:
        return [], missing_memory_warning()

    try:
        hits = module.Memory().sessions(
            query, limit=limit, working_dirs=_project_dirs(project)
        )
    except module.MemoryError as exc:
        return [], _failure_warning("sessions", exc)
    except (OSError, TypeError) as exc:
        # A pre-working_dirs memory build raises TypeError; either way the
        # pane log remains the primary output.
        return [], _failure_warning("sessions", exc)

    return [
        MemoryHit(path=str(hit.path), snippet=str(hit.snippet)) for hit in hits
    ], None


def memory_brief(project: str) -> tuple[str | None, str | None]:
    """Run the memory brief for ``project``; None + warning when unavailable."""
    module = _load_api()
    if module is None:
        return None, missing_memory_warning()

    try:
        text = module.Memory().brief(project)
    except module.MemoryError as exc:
        return None, _failure_warning("brief", exc)
    except (OSError, TypeError) as exc:
        return None, _failure_warning("brief", exc)
    return str(text).rstrip(), None
