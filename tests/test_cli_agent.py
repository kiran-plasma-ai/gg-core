"""Tests for ``gg agent`` (show/set a project's remembered agent)."""

from __future__ import annotations

import importlib

import pytest

from gg_core._errors import ValidationError

run_mod = importlib.import_module("gg_core.cli.run")


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch):
    """Patch the session preference helpers cmd_agent uses."""
    state = {"stored": "omp", "running": False, "live": "omp"}

    monkeypatch.setattr(run_mod, "validate_project", lambda project: None)
    monkeypatch.setattr(
        run_mod, "agent_preference", lambda project: state["stored"]
    )
    monkeypatch.setattr(
        run_mod, "resolve_project_agent", lambda project, explicit: "jcode"
    )
    monkeypatch.setattr(
        run_mod, "resolve_agent", lambda project: state["live"]
    )
    monkeypatch.setattr(
        run_mod,
        "get_tmux",
        lambda: type(
            "T",
            (),
            {"has_session": staticmethod(lambda project: state["running"])},
        )(),
    )
    saved: list[tuple[str, str]] = []
    monkeypatch.setattr(
        run_mod,
        "set_agent_preference",
        lambda project, agent: saved.append((project, agent)),
    )
    state["saved"] = saved
    return state


class TestShow:
    def test_show_reports_stored_running_next(
        self, isolated, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert run_mod.cmd_agent("proj") == 0
        out = capsys.readouterr().out
        assert "stored:     omp" in out
        assert "running:    (not running)" in out
        assert "next start: jcode" in out

    def test_show_running_agent(
        self, isolated, capsys: pytest.CaptureFixture[str]
    ) -> None:
        isolated["running"] = True
        assert run_mod.cmd_agent("proj") == 0
        assert "running:    omp" in capsys.readouterr().out


class TestSet:
    def test_set_stores_preference(
        self, isolated, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert run_mod.cmd_agent("proj", "jcode") == 0
        assert isolated["saved"] == [("proj", "jcode")]
        assert "next start" in capsys.readouterr().out

    def test_set_notes_running_session_difference(
        self, isolated, capsys: pytest.CaptureFixture[str]
    ) -> None:
        isolated["running"] = True  # live agent is omp
        assert run_mod.cmd_agent("proj", "jcode") == 0
        assert "running with omp" in capsys.readouterr().err

    def test_set_rejects_invalid_agent(self, isolated) -> None:
        with pytest.raises(ValidationError):
            run_mod.cmd_agent("proj", "not-an-agent")
        assert isolated["saved"] == []


class TestWiring:
    def test_parser_and_dispatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, object] = {}

        def fake_cmd_agent(project, agent):
            seen.update(project=project, agent=agent)
            return 0

        monkeypatch.setattr(run_mod, "cmd_agent", fake_cmd_agent)
        args = run_mod.create_parser().parse_args(["agent", "proj", "jcode"])
        assert run_mod._dispatch(args) == 0
        assert seen == {"project": "proj", "agent": "jcode"}

    def test_parser_optional_agent(self) -> None:
        args = run_mod.create_parser().parse_args(["agent", "proj"])
        assert args.agent is None


class TestConnectAgentMismatch:
    def _patch(self, monkeypatch: pytest.MonkeyPatch, running: str):
        monkeypatch.setattr(run_mod, "list_sessions", lambda: ["proj"])
        monkeypatch.setattr(run_mod, "resolve_agent", lambda project: running)
        monkeypatch.setattr(run_mod, "_attach_to_session", lambda project: None)

    def test_warns_when_explicit_agent_differs(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._patch(monkeypatch, "omp")
        run_mod.cmd_connect("proj", "jcode")
        err = capsys.readouterr().err
        assert "runs omp" in err and "new start" in err

    def test_no_warning_when_agent_matches(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._patch(monkeypatch, "jcode")
        run_mod.cmd_connect("proj", "jcode")
        assert capsys.readouterr().err == ""

    def test_no_warning_without_explicit_agent(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._patch(monkeypatch, "omp")
        run_mod.cmd_connect("proj", None)
        assert capsys.readouterr().err == ""
