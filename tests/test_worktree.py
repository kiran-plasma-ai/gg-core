"""Worktree isolation: creation, reuse, failure modes, lifecycle (docs/worktree-isolation.md)."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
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
    """Isolate HOME, force the git fallback backend and the record store."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GG_WORKTREE_ROOT", raising=False)
    monkeypatch.setenv("GG_WORKTREE_BACKEND", "git")
    monkeypatch.delenv("GG_WORKTREE_WT_HOOKS", raising=False)
    monkeypatch.setattr(wt, "DATA_DIR", tmp_path / "data")
    return tmp_path


def _install_fake_wt(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """Put a fake `wt` on PATH; returns (bin_dir, call-log path)."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    log = tmp_path / "fake-wt.log"
    script = bin_dir / "wt"
    script.write_text(f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("FAKE_WT_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(args) + "\\n")

raw_error = os.environ.get("FAKE_WT_ERROR")
if raw_error:
    sys.stderr.write(raw_error + "\\n")
    sys.exit(1)
if os.environ.get("FAKE_WT_BAD_JSON"):
    print("not json")
    sys.exit(0)
if os.environ.get("FAKE_WT_OMIT_PATH"):
    print(json.dumps({{"action": "created", "branch": "x"}}))
    sys.exit(0)

repo = None
for i, arg in enumerate(args):
    if arg == "-C" and i + 1 < len(args):
        repo = args[i + 1]
if "switch" not in args or repo is None:
    sys.stderr.write("unsupported fake wt invocation\\n")
    sys.exit(1)
rest = args[args.index("switch") + 1:]
branch = None
path_override = None
create = False
i = 0
value_opts = {{"--base", "--path", "--format", "-x", "--execute"}}
while i < len(rest):
    arg = rest[i]
    if arg == "--create":
        create = True
        i += 1
    elif arg in value_opts:
        if arg == "--path":
            path_override = rest[i + 1]
        i += 2
    elif arg.startswith("-"):
        i += 1
    else:
        branch = arg
        i += 1
if branch is None:
    sys.stderr.write("missing branch\\n")
    sys.exit(1)
repo_path = Path(repo)
if path_override:
    path = Path(path_override)
else:
    base = Path(os.environ.get("FAKE_WT_ROOT") or (repo_path.parent / "wt-worktrees"))
    path = base / branch.replace("/", "-")
path.parent.mkdir(parents=True, exist_ok=True)
git_cmd = ["git", "-C", str(repo_path), "worktree", "add"]
if create:
    git_cmd += ["-b", branch]
git_cmd += [str(path)]
if not create:
    git_cmd += [branch]
result = subprocess.run(git_cmd, capture_output=True, text=True)
if result.returncode != 0:
    sys.stderr.write((result.stderr or result.stdout).strip() + "\\n")
    sys.exit(1)
print(json.dumps({{
    "action": "created",
    "branch": branch,
    "path": str(path),
    "created_branch": create,
}}))
""", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    monkeypatch.setenv("FAKE_WT_ROOT", str(tmp_path / "wt-custom"))
    return bin_dir, log


class TestNaming:
    def test_legacy_slug_is_stable_and_unique(self) -> None:
        assert wt.branch_slug("feat/x") == wt.branch_slug("feat/x")
        assert wt.branch_slug("feat/x") != wt.branch_slug("feat-x")

    def test_fallback_path_is_sibling_worktrunk_default(self, env) -> None:
        path = wt.worktree_path("proj", "feat/x")
        assert path == env / "home" / "proj.feat-x"

    def test_fallback_sanitization_is_deterministic(self) -> None:
        assert wt.sanitize_branch("feat/x") == "feat-x"
        assert wt.sanitize_branch("topic/one-two") == "topic-one-two"
        assert wt.sanitize_branch("a+b@c") == "a+b@c"

    def test_legacy_root_override_is_explicit_only(self, env, monkeypatch) -> None:
        monkeypatch.setenv("GG_WORKTREE_ROOT", str(env / "elsewhere"))
        path = wt.worktree_path("proj", "feat/x")
        assert path.parent == env / "elsewhere" / "proj"
        assert path.name.startswith("feat-x-")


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

    @pytest.fixture(autouse=True)
    def _systemd_backend(self, env, monkeypatch):
        from gg_core.core import session as session_mod

        run_dir = env / "run"
        run_dir.mkdir(exist_ok=True)
        monkeypatch.setattr(session_mod, "LOG_DIR", run_dir)
        monkeypatch.setattr(session_mod, "DATA_DIR", env / "data")
        monkeypatch.setattr(session_mod, "_use_direct_tmux", lambda: False)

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

    def test_legacy_empty_parent_directories_are_removed(self, env, monkeypatch) -> None:
        monkeypatch.setenv("GG_WORKTREE_ROOT", str(env / "worktrees"))
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        wt.remove_worktree(record)
        assert not (env / "worktrees" / "proj").exists()
        assert (env / "worktrees").is_dir()

    def test_default_legacy_empty_parent_directories_are_removed(self, env) -> None:
        repo = _make_repo(env / "home" / "proj")
        legacy = env / "home" / "gg-worktrees" / "proj" / wt.branch_slug("feat/x")
        legacy.parent.mkdir(parents=True)
        _git("worktree", "add", "-b", "feat/x", str(legacy), cwd=repo)
        record = wt.WorktreeRecord(
            project="proj", repo=str(repo), path=str(legacy),
            branch="feat/x", created_at=0,
        )
        wt.record_worktree(record)

        wt.remove_worktree(record)

        assert not (env / "home" / "gg-worktrees" / "proj").exists()
        assert (env / "home" / "gg-worktrees").is_dir()
        assert (env / "home" / "proj").is_dir()

    def test_remove_never_deletes_home_or_parent_dirs(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        record = wt.ensure_worktree("proj", "feat/x")
        wt.remove_worktree(record)
        assert (env / "home").is_dir()
        assert (env / "home" / "proj").is_dir()

        home_root = env / "home"
        monkeypatch.setenv("GG_WORKTREE_ROOT", str(home_root))
        nested = home_root / "empty-parent" / "slug"
        nested.mkdir(parents=True)
        wt._remove_legacy_empty_parents(nested)
        assert home_root.is_dir()
        assert (home_root / "empty-parent").is_dir()


class TestWorktrunkBackend:
    def _setup_wt(self, env, monkeypatch, backend: str = "auto"):
        _, log = _install_fake_wt(env, monkeypatch)
        monkeypatch.setenv("GG_WORKTREE_BACKEND", backend)
        repo = _make_repo(env / "home" / "proj")
        return repo, log

    def _calls(self, log: Path) -> list[list[str]]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def test_auto_detect_uses_wt_json_path(self, env, monkeypatch) -> None:
        repo, log = self._setup_wt(env, monkeypatch, "auto")
        record = wt.ensure_worktree("proj", "feat/x")
        expected = env / "wt-custom" / "feat-x"
        assert record.path == str(expected)
        assert Path(record.path).is_dir()
        assert record.branch == "feat/x"
        assert record.repo == str(repo)
        calls = self._calls(log)
        assert len(calls) == 1
        assert "--create" in calls[0]
        assert calls[0][calls[0].index("--base") + 1] == "HEAD"
        assert calls[0][-1] == "feat/x"

    def test_explicit_git_backend_ignores_wt_on_path(self, env, monkeypatch) -> None:
        _, log = self._setup_wt(env, monkeypatch, "git")
        record = wt.ensure_worktree("proj", "feat/x")
        assert record.path == str(env / "home" / "proj.feat-x")
        assert self._calls(log) == []

    def test_auto_without_wt_falls_back_to_git(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        monkeypatch.setenv("GG_WORKTREE_BACKEND", "auto")
        real_which = wt.shutil.which
        monkeypatch.setattr(
            wt.shutil,
            "which",
            lambda name: None if name == "wt" else real_which(name),
        )
        record = wt.ensure_worktree("proj", "feat/x")
        assert record.path == str(env / "home" / "proj.feat-x")

    def test_explicit_worktrunk_without_wt_is_validation_error(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        monkeypatch.setenv("GG_WORKTREE_BACKEND", "worktrunk")
        real_which = wt.shutil.which
        monkeypatch.setattr(
            wt.shutil,
            "which",
            lambda name: None if name == "wt" else real_which(name),
        )
        with pytest.raises(ValidationError, match="worktrunk"):
            wt.ensure_worktree("proj", "feat/x")

    def test_invalid_backend_is_validation_error(self, env, monkeypatch) -> None:
        _make_repo(env / "home" / "proj")
        monkeypatch.setenv("GG_WORKTREE_BACKEND", "svn")
        with pytest.raises(ValidationError, match="GG_WORKTREE_BACKEND"):
            wt.ensure_worktree("proj", "feat/x")

    def test_existing_branch_uses_wt_without_create(self, env, monkeypatch) -> None:
        repo, log = self._setup_wt(env, monkeypatch, "worktrunk")
        _git("branch", "ready", cwd=repo)
        record = wt.ensure_worktree("proj", "ready")
        assert record.path == str(env / "wt-custom" / "ready")
        assert record.branch == "ready"
        calls = self._calls(log)
        assert len(calls) == 1
        assert "--create" not in calls[0]
        assert "--base" not in calls[0]

    def test_existing_worktree_reused_without_second_wt_call(self, env, monkeypatch) -> None:
        _, log = self._setup_wt(env, monkeypatch, "worktrunk")
        first = wt.ensure_worktree("proj", "feat/x")
        (Path(first.path) / "scratch.txt").write_text("wip", encoding="utf-8")
        second = wt.ensure_worktree("proj", "feat/x")
        assert second.path == first.path
        assert (Path(second.path) / "scratch.txt").read_text() == "wip"
        assert len(self._calls(log)) == 1

    def test_wt_creates_new_branch_from_head(self, env, monkeypatch) -> None:
        repo, _ = self._setup_wt(env, monkeypatch, "worktrunk")
        head = _git("rev-parse", "HEAD", cwd=repo)
        record = wt.ensure_worktree("proj", "feature")
        assert _git("rev-parse", "feature", cwd=repo) == head
        assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=Path(record.path)) == "feature"

    def test_wt_refuses_branch_checked_out_in_primary_repo(self, env, monkeypatch) -> None:
        _, log = self._setup_wt(env, monkeypatch, "worktrunk")
        with pytest.raises(SessionError, match="already used by worktree"):
            wt.ensure_worktree("proj", "main")
        assert self._calls(log) == []

    def test_wt_path_occupied_by_foreign_directory_fails(self, env, monkeypatch) -> None:
        self._setup_wt(env, monkeypatch, "worktrunk")
        occupied = env / "wt-custom" / "feat-x"
        occupied.mkdir(parents=True)
        (occupied / "marker").write_text("x", encoding="utf-8")
        with pytest.raises(SessionError):
            wt.ensure_worktree("proj", "feat/x")
        assert (occupied / "marker").exists()

    def test_wt_error_output_becomes_session_error(self, env, monkeypatch) -> None:
        self._setup_wt(env, monkeypatch, "worktrunk")
        monkeypatch.setenv("FAKE_WT_ERROR", "✗ path is occupied by another branch")
        with pytest.raises(SessionError, match="path is occupied"):
            wt.ensure_worktree("proj", "feat/x")

    def test_wt_invalid_json_is_session_error(self, env, monkeypatch) -> None:
        self._setup_wt(env, monkeypatch, "worktrunk")
        monkeypatch.setenv("FAKE_WT_BAD_JSON", "1")
        with pytest.raises(SessionError, match="invalid JSON"):
            wt.ensure_worktree("proj", "feat/x")

    def test_wt_missing_path_is_session_error(self, env, monkeypatch) -> None:
        self._setup_wt(env, monkeypatch, "worktrunk")
        monkeypatch.setenv("FAKE_WT_OMIT_PATH", "1")
        with pytest.raises(SessionError, match="no worktree path"):
            wt.ensure_worktree("proj", "feat/x")

    def test_wt_skips_hooks_by_default(self, env, monkeypatch) -> None:
        _, log = self._setup_wt(env, monkeypatch, "worktrunk")
        wt.ensure_worktree("proj", "feat/x")
        args = self._calls(log)[0]
        assert "--no-hooks" in args
        assert "--yes" not in args
        assert "-y" not in args

    def test_wt_hooks_opt_in(self, env, monkeypatch) -> None:
        _, log = self._setup_wt(env, monkeypatch, "worktrunk")
        monkeypatch.setenv("GG_WORKTREE_WT_HOOKS", "1")
        wt.ensure_worktree("proj", "feat/x")
        args = self._calls(log)[0]
        assert "--no-hooks" not in args
        assert "--yes" not in args

    def test_wt_legacy_root_override_passes_path(self, env, monkeypatch) -> None:
        _, log = self._setup_wt(env, monkeypatch, "worktrunk")
        legacy = env / "legacy"
        monkeypatch.setenv("GG_WORKTREE_ROOT", str(legacy))
        record = wt.ensure_worktree("proj", "feat/x")
        expected = wt.worktree_path("proj", "feat/x")
        assert Path(record.path) == expected
        assert record.path.startswith(str(legacy))
        args = self._calls(log)[0]
        assert args[args.index("--path") + 1] == str(expected)

    def test_detached_commit_uses_git_fallback_even_with_wt(self, env, monkeypatch) -> None:
        repo, log = self._setup_wt(env, monkeypatch, "worktrunk")
        sha = _git("rev-parse", "HEAD", cwd=repo)
        record = wt.ensure_worktree("proj", sha)
        assert record.branch == "(detached)"
        assert record.path == str(env / "home" / f"proj.{sha}")
        assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=Path(record.path)) == "HEAD"
        assert self._calls(log) == []


class TestReviewRegressionsTail:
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
