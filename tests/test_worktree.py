"""Worktree isolation: creation, reuse, failure modes, lifecycle (docs/worktree-isolation.md)."""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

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
        # Never let the guard see a real tmux session named like the fixture.
        monkeypatch.setattr(
            run_mod,
            "get_tmux",
            lambda: MagicMock(has_session=lambda name: False),
        )
        assert run_mod.cmd_start(project, "omp", worktree=worktree) == 0
        return calls

    def test_start_uses_worktree_dir(self, env, monkeypatch, capsys) -> None:
        _make_repo(env / "home" / "proj")
        calls = self._start(monkeypatch, "proj", "feat/x")
        assert calls["session_dir"] == wt.worktree_path("proj", "feat/x")
        assert "worktree:" in capsys.readouterr().out

    def test_start_without_worktree_is_unchanged(self, env, monkeypatch) -> None:
        seen: dict = {}
        monkeypatch.setattr(
            run_mod,
            "start_session",
            lambda p, a, **kwargs: seen.update(kwargs),
        )
        assert run_mod.cmd_start("proj", "omp") == 0
        assert seen["session_dir"] is None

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
        assert path.name == "gg-worktree.conf"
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
        assert rows[0]["worktree"] == {
            "path": record.path,
            "branch": "feat/x",
            "active": True,
        }

    def test_ps_marks_a_record_the_pane_is_not_using(self, env, monkeypatch) -> None:
        """A plain start after a worktree session leaves a record but runs in the repo."""
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        monkeypatch.setattr(
            run_mod, "_session_metadata", lambda p: (1, 2, str(env / "home" / "proj"))
        )
        rows = run_mod._ps_rows(["proj"])
        assert rows[0]["worktree"]["active"] is False
        assert rows[0]["worktree"]["path"] == record.path

class TestSessionContinuity:
    """Restart and connect must not silently move a session out of its worktree."""

    def test_restart_keeps_the_worktree(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        seen: dict = {}

        def fake_prepare(project, timeout, force):
            return "omp"

        def fake_start(project, agent, session_dir=None):
            seen["dir"] = session_dir

        monkeypatch.setattr(run_mod, "prepare_restart", fake_prepare)
        monkeypatch.setattr(run_mod, "start_session", fake_start)
        assert run_mod.cmd_restart(["proj"]) == 0
        assert seen["dir"] == Path(record.path)

    def test_restart_without_record_passes_none(self, env, monkeypatch) -> None:
        seen: dict = {}
        monkeypatch.setattr(run_mod, "prepare_restart", lambda p, timeout, force: "omp")
        monkeypatch.setattr(
            run_mod,
            "start_session",
            lambda p, a, session_dir=None: seen.update(dir=session_dir),
        )
        assert run_mod.cmd_restart(["proj"]) == 0
        assert seen["dir"] is None

    def test_connect_resumes_the_recorded_worktree(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        seen: dict = {}

        def fake_start(project, agent, **kwargs):
            seen.update(kwargs)

        monkeypatch.setattr(run_mod, "list_sessions", lambda: [])
        monkeypatch.setattr(run_mod, "start_session", fake_start)
        monkeypatch.setattr(run_mod, "_attach_to_session", lambda p: None)
        assert run_mod.cmd_connect("proj", "omp") == 0
        assert seen["session_dir"] == Path(record.path)

    def test_start_does_not_touch_a_running_sessions_worktree(
        self, env, monkeypatch
    ) -> None:
        from gg_core import SessionExists

        _make_repo(env / "home" / "proj")
        monkeypatch.setattr(run_mod, "get_tmux", lambda: type("T", (), {"has_session": lambda self, p: True})())
        with pytest.raises(SessionExists):
            run_mod.cmd_start("proj", "omp", worktree="feat/x")
        assert not wt.worktree_path("proj", "feat/x").exists()

class TestDropInLifecycle:
    """start_session writes the drop-in, a plain start removes it, stop clears it."""

    def _start(self, env, monkeypatch, session_dir):
        from gg_core.core import session as session_mod

        tmux = MagicMock()
        tmux.has_session.side_effect = [False, True, True, True]
        with (
            __import__("unittest").mock.patch.object(
                session_mod, "get_tmux", return_value=tmux
            ),
            __import__("unittest").mock.patch.object(
                session_mod, "run_cmd", return_value=(True, "", "")
            ),
            __import__("unittest").mock.patch.object(
                session_mod, "wait_for", return_value=True
            ),
            __import__("unittest").mock.patch.object(session_mod.time, "sleep"),
        ):
            session_mod.start_session("proj", "omp", session_dir=session_dir)

    def test_worktree_start_writes_drop_in(self, env, monkeypatch) -> None:
        from gg_core.core import session as session_mod

        target = env / "wt"
        target.mkdir()
        self._start(env, monkeypatch, target)
        dropin = session_mod.session_dir_dropin("proj")
        assert dropin.exists()
        assert f"GG_SESSION_DIR={target}" in dropin.read_text()

    def test_plain_start_removes_a_stale_drop_in(self, env, monkeypatch) -> None:
        from gg_core.core import session as session_mod

        dropin = session_mod.session_dir_dropin("proj")
        dropin.parent.mkdir(parents=True, exist_ok=True)
        dropin.write_text("[Service]\nEnvironment=GG_SESSION_DIR=/tmp/stale\n")
        self._start(env, monkeypatch, None)
        assert not dropin.exists()

    def test_stop_clears_the_drop_in_and_reloads(self, env, monkeypatch) -> None:
        from unittest.mock import MagicMock

        from gg_core.core import session as session_mod

        dropin = session_mod.session_dir_dropin("proj")
        dropin.parent.mkdir(parents=True, exist_ok=True)
        dropin.write_text("[Service]\nEnvironment=GG_SESSION_DIR=/tmp/x\n")
        calls: list = []

        def fake_run_cmd(cmd, **kwargs):
            calls.append(cmd)
            return (True, "", "")

        tmux = MagicMock()
        tmux.has_session.return_value = True
        with (
            patch.object(session_mod, "get_tmux", return_value=tmux),
            patch.object(session_mod, "run_cmd", fake_run_cmd),
        ):
            session_mod.stop_session("proj")
        assert not dropin.exists()
        assert any("daemon-reload" in " ".join(c) for c in calls)

    def test_user_drop_in_is_not_deleted(self, env, monkeypatch) -> None:
        """Only gg's own file is removed; a user drop-in survives."""
        from gg_core.core import session as session_mod

        user_dropin = (
            session_mod.session_dir_dropin("proj").parent / "user-worktree.conf"
        )
        user_dropin.parent.mkdir(parents=True, exist_ok=True)
        user_dropin.write_text("[Service]\nEnvironment=GG_SESSION_DIR=/srv/user\n")
        self._start(env, monkeypatch, None)
        assert user_dropin.exists()


class TestReviewRegressions:
    def test_recorded_session_dir(self, env) -> None:
        _make_repo(env / "home" / "proj")
        assert wt.recorded_session_dir("proj") is None
        record = wt.ensure_worktree("proj", "feat/x")
        assert wt.recorded_session_dir("proj") == Path(record.path)
        subprocess.run(["rm", "-rf", record.path], check=True)
        assert wt.recorded_session_dir("proj") is None

    def test_stale_registration_is_pruned_and_recreated(self, env) -> None:
        """A deleted directory that git still registers must not block a start."""
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        subprocess.run(["rm", "-rf", record.path], check=True)
        again = wt.ensure_worktree("proj", "feat/x")
        assert Path(again.path).is_dir()

    def test_detached_worktree_is_reused_for_the_same_commit(self, env) -> None:
        repo = _make_repo(env / "home" / "proj")
        sha = _git("rev-parse", "HEAD", cwd=repo)
        first = wt.ensure_worktree("proj", sha)
        second = wt.ensure_worktree("proj", sha)
        assert second.path == first.path

    def test_detached_worktree_is_not_reused_for_a_branch(self, env) -> None:
        """The detached checkout at a path is not silently adopted as a branch."""
        repo = _make_repo(env / "home" / "proj")
        sha = _git("rev-parse", "HEAD", cwd=repo)
        first = wt.ensure_worktree("proj", sha)
        # A different branch name maps to a different path, so nothing is
        # adopted: the requested branch gets its own checkout.
        second = wt.ensure_worktree("proj", "feature")
        assert second.path != first.path
        assert second.branch == "feature"

    def test_empty_parent_directories_are_removed(self, env) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        wt.remove_worktree(record)
        assert not (env / "worktrees" / "proj").exists()

    def test_force_without_remove_worktree_is_a_usage_error(
        self, env, capsys
    ) -> None:
        assert run_mod.cmd_stop("proj", force=True) == 2
        assert "--force only applies" in capsys.readouterr().err

    def test_doctor_reports_and_fixes_stale_records(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        subprocess.run(["rm", "-rf", record.path], check=True)
        monkeypatch.setattr(run_mod, "DATA_DIR", env / "data")
        monkeypatch.setattr(run_mod, "shutil", __import__("shutil"))
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_mod.cmd_doctor(fix=True)
        out = buf.getvalue()
        assert "worktree proj" in out
        assert "Fixed: pruned the stale registration" in out
        assert wt.recorded_worktree("proj") is None
        assert code in (0, 1)
