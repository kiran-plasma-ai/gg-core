"""Tests for the importable memory library bridge."""

from __future__ import annotations

import importlib
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from gg_core.core import memory as memory_mod
from gg_core.core.memory import (
    find_memory_root,
    memory_brief,
    memory_recall,
)

FAKE_PACKAGE = textwrap.dedent(
    """
    from dataclasses import dataclass

    LAST = {}
    FAIL = False
    BRIEF = "# Brief: proj\\n## Docs\\n- README"

    class MemoryError(Exception):
        def __init__(self, message, code=4):
            super().__init__(message)
            self.code = code

    @dataclass(frozen=True)
    class SessionHit:
        path: str
        snippet: str

    class Memory:
        def sessions(self, query, limit=20, working_dirs=None):
            import memory as m
            m.LAST = {
                "query": query,
                "limit": limit,
                "working_dirs": [str(p) for p in (working_dirs or [])],
            }
            if m.FAIL:
                raise m.MemoryError("index missing; run 'memory index'", 3)
            return [m.SessionHit("/sessions/proj.json", "prior evidence")]

        def brief(self, project, max_bytes=6000):
            import memory as m
            m.LAST = {"project": project, "max_bytes": max_bytes}
            if m.FAIL:
                raise m.MemoryError("brief failed", 4)
            return m.BRIEF + "\\n"
    """
)


@pytest.fixture
def fake_memory(tmp_path, monkeypatch):
    package = tmp_path / "memory"
    package.mkdir()
    (package / "__init__.py").write_text(FAKE_PACKAGE, encoding="utf-8")
    monkeypatch.setenv("GG_MEMORY_ROOT", str(tmp_path))
    monkeypatch.delenv("MEMORY_ROOT", raising=False)
    monkeypatch.delenv("GG_MEMORY_CMD", raising=False)
    monkeypatch.setattr(memory_mod, "recorded_worktree", lambda _p: None)
    monkeypatch.delitem(sys.modules, "memory", raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.import_module("memory")
    yield tmp_path
    sys.modules.pop("memory", None)


def _fake() -> Any:
    return sys.modules["memory"]


class TestRoot:
    def test_gg_override_wins(self, monkeypatch) -> None:
        monkeypatch.setenv("GG_MEMORY_ROOT", "/first")
        monkeypatch.setenv("MEMORY_ROOT", "/second")
        assert find_memory_root() == Path("/first")

    def test_memory_root_then_home(self, monkeypatch) -> None:
        monkeypatch.delenv("GG_MEMORY_ROOT", raising=False)
        monkeypatch.setenv("MEMORY_ROOT", "/second")
        assert find_memory_root() == Path("/second")
        monkeypatch.delenv("MEMORY_ROOT")
        assert find_memory_root() == Path.home() / "memory"


class TestRecall:
    def test_calls_library_with_project_dirs(self, fake_memory) -> None:
        hits, warning = memory_recall("proj", "query", limit=7)
        assert warning is None
        assert [(hit.path, hit.snippet) for hit in hits] == [
            ("/sessions/proj.json", "prior evidence")
        ]
        last = _fake().LAST
        assert last["query"] == "query" and last["limit"] == 7
        assert str(Path.home() / "proj") in last["working_dirs"]
        assert str((Path.home() / "proj").resolve()) in last["working_dirs"]

    def test_worktree_is_passed(self, fake_memory, monkeypatch) -> None:
        record = type("Record", (), {"path": str(fake_memory / "worktree")})()
        monkeypatch.setattr(memory_mod, "recorded_worktree", lambda _p: record)
        memory_recall("proj", "query")
        assert str(fake_memory / "worktree") in _fake().LAST["working_dirs"]

    def test_library_error_is_a_warning(self, fake_memory) -> None:
        _fake().FAIL = True
        hits, warning = memory_recall("proj", "query")
        assert hits == []
        assert warning == "memory sessions failed: index missing; run 'memory index'"


class TestBrief:
    def test_returns_text_without_trailing_newline(self, fake_memory) -> None:
        text, warning = memory_brief("proj")
        assert warning is None
        assert text == "# Brief: proj\n## Docs\n- README"
        assert _fake().LAST == {"project": "proj", "max_bytes": 6000}

    def test_library_error_is_a_warning(self, fake_memory) -> None:
        _fake().FAIL = True
        text, warning = memory_brief("proj")
        assert text is None
        assert warning == "memory brief failed: brief failed"


class TestMissing:
    def test_missing_package_warns(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("GG_MEMORY_ROOT", str(tmp_path / "absent"))
        monkeypatch.delenv("MEMORY_ROOT", raising=False)
        monkeypatch.delitem(sys.modules, "memory", raising=False)
        hits, warning = memory_recall("proj", "query")
        assert hits == []
        assert warning and "memory library not found" in warning
        text, warning = memory_brief("proj")
        assert text is None
        assert warning and "memory library not found" in warning

    def test_package_without_class_is_rejected(self, tmp_path, monkeypatch) -> None:
        package = tmp_path / "memory"
        package.mkdir()
        (package / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
        monkeypatch.setenv("GG_MEMORY_ROOT", str(tmp_path))
        monkeypatch.delitem(sys.modules, "memory", raising=False)
        hits, warning = memory_recall("proj", "query")
        assert hits == []
        assert warning and "memory library not found" in warning
        sys.modules.pop("memory", None)
