from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import sys
from pathlib import Path


def _get_rundir() -> Path:
    uid = os.getuid()
    if sys.platform == "darwin":
        # TMPDIR varies across bootstrap contexts and is cleaned by macOS.
        base = Path.home() / ".local" / "state" / "gg-core" / "run"
        if base.is_symlink():
            raise RuntimeError(f"Refusing symlink for runtime dir: {base}")
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        base.chmod(0o700)
        return base
    expected = Path(f"/run/user/{uid}")
    if not expected.exists():
        with contextlib.suppress(OSError):
            expected.mkdir(parents=True, exist_ok=True)
    rundir = os.environ.get("XDG_RUNTIME_DIR")
    if rundir:
        try:
            resolved = Path(rundir).resolve()
            s = str(resolved)
            if (s == f"/run/user/{uid}" or s.startswith(f"/run/user/{uid}/")) and resolved.exists() and os.access(resolved, os.W_OK):
                return resolved
        except (OSError, ValueError, PermissionError):
            pass
    if expected.exists() and os.access(expected, os.W_OK):
        return expected
    try:
        expected.mkdir(parents=True, exist_ok=True)
        return expected
    except OSError:
        return expected


RUNDIR = _get_rundir()
LOG_DIR = RUNDIR
PREFIX = Path.home() / ".local"
DATA_DIR = PREFIX / "share" / "gg-core"
BIN_DIR = PREFIX / "bin"


def projects_root() -> Path:
    """Base directory for projects (GG_PROJECTS_ROOT, default $HOME)."""
    raw = (os.environ.get("GG_PROJECTS_ROOT") or "").strip()
    return Path(raw).expanduser() if raw else Path.home()


def default_project_dir(project: str) -> Path:
    return projects_root() / project


def find_omp_binary() -> Path | None:
    for c in (Path.home() / ".local" / "bin" / "omp", Path.home() / ".bun" / "bin" / "omp"):
        if c.exists():
            return c
    found = shutil.which("omp")
    return Path(found) if found else None


def default_omp_command() -> str:
    b = find_omp_binary()
    return f"{b} -c" if b else "omp -c"


def find_dsh_binary() -> Path | None:
    c = Path.home() / ".local" / "bin" / "dsh-tui"
    if c.exists():
        return c
    found = shutil.which("dsh-tui")
    return Path(found) if found else None


def default_dsh_command() -> str:
    b = find_dsh_binary()
    return str(b) if b else "dsh-tui"


def find_jcode_binary() -> Path | None:
    c = Path.home() / ".local" / "bin" / "jcode"
    if c.exists():
        return c
    found = shutil.which("jcode")
    return Path(found) if found else None


def default_jcode_command() -> str:
    b = find_jcode_binary()
    return f"{str(b) if b else 'jcode'} --no-update"


DEFAULT_AGENTS: dict[str, str] = {
    "omp": default_omp_command(),
    "dsh": default_dsh_command(),
    "jcode": default_jcode_command(),
    "kimi": "~/.kimi-code/bin/kimi -c",
    "coder": "~/.cargo/bin/coder -m kimi -S {project} --yolo",
    "grok": "~/.cargo/bin/coder -m grok -S {project} --yolo",
    "minimax": "~/.cargo/bin/coder -m minimax -S {project} --yolo",
    "gemini": "~/.local/bin/gemini",
    "opencode": "~/.local/bin/opencode",
    "custom": "",
}

DEFAULT_AGENT: str = (os.environ.get("GG_DEFAULT_AGENT") or "omp").strip().lower()
MODEL_CAPABLE_AGENTS: frozenset[str] = frozenset({"kimi", "coder", "opencode", "omp", "jcode"})


def get_agent_command(agent: str, project: str, model: str | None = None, *, auto: bool = False) -> str:
    template = os.environ.get(f"GG_{agent.upper()}_CMD", DEFAULT_AGENTS.get(agent, ""))
    template = os.path.expanduser(template)
    cmd = template.format(project=shlex.quote(project))
    parts = shlex.split(cmd)
    if model and agent in MODEL_CAPABLE_AGENTS:
        safe_model = shlex.quote(model)
        if "-m" in parts:
            parts[parts.index("-m") + 1] = safe_model
        elif "-S" in parts:
            i = parts.index("-S")
            parts[i:i] = ["-m", safe_model]
        elif "-C" in parts:
            i = parts.index("-C")
            parts[i:i] = ["-m", safe_model]
        elif "--model" in parts or agent == "omp":
            if "--model" in parts:
                parts[parts.index("--model") + 1] = safe_model
            else:
                parts.extend(["--model", safe_model])
        else:
            parts.extend(["-m", safe_model])
    if auto:
        if agent == "kimi":
            parts.insert(1, "--auto")
        elif agent == "omp":
            parts.insert(1, "--auto-approve")
    return " ".join(shlex.quote(p) for p in parts)


SYSTEMD_SERVICE_TEMPLATE = "gg@{project}.service"
LOG_PREFIX = "gg-"
VALID_PROJECT_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$"
MAX_PROJECT_NAME_LENGTH = 64
TIMEOUT_DEFAULT = 10
TIMEOUT_SYSTEMD = 30
TIMEOUT_TMUX = 5
WAIT_FOR_TIMEOUT = 10.0
WAIT_FOR_INTERVAL = 0.5
WAIT_FOR_SESSION_INTERVAL = 0.2
LOGS_DEFAULT_LINES = int(os.environ.get("GG_LOGS_LINES", "100"))
ANSI_ESCAPE = re.compile(
    r"\x1b\][^\x07]*\x07"
    r"|\x1b\][^\x07]*\x1b\\"
    r"|\x1b\[[\?\>\<\!]*[\d;]*[a-zA-Z]"
    r"|\x9b[\?\>\<\!]*[\d;]*[a-zA-Z]"
    r"|\x1b[()][AB012]"
    r"|\x9c"
)
