"""Tests for the jcode session transcript reader and integration."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from gg_core._types import AgentState, SessionState
from gg_core.core import jcode
from gg_core.core import session as session_mod


def _message(mid: str, role: str, text: str, *, kind: str = "text") -> dict:
    return {
        "id": mid,
        "role": role,
        "content": [{"type": kind, "text": text}],
        "timestamp": "2026-11-30T06:29:49.552616355Z",
    }


def _checkpoint(
    project_dir: Path,
    *,
    session_id: str = "session_test_1796020000000_abcdef",
    messages: list[dict] | None = None,
    status: object = "Active",
    parent_id: str | None = None,
) -> dict:
    return {
        "id": session_id,
        "parent_id": parent_id,
        "title": "test session",
        "created_at": "2026-11-30T06:29:49.552616355Z",
        "updated_at": "2026-11-30T06:29:49.552616355Z",
        "working_dir": str(project_dir),
        "status": status,
        "messages": messages
        if messages is not None
        else [
            {
                **_message("m1", "user", "context"),
                "display_role": "system",
            },
            _message("m2", "user", "Reply with exactly: OK"),
        ],
    }


@pytest.fixture
def jcode_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point jcode at a throwaway state directory."""
    home = tmp_path / ".jcode"
    (home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("JCODE_HOME", str(home))
    return home


def _write(
    jcode_home: Path,
    project_dir: Path,
    *,
    name: str = "session_test_1796020000000_abcdef",
    checkpoint: dict | None = None,
    journal: list[dict] | None = None,
    mtime: float | None = None,
) -> Path:
    sessions = jcode_home / "sessions"
    path = sessions / f"{name}.json"
    path.write_text(
        json.dumps(checkpoint or _checkpoint(project_dir)), encoding="utf-8"
    )
    if journal:
        journal_path = sessions / f"{name}.journal.jsonl"
        journal_path.write_text(
            "\n".join(json.dumps(entry) for entry in journal) + "\n",
            encoding="utf-8",
        )
        if mtime is not None:
            os.utime(journal_path, (mtime, mtime))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class TestFindSession:
    def test_matches_working_dir(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(jcode_home, project)
        found = jcode.find_jcode_session_path("proj", working_dir=str(project))
        assert found == path

    def test_ignores_other_working_dirs(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        other = tmp_path / "other"
        other.mkdir()
        _write(jcode_home, other)
        assert jcode.find_jcode_session_path("proj", working_dir="/nonexistent") is None

    def test_newest_wins_by_journal_mtime(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        now = time.time()
        _write(
            jcode_home,
            project,
            name="session_old_1_aaaaaaaa",
            checkpoint=_checkpoint(project, session_id="session_old_1_aaaaaaaa"),
            mtime=now - 300,
        )
        new = _write(
            jcode_home,
            project,
            name="session_new_2_bbbbbbbb",
            checkpoint=_checkpoint(project, session_id="session_new_2_bbbbbbbb"),
            journal=[{"meta": {}, "append_messages": []}],
            mtime=now,
        )
        assert jcode.find_jcode_session_path("proj", working_dir=str(project)) == new

    def test_swarm_children_skipped(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        now = time.time()
        _write(
            jcode_home,
            project,
            name="session_root_1_aaaaaaaa",
            checkpoint=_checkpoint(project, session_id="session_root_1_aaaaaaaa"),
            mtime=now - 60,
        )
        _write(
            jcode_home,
            project,
            name="session_child_2_bbbbbbbb",
            checkpoint=_checkpoint(
                project, session_id="session_child_2_bbbbbbbb", parent_id="session_root_1_aaaaaaaa"
            ),
            mtime=now,
        )
        found = jcode.find_jcode_session_path("proj", working_dir=str(project))
        assert found is not None and "session_root" in found.name

    def test_latest_id_and_is_session(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        _write(jcode_home, project)
        assert (
            jcode.latest_jcode_session_id("proj", working_dir=str(project))
            == "session_test_1796020000000_abcdef"
        )
        assert jcode.is_jcode_session("proj", working_dir=str(project)) is True

    def test_stale_session_not_fresh(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        _write(jcode_home, project, mtime=time.time() - 7200)
        assert jcode.is_jcode_session("proj", working_dir=str(project)) is False


class TestMessages:
    def test_journal_appends_merged(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(
            jcode_home,
            project,
            journal=[
                {
                    "meta": {},
                    "append_messages": [_message("m3", "assistant", "OK")],
                }
            ],
        )
        roles = [m["role"] for m in jcode.read_jcode_messages(path)]
        assert roles == ["user", "user", "assistant"]

    def test_duplicate_ids_deduped(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(
            jcode_home,
            project,
            journal=[
                {
                    "meta": {},
                    "append_messages": [
                        _message("m2", "user", "Reply with exactly: OK"),
                        _message("m3", "assistant", "OK"),
                    ],
                }
            ],
        )
        ids = [m.get("id") for m in jcode.read_jcode_messages(path)]
        assert ids == ["m1", "m2", "m3"]

    def test_missing_journal_is_fine(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(jcode_home, project)
        assert len(jcode.read_jcode_messages(path)) == 2


class TestExtraction:
    def test_answers_text_only_after_last_user(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(
            jcode_home,
            project,
            journal=[
                {
                    "meta": {},
                    "append_messages": [
                        _message("m3", "assistant", "TUI_TEST_OK"),
                        _message("m4", "assistant", "hidden reasoning", kind="reasoning"),
                    ],
                }
            ],
        )
        assert jcode.extract_jcode_text(path) == ["TUI_TEST_OK"]

    def test_tool_narration_is_not_the_answer(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        """Assistant prose that precedes a tool call is not the turn's answer."""
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(
            jcode_home,
            project,
            journal=[
                {
                    "meta": {},
                    "append_messages": [
                        _blocks(
                            "m3",
                            "assistant",
                            [
                                {"type": "text", "text": "Let me check the tests."},
                                {"type": "tool_use", "name": "bash"},
                            ],
                        ),
                        _blocks("m4", "user", [{"type": "tool_result", "text": "fail"}]),
                        _blocks(
                            "m5",
                            "assistant",
                            [{"type": "text", "text": "Fixed it."}],
                        ),
                    ],
                }
            ],
        )
        assert jcode.extract_jcode_text(path) == ["Fixed it."]

    def test_later_turn_wins(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(
            jcode_home,
            project,
            journal=[
                {
                    "meta": {},
                    "append_messages": [
                        _message("m3", "assistant", "first answer"),
                        _message("m4", "user", "second question"),
                        _message("m5", "assistant", "second answer"),
                    ],
                }
            ],
        )
        assert jcode.extract_jcode_text(path) == ["second answer"]


class TestHeaderCache:
    def test_discovery_invalidates_on_checkpoint_rewrite(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        """A rewritten checkpoint must be re-read, not served from the cache."""
        first = tmp_path / "first"
        second = tmp_path / "second"
        first.mkdir()
        second.mkdir()
        path = _write(jcode_home, first)
        assert jcode.find_jcode_session_path("x", working_dir=str(first)) == path
        assert jcode.find_jcode_session_path("x", working_dir=str(second)) is None

        # Same path, new content: stat changes so the header is re-read.
        path.write_text(
            json.dumps(_checkpoint(second, session_id=path.stem)), encoding="utf-8"
        )
        assert jcode.find_jcode_session_path("x", working_dir=str(second)) == path
        assert jcode.find_jcode_session_path("x", working_dir=str(first)) is None

    def test_journal_append_keeps_header_cached(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        """Journal growth must not invalidate or duplicate discovery state."""
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(jcode_home, project)
        assert jcode.find_jcode_session_path("proj", working_dir=str(project)) == path
        journal = jcode_home / "sessions" / f"{path.stem}.journal.jsonl"
        journal.write_text(
            json.dumps({"meta": {}, "append_messages": [_message("m9", "assistant", "x")]})
            + "\n",
            encoding="utf-8",
        )
        assert jcode.find_jcode_session_path("proj", working_dir=str(project)) == path


def _blocks(mid: str, role: str, blocks: list[dict], ts: str = "2026-11-30T06:32:47.062372276Z") -> dict:
    return {"id": mid, "role": role, "content": blocks, "timestamp": ts}


class TestState:
    def _path(self, jcode_home: Path, project: Path, **kwargs) -> Path:
        return _write(jcode_home, project, **kwargs)

    def test_trailing_user_means_working(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = self._path(jcode_home, project)
        assert jcode.detect_jcode_state(path) == AgentState.WORKING

    def test_trailing_assistant_means_idle(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = self._path(
            jcode_home,
            project,
            journal=[
                {
                    "meta": {},
                    "append_messages": [_message("m3", "assistant", "done")],
                }
            ],
        )
        assert jcode.detect_jcode_state(path) == AgentState.IDLE

    def test_crashed_is_not_working(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = self._path(
            jcode_home,
            project,
            checkpoint=_checkpoint(
                project, status={"Crashed": {"message": "exited"}}
            ),
        )
        assert jcode.detect_jcode_state(path) == AgentState.IDLE
        assert jcode.detect_jcode_full_state(path) == SessionState.FAILED

    def test_full_state_working_and_idle(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = self._path(jcode_home, project)
        assert jcode.detect_jcode_full_state(path) == SessionState.WORKING

    def test_trailing_tool_use_is_working(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        """A build can run for minutes while the last row is assistant/tool_use."""
        project = tmp_path / "proj"
        project.mkdir()
        path = self._path(
            jcode_home,
            project,
            journal=[
                {
                    "meta": {},
                    "append_messages": [
                        _blocks(
                            "m3",
                            "assistant",
                            [
                                {"type": "reasoning", "text": "check"},
                                {"type": "tool_use", "name": "bash"},
                            ],
                        )
                    ],
                }
            ],
        )
        assert jcode.detect_jcode_state(path) == AgentState.WORKING
        assert jcode.detect_jcode_full_state(path) == SessionState.WORKING

    def test_trailing_tool_result_is_working(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = self._path(
            jcode_home,
            project,
            journal=[
                {
                    "meta": {},
                    "append_messages": [
                        _blocks("m3", "user", [{"type": "tool_result", "text": "ok"}])
                    ],
                }
            ],
        )
        assert jcode.detect_jcode_full_state(path) == SessionState.WORKING

    def test_error_statuses_are_failed(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        for status in ("RateLimited", {"RateLimited": {"retry_after": 60}}, {"Error": "boom"}):
            path = self._path(
                jcode_home,
                project,
                checkpoint=_checkpoint(project, status=status),
            )
            assert jcode.detect_jcode_full_state(path) == SessionState.FAILED
            assert jcode.detect_jcode_state(path) == AgentState.IDLE

    def test_compacted_status_uses_messages(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = self._path(
            jcode_home,
            project,
            checkpoint=_checkpoint(project, status="Compacted"),
            journal=[
                {"meta": {}, "append_messages": [_message("m3", "assistant", "done")]}
            ],
        )
        assert jcode.detect_jcode_full_state(path) == SessionState.IDLE

    def test_closed_client_is_not_working(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        """A client that exited mid-turn leaves a trailing user message."""
        project = tmp_path / "proj"
        project.mkdir()
        path = self._path(
            jcode_home,
            project,
            checkpoint=_checkpoint(project, status="Closed"),
        )
        assert jcode.detect_jcode_state(path) == AgentState.IDLE
        assert jcode.detect_jcode_full_state(path) == SessionState.IDLE

    def test_empty_session_unknown(self, jcode_home: Path, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = self._path(
            jcode_home, project, checkpoint=_checkpoint(project, messages=[])
        )
        assert jcode.detect_jcode_state(path) == AgentState.UNKNOWN


class TestMessageCache:
    def test_journal_append_invalidates_body_cache(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(jcode_home, project)
        assert len(jcode.read_jcode_messages(path)) == 2
        journal = jcode_home / "sessions" / f"{path.stem}.journal.jsonl"
        journal.write_text(
            json.dumps(
                {"meta": {}, "append_messages": [_message("m9", "assistant", "x")]}
            )
            + "\n",
            encoding="utf-8",
        )
        assert len(jcode.read_jcode_messages(path)) == 3

    def test_read_messages_returns_a_copy(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(jcode_home, project)
        first = jcode.read_jcode_messages(path)
        first.clear()
        assert jcode.read_jcode_messages(path)


class TestLatestModel:
    def test_reads_newest_journal_meta(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(
            jcode_home,
            project,
            journal=[
                {"meta": {"model": "deepseek-flash"}, "append_messages": []},
                {"meta": {"model": "gpt-5.2"}, "append_messages": []},
            ],
        )
        assert jcode.latest_jcode_model(path) == "gpt-5.2"

    def test_missing_journal_returns_none(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(jcode_home, project)
        assert jcode.latest_jcode_model(path) is None

    def test_meta_without_model_returns_none(
        self, jcode_home: Path, tmp_path: Path
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        path = _write(
            jcode_home,
            project,
            journal=[{"meta": {"title": "x"}, "append_messages": []}],
        )
        assert jcode.latest_jcode_model(path) is None


class TestStatusDispatch:
    def test_project_transcript_prefers_jcode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gg_core.core import status

        session = tmp_path / "session.json"
        session.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(status, "resolve_agent", lambda project: "jcode")
        monkeypatch.setattr(
            status, "find_jcode_session_path", lambda project: session
        )
        assert status._project_transcript("proj") == ("jcode", session)

    def test_fresh_fallback_transcript_is_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A transcript from a different agent is trusted while fresh."""
        from gg_core.core import status

        session = tmp_path / "omp.jsonl"
        session.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(status, "resolve_agent", lambda project: "jcode")
        monkeypatch.setattr(status, "find_jcode_session_path", lambda project: None)
        monkeypatch.setattr(
            status, "find_omp_session_path", lambda project: session
        )
        monkeypatch.setattr(status, "find_kimi_wire_path", lambda project: None)
        assert status._project_transcript("proj") == ("omp-session", session)

    def test_stale_fallback_transcript_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stale transcript must not shadow the live agent's state."""
        from gg_core.core import status

        session = tmp_path / "omp.jsonl"
        session.write_text("{}", encoding="utf-8")
        old = time.time() - status._FALLBACK_TRANSCRIPT_MAX_AGE - 60
        os.utime(session, (old, old))
        monkeypatch.setattr(status, "resolve_agent", lambda project: "jcode")
        monkeypatch.setattr(status, "find_jcode_session_path", lambda project: None)
        monkeypatch.setattr(
            status, "find_omp_session_path", lambda project: session
        )
        monkeypatch.setattr(status, "find_kimi_wire_path", lambda project: None)
        assert status._project_transcript("proj") is None

    def test_detect_full_state_uses_jcode_reader(
        self, jcode_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gg_core.core import status

        project = tmp_path / "proj"
        project.mkdir()
        path = _write(
            jcode_home,
            project,
            journal=[
                {"meta": {}, "append_messages": [_message("m3", "assistant", "done")]}
            ],
        )
        monkeypatch.setattr(status, "resolve_agent", lambda project: "jcode")
        monkeypatch.setattr(
            status, "find_jcode_session_path", lambda project: path
        )
        assert status.detect_full_state("proj") == SessionState.IDLE

    def test_full_state_prefers_the_live_pane(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The journal lags; a finished turn must not stay WORKING."""
        from gg_core.core import status

        session = tmp_path / "session.json"
        session.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(status, "resolve_agent", lambda project: "jcode")
        monkeypatch.setattr(
            status, "find_jcode_session_path", lambda project: session
        )
        monkeypatch.setattr(
            status, "detect_jcode_full_state", lambda path: SessionState.WORKING
        )
        monkeypatch.setattr(status, "capture_pane", lambda project, lines=50: ["x"])
        monkeypatch.setattr(
            status, "detect_state_from_lines", lambda lines: AgentState.IDLE
        )
        assert status.detect_full_state("proj") == SessionState.IDLE

    def test_full_state_keeps_transcript_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gg_core.core import status

        session = tmp_path / "session.json"
        session.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(status, "resolve_agent", lambda project: "jcode")
        monkeypatch.setattr(
            status, "find_jcode_session_path", lambda project: session
        )
        monkeypatch.setattr(
            status, "detect_jcode_full_state", lambda path: SessionState.FAILED
        )
        monkeypatch.setattr(status, "capture_pane", lambda project, lines=50: [])
        assert status.detect_full_state("proj") == SessionState.FAILED


class TestSessionIntegration:
    def test_resume_id_appended(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            session_mod, "jcode_latest_session_id", lambda project: "session_x_1_abc"
        )
        cmd = session_mod._build_agent_command("proj", "jcode")
        assert "--resume session_x_1_abc" in cmd

    def test_resume_not_duplicated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GG_JCODE_CMD", "jcode --no-update --resume session_y_2_def")
        monkeypatch.setattr(
            session_mod, "jcode_latest_session_id", lambda project: "session_x_1_abc"
        )
        cmd = session_mod._build_agent_command("proj", "jcode")
        assert cmd.count("--resume") == 1
        assert "session_y_2_def" in cmd

    def test_model_flag_appended(self) -> None:
        from gg_core._config import get_agent_command

        cmd = get_agent_command(
            "jcode", "proj", model="claude-opus-4-6", auto=False
        )
        parts = cmd.split()
        assert parts[parts.index("-m") + 1] == "claude-opus-4-6"
        assert "--no-update" in parts


class TestExtractionFallback:
    def test_falls_back_to_pane_before_journal_flush(
        self, jcode_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A finished turn that has not reached the journal yet is read from the pane."""
        from gg_core.core import extraction

        project = tmp_path / "proj"
        project.mkdir()
        session = _write(jcode_home, project)  # user message only, no assistant yet
        monkeypatch.setattr(
            "gg_core.core.jcode.find_jcode_session_path", lambda *a, **kw: session
        )
        monkeypatch.setattr(
            "gg_core.core.tmux.get_tmux",
            lambda: type("Tmux", (), {"capture_pane": lambda self, *a, **kw: ["E2E_OK"]})(),
        )
        result = extraction.get_latest_response("proj", "jcode")
        assert result == ["E2E_OK"]

    def test_transcript_wins_when_flushed(
        self, jcode_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gg_core.core import extraction

        project = tmp_path / "proj"
        project.mkdir()
        session = _write(
            jcode_home,
            project,
            journal=[
                {
                    "meta": {},
                    "append_messages": [_message("m3", "assistant", "FROM_WIRE")],
                }
            ],
        )
        monkeypatch.setattr(
            "gg_core.core.jcode.find_jcode_session_path", lambda *a, **kw: session
        )
        assert extraction.get_latest_response("proj", "jcode") == ["FROM_WIRE"]


class TestCleaning:
    def _clean(self, *lines: str) -> list:
        from gg_core.cleaning import clean_logs

        return clean_logs(list(lines), agent="jcode")

    def test_status_bar_dropped(self) -> None:
        out = self._clean(
            "               /tmp/jcodetest 3.1k/98k ▱▱▱▱ 3% used local-inkling Inkling 2 Mini"
        )
        assert [c for c in out if c.cleaned] == []

    def test_activity_dropped(self) -> None:
        out = self._clean("⠦ waiting for response… 41s · ↑0 ↓0 · https")
        assert [c for c in out if c.cleaned] == []

    def test_user_line_marked(self) -> None:
        out = self._clean(" 1› Reply with exactly: OK")
        assert out[0].cleaned == "User: Reply with exactly: OK"

    def test_idle_prompt_dropped(self) -> None:
        out = self._clean("2>")
        assert [c for c in out if c.cleaned] == []

    def test_live_typed_prompt_is_not_user_message(self) -> None:
        """Typing at the live prompt must never surface as a submitted message."""
        from gg_core.cleaning import LineType

        out = self._clean("2> half typed message                                    󰖟")
        assert [c for c in out if c.cleaned] == []
        assert all(c.line_type != LineType.CONTENT for c in out)

    def test_typing_region_blanks_wrapped_rows(self) -> None:
        out = self._clean(
            " 1› submitted question",
            "2> a long message that wraps",
            "   onto a continuation row",
        )
        assert out[0].cleaned == "User: submitted question"
        assert [c.cleaned for c in out[1:] if c.cleaned] == []

    def test_answer_after_submitted_prompt_stays_visible(self) -> None:
        out = self._clean(" 1› Reply with exactly: E2E_OK", "", "E2E_OK")
        assert [c.cleaned for c in out if c.cleaned] == [
            "User: Reply with exactly: E2E_OK",
            "E2E_OK",
        ]

    def test_content_kept(self) -> None:
        out = self._clean("TUI_TEST_OK")
        assert out[0].cleaned == "TUI_TEST_OK"


class TestValidation:
    def test_jcode_is_valid_agent(self) -> None:
        from gg_core.core.validation import normalize_agent, validate_agent

        assert validate_agent("jcode") == "jcode"
        assert normalize_agent("jcode") == "jcode"

    def test_window_inference(self) -> None:
        from gg_core.core.validation import match_agent_in_window

        assert match_agent_in_window("jcode") == "jcode"
