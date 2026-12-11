"""JOB envelope and `gg wait --job`.

The report envelope turns "the target went idle" into a machine-readable
outcome: ``JOB <id>: DONE|BLOCKED|ESCALATE``.
"""

from __future__ import annotations

import importlib
from unittest.mock import patch

import pytest

from gg_core import SessionState, ValidationError

run_mod = importlib.import_module("gg_core.cli.run")


@pytest.fixture
def queue_env(tmp_path, monkeypatch):
    monkeypatch.setattr(run_mod, "DATA_DIR", tmp_path)


def _send(reply_to: str = "caller", job: str | None = None, **kwargs):
    with (
        patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
        patch.object(run_mod, "send_command") as send_mock,
    ):
        code = run_mod.cmd_send("target", "do it", reply_to=reply_to, job=job, **kwargs)
    return code, send_mock.call_args[0][1]


class TestJobEnvelope:
    def test_generated_id_is_printed_and_instructed(self, queue_env, capsys) -> None:
        code, message = _send()
        assert code == 0
        out = capsys.readouterr().out
        job_line = [line for line in out.splitlines() if line.startswith("job: ")]
        assert len(job_line) == 1
        job_id = job_line[0].split(": ", 1)[1]
        assert job_id.startswith("job-")
        assert f"JOB {job_id}: DONE" in message
        assert f"JOB {job_id}: BLOCKED" in message
        assert f"JOB {job_id}: ESCALATE" in message

    def test_explicit_job_id_overrides(self, queue_env, capsys) -> None:
        code, message = _send(job="build-42")
        assert code == 0
        assert "job: build-42" in capsys.readouterr().out
        assert message.count("JOB build-42: DONE") == 2  # template + instruction

    def test_job_id_is_unique_per_send(self, queue_env) -> None:
        _, first = _send()
        _, second = _send()
        first_id = first.split("JOB ", 1)[1].split(":", 1)[0]
        second_id = second.split("JOB ", 1)[1].split(":", 1)[0]
        assert first_id != second_id

    def test_job_without_reply_to_refused(self, queue_env) -> None:
        with pytest.raises(ValidationError):
            run_mod.cmd_send("target", "do it", job="x")

    @pytest.mark.parametrize("bad", ["bad id", "x" * 65, "-lead"])
    def test_invalid_job_id_refused(self, queue_env, bad: str) -> None:
        with pytest.raises(ValidationError):
            run_mod.cmd_send("target", "do it", reply_to="caller", job=bad)

    def test_hint_names_the_wait_command(self, queue_env, monkeypatch, capsys) -> None:
        monkeypatch.setenv("GG_HINTS", "1")
        _send(job="j1")
        err = capsys.readouterr().err
        assert "gg wait caller --job j1" in err


class TestWaitJob:
    def _wait(self, status: str | None, job: str = "j1", timeout: float = 0.5):
        with patch.object(run_mod, "_job_status", return_value=status):
            return run_mod.cmd_wait("caller", mode=None, job=job, timeout=timeout)

    def test_done_exits_zero(self) -> None:
        with patch.object(run_mod, "get_pane", return_value=object()):
            assert self._wait("DONE") == 0

    def test_blocked_exits_three(self) -> None:
        with patch.object(run_mod, "get_pane", return_value=object()):
            assert self._wait("BLOCKED") == 3

    def test_escalate_exits_four(self) -> None:
        with patch.object(run_mod, "get_pane", return_value=object()):
            assert self._wait("ESCALATE") == 4

    def test_timeout_exits_124_with_diagnostics(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=object()),
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "_last_pane_line", return_value="working on it"),
        ):
            code = run_mod.cmd_wait("caller", mode=None, job="j1", timeout=0)
        assert code == 124
        err = capsys.readouterr().err
        assert "Timeout" in err
        assert "idle" in err
        assert "working on it" in err

    def test_missing_session_is_not_blocked(self, capsys) -> None:
        with patch.object(run_mod, "get_pane", return_value=None):
            code = run_mod.cmd_wait("caller", mode=None, job="j1", timeout=1)
        assert code == 1
        assert "not found" in capsys.readouterr().err

    def test_mixed_mode_refused(self) -> None:
        assert run_mod.cmd_wait("caller", mode="idle", job="j1", timeout=1) == 2

    def test_invalid_job_id_refused(self) -> None:
        with pytest.raises(ValidationError):
            run_mod.cmd_wait("caller", mode=None, job="bad id", timeout=1)

    def test_caller_session_dying_mid_wait_exits_one(self, capsys) -> None:
        """A caller that disappears while waiting must not hang forever."""
        panes = iter([object(), None])  # alive on the first check, gone after
        with (
            patch.object(run_mod, "_job_status", return_value=None),
            patch.object(run_mod, "get_pane", side_effect=lambda _p: next(panes)),
        ):
            code = run_mod.cmd_wait("caller", mode=None, job="j1", timeout=None)
        assert code == 1
        assert "not found" in capsys.readouterr().err

    def test_scan_ignores_other_ids_and_picks_latest(self) -> None:
        lines = [
            "JOB other: DONE",
            "some chatter",
            "JOB j1: BLOCKED because the build broke",
            "more chatter",
            "JOB j1: DONE with evidence abc123",
        ]
        with patch.object(run_mod, "capture_pane", return_value=lines):
            assert run_mod._job_status("caller", "j1") == "DONE"

    def test_scan_matches_through_ansi(self) -> None:
        lines = ["\x1b[1mJOB j1: BLOCKED\x1b[0m - waiting on creds"]
        with patch.object(run_mod, "capture_pane", return_value=lines):
            assert run_mod._job_status("caller", "j1") == "BLOCKED"

    def test_scan_without_token_returns_none(self) -> None:
        with patch.object(run_mod, "capture_pane", return_value=["nothing here"]):
            assert run_mod._job_status("caller", "j1") is None

    def test_capture_failure_is_not_fatal(self) -> None:
        with patch.object(run_mod, "capture_pane", side_effect=RuntimeError("boom")):
            assert run_mod._job_status("caller", "j1") is None

    def test_scan_window_is_large(self) -> None:
        assert run_mod.WAIT_JOB_LINES >= 1000


class TestJobEnvelopeAnchoring:
    """Only a report line counts; template and echo forms must not.

    A caller pane contains the brief it sent (with the envelope template) and
    the waiter's own printed output, so a substring search returned DONE from
    the worker's own instructions while the turn was still running.
    """

    def _scan(self, *lines: str, job: str = "j1") -> str | None:
        with patch.object(run_mod, "capture_pane", return_value=list(lines)):
            return run_mod._job_status("caller", job)

    # --- accepted forms -------------------------------------------------
    def test_bare_envelope(self) -> None:
        assert self._scan("JOB j1: DONE") == "DONE"

    def test_reply_marker_and_body_without_space(self) -> None:
        """omp joins the report's newlines: status runs into the next field."""
        assert self._scan(" [Reply] JOB j1: DONEFile: ~/.agents/skills/x.md") == "DONE"

    def test_ansi_wrapped_with_trailing_prose(self) -> None:
        assert self._scan("[1mJOB j1: BLOCKED[0m - waiting on creds") == "BLOCKED"

    def test_prose_after_status(self) -> None:
        assert self._scan("JOB j1: BLOCKED because the build broke") == "BLOCKED"

    def test_box_drawing_prefix(self) -> None:
        assert self._scan("│ JOB j1: ESCALATE") == "ESCALATE"

    def test_uppercase_reply_marker(self) -> None:
        assert self._scan("[REPLY] JOB j1: DONE") == "DONE"

    # --- rejected forms -------------------------------------------------
    def test_brief_template_with_pipes(self) -> None:
        line = (
            "Report: to gateway gg-voice with `JOB j1: DONE|BLOCKED|ESCALATE` "
            "as the first line, then evidence"
        )
        assert self._scan(line) is None

    def test_bare_template_with_pipes(self) -> None:
        assert self._scan("JOB j1: DONE|BLOCKED|ESCALATE") is None

    def test_placeholder_after_status(self) -> None:
        assert self._scan("JOB j1: DONE<the Report line from this brief>") is None

    def test_waiter_own_output(self) -> None:
        """gg wait itself prints '<project>: JOB <id>: <status>'."""
        assert self._scan("gg-voice: JOB j1: DONE") is None

    def test_waiter_output_behind_box_drawing(self) -> None:
        assert self._scan("│ gg-voice: JOB j1: DONE") is None

    def test_instruction_template_inside_the_brief(self) -> None:
        """The callback instruction carries the envelope as a template line."""
        assert self._scan("JOB j1: DONE", "GGREPORT") == "DONE"
        # ...but a fenced copy is not a report
        assert self._scan("```", "JOB j1: DONE|BLOCKED|ESCALATE", "```") is None

    def test_other_job_ids_ignored(self) -> None:
        assert self._scan("JOB j10: DONE", "JOB other: DONE") is None

    def test_real_report_wins_over_template(self) -> None:
        lines = [
            "Report: to gateway gg-voice with `JOB j1: DONE|BLOCKED|ESCALATE`",
            " [Reply] JOB j1: DONEFile: skills/gitgantt/SKILL.md",
        ]
        assert self._scan(*lines) == "DONE"

    def test_latest_status_wins(self) -> None:
        lines = ["JOB j1: BLOCKED because creds", "JOB j1: DONE with evidence"]
        assert self._scan(*lines) == "DONE"


class TestReviewRegressions:
    """Edge cases found in review."""

    def test_job_id_printed_when_message_is_queued(
        self, queue_env, capsys, monkeypatch
    ) -> None:
        """A queued delegation still tells the caller which job to wait for."""
        from gg_core import AgentQuestion, PendingQuestion, QuestionOption

        pending = PendingQuestion(
            questions=[
                AgentQuestion(text="Proceed?", options=[QuestionOption("yes", "go")])
            ],
            source="omp-session",
            call_id="c1",
        )
        with (
            patch.object(
                run_mod, "detect_full_state", return_value=SessionState.AWAITING_INPUT
            ),
            patch.object(run_mod, "get_pending_question", return_value=pending),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("target", "do it", reply_to="caller", job="q1") == 0
        send_mock.assert_not_called()
        out = capsys.readouterr().out
        assert "Queued message" in out
        assert "job: q1" in out

    def test_blank_job_is_invalid_not_generated(self, queue_env) -> None:
        with pytest.raises(ValidationError):
            run_mod.cmd_send("target", "do it", reply_to="caller", job="")

    def test_undecodable_file_is_a_validation_error(self, queue_env, tmp_path) -> None:
        path = tmp_path / "bad.txt"
        path.write_bytes(b"\xff\xfe\x00binary")
        with pytest.raises(ValidationError):
            run_mod.cmd_send("target", file_path=str(path))
