"""gg interrupt: cancel the turn, keep the session.

The keys shipped here were probed on real sessions: omp ends a turn on
Escape, jcode on Ctrl-C; both leave the prompt usable.
"""

from __future__ import annotations

import importlib
from unittest.mock import patch

import pytest

from gg_core import SessionState

run_mod = importlib.import_module("gg_core.cli.run")


def _patch(agent: str, states: list[SessionState]):
    return (
        patch.object(run_mod, "get_pane", return_value=object()),
        patch.object(run_mod, "resolve_agent", return_value=agent),
        patch.object(run_mod, "detect_full_state", side_effect=states),
    )


class TestInterrupt:
    def test_omp_uses_escape_and_reports(self, capsys) -> None:
        pane, agent, state = _patch("omp", [SessionState.WORKING, SessionState.FAILED])
        with pane, agent, state, patch.object(run_mod, "send_keys") as send:
            assert run_mod.cmd_interrupt("proj") == 0
        send.assert_called_once_with("proj", "Escape", literal=False)
        assert "interrupted" in capsys.readouterr().out

    def test_jcode_uses_ctrl_c(self) -> None:
        pane, agent, state = _patch("jcode", [SessionState.WORKING, SessionState.IDLE])
        with pane, agent, state, patch.object(run_mod, "send_keys") as send:
            assert run_mod.cmd_interrupt("proj") == 0
        send.assert_called_once_with("proj", "C-c", literal=False)

    def test_idle_is_a_noop(self, capsys) -> None:
        pane, agent, state = _patch("omp", [SessionState.IDLE])
        with pane, agent, state, patch.object(run_mod, "send_keys") as send:
            assert run_mod.cmd_interrupt("proj") == 0
        send.assert_not_called()
        assert "nothing to interrupt" in capsys.readouterr().out

    def test_awaiting_input_is_not_interrupted(self) -> None:
        """A form is answered with gg answer, never with a cancel key."""
        pane, agent, state = _patch("omp", [SessionState.AWAITING_INPUT])
        with pane, agent, state, patch.object(run_mod, "send_keys") as send:
            assert run_mod.cmd_interrupt("proj") == 0
        send.assert_not_called()

    def test_unverified_agent_refuses_without_key(self, capsys) -> None:
        pane, agent, state = _patch("kimi", [SessionState.WORKING])
        with pane, agent, state, patch.object(run_mod, "send_keys") as send:
            assert run_mod.cmd_interrupt("proj") == 2
        send.assert_not_called()
        assert "no verified cancel key" in capsys.readouterr().err

    def test_explicit_key_works_for_other_agents(self) -> None:
        pane, agent, state = _patch("kimi", [SessionState.WORKING, SessionState.IDLE])
        with pane, agent, state, patch.object(run_mod, "send_keys") as send:
            assert run_mod.cmd_interrupt("proj", key="C-c") == 0
        send.assert_called_once_with("proj", "C-c", literal=False)

    def test_key_that_does_not_take_effect(self, capsys) -> None:
        with (
            patch.object(run_mod, "get_pane", return_value=object()),
            patch.object(run_mod, "resolve_agent", return_value="omp"),
            patch.object(
                run_mod, "detect_full_state", return_value=SessionState.WORKING
            ),
            patch.object(run_mod, "send_keys", return_value=True),
            patch.object(run_mod.time, "sleep"),
        ):
            assert run_mod.cmd_interrupt("proj", timeout=0) == 1
        assert "did not cancel" in capsys.readouterr().err

    def test_send_failure_is_reported(self, capsys) -> None:
        pane, agent, state = _patch("omp", [SessionState.WORKING])
        with pane, agent, state, patch.object(run_mod, "send_keys", return_value=False):
            assert run_mod.cmd_interrupt("proj") == 1
        assert "could not send" in capsys.readouterr().err

    def test_missing_session(self, capsys) -> None:
        with patch.object(run_mod, "get_pane", return_value=None):
            assert run_mod.cmd_interrupt("proj") == 3
        assert "not found" in capsys.readouterr().err
