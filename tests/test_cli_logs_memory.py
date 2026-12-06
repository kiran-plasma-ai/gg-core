"""Tests for gg logs --recall / --brief (memory integration)."""

from __future__ import annotations

import importlib
import json
from unittest.mock import MagicMock, patch

from gg_core.core.memory import MemoryHit

run_mod = importlib.import_module("gg_core.cli.run")
cmd_logs = run_mod.cmd_logs


def _hit(path: str = "/sessions/proj.json", snippet: str = "prior evidence"):
    return MemoryHit(path=path, snippet=snippet)


def _pane(*lines: str) -> MagicMock:
    pane = MagicMock()
    pane.capture_pane.return_value = list(lines)
    return pane


class TestRecall:
    def test_works_without_a_live_session(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod, "memory_recall", return_value=([_hit()], None)
            ) as recall,
        ):
            assert cmd_logs("proj", recall="explain the bug") == 0
        recall.assert_called_once_with("proj", "explain the bug")
        out = capsys.readouterr().out
        assert "Project: proj" in out
        assert "Prior sessions (memory: explain the bug)" in out
        assert "/sessions/proj.json" in out and "prior evidence" in out

    def test_zero_hits_is_success(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_recall", return_value=([], None)),
        ):
            assert cmd_logs("proj", recall="nothing") == 0
        assert "no prior-session hits" in capsys.readouterr().out

    def test_json_carries_memory(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_recall", return_value=([_hit()], None)),
        ):
            assert cmd_logs("proj", recall="q", as_json=True) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["lines"] == []
        assert payload["memory"]["query"] == "q"
        assert payload["memory"]["recall"] == [
            {"path": "/sessions/proj.json", "snippet": "prior evidence"}
        ]

    def test_appends_to_pane_output(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=_pane("live line")),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_recall", return_value=([_hit()], None)),
        ):
            assert cmd_logs("proj", recall="q") == 0
        out = capsys.readouterr().out
        assert "live line" in out
        assert "Prior sessions" in out

    def test_missing_memory_with_live_pane_is_non_fatal(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=_pane("live line")),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod,
                "memory_recall",
                return_value=([], "memory command not found"),
            ),
        ):
            assert cmd_logs("proj", recall="q") == 0
        captured = capsys.readouterr()
        assert "live line" in captured.out
        assert "memory command not found" in captured.err

    def test_missing_memory_without_a_pane_exits_1(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod,
                "memory_recall",
                return_value=([], "memory command not found"),
            ),
        ):
            assert cmd_logs("proj", recall="q") == 1
        assert "memory command not found" in capsys.readouterr().err

    def test_follow_is_refused(self, capsys) -> None:
        with patch.object(run_mod, "get_pane") as pane:
            assert cmd_logs("proj", follow=True, recall="q") == 2
        pane.assert_not_called()
        assert "one-shot" in capsys.readouterr().err


class TestBrief:
    def test_brief_is_appended(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=_pane("live line")),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod, "memory_brief", return_value=("## Docs\n- README", None)
            ),
        ):
            assert cmd_logs("proj", brief=True) == 0
        out = capsys.readouterr().out
        assert "live line" in out
        assert "Memory brief" in out and "## Docs" in out

    def test_brief_without_a_pane(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_brief", return_value=("docs", None)),
        ):
            assert cmd_logs("proj", brief=True) == 0
        assert "Memory brief" in capsys.readouterr().out


class TestCombined:
    def test_recall_and_brief(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_recall", return_value=([_hit()], None)),
            patch.object(run_mod, "memory_brief", return_value=("docs", None)),
        ):
            assert cmd_logs("proj", recall="q", brief=True) == 0
        out = capsys.readouterr().out
        assert "Prior sessions" in out and "Memory brief" in out

    def test_json_has_both(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_recall", return_value=([_hit()], None)),
            patch.object(run_mod, "memory_brief", return_value=("docs", None)),
        ):
            assert cmd_logs("proj", recall="q", brief=True, as_json=True) == 0
        memory = json.loads(capsys.readouterr().out)["memory"]
        assert memory["recall"] and memory["brief"] == "docs"


class TestNoFlagsUnchanged:
    def test_missing_session_still_exits_3(self, capsys) -> None:
        with patch.object(run_mod, "get_pane", return_value=None):
            assert cmd_logs("ghost") == 3
        assert "not found" in capsys.readouterr().err
