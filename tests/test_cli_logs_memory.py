"""Tests for gg logs --recall / --brief (memory integration)."""

from __future__ import annotations

import importlib
import json
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from gg_core.core.memory import MemoryHit

run_mod = importlib.import_module("gg_core.cli.run")
cmd_logs = run_mod.cmd_logs


@pytest.fixture(autouse=True)
def _known_home(tmp_path, monkeypatch):
    """Memory-mode project existence is ``~/<project>``; keep it in tmp."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "proj").mkdir()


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
        captured = capsys.readouterr()
        assert "memory command not found" in captured.err
        assert "memory unavailable" in captured.out

    def test_empty_query_exits_2_without_calling_memory(self, capsys) -> None:
        with patch.object(run_mod, "memory_recall") as recall:
            assert cmd_logs("proj", recall="   ") == 2
        recall.assert_not_called()
        assert "non-empty query" in capsys.readouterr().err

    def test_follow_is_refused(self, capsys) -> None:
        with patch.object(run_mod, "get_pane") as pane:
            assert cmd_logs("proj", follow=True, recall="q") == 2
            assert cmd_logs("proj", follow=True, brief=True) == 2
        pane.assert_not_called()
        assert "one-shot" in capsys.readouterr().err

    def test_no_pane_json_keeps_since(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_recall", return_value=([], None)),
        ):
            assert cmd_logs("proj", recall="q", as_json=True, since="1h") == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["since"] == "1h"

    def test_unavailable_brief_is_not_reported_as_empty(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod,
                "memory_brief",
                return_value=(None, "memory command not found"),
            ),
        ):
            assert cmd_logs("proj", brief=True) == 1
        captured = capsys.readouterr()
        assert "memory command not found" in captured.err
        assert "memory unavailable" in captured.out
        assert "(empty)" not in captured.out

    def test_unscoped_brief_still_shows_its_text(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod,
                "memory_brief",
                return_value=(
                    "# Brief: proj\n## Docs\n- README",
                    "memory brief is not project-scoped",
                ),
            ),
        ):
            assert cmd_logs("proj", brief=True) == 0
        captured = capsys.readouterr()
        assert "# Brief: proj" in captured.out
        assert "not project-scoped" in captured.out
        assert "memory brief is not project-scoped" in captured.err

    def test_recall_failure_with_brief_text_still_exits_1(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod, "memory_recall", return_value=([], "memory sessions failed")
            ),
            patch.object(run_mod, "memory_brief", return_value=("# Brief: proj", None)),
        ):
            assert cmd_logs("proj", recall="q", brief=True) == 1
        captured = capsys.readouterr()
        assert "# Brief: proj" in captured.out
        assert "memory sessions failed" in captured.err


class TestNoPane:
    def test_text_is_memory_only(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane") as pane,
            patch.object(run_mod, "resolve_agent") as resolve,
            patch.object(run_mod, "memory_recall", return_value=([_hit()], None)),
        ):
            assert cmd_logs("proj", recall="q", no_pane=True) == 0
        pane.assert_not_called()
        resolve.assert_not_called()
        out = capsys.readouterr().out
        assert "Prior sessions (memory: q)" in out
        assert "prior evidence" in out
        assert "Project:" not in out
        assert "=" * 10 not in out

    def test_json_has_empty_lines_and_memory(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane") as pane,
            patch.object(run_mod, "resolve_agent"),
            patch.object(run_mod, "memory_recall", return_value=([_hit()], None)),
        ):
            assert (
                cmd_logs("proj", recall="q", no_pane=True, as_json=True, since="1h")
                == 0
            )
        pane.assert_not_called()
        payload = json.loads(capsys.readouterr().out)
        assert payload["lines"] == []
        assert payload["memory"]["recall"][0]["path"] == "/sessions/proj.json"
        assert payload["since"] == "1h"

    def test_requires_a_memory_flag(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane") as pane,
            patch.object(run_mod, "memory_recall") as recall,
        ):
            assert cmd_logs("proj", no_pane=True) == 2
        pane.assert_not_called()
        recall.assert_not_called()
        assert "--no-pane requires --recall or --brief" in capsys.readouterr().err

    def test_brief_only_is_allowed(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane") as pane,
            patch.object(run_mod, "resolve_agent"),
            patch.object(run_mod, "memory_brief", return_value=("docs", None)),
        ):
            assert cmd_logs("proj", brief=True, no_pane=True) == 0
        pane.assert_not_called()
        out = capsys.readouterr().out
        assert "Memory brief" in out and "docs" in out
        assert "Project:" not in out


class TestUnknownProject:
    """Memory mode must not turn a typo into an empty-success handoff."""

    def test_no_pane_text_exits_3(self, capsys) -> None:
        with patch.object(run_mod, "memory_recall") as recall:
            assert cmd_logs("no-such-project-xyz", recall="q", no_pane=True) == 3
        recall.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Session not found: no-such-project-xyz" in captured.err

    def test_no_pane_json_exits_3(self, capsys) -> None:
        with patch.object(run_mod, "memory_brief") as brief:
            assert (
                cmd_logs("no-such-project-xyz", brief=True, no_pane=True, as_json=True)
                == 3
            )
        brief.assert_not_called()
        assert json.loads(capsys.readouterr().out) == {
            "project": "no-such-project-xyz",
            "error": "session not found",
        }

    def test_pane_fallback_text_exits_3(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_recall") as recall,
        ):
            assert cmd_logs("no-such-project-xyz", recall="q") == 3
        recall.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Session not found: no-such-project-xyz" in captured.err

    def test_pane_fallback_json_exits_3(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_brief") as brief,
        ):
            assert cmd_logs("no-such-project-xyz", brief=True, as_json=True) == 3
        brief.assert_not_called()
        assert json.loads(capsys.readouterr().out) == {
            "project": "no-such-project-xyz",
            "error": "session not found",
        }

    def test_known_project_without_a_pane_still_works(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(run_mod, "memory_brief", return_value=("docs", None)) as brief,
        ):
            assert cmd_logs("proj", brief=True) == 0
        brief.assert_called_once_with("proj")
        assert "docs" in capsys.readouterr().out


class TestWarningDedupe:
    def test_same_warning_is_printed_and_stored_once(self, capsys) -> None:
        with (
            patch.object(
                run_mod, "memory_recall", return_value=([], "memory unavailable")
            ),
            patch.object(
                run_mod, "memory_brief", return_value=(None, "memory unavailable")
            ),
        ):
            assert (
                cmd_logs("proj", recall="q", brief=True, no_pane=True, as_json=True)
                == 1
            )
        captured = capsys.readouterr()
        assert captured.err.count("warning: memory unavailable") == 1
        payload = json.loads(captured.out)
        assert payload["memory"]["warnings"] == ["memory unavailable"]
        assert payload["memory"]["recall_warning"] == "memory unavailable"
        assert payload["memory"]["brief_warning"] == "memory unavailable"

    def test_distinct_warnings_are_kept(self, capsys) -> None:
        with (
            patch.object(run_mod, "memory_recall", return_value=([], "recall failed")),
            patch.object(run_mod, "memory_brief", return_value=(None, "brief failed")),
        ):
            assert cmd_logs("proj", recall="q", brief=True, no_pane=True) == 1
        err = capsys.readouterr().err
        assert err.count("warning: recall failed") == 1
        assert err.count("warning: brief failed") == 1


def test_recall_help_names_package_cap_and_no_pane() -> None:
    from gg_core.cli.parser import RECALL_HELP

    assert "local memory package" in RECALL_HELP
    assert "on demand" in RECALL_HELP
    assert "20 hits" in RECALL_HELP
    assert "--no-pane" in RECALL_HELP and "exits 1" in RECALL_HELP


class TestKimiStateLabel:
    """kimi sessions store their state.json without a timestamp in the path."""

    @staticmethod
    def _state(
        tmp_path,
        *,
        bucket: str = "wd_my-proj_abcdef123456",
        updated=None,
        created=None,
        raw: str | None = None,
        exists: bool = True,
    ):
        session = (
            tmp_path / ".kimi-code" / "sessions" / bucket / "session_abc" / "state.json"
        )
        session.parent.mkdir(parents=True)
        if exists:
            if raw is not None:
                session.write_text(raw, encoding="utf-8")
            else:
                data = {}
                if updated is not None:
                    data["updatedAt"] = updated
                if created is not None:
                    data["createdAt"] = created
                session.write_text(json.dumps(data), encoding="utf-8")
        return session

    def test_updated_at_wins(self, tmp_path) -> None:
        updated = 1796565610772
        created = 1796000000000
        path = self._state(tmp_path, updated=updated, created=created)
        stamp = datetime.fromtimestamp(updated / 1000).strftime("%Y-%m-%d %H:%M")
        assert run_mod._hit_label(str(path)) == f"{stamp}  my-proj"

    def test_created_at_fallback(self, tmp_path) -> None:
        created = 1796000000000
        path = self._state(tmp_path, created=created)
        stamp = datetime.fromtimestamp(created / 1000).strftime("%Y-%m-%d %H:%M")
        assert run_mod._hit_label(str(path)) == f"{stamp}  my-proj"

    def test_iso_updated_at_is_supported(self, tmp_path) -> None:
        # Local kimi builds write ISO strings even though the gateway uses ms.
        updated = "2026-06-09T20:28:56.934Z"
        path = self._state(tmp_path, updated=updated)
        stamp = datetime.fromisoformat(updated.replace("Z", "+00:00")).astimezone()
        assert run_mod._hit_label(str(path)) == (f"{stamp:%Y-%m-%d %H:%M}  my-proj")

    def test_malformed_json_falls_back_to_path(self, tmp_path) -> None:
        path = self._state(tmp_path, raw="{not json")
        assert run_mod._hit_label(str(path)) == str(path)

    def test_missing_state_falls_back_to_path(self, tmp_path) -> None:
        path = self._state(tmp_path, exists=False)
        assert run_mod._hit_label(str(path)) == str(path)

    def test_unparseable_bucket_falls_back_to_path(self, tmp_path) -> None:
        path = self._state(
            tmp_path,
            bucket="wd_myproj",
            created=1796000000000,
        )
        assert run_mod._hit_label(str(path)) == str(path)

    def test_json_keeps_the_full_path(self, tmp_path, capsys) -> None:
        updated = 1796565610772
        path = self._state(tmp_path, updated=updated)
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod,
                "memory_recall",
                return_value=([MemoryHit(str(path), "s")], None),
            ),
        ):
            assert cmd_logs("proj", recall="q", no_pane=True, as_json=True) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["memory"]["recall"][0]["path"] == str(path)


class TestKimiLogLabel:
    """kimi session logs carry their first timestamp in the file body."""

    @staticmethod
    def _log(
        tmp_path,
        *,
        content: str | None = None,
        exists: bool = True,
        bucket: str = "wd_my-proj_abcdef123456",
        state_created: int | None = None,
        state_raw: str | None = None,
    ):
        session = tmp_path / ".kimi-code" / "sessions" / bucket / "session_abc"
        logs = session / "logs"
        logs.mkdir(parents=True)
        log = logs / "kimi-code.log"
        if exists:
            log.write_text(content or "", encoding="utf-8")
        if state_created is not None or state_raw is not None:
            state = session / "state.json"
            if state_raw is not None:
                state.write_text(state_raw, encoding="utf-8")
            else:
                state.write_text(
                    json.dumps({"createdAt": state_created}), encoding="utf-8"
                )
        return log

    def test_first_iso_timestamp_is_labelled(self, tmp_path) -> None:
        ts = "2026-06-09T21:04:37.293Z"
        log = self._log(tmp_path, content=f"{ts} INFO hello\nmore\n")
        stamp = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
        assert run_mod._hit_label(str(log)) == f"{stamp:%Y-%m-%d %H:%M}  my-proj"

    def test_prefix_is_bounded_to_64k(self, tmp_path) -> None:
        content = "x" * (64 * 1024) + "\n2026-06-09T21:04:37.293Z INFO late\n"
        log = self._log(tmp_path, content=content)
        assert run_mod._hit_label(str(log)) == str(log)

    def test_missing_log_falls_back_to_path(self, tmp_path) -> None:
        log = self._log(tmp_path, exists=False)
        assert run_mod._hit_label(str(log)) == str(log)

    def test_malformed_log_falls_back_to_path(self, tmp_path) -> None:
        log = self._log(tmp_path, content="no timestamp here\n" * 10)
        assert run_mod._hit_label(str(log)) == str(log)

    def test_no_timestamp_falls_back_to_sibling_state(self, tmp_path) -> None:
        created = 1796000000000
        log = self._log(tmp_path, content="no timestamp here\n", state_created=created)
        stamp = datetime.fromtimestamp(created / 1000).strftime("%Y-%m-%d %H:%M")
        assert run_mod._hit_label(str(log)) == f"{stamp}  my-proj"

    def test_unparseable_bucket_falls_back_to_path(self, tmp_path) -> None:
        log = self._log(
            tmp_path,
            content="2026-06-09T21:04:37.293Z INFO\n",
            bucket="wd_myproj",
        )
        assert run_mod._hit_label(str(log)) == str(log)


class TestHitLabel:
    def test_omp_session_file(self) -> None:
        path = (
            "/home/u/.omp/agent/sessions/-gg-core/2026-12-06T13-07-48-935Z_01a24b.jsonl"
        )
        assert run_mod._hit_label(path) == "2026-12-06 13:07  gg-core"

    def test_timestamped_session_directory_uses_bucket(self) -> None:
        path = (
            "/home/u/.omp/agent/sessions/-gg-core/"
            "2026-12-06T13-07-48-935Z_01a24b/ChannelsRecon.jsonl"
        )
        assert run_mod._hit_label(path) == "2026-12-06 13:07  gg-core"

    def test_local_log_uses_parent(self) -> None:
        path = (
            "/home/u/.omp/agent/sessions/-gg-core/"
            "2026-12-06T13-07-48-935Z_01a24b/local/2.log"
        )
        assert run_mod._hit_label(path) == "2026-12-06 13:07  local"

    def test_jcode_epoch(self) -> None:
        path = "/home/u/.jcode/sessions/session_vole_1796565610772_7c40.jsonl"
        expected = datetime.fromtimestamp(1796565610772 / 1000).strftime(
            "%Y-%m-%d %H:%M"
        )
        assert run_mod._hit_label(path) == f"{expected}  vole"

    def test_kimi_layout_falls_back_to_path(self) -> None:
        path = (
            "/home/u/.kimi-code/sessions/wd_lazyvim_c91f3771a6a2/"
            "session_9e84/agents/main/wire.jsonl"
        )
        assert run_mod._hit_label(path) == path

    def test_text_uses_label_json_keeps_path(self, capsys) -> None:
        path = (
            "/home/u/.omp/agent/sessions/-gg-core/2026-12-06T13-07-48-935Z_01a24b.jsonl"
        )
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod, "memory_recall", return_value=([MemoryHit(path, "s")], None)
            ),
        ):
            assert cmd_logs("proj", recall="q") == 0
        out = capsys.readouterr().out
        assert "2026-12-06 13:07  gg-core\ts" in out
        assert path not in out


class TestSnippetText:
    """Text mode is for humans; JSON keeps the full 300-byte memory snippet."""

    def test_collapses_whitespace_and_escapes(self) -> None:
        raw = '{"type":"message",\\n"text":"hello\\tworld"}\n\n'
        assert run_mod._text_snippet(raw) == '{"type":"message", "text":"hello world"}'

    def test_strips_ansi_and_control_chars(self) -> None:
        assert run_mod._text_snippet("\x1b[31mred\x1b[0m\x07 text") == "red text"

    def test_caps_long_snippet_with_ellipsis(self) -> None:
        out = run_mod._text_snippet("x" * 400)
        assert len(out) <= run_mod.MEMORY_SNIPPET_MAX
        assert out.endswith("…")

    def test_keeps_unicode(self) -> None:
        assert run_mod._text_snippet("árvíztűrő tükörfúrógép") == (
            "árvíztűrő tükörfúrógép"
        )

    def test_text_output_is_one_line_but_json_is_full(self, capsys) -> None:
        raw = '{"type":"message",' + "\\n" + "x" * 400 + "}"
        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod,
                "memory_recall",
                return_value=([MemoryHit("/p/x.json", raw)], None),
            ),
        ):
            assert cmd_logs("proj", recall="q") == 0
        out = capsys.readouterr().out
        line = next(ln for ln in out.splitlines() if ln.startswith("/p/x.json"))
        snippet = line.split("\t", 1)[1]
        assert len(snippet) <= run_mod.MEMORY_SNIPPET_MAX
        assert snippet.endswith("…")
        assert raw not in out

        with (
            patch.object(run_mod, "get_pane", return_value=None),
            patch.object(run_mod, "resolve_agent", return_value="generic"),
            patch.object(
                run_mod,
                "memory_recall",
                return_value=([MemoryHit("/p/x.json", raw)], None),
            ),
        ):
            assert cmd_logs("proj", recall="q", as_json=True) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["memory"]["recall"][0]["snippet"] == raw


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
