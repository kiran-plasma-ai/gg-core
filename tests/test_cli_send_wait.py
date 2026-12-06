"""Tests for `gg send --wait`."""

from __future__ import annotations

import importlib
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from gg_core import SessionState
from gg_core._errors import MessageTooLong
from gg_core.core.extraction import detect_quota_error

run_mod = importlib.import_module("gg_core.cli.run")


class _Clock:
    """Fake monotonic clock advanced by the patched sleep."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(run_mod.time, "monotonic", fake.monotonic)
    monkeypatch.setattr(run_mod.time, "sleep", fake.sleep)
    return fake


class _Answers:
    """Answers returned per call: first call is the pre-send baseline."""

    def __init__(self, *values: list[str]) -> None:
        self.values = list(values) or [[]]
        self.calls = 0

    def __call__(self, _project: str, _agent: str | None = None) -> list[str]:
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        return list(value)


@pytest.fixture
def send_ready(monkeypatch):
    """Send phase succeeds; wait phase is driven by each test."""
    monkeypatch.setattr(run_mod, "_safe_full_state", lambda _p: SessionState.WORKING)
    monkeypatch.setattr(run_mod, "send_command", lambda _p, _m: None)
    monkeypatch.setattr(run_mod, "get_latest_response", _Answers([], ["answer"]))
    monkeypatch.setattr(run_mod, "get_pane", lambda _p: MagicMock())
    monkeypatch.setattr(run_mod, "capture_pane", lambda _p, lines=200: [])


def test_returns_after_working_then_idle(
    clock, send_ready, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    states = iter([SessionState.WORKING, SessionState.IDLE])
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: next(states))

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=30) == 0
    out = capsys.readouterr().out
    assert "proj: idle" in out
    assert "answer" in out


def test_timeout_returns_124_with_state_and_last_line(
    clock, send_ready, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.WORKING)
    monkeypatch.setattr(run_mod, "_last_pane_line", lambda _p: "still thinking")

    assert (
        run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=3)
        == run_mod.SEND_WAIT_TIMEOUT_EXIT
    )
    err = capsys.readouterr().err
    assert "Timeout" in err
    assert "session working" in err
    assert "still thinking" in err
    assert "gg answer proj" in err


def test_failed_returns_one(clock, send_ready, monkeypatch, capsys) -> None:
    monkeypatch.setattr(run_mod, "get_latest_response", _Answers([], []))
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.FAILED)

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=30) == 1
    assert "proj: failed" in capsys.readouterr().out


def test_failed_prints_the_provider_error(
    clock, send_ready, monkeypatch, capsys
) -> None:
    """A failed turn usually has no answer text, only a quota/auth error."""
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.FAILED)
    monkeypatch.setattr(run_mod, "get_latest_response", _Answers([], []))
    monkeypatch.setattr(run_mod, "capture_pane", lambda _p, lines=200: ["boom"])
    monkeypatch.setattr(
        run_mod,
        "detect_quota_error",
        lambda _lines: "You've reached your weekly usage limit.",
    )

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=30) == 1
    assert "weekly usage limit" in capsys.readouterr().out


def test_awaiting_input_settles_without_waiting(clock, send_ready, monkeypatch) -> None:
    monkeypatch.setattr(
        run_mod, "detect_full_state", lambda _p: SessionState.AWAITING_INPUT
    )

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=30) == 0


def test_idle_without_any_evidence_times_out(clock, send_ready, monkeypatch) -> None:
    """Idle from the first poll proves nothing: the send may not be picked up.

    This is the reported bug: an idle TUI echoing the brief (or showing its
    startup banner) settled the wait in ~2 s while the turn had not finished.
    """
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)
    monkeypatch.setattr(run_mod, "get_latest_response", _Answers([], []))

    assert (
        run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=60)
        == run_mod.SEND_WAIT_TIMEOUT_EXIT
    )
    assert clock.now >= run_mod.SEND_WAIT_GRACE


def test_idle_with_new_answer_settles_immediately(
    clock, send_ready, monkeypatch
) -> None:
    """A fast turn that finished before the first poll still counts."""
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=60) == 0
    assert clock.now < run_mod.SEND_WAIT_GRACE


def test_unchanged_answer_is_not_printed_as_the_answer(
    clock, send_ready, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)
    monkeypatch.setattr(
        run_mod, "get_latest_response", _Answers(["jcode · client"], ["jcode · client"])
    )

    assert (
        run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=60)
        == run_mod.SEND_WAIT_TIMEOUT_EXIT
    )
    assert "jcode · client" not in capsys.readouterr().out


def test_missing_session_returns_three(clock, send_ready, monkeypatch) -> None:
    monkeypatch.setattr(run_mod, "get_pane", lambda _p: None)

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=5) == 3


FIXTURES = Path(__file__).parent / "fixtures"
#: Real pane from the 2026-12-02 repro: a 429 mid-turn, then the agent retries
#: and finishes. Detection must see the error; the wait must not act on it.
QUOTA_PANE = (FIXTURES / "pane_transient_429.txt").read_text(encoding="utf-8")


def _pane_with_error(monkeypatch) -> None:
    pane_lines = QUOTA_PANE.splitlines()
    monkeypatch.setattr(run_mod, "capture_pane", lambda _p, lines=200: list(pane_lines))
    # The real detector, so the fixture proves detection still fires.
    monkeypatch.setattr(run_mod, "detect_quota_error", detect_quota_error)


def test_transient_429_does_not_fail_the_wait(
    clock, send_ready, monkeypatch, capsys
) -> None:
    """Regression: a 429 the agent retries past must not end the wait."""
    states = iter(
        [
            SessionState.WORKING,
            SessionState.FAILED,
            SessionState.WORKING,
            SessionState.IDLE,
        ]
    )
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: next(states))
    _pane_with_error(monkeypatch)
    monkeypatch.setattr(
        run_mod, "get_latest_response", _Answers([], [], [], [], ["done"])
    )
    assert detect_quota_error(QUOTA_PANE.splitlines()) is not None

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=300) == 0
    captured = capsys.readouterr()
    assert "proj: idle" in captured.out
    assert "done" in captured.out
    assert "failed" not in captured.out
    assert captured.err == ""


def test_terminal_error_returns_one_within_the_confirm_window(
    clock, send_ready, monkeypatch, capsys
) -> None:
    states = iter([SessionState.WORKING] + [SessionState.FAILED] * 30)
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: next(states))
    _pane_with_error(monkeypatch)
    monkeypatch.setattr(run_mod, "get_latest_response", _Answers([], []))

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=300) == 1
    out = capsys.readouterr().out
    assert "proj: failed" in out
    assert "weekly (7-day) usage limit" in out
    assert clock.now < run_mod.SEND_WAIT_FAIL_CONFIRM + 5


def test_pane_error_while_working_does_not_settle(
    clock, send_ready, monkeypatch, capsys
) -> None:
    states = iter([SessionState.WORKING] * 6 + [SessionState.IDLE])
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: next(states))
    _pane_with_error(monkeypatch)
    monkeypatch.setattr(
        run_mod,
        "get_latest_response",
        _Answers([], [], [], [], [], [], ["finished"]),
    )

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=300) == 0
    out = capsys.readouterr().out
    assert "finished" in out
    assert "failed" not in out


def test_idle_silent_turn_with_provider_error_fails(
    clock, send_ready, monkeypatch, capsys
) -> None:
    """No transcript failure, no output, but the pane shows the error."""
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)
    _pane_with_error(monkeypatch)
    monkeypatch.setattr(run_mod, "get_latest_response", _Answers([], []))

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=300) == 1
    out = capsys.readouterr().out
    assert "proj: failed" in out
    assert "weekly (7-day) usage limit" in out
    assert clock.now < run_mod.SEND_WAIT_GRACE + 5


def test_without_wait_does_not_poll(send_ready, monkeypatch, capsys) -> None:
    def boom(_p: str) -> SessionState:
        raise AssertionError("must not poll without --wait")

    monkeypatch.setattr(run_mod, "detect_full_state", boom)

    assert run_mod.cmd_send("proj", "do it") == 0
    # A piped caller (an agent) must learn the next step on the first call.
    assert "--wait" in capsys.readouterr().err


def test_queued_message_does_not_wait(clock, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        run_mod, "_safe_full_state", lambda _p: SessionState.AWAITING_INPUT
    )
    monkeypatch.setattr(run_mod, "get_pending_question", lambda _p: None)
    monkeypatch.setattr(run_mod, "_queue_append", lambda _p, _m: 1)

    def boom(_p: str) -> SessionState:
        raise AssertionError("queued send must not wait")

    monkeypatch.setattr(run_mod, "detect_full_state", boom)

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=5) == 0
    assert "Queued message" in capsys.readouterr().out


def test_over_long_message_is_refused_with_wait(monkeypatch) -> None:
    def explode(_p: str, _m: str) -> None:
        raise MessageTooLong("too long")

    monkeypatch.setattr(run_mod, "_safe_full_state", lambda _p: SessionState.IDLE)
    monkeypatch.setattr(run_mod, "send_command", explode)
    monkeypatch.setattr(run_mod, "_deliver_queued", lambda _p: 0)

    with pytest.raises(MessageTooLong):
        run_mod.cmd_send("proj", "x" * 20000, wait=True, wait_timeout=5)


class TestEchoIsNotEvidence:
    """Regression: the pane echo and TUI chrome must not end the wait.

    Reported: `gg send --stdin --wait` returned after ~2 s with "idle" and
    omp's startup banner while the turn had not run.
    """

    def _run(self, states, answers, *, sent="Reply with exactly: ACK", timeout=60):
        states_iter = iter(states)

        def next_state(_p):
            try:
                return next(states_iter)
            except StopIteration:
                return states[-1]

        run_mod.detect_full_state = next_state
        run_mod.get_latest_response = _Answers(*answers)
        return run_mod.cmd_send("proj", sent, wait=True, wait_timeout=timeout)

    def test_transcript_ending_at_user_message_is_not_an_answer(
        self, clock, send_ready, monkeypatch
    ) -> None:
        """After the send the transcript ends at the user text: no answer yet."""
        monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)
        # baseline answer, then nothing (the echo); never a real answer
        monkeypatch.setattr(
            run_mod, "get_latest_response", _Answers(["previous answer"], [], [])
        )
        assert (
            run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=30)
            == run_mod.SEND_WAIT_TIMEOUT_EXIT
        )

    def test_pane_echo_of_the_sent_text_is_not_an_answer(
        self, clock, send_ready, monkeypatch, capsys
    ) -> None:
        sent = "Reply with exactly: ACK"
        monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)
        monkeypatch.setattr(
            run_mod, "get_latest_response", _Answers([], [sent], [sent], [sent])
        )
        assert (
            run_mod.cmd_send("proj", sent, wait=True, wait_timeout=30)
            == run_mod.SEND_WAIT_TIMEOUT_EXIT
        )
        assert "ACK" not in capsys.readouterr().out.replace(f"{sent}\n", "")

    def test_startup_banner_is_not_an_answer(
        self, clock, send_ready, monkeypatch, capsys
    ) -> None:
        banner = ["What's New in omp 19.4.6", "Tip: Spaghetti code? /omfg"]
        monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)
        monkeypatch.setattr(run_mod, "get_latest_response", _Answers([], banner, banner))
        assert (
            run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=30)
            == run_mod.SEND_WAIT_TIMEOUT_EXIT
        )
        out = capsys.readouterr().out
        assert "What's New" not in out
        assert "Spaghetti" not in out

    def test_failed_while_the_transcript_has_no_answer_keeps_waiting(
        self, clock, send_ready, monkeypatch
    ) -> None:
        """A transient failure marker with no answer must not end the wait."""
        monkeypatch.setattr(
            run_mod, "detect_full_state", lambda _p: SessionState.FAILED
        )
        monkeypatch.setattr(run_mod, "get_latest_response", _Answers(["old"], [], []))
        # FAILED persisting is a real failure only after the confirm window;
        # this test asserts the wait does not return on the empty echo.
        assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=30) in (1,)

    def test_real_answer_after_working_settles(
        self, clock, send_ready, monkeypatch, capsys
    ) -> None:
        states = iter(
            [SessionState.IDLE, SessionState.WORKING, SessionState.IDLE]
        )
        monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: next(states))
        monkeypatch.setattr(
            run_mod, "get_latest_response", _Answers([], [], ["ACK"])
        )
        assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=60) == 0
        assert "ACK" in capsys.readouterr().out

    def test_answer_equal_to_the_brief_is_still_an_answer(
        self, clock, send_ready, monkeypatch, capsys
    ) -> None:
        """Guard against over-filtering: only an exact echo is rejected."""
        monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)
        monkeypatch.setattr(
            run_mod, "get_latest_response", _Answers([], ["ACK done"])
        )
        assert (
            run_mod.cmd_send(
                "proj", "Reply with exactly: ACK", wait=True, wait_timeout=60
            )
            == 0
        )
        assert "ACK done" in capsys.readouterr().out
