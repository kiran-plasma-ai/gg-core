"""Tests for ask-aware gg send (queueing) and gg answer."""

from __future__ import annotations

import importlib
import json
from unittest.mock import MagicMock, patch

import pytest

from gg_core import AgentQuestion, PendingQuestion, QuestionOption, SessionState

run_mod = importlib.import_module("gg_core.cli.run")


@pytest.fixture
def queue_env(tmp_path, monkeypatch):
    """Redirect the send queue to a temp dir."""
    monkeypatch.setattr(run_mod, "DATA_DIR", tmp_path)
    return tmp_path


def _pending() -> PendingQuestion:
    return PendingQuestion(
        questions=[
            AgentQuestion(
                text="Proceed?",
                options=[QuestionOption("yes", "go"), QuestionOption("no")],
            )
        ],
        source="omp-session",
        call_id="c1",
    )


class TestAskAwareSend:
    """The core regression: never type into a session sitting in a modal form."""

    def test_awaiting_input_queues_instead_of_sending(
        self, queue_env, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch.object(
                run_mod, "detect_full_state", return_value=SessionState.AWAITING_INPUT
            ),
            patch.object(run_mod, "get_pending_question", return_value=_pending()),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", "do the thing") == 0

        send_mock.assert_not_called()  # nothing typed into the form
        queued = json.loads((queue_env / "send-queue" / "proj.json").read_text())
        assert queued == ["do the thing"]
        out = capsys.readouterr().out
        assert "awaiting input" in out
        assert "Queued" in out
        assert "gg answer proj" in out

    def test_no_queue_refuses(self, queue_env) -> None:
        with (
            patch.object(
                run_mod, "detect_full_state", return_value=SessionState.AWAITING_INPUT
            ),
            patch.object(run_mod, "get_pending_question", return_value=_pending()),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", "hi", no_queue=True) == 1
        send_mock.assert_not_called()
        assert not (queue_env / "send-queue" / "proj.json").exists()

    def test_idle_session_sends_normally(self, queue_env) -> None:
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", "hi") == 0
        send_mock.assert_called_once_with("proj", "hi")

    def test_queue_flushes_once_form_clears(self, queue_env) -> None:
        """Queued messages deliver in order before the new message."""
        with (
            patch.object(
                run_mod, "detect_full_state", return_value=SessionState.AWAITING_INPUT
            ),
            patch.object(run_mod, "get_pending_question", return_value=_pending()),
            patch.object(run_mod, "send_command"),
        ):
            run_mod.cmd_send("proj", "first")
            run_mod.cmd_send("proj", "second")

        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", "third") == 0

        assert send_mock.call_args_list == [
            (("proj", "first"),),
            (("proj", "second"),),
            (("proj", "third"),),
        ]
        assert not (queue_env / "send-queue" / "proj.json").exists()

    def test_reply_prefix_preserved_in_queue(self, queue_env) -> None:
        with (
            patch.object(
                run_mod, "detect_full_state", return_value=SessionState.AWAITING_INPUT
            ),
            patch.object(run_mod, "get_pending_question", return_value=_pending()),
            patch.object(run_mod, "send_command"),
        ):
            run_mod.cmd_send("proj", "answer text", reply=True)
        queued = json.loads((queue_env / "send-queue" / "proj.json").read_text())
        assert queued == ["[Reply] answer text"]

    def test_detection_failure_sends_blind_with_warning(
        self, queue_env, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch.object(
                run_mod, "detect_full_state", side_effect=RuntimeError("no transcript")
            ),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", "hi") == 0
        send_mock.assert_called_once()
        assert "sending blind" in capsys.readouterr().err


class TestResolveAnswer:
    def test_index_selects_label(self) -> None:
        q = _pending().questions[0]
        assert run_mod._resolve_answer(q, "1") == "yes"
        assert run_mod._resolve_answer(q, "2") == "no"

    def test_label_matches_case_insensitively(self) -> None:
        q = _pending().questions[0]
        assert run_mod._resolve_answer(q, "YES") == "yes"

    def test_free_text_passthrough(self) -> None:
        q = _pending().questions[0]
        assert run_mod._resolve_answer(q, "maybe later") == "maybe later"

    def test_out_of_range_index_raises(self) -> None:
        from gg_core import ValidationError

        q = _pending().questions[0]
        with pytest.raises(ValidationError):
            run_mod._resolve_answer(q, "3")


class TestCmdAnswer:
    def _pane(self) -> MagicMock:
        return MagicMock()

    def test_no_pending_question(self, capsys: pytest.CaptureFixture[str]) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=self._pane()),
            patch.object(run_mod, "get_pending_question", return_value=None),
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_answer("proj", ["1"]) == 1
        send_mock.assert_not_called()
        assert "No pending question" in capsys.readouterr().err

    def test_no_answers_prints_form(self, capsys: pytest.CaptureFixture[str]) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=self._pane()),
            patch.object(run_mod, "get_pending_question", return_value=_pending()),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_answer("proj", []) == 0
        send_mock.assert_not_called()
        out = capsys.readouterr().out
        assert "Q1: Proceed?" in out
        assert "1) yes — go" in out

    def test_answers_by_index(self) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=self._pane()),
            patch.object(run_mod, "get_pending_question", return_value=_pending()),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_answer("proj", ["2"]) == 0
        send_mock.assert_called_once_with("proj", "no")

    def test_wrong_answer_count_rejected(self) -> None:
        two = PendingQuestion(
            questions=_pending().questions * 2, source="omp-session", call_id="c1"
        )
        with (
            patch.object(run_mod, "get_pane", return_value=self._pane()),
            patch.object(run_mod, "get_pending_question", return_value=two),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_answer("proj", ["1"]) == 2
        send_mock.assert_not_called()

    def test_answer_delivers_queued_messages(self, queue_env) -> None:
        (queue_env / "send-queue").mkdir()
        (queue_env / "send-queue" / "proj.json").write_text(
            json.dumps(["queued directive"])
        )
        with (
            patch.object(run_mod, "get_pane", return_value=self._pane()),
            patch.object(run_mod, "get_pending_question", return_value=_pending()),
            patch.object(run_mod.time, "sleep", return_value=None),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_answer("proj", ["yes"]) == 0
        assert send_mock.call_args_list == [
            (("proj", "yes"),),
            (("proj", "queued directive"),),
        ]
        assert not (queue_env / "send-queue" / "proj.json").exists()

    def test_delivery_failure_preserves_failed_and_remaining(self, queue_env) -> None:
        from gg_core._errors import SessionError

        queue = queue_env / "send-queue"
        queue.mkdir()
        path = queue / "proj.json"
        path.write_text(json.dumps(["one", "two", "three"]))

        def send(_project: str, message: str) -> None:
            if message == "two":
                raise SessionError("message not submitted")

        with (
            patch.object(run_mod, "send_command", side_effect=send),
            pytest.raises(SessionError),
        ):
            run_mod._deliver_queued("proj")

        # "one" was delivered and removed; the failed and later messages stay.
        assert json.loads(path.read_text()) == ["two", "three"]


class TestSendLongMessages:
    """No 10k guard: long briefs are pasted whole through a tmux buffer."""

    @staticmethod
    def _long_text(size: int = 200_000) -> str:
        base = "".join(
            f'line {i} "quoted" $HOME `tick` árvíztűrő\n' for i in range(6000)
        )
        text = base[: size - 1] + "Z"
        assert len(text) == size and not text.endswith(("\n", "\r"))
        return text

    def test_send_command_200k_pastes_whole(self) -> None:
        from gg_core.core import session as session_mod

        tmux = MagicMock()
        tmux.has_session.return_value = True
        text = self._long_text()
        with (
            patch.object(session_mod, "get_tmux", return_value=tmux),
            patch.object(session_mod, "paste_text", return_value=True) as pasted,
            patch.object(session_mod, "send_enter", return_value=True),
            patch.object(session_mod, "_turn_started", return_value=True),
            patch.object(session_mod.time, "sleep"),
        ):
            session_mod.send_command("proj", text)
        assert pasted.call_args.args == ("proj", text)

    def test_stdin_200k_reaches_send_command_intact(
        self, queue_env, monkeypatch
    ) -> None:
        import io

        text = self._long_text()
        monkeypatch.setattr("sys.stdin", io.StringIO(text + "\n"))
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", use_stdin=True) == 0
        assert send_mock.call_args.args == ("proj", text)

    def test_file_50k_reaches_send_command_intact(self, queue_env, tmp_path) -> None:
        text = self._long_text(50_000)
        path = tmp_path / "brief.txt"
        path.write_text(text, encoding="utf-8")
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", file_path=str(path)) == 0
        assert send_mock.call_args.args == ("proj", text)


class TestReplyTo:
    """--reply-to makes the target report back to the caller itself."""

    def test_message_carries_callback_instruction(self, queue_env) -> None:
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("target", "do it", reply_to="caller") == 0
        message = send_mock.call_args[0][1]
        assert message.startswith("do it")
        assert "gg send caller --reply" in message
        assert "report back" in message
        assert "Do not poll" in message
        assert "succeeded or failed" in message
        assert "Report line from this brief" in message

    def test_no_callback_without_flag(self, queue_env) -> None:
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("target", "do it") == 0
        message = send_mock.call_args[0][1]
        assert "gg send" not in message

    def test_reply_to_validates_caller(self, queue_env) -> None:
        from gg_core._errors import ValidationError

        with pytest.raises(ValidationError):
            run_mod.cmd_send("target", "do it", reply_to="bad name!")

    def test_callback_hint_printed_without_wait(
        self, queue_env, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command"),
            patch.dict(__import__("os").environ, {"GG_HINTS": "1"}),
        ):
            assert run_mod.cmd_send("target", "do it", reply_to="caller") == 0
        err = capsys.readouterr().err
        assert "report back to caller" in err
        assert "no polling needed" in err


class TestMessageSources:
    """--stdin / --file: the message never travels through shell quotes."""

    def test_stdin_roundtrip(self, queue_env, monkeypatch) -> None:
        import io

        monkeypatch.setattr("sys.stdin", io.StringIO("hello from stdin\n"))
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", use_stdin=True) == 0
        assert send_mock.call_args[0][1] == "hello from stdin"

    def test_file_roundtrip(self, queue_env, tmp_path) -> None:
        path = tmp_path / "brief.txt"
        path.write_text("line one\nline two\n", encoding="utf-8")
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", file_path=str(path)) == 0
        assert send_mock.call_args[0][1] == "line one\nline two"

    def test_quotes_newlines_and_accents_preserved(
        self, queue_env, monkeypatch
    ) -> None:
        import io

        report = 'JOB job-1: DONE\nit\'s "done" $HOME `x`\nárvíztűrő tükörfúrógép'
        monkeypatch.setattr("sys.stdin", io.StringIO(report + "\n"))
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("proj", use_stdin=True) == 0
        assert send_mock.call_args[0][1] == report

    def test_no_source_refused(self, queue_env) -> None:
        from gg_core import ValidationError

        with pytest.raises(ValidationError):
            run_mod.cmd_send("proj")

    def test_conflicting_sources_refused(self, queue_env) -> None:
        from gg_core import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            run_mod.cmd_send("proj", "text", use_stdin=True)
        assert "conflicting" in str(exc_info.value)

    def test_empty_message_refused(self, queue_env, monkeypatch) -> None:
        import io

        from gg_core import ValidationError

        monkeypatch.setattr("sys.stdin", io.StringIO("\n\n"))
        with pytest.raises(ValidationError):
            run_mod.cmd_send("proj", use_stdin=True)

    def test_unreadable_file_refused(self, queue_env) -> None:
        from gg_core import ValidationError

        with pytest.raises(ValidationError):
            run_mod.cmd_send("proj", file_path="/nonexistent/brief.txt")

    def test_instruction_uses_stdin(self, queue_env) -> None:
        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("target", "do it", reply_to="caller") == 0
        message = send_mock.call_args[0][1]
        assert "gg send caller --reply --stdin" in message
        assert "<<'GGREPORT'" in message
        assert message.count("GGREPORT") == 2  # opener + terminator
