"""Tests for gg logs CLI flags (--since/--ts/--follow/--json)."""

from __future__ import annotations

import importlib
import json
import time
from unittest.mock import MagicMock, patch

import pytest

from gg_core._errors import ValidationError

run_mod = importlib.import_module("gg_core.cli.run")
_logs_json = run_mod._logs_json
_parse_since = run_mod._parse_since
_visible_lines = run_mod._visible_lines
cmd_logs = run_mod.cmd_logs


class TestParseSince:
    """--since duration parsing."""

    def test_valid_units(self) -> None:
        assert _parse_since("30s") == "-30s"
        assert _parse_since("5m") == "-5m"
        assert _parse_since("2h") == "-2h"
        assert _parse_since("1d") == "-1d"
        assert _parse_since(" 10M ") == "-10m"

    @pytest.mark.parametrize("bad", ["", "5", "m", "5x", "-5m", "soon"])
    def test_invalid_rejected(self, bad: str) -> None:
        with pytest.raises(ValidationError):
            _parse_since(bad)


class TestVisibleLines:
    """Raw vs cleaned line pipelines."""

    def test_raw_strips_ansi(self) -> None:
        assert _visible_lines(["\x1b[31mred\x1b[0m"], "generic", raw=True) == ["red"]

    def test_cleaned_generic(self) -> None:
        out = _visible_lines(["hello world"], "generic", raw=False)
        assert out == ["hello world"]

    def test_invalid_agent_falls_back_to_generic(self) -> None:
        out = _visible_lines(["hello"], "not-an-agent", raw=False)
        assert out == ["hello"]


class TestLogsJson:
    """JSON output shape."""

    def test_shape(self) -> None:
        payload = json.loads(_logs_json("proj", ["a", ""], ts=False, raw=False))
        assert payload["project"] == "proj"
        assert payload["raw"] is False
        assert [ln["text"] for ln in payload["lines"]] == ["a", ""]
        assert "captured_at" in payload
        # Regression: a null ts left callers unable to tell old from new.
        assert all(ln["ts"] for ln in payload["lines"])
        assert payload["ts_kind"] == "capture"
        assert all(ln["ts"] == payload["captured_at"] for ln in payload["lines"])

    def test_ts_populated_when_requested(self) -> None:
        payload = json.loads(_logs_json("proj", ["a"], ts=True, raw=True))
        assert payload["lines"][0]["ts"] is not None

    def test_since_is_echoed(self) -> None:
        payload = json.loads(_logs_json("proj", ["a"], ts=False, raw=True, since="10m"))
        assert payload["since"] == "10m"
        assert "since" not in json.loads(_logs_json("proj", ["a"], ts=False, raw=True))

    def test_warning_is_carried(self) -> None:
        payload = json.loads(
            _logs_json("proj", [], ts=False, raw=True, warning="window did nothing")
        )
        assert payload["warning"] == "window did nothing"
        assert payload["lines"] == []


def _mock_pane(captures: list) -> MagicMock:
    pane = MagicMock()
    pane.capture_pane.side_effect = captures
    return pane


class TestCmdLogs:
    """cmd_logs dispatch behaviour with a mocked pane."""

    def test_missing_session_text(self, capsys: pytest.CaptureFixture[str]) -> None:
        with patch("gg_core.cli.run.get_pane", return_value=None):
            assert cmd_logs("ghost") == 3
        assert "not found" in capsys.readouterr().err

    def test_missing_session_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        with patch("gg_core.cli.run.get_pane", return_value=None):
            assert cmd_logs("ghost", as_json=True) == 3
        payload = json.loads(capsys.readouterr().out)
        assert payload == {"project": "ghost", "error": "session not found"}

    def test_since_passes_time_start_to_capture(self) -> None:
        pane = _mock_pane([["line1"]])
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", since="5m", raw=True) == 0
        _, kwargs = pane.capture_pane.call_args
        assert kwargs["start"] == "-5m"
        assert kwargs["join_wrapped"] is False

    def test_default_uses_line_count(self) -> None:
        pane = _mock_pane([["line1"]])
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", lines=42, raw=True) == 0
        _, kwargs = pane.capture_pane.call_args
        assert kwargs["start"] == -42

    def test_invalid_since_exits_2(self) -> None:
        with pytest.raises(ValidationError):
            cmd_logs("proj", since="bogus")

    def test_agent_defaults_to_session_agent(self) -> None:
        """Without -a the cleaner must follow the session's recorded agent."""
        pane = _mock_pane([["line1"]])
        with (
            patch("gg_core.cli.run.get_pane", return_value=pane),
            patch("gg_core.cli.run.resolve_agent", return_value="jcode") as resolve,
        ):
            assert cmd_logs("proj", lines=5) == 0
        resolve.assert_called_once_with("proj")

    def test_explicit_agent_skips_resolution(self) -> None:
        pane = _mock_pane([["line1"]])
        with (
            patch("gg_core.cli.run.get_pane", return_value=pane),
            patch("gg_core.cli.run.resolve_agent") as resolve,
        ):
            assert cmd_logs("proj", lines=5, agent="generic") == 0
        resolve.assert_not_called()

    def test_ts_prefixes_lines(self, capsys: pytest.CaptureFixture[str]) -> None:
        pane = _mock_pane([["line1"]])
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", raw=True, ts=True) == 0
        out = capsys.readouterr().out
        prefixed = [ln for ln in out.splitlines() if "line1" in ln]
        assert len(prefixed) == 1
        # "YYYY-MM-DD HH:MM:SS line1"
        assert prefixed[0].endswith(" line1") and len(prefixed[0]) == len("line1") + 20

    def test_capture_failure_raises_ggerror(self) -> None:
        pane = _mock_pane([RuntimeError("boom")])
        with (
            patch("gg_core.cli.run.get_pane", return_value=pane),
            pytest.raises(Exception, match="Failed to capture pane"),
        ):
            cmd_logs("proj", raw=True)

    def test_follow_streams_new_batches(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """follow prints only new lines and stops on KeyboardInterrupt."""
        batches = [["a"], ["a", "b"], ["a", "b", "c"]]
        pane = _mock_pane(batches)
        sleeps = iter([None, None, KeyboardInterrupt()])

        def fake_sleep(_seconds: float) -> None:
            nxt = next(sleeps)
            if isinstance(nxt, KeyboardInterrupt):
                raise nxt

        monkeypatch.setattr(run_mod.time, "sleep", fake_sleep)
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", raw=True, follow=True) == 0

        out_lines = [
            ln for ln in capsys.readouterr().out.splitlines() if ln in {"a", "b", "c"}
        ]
        # 'a' printed on first full-capture batch, then only the deltas b and c
        assert out_lines == ["a", "b", "c"]

    def test_follow_json_emits_jsonl(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batches = [["a"], ["a", "b"]]
        pane = _mock_pane(batches)
        sleeps = iter([None, KeyboardInterrupt()])

        def fake_sleep(_seconds: float) -> None:
            nxt = next(sleeps)
            if isinstance(nxt, KeyboardInterrupt):
                raise nxt

        monkeypatch.setattr(run_mod.time, "sleep", fake_sleep)
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", raw=True, follow=True, as_json=True) == 0

        json_lines = [
            ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("{")
        ]
        assert len(json_lines) == 2
        for ln in json_lines:
            payload = json.loads(ln)
            assert payload["project"] == "proj"

    def test_since_empty_emits_warning(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty --since result must explain itself, not imply silence."""
        pane = _mock_pane([[]])
        pane.window.window_activity = int(time.time())  # pane just active
        monkeypatch.setattr(run_mod.time, "time", lambda: 1000)
        pane.window.window_activity = 1000  # active right now
        with patch.object(run_mod, "get_pane", return_value=pane):
            assert cmd_logs("proj", since="2m", raw=True) == 0
        err = capsys.readouterr().err
        assert "warning:" in err
        assert "redraws in place" in err

    def test_since_empty_json_has_warning_field(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pane = _mock_pane([[]])
        pane.window.window_activity = None
        with patch.object(run_mod, "get_pane", return_value=pane):
            assert cmd_logs("proj", since="1h", raw=True, as_json=True) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["lines"] == []
        assert "warning" in payload


class TestSinceWindowIneffective:
    """A --since window that cannot narrow the capture must say so."""

    def _pane(self, windowed: list[str], screen: list[str]) -> MagicMock:
        pane = MagicMock()

        def capture(start=None, **_kwargs):
            return screen if start is None else windowed

        pane.capture_pane.side_effect = capture
        return pane

    def test_alternate_screen_warns(self, capsys: pytest.CaptureFixture[str]) -> None:
        pane = self._pane(["status bar"], ["status bar"])
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", since="10m", raw=True) == 0
        err = capsys.readouterr().err
        assert "did not narrow" in err
        assert "not evidence" in err

    def test_json_carries_the_warning(self, capsys: pytest.CaptureFixture[str]) -> None:
        pane = self._pane(["status bar"], ["status bar"])
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", since="10m", raw=True, as_json=True) == 0
        payload = json.loads(capsys.readouterr().out)
        assert "did not narrow" in payload["warning"]
        assert payload["since"] == "10m"
        assert payload["lines"][0]["ts"]

    def test_real_scrollback_does_not_warn(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pane = self._pane(["old", "new"], ["new"])
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", since="10m", raw=True) == 0
        assert "did not narrow" not in capsys.readouterr().err

    def test_probe_failure_does_not_hide_output(self) -> None:
        pane = MagicMock()
        pane.capture_pane.side_effect = [["line"], RuntimeError("boom")]
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", since="5m", raw=True) == 0

    def test_since_matching_nothing_warns(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pane = self._pane([], [])
        with patch("gg_core.cli.run.get_pane", return_value=pane):
            assert cmd_logs("proj", since="10m", raw=True) == 0
        captured = capsys.readouterr()
        assert "no pane lines newer" in captured.err
        assert "No output" in captured.out
