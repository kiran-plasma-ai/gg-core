from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from .._config import default_project_dir
from .worktree import recorded_worktree

MEMORY_RECALL_LIMIT = 20


@dataclass(frozen=True)
class MemoryHit:
    path: str
    snippet: str


def find_memory_root() -> Path:
    for name in ("GG_MEMORY_ROOT", "MEMORY_ROOT"):
        value = os.environ.get(name)
        if value:
            return Path(value).expanduser()
    return Path.home() / "memory"


def _load_api() -> ModuleType | None:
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
            except Exception:
                sys.modules.pop("memory", None)
                return None
    else:
        try:
            module = importlib.import_module("memory")
        except Exception:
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
    raw: list[Path] = [default_project_dir(project)]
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


def memory_recall(project: str, query: str, *, limit: int = MEMORY_RECALL_LIMIT) -> tuple[list[MemoryHit], str | None]:
    query = query.strip()
    if not query:
        return [], "memory recall needs a non-empty query"
    module = _load_api()
    if module is None:
        return [], missing_memory_warning()
    try:
        hits = module.Memory().sessions(query, limit=limit, working_dirs=_project_dirs(project))
        return [MemoryHit(path=str(hit.path), snippet=str(hit.snippet)) for hit in hits], None
    except (module.MemoryError, ValueError, OSError, TypeError, AttributeError) as exc:
        return [], _failure_warning("sessions", exc)


def memory_brief(project: str) -> tuple[str | None, str | None]:
    module = _load_api()
    if module is None:
        return None, missing_memory_warning()
    try:
        memory = module.Memory()
    except Exception as exc:
        return None, _failure_warning("library", exc)
    dirs = _project_dirs(project)
    try:
        text = memory.brief(project, working_dirs=dirs)
    except TypeError:
        try:
            text = memory.brief(project)
        except (module.MemoryError, ValueError, OSError, TypeError, AttributeError) as exc:
            return None, _failure_warning("brief", exc)
        return str(text).rstrip(), "memory brief is not project-scoped; update the memory library"
    except (module.MemoryError, ValueError, OSError, AttributeError) as exc:
        return None, _failure_warning("brief", exc)
    return str(text).rstrip(), None
