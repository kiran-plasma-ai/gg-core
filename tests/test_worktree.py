"""Worktree isolation: creation, reuse, failure modes, lifecycle (docs/worktree-isolation.md)."""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path

import pytest

from gg_core import SessionError, ValidationError

wt = importlib.import_module("gg_core.core.worktree")
run_mod = importlib.import_module("gg_core.cli.run")


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", "main", cwd=path)
    _git(
        "-c",
        "user.email=t@example.com",
        "-c",
        "user.name=T",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "init",
        cwd=path,
    )
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolate HOME, the worktree root and the record store."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GG_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    monkeypatch.setattr(wt, "DATA_DIR", tmp_path / "data")
    return tmp_path


class TestNaming:
    def test_slug_is_stable_and_unique(self) -> None:
        assert wt.branch_slug("feat/x") == wt.branch_slug("feat/x")
        assert wt.branch_slug("feat/x") != wt.branch_slug("feat-x")

    def test_path_layout(self, env) -> None:
        path = wt.worktree_path("proj", "feat/x")
        assert path.parent == env / "worktrees" / "proj"
        assert path.name.startswith("feat-x-")

    def test_root_override(self, env, monkeypatch) -> None:
        monkeypatch.setenv("GG_WORKTREE_ROOT", str(env / "elsewhere"))
        assert wt.worktree_root() == env / "elsewhere"


class TestCreateAndReuse:
    def test_creates_new_branch_worktree(self, env) -> None:
        repo = _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        assert Path(record.path).is_dir()
        assert record.branch == "feat/x"
        assert record.repo == str(repo)
        assert (
            _git("rev-parse", "--abbrev-ref", "HEAD", cwd=Path(record.path)) == "feat/x"
        )

    def test_reuses_existing_worktree_and_keeps_work(self, env) -> None:
        _make_repo(env / "home" / "proj")
        first = wt.ensure_worktree("proj", "feat/x")
        (Path(first.path) / "scratch.txt").write_text("wip", encoding="utf-8")
        second = wt.ensure_worktree("proj", "feat/x")
        assert second.path == first.path
        assert (Path(second.path) / "scratch.txt").read_text() == "wip"

    def test_existing_branch_is_checked_out(self, env) -> None:
        repo = _make_repo(env / "home" / "proj")
        _git("branch", "ready", cwd=repo)
        record = wt.ensure_worktree("proj", "ready")
        assert record.branch == "ready"

    def test_commit_ish_becomes_detached(self, env) -> None:
        repo = _make_repo(env / "home" / "proj")
        sha = _git("rev-parse", "HEAD", cwd=repo)
        record = wt.ensure_worktree("proj", sha)
        assert record.branch == "(detached)"
        assert (
            _git("rev-parse", "--abbrev-ref", "HEAD", cwd=Path(record.path)) == "HEAD"
        )

    def test_record_persists(self, env) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        assert wt.recorded_worktree("proj") == record
        assert (
            json.loads((env / "data" / "worktrees" / "proj.json").read_text())["branch"]
            == "feat/x"
        )

    def test_plain_project_has_no_record(self, env) -> None:
        assert wt.recorded_worktree("proj") is None


class TestFailureModes:
    def test_missing_repo(self, env) -> None:
        with pytest.raises(ValidationError, match="not found"):
            wt.ensure_worktree("ghost", "main")

    def test_non_git_directory(self, env) -> None:
        (env / "home" / "proj").mkdir(parents=True)
        with pytest.raises(ValidationError, match="needs a git repository"):
            wt.ensure_worktree("proj", "main")

    @pytest.mark.parametrize("branch", ["bad name", "../escape", "-x"])
    def test_invalid_branch_names(self, env, branch: str) -> None:
        _make_repo(env / "home" / "proj")
        with pytest.raises(ValidationError):
            wt.ensure_worktree("proj", branch)

    def test_branch_checked_out_elsewhere(self, env) -> None:
        """'main' is checked out in the repo itself; git refuses a second one."""
        _make_repo(env / "home" / "proj")
        with pytest.raises(SessionError, match="already used by worktree"):
            wt.ensure_worktree("proj", "main")

    def test_path_taken_by_foreign_directory(self, env) -> None:
        _make_repo(env / "home" / "proj")
        path = wt.worktree_path("proj", "feat/x")
        path.mkdir(parents=True)
        with pytest.raises(SessionError, match="exists and is not a worktree"):
            wt.ensure_worktree("proj", "feat/x")


class TestRemoval:
    def test_removes_clean_worktree_and_keeps_branch(self, env) -> None:
        repo = _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        wt.remove_worktree(record)
        assert not Path(record.path).exists()
        assert wt.recorded_worktree("proj") is None
        assert "feat/x" in _git("branch", "--list", "feat/x", cwd=repo)

    def test_refuses_dirty_worktree(self, env) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        (Path(record.path) / "wip.txt").write_text("x", encoding="utf-8")
        with pytest.raises(SessionError, match="uncommitted or untracked"):
            wt.remove_worktree(record)
        assert Path(record.path).is_dir()

    def test_force_removes_dirty_worktree(self, env) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        (Path(record.path) / "wip.txt").write_text("x", encoding="utf-8")
        wt.remove_worktree(record, force=True)
        assert not Path(record.path).exists()

    def test_detects_stale_records(self, env) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        subprocess.run(["rm", "-rf", record.path], check=True)
        stale = wt.stale_records(["proj"])
        assert stale and stale[0][2] == "path is gone"


class TestClaudeStartAndStop:
    """CLI level: start/connect pass the worktree dir, stop keeps or removes it."""

    def _start(self, monkeypatch, project: str, worktree: str):
        calls: dict = {}

        def fake_start(name, agent, **kwargs):
            calls["name"] = name
            calls["agent"] = agent
            calls.update(kwargs)

        monkeypatch.setattr(run_mod, "start_session", fake_start)
        assert run_mod.cmd_start(project, "omp", worktree=worktree) == 0
        return calls

    def test_start_uses_worktree_dir(self, env, monkeypatch, capsys) -> None:
        _make_repo(env / "home" / "proj")
        calls = self._start(monkeypatch, "proj", "feat/x")
        assert calls["session_dir"] == wt.worktree_path("proj", "feat/x")
        assert "worktree:" in capsys.readouterr().out

    def test_start_without_worktree_is_unchanged(self, env, monkeypatch) -> None:
        monkeypatch.setattr(run_mod, "start_session", lambda *a, **k: None)
        assert run_mod.cmd_start("proj", "omp") == 0

    def test_start_is_idempotent_after_stop(self, env, monkeypatch, capsys) -> None:
        _make_repo(env / "home" / "proj")
        first = self._start(monkeypatch, "proj", "feat/x")
        monkeypatch.setattr(run_mod, "stop_session", lambda *a, **k: None)
        assert run_mod.cmd_stop("proj") == 0
        second = self._start(monkeypatch, "proj", "feat/x")
        assert first["session_dir"] == second["session_dir"]

    def test_stop_keeps_worktree_by_default(self, env, monkeypatch, capsys) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        monkeypatch.setattr(run_mod, "stop_session", lambda *a, **k: None)
        assert run_mod.cmd_stop("proj") == 0
        assert Path(record.path).is_dir()
        assert "worktree kept" in capsys.readouterr().out

    def test_stop_removes_worktree_with_flag(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        monkeypatch.setattr(run_mod, "stop_session", lambda *a, **k: None)
        assert run_mod.cmd_stop("proj", remove_worktree=True) == 0
        assert not Path(record.path).exists()

    def test_stop_remove_worktree_refuses_dirty(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        (Path(record.path) / "wip.txt").write_text("x", encoding="utf-8")
        monkeypatch.setattr(run_mod, "stop_session", lambda *a, **k: None)
        with pytest.raises(SessionError):
            run_mod.cmd_stop("proj", remove_worktree=True)

    def test_dirty_refusal_does_not_stop_the_session(self, env, monkeypatch) -> None:
        """Refuse before stopping: a failed removal must not kill the turn."""
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        (Path(record.path) / "wip.txt").write_text("x", encoding="utf-8")
        stopped: list[str] = []
        monkeypatch.setattr(run_mod, "get_pane", lambda p: object())
        monkeypatch.setattr(run_mod, "stop_session", lambda p: stopped.append(p))
        with pytest.raises(SessionError, match="was not stopped"):
            run_mod.cmd_stop("proj", remove_worktree=True)
        assert stopped == []

    def test_stop_removes_worktree_without_a_running_session(
        self, env, monkeypatch
    ) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        monkeypatch.setattr(run_mod, "get_pane", lambda p: None)
        assert run_mod.cmd_stop("proj", remove_worktree=True) == 0
        assert not Path(record.path).exists()

    def test_stop_without_session_still_fails(self, env, monkeypatch) -> None:
        from gg_core import SessionNotFound

        monkeypatch.setattr(run_mod, "get_pane", lambda p: None)

        def fake_stop(project: str) -> None:
            raise SessionNotFound(f"Session not running: {project}")

        monkeypatch.setattr(run_mod, "stop_session", fake_stop)
        with pytest.raises(SessionNotFound):
            run_mod.cmd_stop("proj")


class TestDropIn:
    def test_start_writes_and_stop_clears_session_dir(self, env, monkeypatch) -> None:
        from gg_core.core import session as session_mod

        dropin = session_mod.session_dir_dropin("proj")
        dropin.parent.mkdir(parents=True, exist_ok=True)
        dropin.write_text("[Service]\nEnvironment=GG_SESSION_DIR=/tmp/x\n")
        session_mod._clear_session_dir_dropin("proj")
        assert not dropin.exists()

    def test_dropin_path_matches_service(self) -> None:
        from gg_core.core import session as session_mod

        path = session_mod.session_dir_dropin("proj")
        assert path.name == "worktree.conf"
        assert "gg@proj.service.d" in str(path)


class TestPsShowsWorktree:
    def test_ps_row_carries_worktree(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        monkeypatch.setattr(run_mod, "list_sessions", lambda: ["proj"])
        monkeypatch.setattr(
            run_mod, "_safe_full_state", lambda p: run_mod.SessionState.IDLE
        )
        monkeypatch.setattr(run_mod, "_session_metadata", lambda p: (1, 2, record.path))
        monkeypatch.setattr(run_mod, "resolve_agent", lambda p: "omp")
        rows = run_mod._ps_rows(["proj"])
        assert rows[0]["worktree"] == {"path": record.path, "branch": "feat/x"}
