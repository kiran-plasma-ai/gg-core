"""Host-aware --reply-to: [host:]project resolution and the emitted command."""

from __future__ import annotations

import importlib
import os
import subprocess
from pathlib import Path

import pytest

from gg_core import SessionState, ValidationError

run_mod = importlib.import_module("gg_core.cli.run")

REPORT = """JOB job-1: DONE
it's "done" $HOME `x` back\\slash
árvíztűrő tükörfúrógép — több sor"""


@pytest.fixture
def hosts_env(tmp_path, monkeypatch):
    """A registry with one remote host (aliased) and one local-only host."""
    remote_dir = tmp_path / "remote"
    remote_dir.mkdir()
    config = tmp_path / "hosts.toml"
    config.write_text(
        f"""
[[hosts]]
name = "here"
ssh = ""
dir = ""
enabled = true

[[hosts]]
name = "ima64"
ssh = "ima64-alias"
dir = "{remote_dir}"
enabled = true

[[hosts]]
name = "plain"
ssh = "plain-ssh"
dir = ""
enabled = true
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("GG_HOSTS", str(config))
    return config


@pytest.fixture
def queue_env(tmp_path, monkeypatch):
    monkeypatch.setattr(run_mod, "DATA_DIR", tmp_path / "data")
    return tmp_path


class TestReplyTargetParsing:
    def test_bare_project_is_local(self, hosts_env) -> None:
        host, project = run_mod._parse_reply_target("proj")
        assert host is None
        assert project == "proj"

    def test_remote_alias_resolves(self, hosts_env) -> None:
        host, project = run_mod._parse_reply_target("ima64:proj")
        assert host is not None
        assert host.ssh == "ima64-alias"
        assert host.dir == str(hosts_env.parent / "remote")
        assert project == "proj"

    def test_local_entry_in_registry_stays_local(self, hosts_env) -> None:
        host, project = run_mod._parse_reply_target("here:proj")
        assert host is None
        assert project == "proj"

    def test_unknown_host_is_an_error_listing_known_hosts(self, hosts_env) -> None:
        with pytest.raises(ValidationError) as exc_info:
            run_mod._parse_reply_target("nope:proj")
        message = str(exc_info.value)
        assert "unknown host 'nope'" in message
        assert "ima64" in message

    @pytest.mark.parametrize("spec", [":proj", "ima64:", ":"])
    def test_malformed_spec_rejected(self, hosts_env, spec: str) -> None:
        with pytest.raises(ValidationError):
            run_mod._parse_reply_target(spec)

    def test_invalid_project_part_rejected(self, hosts_env) -> None:
        with pytest.raises(ValidationError):
            run_mod._parse_reply_target("ima64:bad name!")


class TestReplyCommand:
    def test_local_command_uses_stdin(self, hosts_env) -> None:
        command, display = run_mod._reply_command("proj")
        assert command == "gg send proj --reply --stdin"
        assert display == "proj"

    def test_remote_command_is_batchmode_ssh(self, hosts_env) -> None:
        remote_dir = hosts_env.parent / "remote"
        command, display = run_mod._reply_command("ima64:proj")
        assert command.startswith("ssh -o BatchMode=yes ima64-alias ")
        assert "gg send proj --reply --stdin" in command
        assert f"cd {remote_dir}" in command
        assert display == "ima64:proj"

    def test_remote_without_dir_has_no_cd(self, hosts_env) -> None:
        command, _ = run_mod._reply_command("plain:proj")
        assert "cd " not in command

    def test_instruction_names_the_remote_target(self, hosts_env) -> None:
        instruction = run_mod._callback_instruction("ima64:proj", "job-1")
        assert "report back to ima64:proj" in instruction
        assert "ssh -o BatchMode=yes ima64-alias" in instruction
        assert instruction.count("GGREPORT") == 2

    def test_cmd_send_carries_host_aware_instruction(
        self, hosts_env, queue_env
    ) -> None:
        from unittest.mock import patch

        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
        ):
            assert run_mod.cmd_send("target", "do it", reply_to="ima64:caller") == 0
        message = send_mock.call_args[0][1]
        assert "ssh -o BatchMode=yes ima64-alias" in message
        assert "gg send caller --reply --stdin" in message

    def test_cmd_send_rejects_unknown_host_before_sending(
        self, hosts_env, queue_env
    ) -> None:
        from unittest.mock import patch

        with (
            patch.object(run_mod, "detect_full_state", return_value=SessionState.IDLE),
            patch.object(run_mod, "send_command") as send_mock,
            pytest.raises(ValidationError),
        ):
            run_mod.cmd_send("target", "do it", reply_to="nope:caller")
        send_mock.assert_not_called()


class TestEmittedCommandRoundtrip:
    """The emitted command must deliver a hostile report unchanged."""

    def _run_emitted(self, instruction: str, report: str, tmp_path: Path) -> str:
        lines = instruction.splitlines()
        assert any(line.endswith("<<'GGREPORT'") for line in lines)
        opener = next(
            i for i, line in enumerate(lines) if line.endswith("<<'GGREPORT'")
        )
        command = lines[opener][: -len(" <<'GGREPORT'")]
        script = f"{command} <<'GGREPORT'\n{report}\nGGREPORT\n"

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake_gg = bin_dir / "gg"
        fake_gg.write_text('#!/bin/sh\ncat > "$GG_CAPTURE"\n', encoding="utf-8")
        fake_gg.chmod(0o755)
        capture = tmp_path / "captured.txt"

        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "GG_CAPTURE": str(capture),
        }
        subprocess.run(["bash", "-c", script], env=env, check=True)
        return capture.read_text(encoding="utf-8")

    def test_hostile_report_survives_local(self, hosts_env, tmp_path) -> None:
        instruction = run_mod._callback_instruction("caller", "job-1")
        captured = self._run_emitted(instruction, REPORT, tmp_path)
        assert captured.rstrip("\n") == REPORT

    def test_hostile_report_survives_via_ssh_shim(self, hosts_env, tmp_path) -> None:
        """A fake ssh forwards stdin to the shell, like the real one."""
        instruction = run_mod._callback_instruction("ima64:caller", "job-1")
        lines = instruction.splitlines()
        opener = next(
            i for i, line in enumerate(lines) if line.endswith("<<'GGREPORT'")
        )
        assert lines[opener].startswith("ssh ")

        # Replace the ssh binary with a shim that runs the quoted remote
        # command locally: proves the quoting of the remote command is sound.
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "ssh"
        shim.write_text('#!/bin/sh\nshift 3\nexec bash -c "$1"\n', encoding="utf-8")
        shim.chmod(0o755)
        fake_gg = bin_dir / "gg"
        fake_gg.write_text('#!/bin/sh\ncat > "$GG_CAPTURE"\n', encoding="utf-8")
        fake_gg.chmod(0o755)
        capture = tmp_path / "captured.txt"

        command = lines[opener][: -len(" <<'GGREPORT'")]
        script = f"{command} <<'GGREPORT'\n{REPORT}\nGGREPORT\n"
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "GG_CAPTURE": str(capture),
        }
        subprocess.run(["bash", "-c", script], env=env, check=True)
        assert capture.read_text(encoding="utf-8").rstrip("\n") == REPORT


class TestRemoteDirQuoting:
    """A registry dir of ~/x must still expand on the remote side."""

    def test_tilde_is_not_single_quoted(self) -> None:
        assert run_mod.remote_dir_expr("~/gg-core") == '"$HOME"/gg-core'

    def test_bare_tilde(self) -> None:
        assert run_mod.remote_dir_expr("~") == '"$HOME"'

    def test_absolute_and_spaces(self) -> None:
        assert run_mod.remote_dir_expr("/srv/gg") == "/srv/gg"
        assert run_mod.remote_dir_expr("/srv/with space") == "'/srv/with space'"

    def test_shared_with_hosts_module(self) -> None:
        """run.py and hosts.py share one implementation."""
        from gg_core.core import hosts

        assert run_mod.remote_dir_expr is hosts.remote_dir_expr


class TestFetchRemotePsTilde:
    """fetch_remote_ps must expand ~/dir like the reply command does."""

    def test_tilde_dir_expands_in_remote_cmd(self, hosts_env) -> None:
        from unittest.mock import patch

        from gg_core.core import hosts

        host = hosts.HostConfig(name="gw", ssh="gw-alias", dir="~/gg-core")
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            result = subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
            return result

        with patch.object(hosts.subprocess, "run", side_effect=fake_run):
            hosts.fetch_remote_ps(host)
        remote_cmd = captured["cmd"][-1]
        assert 'cd "$HOME"/gg-core' in remote_cmd
        assert "'~/gg-core'" not in remote_cmd

    def test_absolute_dir_still_quoted(self, hosts_env) -> None:
        from unittest.mock import patch

        from gg_core.core import hosts

        host = hosts.HostConfig(name="gw", ssh="gw-alias", dir="/srv/with space")
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with patch.object(hosts.subprocess, "run", side_effect=fake_run):
            hosts.fetch_remote_ps(host)
        assert "cd '/srv/with space'" in captured["cmd"][-1]
