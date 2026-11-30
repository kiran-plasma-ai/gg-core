"""Tests for `gg send --wait`."""

from __future__ import annotations

import importlib
from unittest.mock import MagicMock

import pytest

from gg_core import SessionState
from gg_core._errors import MessageTooLong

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


def test_returns_after_working_then_idle(
    clock, send_ready, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    states = iter([SessionState.WORKING, SessionState.IDLE])
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: next(states))

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=30) == 0
    out = capsys.readouterr().out
    assert "proj: idle" in out
    assert "answer" in out


def test_timeout_returns_one(clock, send_ready, monkeypatch, capsys) -> None:
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.WORKING)

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=3) == 1
    err = capsys.readouterr().err
    assert "Timeout" in err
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


def test_idle_without_working_settles_after_grace(
    clock, send_ready, monkeypatch
) -> None:
    """A silent turn settles at the grace period, not the full timeout."""
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)
    monkeypatch.setattr(run_mod, "get_latest_response", _Answers([], []))

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=60) == 0
    assert clock.now >= run_mod.SEND_WAIT_GRACE


def test_idle_with_new_answer_settles_immediately(
    clock, send_ready, monkeypatch
) -> None:
    """A fast turn that finished before the first poll still counts."""
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=60) == 0
    assert clock.now < run_mod.SEND_WAIT_GRACE


def test_unchanged_answer_warns_instead_of_printing_chrome(
    clock, send_ready, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.IDLE)
    monkeypatch.setattr(
        run_mod, "get_latest_response", _Answers(["jcode · client"], ["jcode · client"])
    )

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=60) == 0
    captured = capsys.readouterr()
    assert "no new output" in captured.err
    assert "jcode · client" not in captured.out


def test_missing_session_returns_three(clock, send_ready, monkeypatch) -> None:
    monkeypatch.setattr(run_mod, "get_pane", lambda _p: None)

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=5) == 3


def test_provider_error_ends_the_wait_early(
    clock, send_ready, monkeypatch, capsys
) -> None:
    """A quota-exhausted agent spins forever; do not burn the whole timeout."""
    monkeypatch.setattr(run_mod, "detect_full_state", lambda _p: SessionState.WORKING)
    monkeypatch.setattr(run_mod, "capture_pane", lambda _p, lines=200: ["limit"])
    monkeypatch.setattr(
        run_mod, "detect_quota_error", lambda _lines: "weekly usage limit reached"
    )

    assert run_mod.cmd_send("proj", "do it", wait=True, wait_timeout=600) == 1
    out = capsys.readouterr().out
    assert "proj: failed" in out
    assert "weekly usage limit" in out
    assert clock.now < 600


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
