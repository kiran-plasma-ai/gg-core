"""Tests for doctor PATH-mechanism reporting."""

from __future__ import annotations

import importlib
from unittest.mock import MagicMock

import pytest

run_mod = importlib.import_module("gg_core.cli.run")


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setattr(run_mod.Path, "home", classmethod(lambda cls: tmp_path))
    return tmp_path


class TestPathMechanism:
    def test_neither_when_nothing_installed(self, fake_home) -> None:
        mech, missing = run_mod._path_mechanism(fake_home)
        assert mech == "neither"
        assert len(missing) == 2

    def test_rc_block_detected(self, fake_home) -> None:
        (fake_home / ".zshenv").write_text(
            "# >>> gg-core PATH >>>\nexport PATH=...\n# <<< gg-core PATH <<<\n"
        )
        mech, missing = run_mod._path_mechanism(fake_home)
        assert mech.startswith("rc block")
        assert str(fake_home / ".zshenv") in mech
        assert missing == []

    def test_symlink_detected(self, fake_home, tmp_path) -> None:
        link = tmp_path / "gg"
        link.symlink_to("/home/u/.local/bin/gg")
        mech, _ = run_mod._path_mechanism(fake_home, symlink=link)
        assert mech.startswith("symlink")
        assert "-> /home/u/.local/bin/gg" in mech

    def test_darwin_doctor_skips_systemd(self, fake_home, monkeypatch, capsys) -> None:
        monkeypatch.setattr(run_mod, "_use_direct_tmux", lambda: True)
        monkeypatch.setattr(run_mod.shutil, "which", lambda name: "/usr/bin/true")
        monkeypatch.setattr(run_mod, "_path_mechanism", lambda home: ("rc block", []))
        monkeypatch.setattr(run_mod, "DATA_DIR", fake_home / "data")
        monkeypatch.setattr(run_mod, "stale_records", lambda projects: [])
        mock_run = MagicMock(return_value=MagicMock(returncode=0, stdout="ok", stderr=""))
        monkeypatch.setattr(run_mod.subprocess, "run", mock_run)

        rc = run_mod.cmd_doctor(fix=True)
        out = capsys.readouterr().out

        assert rc == 0
        assert "All checks passed!" in out
        assert "session backend: direct tmux (macOS)" in out
        assert "systemd service" not in out
        assert mock_run.called
        for call in mock_run.call_args_list:
            assert "systemctl" not in call.args[0]
