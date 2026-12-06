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
import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from .worktree import recorded_worktree

#: gg asks for the full result window; the library accepts 1-100.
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
    """Load the memory package, or None when it is missing or unusable.

    A checkout is loaded from its ``__init__.py`` by path, so no entry is
    added to ``sys.path`` and a stale path cannot shadow it. Without a
    checkout an installed package is used. Import-time failures in the
    local, actively edited checkout are treated as "unavailable": a
    retrieval failure must not crash ``gg logs``.
    """
    root = find_memory_root()
    init = root / "memory" / "__init__.py"
    loaded_here = False

    if init.is_file():
        existing = sys.modules.get("memory")
        if existing is not None and getattr(existing, "__file__", None) == str(init):
            module = existing
        else:
            spec = importlib.util.spec_from_file_location(
                "memory", init, submodule_search_locations=[str(init.parent)]
            )
            if spec is None or spec.loader is None:
                return None
            module = importlib.util.module_from_spec(spec)
            sys.modules["memory"] = module
            loaded_here = True
            try:
                spec.loader.exec_module(module)
            except Exception:  # noqa: BLE001 - broken checkout is non-fatal
                sys.modules.pop("memory", None)
                return None
    else:
        try:
            module = importlib.import_module("memory")
        except Exception:  # noqa: BLE001 - broken install is non-fatal
            return None

    if not all(hasattr(module, name) for name in ("Memory", "MemoryError")):
        if loaded_here:
            sys.modules.pop("memory", None)
        return None
    return module


def missing_memory_warning() -> str:
    return (
        f"memory library not found or unusable under {find_memory_root()} "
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
    query = query.strip()
    if not query:
        return [], "memory recall needs a non-empty query"

    module = _load_api()
    if module is None:
        return [], missing_memory_warning()

    try:
        hits = module.Memory().sessions(
            query, limit=limit, working_dirs=_project_dirs(project)
        )
        return [
            MemoryHit(path=str(hit.path), snippet=str(hit.snippet)) for hit in hits
        ], None
    except (
        module.MemoryError,
        ValueError,
        OSError,
        TypeError,
        AttributeError,
    ) as exc:
        # A pre-working_dirs memory build raises TypeError; a broken or
        # incompatible library must not hide the pane either.
        return [], _failure_warning("sessions", exc)


def memory_brief(project: str) -> tuple[str | None, str | None]:
    """Run the memory brief for ``project``; None + warning when unavailable."""
    module = _load_api()
    if module is None:
        return None, missing_memory_warning()

    try:
        memory = module.Memory()
    except Exception as exc:  # noqa: BLE001 - library boundary
        return None, _failure_warning("library", exc)

    dirs = _project_dirs(project)
    try:
        text = memory.brief(project, working_dirs=dirs)
    except TypeError:
        # Older library: keep the brief useful, but say it is not scoped.
        try:
            text = memory.brief(project)
        except (
            module.MemoryError,
            ValueError,
            OSError,
            TypeError,
            AttributeError,
        ) as exc:
            return None, _failure_warning("brief", exc)
        return (
            str(text).rstrip(),
            "memory brief is not project-scoped; update the memory library",
        )
    except (module.MemoryError, ValueError, OSError, AttributeError) as exc:
        return None, _failure_warning("brief", exc)
    return str(text).rstrip(), None
