"""Tests for session management."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from gg_core._errors import (
    SessionError,
    SessionExists,
    SessionNotFound,
    ValidationError,
)
from gg_core.core import session as session_module
from gg_core.core.session import (
    ensure_kimi_workspace_trust,
    kimi_trust_dir,
    kimi_workspace_trust_key,
    run_cmd,
    send_command,
    start_session,
    stop_session,
)


@pytest.fixture(autouse=True)
def _isolate_log_dir(tmp_path, monkeypatch):
    """Keep log, marker, and preference writes out of the real directories."""
    monkeypatch.setattr(session_module, "LOG_DIR", tmp_path)
    monkeypatch.setattr(session_module, "DATA_DIR", tmp_path / "data")
    # start_session writes a systemd drop-in under $HOME/.config/systemd/user;
    # without this the tests pollute the developer's real units.
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


class TestKimiWorkspaceTrust:
    """Tests for kimi-code workspace-trust pre-seeding."""

    def test_key_matches_live_gateway_record(self):
        """Key derivation must match kimi-code's own records on the gateway."""
        # Observed: ~/.kimi-code/workspace-trust/wd_gg-docent_6c233232a2e3
        # for root /home/user/gg-docent
        assert (
            kimi_workspace_trust_key("/home/user/gg-docent")
            == "wd_gg-docent_6c233232a2e3"
        )
        assert (
            kimi_workspace_trust_key("/home/user/websites")
            == "wd_websites_f915b85ff427"
        )

    def test_slug_normalization(self):
        """Slug rules mirror kimi-code workdir-slug.ts."""
        # Uppercase and spaces fold to a lowercase dash slug
        key = kimi_workspace_trust_key("/home/u/Some Project")
        assert key.startswith("wd_some-project_")
        assert len(key) == len("wd_some-project_") + 12

    def test_seed_writes_record(self, tmp_path, monkeypatch):
        """ensure_kimi_workspace_trust writes the record file."""
        monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path))
        project_dir = tmp_path / "myproj"
        project_dir.mkdir()

        ensure_kimi_workspace_trust("myproj")

        trust_dir = kimi_trust_dir()
        record = trust_dir / kimi_workspace_trust_key(str(project_dir))
        assert record.exists()
        payload = json.loads(record.read_text(encoding="utf-8"))
        assert payload["root"] == str(project_dir)
        assert isinstance(payload["trustedAt"], int)

    def test_seed_idempotent(self, tmp_path, monkeypatch):
        """Seeding twice must not overwrite an existing record."""
        monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path))
        project_dir = tmp_path / "myproj"
        project_dir.mkdir()

        ensure_kimi_workspace_trust("myproj")
        record = kimi_trust_dir() / kimi_workspace_trust_key(str(project_dir))
        original = record.read_text(encoding="utf-8")

        ensure_kimi_workspace_trust("myproj")
        assert record.read_text(encoding="utf-8") == original

    def test_seed_trusts_session_dir_for_worktree(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        wt_dir = tmp_path / "wt-branch"
        wt_dir.mkdir()

        ensure_kimi_workspace_trust("myproj", session_dir=wt_dir)

        record = kimi_trust_dir() / kimi_workspace_trust_key(str(wt_dir))
        assert json.loads(record.read_text(encoding="utf-8"))["root"] == str(wt_dir)

    @patch("gg_core.core.session.ensure_kimi_workspace_trust")
    @patch("gg_core.core.session.wait_for", return_value=True)
    @patch("gg_core.core.session.run_cmd", return_value=(True, "", ""))
    @patch("gg_core.core.session.get_tmux")
    def test_seed_skips_non_kimi(
        self, mock_get_tmux, mock_run_cmd, mock_wait_for, mock_seed, tmp_path
    ):
        """Trust seeding is skipped for non-kimi agents."""
        # coder etc. do not use kimi-code's workspace-trust feature.
        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True, True]
        mock_get_tmux.return_value = mock_tmux

        start_session("coderproj", "coder")

        mock_seed.assert_not_called()


class TestRunCmd:
    """Tests for run_cmd function."""

    def test_success(self, mock_subprocess):
        """Test successful command execution."""
        mock_subprocess.return_value.returncode = 0
        mock_subprocess.return_value.stdout = "output"
        mock_subprocess.return_value.stderr = ""

        success, stdout, stderr = run_cmd(["echo", "hello"])

        assert success is True
        assert stdout == "output"
        assert stderr == ""

    def test_failure(self, mock_subprocess):
        """Test failed command execution."""
        mock_subprocess.return_value.returncode = 1
        mock_subprocess.return_value.stdout = ""
        mock_subprocess.return_value.stderr = "error"

        success, stdout, stderr = run_cmd(["false"])

        assert success is False
        assert stderr == "error"

    def test_timeout(self, mock_subprocess):
        """Test command timeout."""
        mock_subprocess.side_effect = session_module.subprocess.TimeoutExpired("cmd", 1)

        success, stdout, stderr = run_cmd(["sleep", "10"], timeout=1)

        assert success is False
        assert stderr == "Timeout"

    def test_not_found(self, mock_subprocess):
        """Test command not found."""
        mock_subprocess.side_effect = FileNotFoundError("cmd not found")

        success, stdout, stderr = run_cmd(["nonexistent"])

        assert success is False
        assert "not found" in stderr

    def test_check_raises(self, mock_subprocess):
        """Test check=True raises on failure."""
        mock_subprocess.return_value.returncode = 1
        mock_subprocess.return_value.stderr = "error"

        with pytest.raises(SessionError) as exc_info:
            run_cmd(["false"], check=True)

        assert "Command failed" in str(exc_info.value)


class TestStartSession:
    """Tests for start_session function (systemd backend)."""

    @pytest.fixture(autouse=True)
    def _systemd_backend(self):
        with patch("gg_core.core.session._use_direct_tmux", return_value=False):
            yield

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_start_success(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux, tmp_path, monkeypatch
    ):
        """Test successful session start."""
        # Setup mocks: initial check returns False, later checks return True.
        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True, True]
        mock_get_tmux.return_value = mock_tmux

        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = True  # Session appears

        # Mock LOG_DIR to tmp_path; isolate kimi-code trust seeding too
        monkeypatch.setattr(session_module, "LOG_DIR", tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path))

        # Start session
        start_session("testproj", "kimi")

        # Verify calls - should reset-failed, stop, set-env, start
        calls = mock_run_cmd.call_args_list
        assert len(calls) >= 4  # reset-failed, stop, set-env, start

        # kimi sessions must have their workspace trust pre-seeded so the
        # "Trust this folder?" prompt never blocks headless startup.
        trust_dir = tmp_path / "workspace-trust"  # KIMI_CODE_HOME=tmp_path
        records = list(trust_dir.glob("wd_testproj_*"))
        assert records, f"expected a trust record for testproj in {trust_dir}"
        payload = json.loads(records[0].read_text(encoding="utf-8"))
        assert payload["root"] == str(tmp_path / "testproj")

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_start_records_agent_marker(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux, tmp_path
    ):
        """Starting a session records the agent for later resolution."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True, True]
        mock_get_tmux.return_value = mock_tmux
        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = True

        start_session("markerproj", "omp")

        assert session_module.recorded_agent("markerproj") == "omp"
        assert session_module.agent_marker_path("markerproj").parent == tmp_path
        assert session_module.agent_preference("markerproj") == "omp"

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_start_without_agent_uses_remembered_agent(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux
    ):
        """Omitting the agent honors the preference, not a legacy default."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True]
        mock_get_tmux.return_value = mock_tmux
        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = True

        session_module.set_agent_preference("prefproj", "dsh")
        start_session("prefproj")

        assert session_module.recorded_agent("prefproj") == "dsh"

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_start_without_agent_falls_back_to_default(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux
    ):
        """With no preference, omitting the agent uses DEFAULT_AGENT."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True]
        mock_get_tmux.return_value = mock_tmux
        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = True

        start_session("defaultproj")

        assert session_module.recorded_agent("defaultproj") == (
            session_module.DEFAULT_AGENT
        )

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_start_reset_failed_not_loaded_is_quiet(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux, caplog
    ):
        """A freshly stopped unit is not loaded; that is not a warning.

        This is the exact state ``gg restart`` produces before re-starting,
        so the benign case must stay quiet while real errors still warn.
        """
        mock_tmux = MagicMock()
        has_session_calls = iter([False, True, False, True])
        mock_tmux.has_session.side_effect = lambda name: next(has_session_calls)
        mock_get_tmux.return_value = mock_tmux

        not_loaded = (
            "Failed to reset-failed gg@p.service: Unit gg@p.service not loaded."
        )

        def run_cmd_side_effect(cmd, *args, **kwargs):
            if cmd[:3] == ["systemctl", "--user", "reset-failed"]:
                return (False, "", not_loaded)
            return (True, "", "")

        mock_run_cmd.side_effect = run_cmd_side_effect
        mock_wait_for.return_value = True

        import logging

        with caplog.at_level(logging.WARNING, logger="gg_core.core.session"):
            start_session("p", "omp")
        assert [r.getMessage() for r in caplog.records] == []

        def failing_side_effect(cmd, *args, **kwargs):
            if cmd[:3] == ["systemctl", "--user", "reset-failed"]:
                return (False, "", "Failed to reset-failed gg@p.service: boom")
            return (True, "", "")

        mock_run_cmd.side_effect = failing_side_effect
        with caplog.at_level(logging.WARNING, logger="gg_core.core.session"):
            start_session("p2", "omp")
        assert any("reset-failed" in r.getMessage() for r in caplog.records)

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_start_warns_when_drop_in_pins_agent_cmd(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux, tmp_path, monkeypatch, caplog
    ):
        """A sandbox drop-in overrides agent.conf; warn instead of lying silently."""
        import logging

        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True]
        mock_get_tmux.return_value = mock_tmux
        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = True

        monkeypatch.setenv("HOME", str(tmp_path))
        drop_in = tmp_path / ".config" / "systemd" / "user" / "gg@p.service.d"
        drop_in.mkdir(parents=True)
        (drop_in / "sandbox.conf").write_text(
            '[Service]\nEnvironment="AGENT_CMD=/usr/bin/bwrap x /usr/bin/omp -c"\n'
        )

        with caplog.at_level(logging.WARNING, logger="gg_core.core.session"):
            start_session("p", "jcode")
        assert any("pins AGENT_CMD" in r.getMessage() for r in caplog.records)

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_drop_in_before_agent_conf_does_not_warn(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux, tmp_path, caplog
    ):
        """systemd applies drop-ins in name order; an earlier file loses."""
        import logging

        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True]
        mock_get_tmux.return_value = mock_tmux
        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = True

        drop_in = tmp_path / ".config" / "systemd" / "user" / "gg@p.service.d"
        drop_in.mkdir(parents=True)
        (drop_in / "00-sandbox.conf").write_text(
            "[Service]\nEnvironment=AGENT_CMD=/usr/bin/omp\n", encoding="utf-8"
        )

        with caplog.at_level(logging.WARNING, logger="gg_core.core.session"):
            start_session("p", "jcode")
        assert not any("pins AGENT_CMD" in r.getMessage() for r in caplog.records)

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_commented_agent_cmd_does_not_warn(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux, tmp_path, caplog
    ):
        """A commented example is not an override."""
        import logging

        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True]
        mock_get_tmux.return_value = mock_tmux
        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = True

        drop_in = tmp_path / ".config" / "systemd" / "user" / "gg@p.service.d"
        drop_in.mkdir(parents=True)
        (drop_in / "zz-notes.conf").write_text(
            "[Service]\n# Environment=AGENT_CMD=/usr/bin/omp\n", encoding="utf-8"
        )

        with caplog.at_level(logging.WARNING, logger="gg_core.core.session"):
            start_session("p", "jcode")
        assert not any("pins AGENT_CMD" in r.getMessage() for r in caplog.records)

    @patch("gg_core.core.session.dsh_live_tui")
    @patch("gg_core.core.session.get_tmux")
    def test_start_dsh_refuses_live_tui(self, mock_get_tmux, mock_live_tui):
        """A dsh-tui running outside tmux cannot be attached, so refuse it."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = False
        mock_get_tmux.return_value = mock_tmux
        mock_live_tui.return_value = MagicMock(pid=1234, session_id="sid-1")

        with pytest.raises(SessionError, match="outside tmux"):
            start_session("dshproj", "dsh")

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    def test_start_session_exists(self, mock_run_cmd, mock_get_tmux):
        """Test starting session that already exists."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = True
        mock_get_tmux.return_value = mock_tmux

        with pytest.raises(SessionExists):
            start_session("testproj", "kimi")

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    def test_start_invalid_project(self, mock_run_cmd, mock_get_tmux):
        """Test starting session with invalid project name."""
        with pytest.raises(ValidationError):
            start_session("invalid;name", "kimi")

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_start_timeout(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux, tmp_path, monkeypatch
    ):
        """Test session start timeout."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = False
        mock_get_tmux.return_value = mock_tmux

        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = False  # Session never appears

        monkeypatch.setattr(session_module, "LOG_DIR", tmp_path)

        with pytest.raises(SessionError) as exc_info:
            start_session("testproj", "kimi")

        assert "tmux session not found" in str(exc_info.value)

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    @patch("gg_core.core.session.time")
    def test_start_session_dies_immediately(
        self,
        mock_time,
        mock_wait_for,
        mock_run_cmd,
        mock_get_tmux,
        tmp_path,
        monkeypatch,
    ):
        """Test session that exits right after appearing."""
        mock_tmux = MagicMock()
        # Initial check: no session. After wait_for reports success, verify
        # check finds the session has already died.
        mock_tmux.has_session.side_effect = [False, False]
        mock_get_tmux.return_value = mock_tmux

        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = True

        monkeypatch.setattr(session_module, "LOG_DIR", tmp_path)

        with pytest.raises(SessionError) as exc_info:
            start_session("testproj", "kimi")

        assert "exited immediately" in str(exc_info.value)
        assert "Agent command:" in str(exc_info.value)


class TestStopSession:
    """Tests for stop_session function."""

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    def test_stop_success(self, mock_run_cmd, mock_get_tmux):
        """Test successful session stop."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = True
        mock_get_tmux.return_value = mock_tmux

        mock_run_cmd.return_value = (True, "", "")

        stop_session("testproj")

        # Should call systemctl stop
        mock_run_cmd.assert_called()

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    def test_stop_clears_agent_marker(self, mock_run_cmd, mock_get_tmux):
        """Stopping a session removes its recorded-agent marker."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = True
        mock_get_tmux.return_value = mock_tmux
        mock_run_cmd.return_value = (True, "", "")

        session_module.record_agent("markerproj", "kimi")
        assert session_module.recorded_agent("markerproj") == "kimi"

        stop_session("markerproj")

        assert session_module.recorded_agent("markerproj") is None

    @patch("gg_core.core.session.get_tmux")
    def test_stop_not_exists(self, mock_get_tmux):
        """Test stopping session that doesn't exist."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = False
        mock_get_tmux.return_value = mock_tmux

        with pytest.raises(SessionNotFound):
            stop_session("testproj")


class TestSendCommand:
    """Tests for send_command function."""

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session._pending_question_id", return_value=None)
    @patch("gg_core.core.session._composer_still_holds", return_value=True)
    @patch("gg_core.core.session._latest_answer", return_value=[])
    @patch("gg_core.core.session.send_enter", return_value=True)
    @patch("gg_core.core.session.paste_text", return_value=True)
    @patch("gg_core.core.session.time.sleep")
    def test_send_success(
        self,
        _sleep,
        mock_paste_text,
        mock_send_enter,
        _answer,
        _composer,
        _pending,
        mock_get_tmux,
    ):
        """Text and submit are separate operations, then the turn is verified."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = True
        mock_get_tmux.return_value = mock_tmux

        # idle before Enter, working once Enter lands
        with patch.object(session_module, "_turn_started", side_effect=[False, True]):
            send_command("testproj", "echo hello")

        mock_paste_text.assert_called_once_with("testproj", "echo hello")
        mock_send_enter.assert_called_once_with("testproj")

    @patch("gg_core.core.session.get_tmux")
    def test_send_not_exists(self, mock_get_tmux):
        """Test sending to session that doesn't exist."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = False
        mock_get_tmux.return_value = mock_tmux

        with pytest.raises(SessionNotFound):
            send_command("testproj", "echo hello")

    def test_send_invalid_project(self):
        """Test sending to invalid project name."""
        with pytest.raises(ValidationError):
            send_command("invalid;name", "echo hello")


class TestComposerDetection:
    """The composer check must see the same text a human sees."""

    def test_joins_multiline_composer_rows(self):
        from gg_core.core import session as sm

        rows = ["> … path carefully and report", "  back.", "  Thanks!"]
        with patch.object(sm, "capture_pane", return_value=rows):
            assert (
                sm._composer_still_holds(
                    "proj", "path carefully and report back.\nThanks!"
                )
                is True
            )

    def test_strips_ansi_before_comparing(self):
        from gg_core.core import session as sm

        with patch.object(
            sm, "capture_pane", return_value=["\x1b[31mfiller text ok\x1b[0m"]
        ):
            assert sm._composer_still_holds("proj", "filler text ok") is True

    def test_tail_ignores_whitespace(self):
        from gg_core.core import session as sm

        with patch.object(sm, "capture_pane", return_value=["  filler  text ok  "]):
            assert sm._composer_still_holds("proj", "filler text ok") is True

    def test_check_ignores_transcript_echo(self):
        """A delivered brief is echoed above the composer, not inside it."""
        from gg_core.core import session as sm

        rows = ["· turn 1 done", "", "  ⠇ working 3s", "", ""]
        with patch.object(sm, "capture_pane", return_value=rows) as capture:
            assert sm._composer_still_holds("proj", "filler text ok") is False
        capture.assert_called_once_with("proj", lines=sm.COMPOSER_ROWS)

    def test_capture_failure_is_not_evidence_of_delivery(self):
        from gg_core.core import session as sm

        with patch.object(sm, "capture_pane", side_effect=RuntimeError("tmux died")):
            assert sm._composer_still_holds("proj", "filler text ok") is None


class TestSubmitMessage:
    """Regression: a long paste must actually start the turn.

    A TUI ingesting a multi-KB paste can swallow the carriage return that
    arrived during the paste, leaving the brief in the composer with the
    session idle while the sender believes it was delivered.
    """

    def test_retries_enter_until_turn_starts(self):
        from gg_core.core import session as sm

        with (
            patch.object(sm, "_pending_question_id", return_value=None),
            patch.object(sm.time, "sleep"),
            patch.object(sm, "SUBMIT_VERIFY_TIMEOUT", 0.02),
            patch.object(sm, "_composer_still_holds", return_value=True),
            patch.object(sm, "send_enter", return_value=True) as mock_enter,
            # The first Enter is swallowed; the second one starts the turn.
            patch.object(
                sm,
                "_turn_started",
                side_effect=lambda _p: mock_enter.call_count >= 2,
            ),
        ):
            assert sm._submit_message("proj", "brief") is True
        assert mock_enter.call_count == 2

    def test_fails_when_text_stays_in_composer(self):
        from gg_core.core import session as sm

        with (
            patch.object(sm, "_pending_question_id", return_value=None),
            patch.object(sm.time, "sleep"),
            patch.object(sm, "SUBMIT_VERIFY_TIMEOUT", 0.02),
            patch.object(sm, "_turn_started", return_value=False),
            patch.object(sm, "_composer_still_holds", return_value=True),
            patch.object(sm, "send_enter", return_value=True) as mock_enter,
        ):
            assert sm._submit_message("proj", "brief") is False
        assert mock_enter.call_count == sm.SUBMIT_ENTER_RETRIES + 1

    def test_composer_cleared_counts_as_submitted(self):
        """A TUI that consumed the text without a visible turn is not a failure."""
        from gg_core.core import session as sm

        with (
            patch.object(sm, "_pending_question_id", return_value=None),
            patch.object(sm.time, "sleep"),
            patch.object(sm, "SUBMIT_VERIFY_TIMEOUT", 0.02),
            patch.object(sm, "_turn_started", return_value=False),
            patch.object(sm, "_composer_still_holds", return_value=False),
            patch.object(sm, "send_enter", return_value=True) as mock_enter,
        ):
            assert sm._submit_message("proj", "brief") is True
        assert mock_enter.call_count == 1

    def test_capture_failure_fails_closed(self):
        """A dead pane is not proof of delivery."""
        from gg_core.core import session as sm

        with (
            patch.object(sm, "_pending_question_id", return_value=None),
            patch.object(sm.time, "sleep"),
            patch.object(sm, "SUBMIT_VERIFY_TIMEOUT", 0.02),
            patch.object(sm, "_turn_started", return_value=False),
            patch.object(sm, "_composer_still_holds", return_value=None),
            patch.object(sm, "send_enter", return_value=True) as mock_enter,
        ):
            assert sm._submit_message("proj", "brief") is False
        assert mock_enter.call_count == 1

    def test_busy_turn_is_not_its_own_evidence(self):
        """An already-working session cannot confirm our submit."""
        from gg_core.core import session as sm

        with (
            patch.object(sm, "_pending_question_id", return_value=None),
            patch.object(sm.time, "sleep"),
            patch.object(sm, "SUBMIT_VERIFY_TIMEOUT", 0.02),
            patch.object(sm, "_turn_started", return_value=True),
            patch.object(sm, "_latest_answer", return_value=[]),
            patch.object(sm, "_composer_still_holds", return_value=True),
            patch.object(sm, "send_enter", return_value=True) as mock_enter,
        ):
            assert sm._submit_message("proj", "brief") is False
        assert mock_enter.call_count == sm.SUBMIT_ENTER_RETRIES + 1

    def test_busy_turn_queues_when_composer_clears(self):
        from gg_core.core import session as sm

        with (
            patch.object(sm, "_pending_question_id", return_value=None),
            patch.object(sm.time, "sleep"),
            patch.object(sm, "SUBMIT_VERIFY_TIMEOUT", 0.02),
            patch.object(sm, "_turn_started", return_value=True),
            patch.object(sm, "_composer_still_holds", return_value=False),
            patch.object(sm, "send_enter", return_value=True) as mock_enter,
        ):
            assert sm._submit_message("proj", "brief") is True
        assert mock_enter.call_count == 1

    def test_form_answer_clears_the_form(self):
        from gg_core.core import session as sm

        state = {"call": "call-1"}

        def enter(_project: str) -> bool:
            state["call"] = None
            return True

        with (
            patch.object(
                sm, "_pending_question_id", side_effect=lambda _p: state["call"]
            ),
            patch.object(sm.time, "sleep"),
            patch.object(sm, "SUBMIT_VERIFY_TIMEOUT", 0.02),
            patch.object(sm, "send_enter", side_effect=enter),
        ):
            assert sm._submit_message("proj", "yes") is True

    def test_form_answer_that_never_clears_is_a_failure(self):
        from gg_core.core import session as sm

        with (
            patch.object(sm, "_pending_question_id", return_value="call-1"),
            patch.object(sm.time, "sleep"),
            patch.object(sm, "SUBMIT_VERIFY_TIMEOUT", 0.02),
            patch.object(sm, "send_enter", return_value=True) as mock_enter,
        ):
            assert sm._submit_message("proj", "yes") is False
        assert mock_enter.call_count == sm.SUBMIT_ENTER_RETRIES + 1

    def test_enter_failure_is_reported(self):
        from gg_core.core import session as sm

        with (
            patch.object(sm, "_pending_question_id", return_value=None),
            patch.object(sm.time, "sleep"),
            patch.object(sm, "SUBMIT_VERIFY_TIMEOUT", 0.02),
            patch.object(sm, "send_enter", return_value=False),
        ):
            assert sm._submit_message("proj", "brief") is False

    def test_settle_grows_with_message_and_is_bounded(self):
        from gg_core.core import session as sm

        sleeps: list[float] = []
        with (
            patch.object(sm, "_pending_question_id", return_value=None),
            patch.object(sm.time, "sleep", side_effect=sleeps.append),
            patch.object(sm, "_turn_started", return_value=False),
            patch.object(sm, "_composer_still_holds", return_value=False),
            patch.object(sm, "send_enter", return_value=True),
        ):
            sm._submit_message("proj", "small")
            small = sleeps[0]
            sleeps.clear()
            sm._submit_message("proj", "x" * 8192)
            large = sleeps[0]
        assert small <= large <= sm.SUBMIT_SETTLE_MAX
        assert small >= sm.SUBMIT_SETTLE_BASE

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session._submit_message", return_value=False)
    @patch("gg_core.core.session.paste_text", return_value=True)
    def test_send_command_raises_when_not_submitted(
        self, _pasted, _submit, mock_get_tmux
    ):
        """Never report success while the brief sits unsubmitted."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = True
        mock_get_tmux.return_value = mock_tmux

        with pytest.raises(SessionError, match="not submitted"):
            send_command("testproj", "echo hello")

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session._submit_message", return_value=True)
    @patch("gg_core.core.session.paste_text", return_value=True)
    def test_long_message_reaches_paste_intact(
        self, mock_paste, _submit, mock_get_tmux
    ):
        """A 200k-character brief is pasted whole, never truncated."""
        base = "".join(
            f'line {i} "quoted" $HOME `tick` árvíztűrő\n' for i in range(6000)
        )
        text = base[:199_999] + "Z"
        assert len(text) == 200_000 and not text.endswith(("\n", "\r"))
        mock_get_tmux.return_value.has_session.return_value = True

        send_command("proj", text)

        assert mock_paste.call_args.args == ("proj", text)
        assert len(mock_paste.call_args.args[1]) == 200_000


class TestDarwinSession:
    """Tests for macOS direct-tmux session path."""

    @patch("gg_core.core.session._use_direct_tmux", return_value=True)
    @patch("gg_core.core.session._start_session_darwin")
    @patch("gg_core.core.session.get_tmux")
    def test_start_session_dispatch_darwin(
        self, mock_get_tmux, mock_darwin_start, mock_use
    ):
        """start_session dispatches to _start_session_darwin on macOS."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = False
        mock_get_tmux.return_value = mock_tmux

        start_session("testproj", "kimi")

        mock_darwin_start.assert_called_once()

    @patch("gg_core.core.session._use_direct_tmux", return_value=True)
    @patch("gg_core.core.session._stop_session_darwin")
    @patch("gg_core.core.session.get_tmux")
    def test_stop_session_dispatch_darwin(
        self, mock_get_tmux, mock_darwin_stop, mock_use
    ):
        """stop_session dispatches to _stop_session_darwin on macOS."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = True
        mock_get_tmux.return_value = mock_tmux

        stop_session("testproj")

        mock_darwin_stop.assert_called_once_with("testproj")

    @patch("gg_core.core.session.run_cmd", return_value=(True, "", ""))
    def test_start_session_darwin_passes_session_dir_and_path(self, mock_run_cmd, tmp_path):
        tmux = MagicMock()
        tmux.has_session.return_value = True
        session_module._start_session_darwin(
            "testproj", "echo hi", tmux=tmux, session_dir=tmp_path
        )

        new_session_calls = [
            c.args[0] for c in mock_run_cmd.call_args_list if c.args[0][:2] == ["tmux", "new-session"]
        ]
        assert len(new_session_calls) == 1
        cmd = new_session_calls[0]
        assert cmd[cmd.index("-c") + 1] == str(tmp_path)
        assert cmd[cmd.index("-e") + 1].startswith("PATH=")
        assert cmd[-1] == "echo hi"

    @patch("gg_core.core.session.run_cmd", return_value=(True, "", ""))
    @patch("gg_core.core.session.get_tmux")
    def test_start_session_darwin_uses_projects_root(
        self, mock_get_tmux, mock_run_cmd, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("GG_PROJECTS_ROOT", str(tmp_path / "ai"))
        monkeypatch.setattr(session_module, "_use_direct_tmux", lambda: True)
        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True, True]
        mock_get_tmux.return_value = mock_tmux

        with patch.dict(os.environ, {"GG_CUSTOM_CMD": "true"}):
            start_session("proj", "custom")

        new_session = [
            c.args[0] for c in mock_run_cmd.call_args_list if c.args[0][:2] == ["tmux", "new-session"]
        ][0]
        assert new_session[new_session.index("-c") + 1] == str(tmp_path / "ai" / "proj")

    @patch("gg_core.core.session.run_cmd", return_value=(True, "", ""))
    def test_darwin_path_keeps_homebrew_ahead_of_usrlocal(self, mock_run_cmd, monkeypatch):
        monkeypatch.setenv("PATH", "/opt/homebrew/bin:/usr/bin:/bin")
        tmux = MagicMock()
        tmux.has_session.return_value = True

        session_module._start_session_darwin("testproj", "echo hi", tmux=tmux)

        env_arg = mock_run_cmd.call_args_list[-1].kwargs["env"]["PATH"].split(os.pathsep)
        assert env_arg.index("/opt/homebrew/bin") < env_arg.index("/usr/bin")
        assert "/usr/local/bin" not in env_arg or env_arg.index("/usr/bin") < env_arg.index("/usr/local/bin")

    def test_stop_session_darwin_failure_keeps_marker(self, monkeypatch):
        monkeypatch.setattr(session_module, "_use_direct_tmux", lambda: True)
        monkeypatch.setattr(session_module, "run_cmd", lambda *a, **k: (False, "", "boom"))
        tmux = MagicMock()
        tmux.has_session.return_value = True
        monkeypatch.setattr(session_module, "get_tmux", lambda: tmux)
        session_module.record_agent("markerproj", "kimi")

        with pytest.raises(SessionError):
            stop_session("markerproj")
        assert session_module.recorded_agent("markerproj") == "kimi"


class TestBuildAgentCommand:
    """Tests for the per-agent command builder (dsh resume included)."""

    @patch("gg_core.core.session.dsh_latest_session_id", return_value="abc-123")
    def test_dsh_appends_resume(self, mock_latest):
        """dsh gets an explicit --resume for the project's newest session."""
        cmd = session_module._build_agent_command("proj", "dsh")
        assert "--resume abc-123" in cmd
        assert " -c" not in cmd

    @patch("gg_core.core.session.dsh_latest_session_id", return_value=None)
    def test_dsh_new_project_has_no_resume(self, mock_latest):
        """A project without a dsh session starts a fresh TUI."""
        cmd = session_module._build_agent_command("proj", "dsh")
        assert "--resume" not in cmd

    @patch("gg_core.core.session.dsh_latest_session_id", return_value="abc-123")
    def test_dsh_ignores_yolo(self, mock_latest):
        """dsh-tui has no --yolo flag; adding it would abort startup."""
        cmd = session_module._build_agent_command("proj", "dsh", yolo=True)
        assert "--yolo" not in cmd

    def test_dsh_honours_explicit_resume(self, monkeypatch):
        """A custom GG_DSH_CMD that already resumes is left alone."""
        monkeypatch.setenv("GG_DSH_CMD", "dsh-tui --resume old-id")
        with patch("gg_core.core.session.dsh_latest_session_id", return_value="new-id"):
            cmd = session_module._build_agent_command("proj", "dsh")
        assert cmd.count("--resume") == 1
        assert "old-id" in cmd

    def test_kimi_yolo_still_appended(self):
        """Non-dsh agents keep the existing --yolo behavior."""
        with patch("gg_core.core.session._has_yolo_flag", return_value=False):
            cmd = session_module._build_agent_command("proj", "kimi", yolo=True)
        assert "--yolo" in cmd


class TestAgentPreference:
    """Tests for the persistent per-project agent preference."""

    def test_roundtrip(self):
        """The preference survives and outranks the default."""
        session_module.set_agent_preference("prefproj", "dsh")
        assert session_module.agent_preference("prefproj") == "dsh"
        assert session_module.resolve_project_agent("prefproj") == "dsh"
        assert session_module.resolve_project_agent("prefproj", "omp") == "omp"

    def test_invalid_preference_falls_back(self):
        """A stale/invalid preference never fails the command."""
        path = session_module.agent_pref_path("prefproj")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("not-an-agent", encoding="utf-8")
        assert session_module.resolve_project_agent("prefproj") == (
            session_module.DEFAULT_AGENT
        )

    def test_pref_path_rejects_traversal(self):
        """A project name cannot escape the preference directory."""
        with pytest.raises(ValidationError):
            session_module.agent_pref_path("../evil")

    def test_invalid_utf8_preference_is_ignored(self):
        """A corrupted preference file falls back instead of crashing."""
        path = session_module.agent_pref_path("prefproj")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe")
        assert session_module.agent_preference("prefproj") is None
        assert session_module.resolve_project_agent("prefproj") == (
            session_module.DEFAULT_AGENT
        )

    def test_set_preference_normalizes_alias(self):
        """Aliases are stored canonically, so the file is predictable."""
        session_module.set_agent_preference("prefproj", "dsh-tui")
        assert session_module.agent_preference("prefproj") == "dsh"

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    def test_stop_keeps_preference(self, mock_run_cmd, mock_get_tmux):
        """Stop clears the live marker but keeps the project's agent choice."""
        mock_tmux = MagicMock()
        mock_tmux.has_session.return_value = True
        mock_get_tmux.return_value = mock_tmux
        mock_run_cmd.return_value = (True, "", "")

        session_module.set_agent_preference("prefproj", "dsh")
        stop_session("prefproj")

        assert session_module.recorded_agent("prefproj") is None
        assert session_module.agent_preference("prefproj") == "dsh"


class TestStaleSystemdUnits:
    """Discovers and prunes old gg@ instance drop-ins without racing live units."""

    @pytest.fixture(autouse=True)
    def _systemd_backend(self, monkeypatch):
        import importlib

        run_mod = importlib.import_module("gg_core.cli.run")
        monkeypatch.setattr(session_module, "_use_direct_tmux", lambda: False)
        monkeypatch.setattr(run_mod, "_use_direct_tmux", lambda: False)

    def _make_dropin(self, tmp_path, project, files, age_days):
        directory = tmp_path / ".config" / "systemd" / "user" / f"gg@{project}.service.d"
        directory.mkdir(parents=True)
        for name in files:
            (directory / name).write_text("x", encoding="utf-8")
        old = time.time() - age_days * 86400
        for path in [directory, *directory.iterdir()]:
            os.utime(path, (old, old))
        return directory

    def test_detects_only_old_inactive_managed_dropins(self, tmp_path):
        base = tmp_path / ".config" / "systemd" / "user"
        old = self._make_dropin(tmp_path, "old", ["agent.conf"], 10)
        work = self._make_dropin(tmp_path, "work", ["gg-worktree.conf"], 10)
        self._make_dropin(tmp_path, "fresh", ["agent.conf"], 1)
        self._make_dropin(tmp_path, "running", ["agent.conf"], 10)
        self._make_dropin(tmp_path, "custom", ["agent.conf", "sandbox.conf"], 10)
        template = base / "gg@.service.d"
        template.mkdir()
        (template / "agent.conf").write_text("x", encoding="utf-8")
        old_ts = time.time() - 10 * 86400
        os.utime(template / "agent.conf", (old_ts, old_ts))
        os.utime(template, (old_ts, old_ts))

        found = session_module.stale_dropin_dirs(now=time.time(), running={"running"})
        assert [(project, path) for project, path in found] == [("old", old), ("work", work)]

    def test_prune_removes_old_dropins_and_reloads_systemd(self, tmp_path, monkeypatch):
        old = self._make_dropin(tmp_path, "old", ["agent.conf"], 10)
        fresh = self._make_dropin(tmp_path, "fresh", ["agent.conf"], 1)
        mock_run = MagicMock(return_value=(True, "", ""))
        monkeypatch.setattr(session_module, "run_cmd", mock_run)

        pruned = session_module.prune_stale_dropin_dirs(now=time.time(), running=set())

        assert pruned == ["old"]
        assert not old.exists()
        assert fresh.exists()
        calls = [c.args[0] for c in mock_run.call_args_list]
        assert ["systemctl", "--user", "reset-failed", "gg@old.service"] in calls
        assert ["systemctl", "--user", "daemon-reload"] in calls

    def test_running_tmux_and_systemd_unit_states(self, monkeypatch):
        monkeypatch.setattr(session_module, "list_sessions", lambda: ["tmuxproj"])
        mock_run = MagicMock(
            return_value=(
                True,
                "gg@unitproj.service loaded active exited desc\n"
                "gg@dead.service loaded inactive dead desc\n",
                "",
            )
        )
        monkeypatch.setattr(session_module, "run_cmd", mock_run)
        assert session_module._running_tmux_projects() == {"tmuxproj"}
        assert session_module._systemd_unit_states() == {
            "unitproj": "active",
            "dead": "inactive",
        }

        def _broken():
            raise RuntimeError("no tmux")

        monkeypatch.setattr(session_module, "list_sessions", _broken)
        assert session_module._running_tmux_projects() is None
        mock_run.return_value = (False, "", "no bus")
        assert session_module._systemd_unit_states() is None

    def test_prune_stops_active_unit_without_tmux_but_keeps_bwrapped(self, tmp_path, monkeypatch):
        stale = self._make_dropin(tmp_path, "marketwatch", ["agent.conf"], 10)
        bwrapped = self._make_dropin(
            tmp_path,
            "gg-docent",
            ["agent.conf", "sandbox.conf", "sandbox.conf.bak-20261130"],
            10,
        )
        mock_run = MagicMock(
            return_value=(
                True,
                "gg@marketwatch.service loaded active exited desc\n"
                "gg@gg-docent.service loaded active exited desc\n",
                "",
            )
        )
        monkeypatch.setattr(session_module, "run_cmd", mock_run)

        pruned = session_module.prune_stale_dropin_dirs(
            now=time.time(), running={"gg-docent"}
        )

        assert pruned == ["marketwatch"]
        assert not stale.exists()
        assert (bwrapped / "agent.conf").exists()
        assert (bwrapped / "sandbox.conf").exists()
        calls = [c.args[0] for c in mock_run.call_args_list]
        assert ["systemctl", "--user", "stop", "gg@marketwatch.service"] in calls
        assert ["systemctl", "--user", "reset-failed", "gg@marketwatch.service"] in calls
        assert ["systemctl", "--user", "daemon-reload"] in calls

    def test_age_threshold_reads_env_with_fallback(self, monkeypatch):
        monkeypatch.setenv("GG_STALE_UNIT_DAYS", "14")
        assert session_module.stale_dropin_max_age_days() == 14
        monkeypatch.setenv("GG_STALE_UNIT_DAYS", "nope")
        assert session_module.stale_dropin_max_age_days() == 7

    @patch("gg_core.core.session.get_tmux")
    @patch("gg_core.core.session.run_cmd")
    @patch("gg_core.core.session.wait_for")
    def test_start_auto_prunes_stale_dropins(
        self, mock_wait_for, mock_run_cmd, mock_get_tmux, tmp_path, monkeypatch
    ):
        mock_tmux = MagicMock()
        mock_tmux.has_session.side_effect = [False, True]
        mock_get_tmux.return_value = mock_tmux
        mock_run_cmd.return_value = (True, "", "")
        mock_wait_for.return_value = True
        monkeypatch.setattr(session_module, "list_sessions", lambda: [])
        stale = self._make_dropin(tmp_path, "stale", ["agent.conf"], 10)

        start_session("p", "omp")

        assert not stale.exists()
        calls = [c.args[0] for c in mock_run_cmd.call_args_list]
        assert ["systemctl", "--user", "reset-failed", "gg@stale.service"] in calls

    def test_doctor_reports_and_fixes_stale_dropins(self, tmp_path, monkeypatch, capsys):
        import importlib

        old = self._make_dropin(tmp_path, "old", ["agent.conf"], 10)
        monkeypatch.setattr(session_module, "list_sessions", lambda: [])
        monkeypatch.setattr(
            session_module, "run_cmd", MagicMock(return_value=(True, "", ""))
        )
        run_mod = importlib.import_module("gg_core.cli.run")
        monkeypatch.setattr(run_mod, "DATA_DIR", tmp_path / "data")

        run_mod.cmd_doctor(fix=False)
        out = capsys.readouterr().out
        assert "stale gg@ drop-in" in out
        assert old.exists()

        run_mod.cmd_doctor(fix=True)
        out = capsys.readouterr().out
        assert "Fixed: pruned 1 stale gg@ drop-in" in out
        assert not old.exists()


class TestServiceWrapper:
    """The unit must let sandbox drop-ins wrap, not replace, AGENT_CMD."""

    def test_exec_start_composes_agent_cmd_wrapper(self):
        unit = Path(__file__).parent.parent / "systemd" / "gg@.service"
        text = unit.read_text(encoding="utf-8")
        assert "AGENT_CMD_WRAPPER" in text
        assert 'AGENT_RUN="${AGENT_CMD_WRAPPER:+$AGENT_CMD_WRAPPER }$AGENT_CMD"' in text
        assert '"$AGENT_RUN"' in text
