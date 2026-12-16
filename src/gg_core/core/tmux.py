from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import time
import uuid
from functools import lru_cache
from pathlib import Path

import libtmux
from libtmux import exc as libtmux_exc

from .._config import LOG_PREFIX
from .._errors import TmuxError
from .._types import SessionInfo

logger = logging.getLogger(__name__)


class Tmux:
    def __init__(self) -> None:
        self._server = libtmux.Server()

    def has_session(self, name: str) -> bool:
        return self._server.has_session(name)

    def list_sessions(self) -> list[str]:
        return [s.session_name for s in self._server.sessions if s.session_name]

    def get_session(self, name: str) -> libtmux.Session | None:
        for s in self._server.sessions:
            if s.session_name == name:
                return s
        return None

    def capture_pane(self, session: str, lines: int = 50) -> list[str]:
        s = self.get_session(session)
        if not s:
            raise TmuxError(f"Session not found: {session}")
        pane = self._get_active_pane(s)
        if not pane:
            raise TmuxError(f"No pane found in session: {session}")
        try:
            return pane.capture_pane(start=-lines, join_wrapped=True, escape_sequences=True)
        except libtmux_exc.LibTmuxException as e:
            raise TmuxError(f"Failed to capture pane: {e}") from e

    def send_keys(self, session: str, keys: str, *, literal: bool = False) -> None:
        s = self.get_session(session)
        if not s:
            raise TmuxError(f"Session not found: {session}")
        pane = self._get_active_pane(s)
        if not pane:
            raise TmuxError(f"No pane found in session: {session}")
        text = keys.rstrip("\r\n")
        if not text:
            return
        try:
            pane.send_keys(text, literal=literal, enter=False)
            time.sleep(0.5)
            pane.send_keys("\r", literal=True, enter=False)
        except libtmux_exc.LibTmuxException as e:
            raise TmuxError(f"Failed to send keys: {e}") from e

    def _get_active_pane(self, session: libtmux.Session) -> libtmux.Pane | None:
        try:
            if session.active_window and session.active_window.active_pane:
                return session.active_window.active_pane
        except AttributeError:
            pass
        try:
            if session.windows and session.windows[0].panes:
                return session.windows[0].panes[0]
        except (AttributeError, IndexError):
            pass
        return None

    def get_session_info(self, name: str, log_dir: Path) -> SessionInfo:
        s = self.get_session(name)
        exists = s is not None
        active = False
        if s:
            try:
                active = bool(s.active_window and s.active_window.active_pane)
            except AttributeError:
                active = False
        log_path = log_dir / f"{LOG_PREFIX}{name}.log"
        log_size = None
        if log_path.exists():
            try:
                log_size = log_path.stat().st_size
            except OSError as e:
                logger.warning(f"Failed to get log file size for {log_path}: {e}")
        return SessionInfo(name=name, exists=exists, active=active, log_path=log_path, log_size=log_size)


@lru_cache(maxsize=1)
def _get_tmux_impl() -> Tmux | None:
    try:
        return Tmux()
    except Exception:
        logger.error("Failed to initialize Tmux")
        return None


def get_tmux() -> Tmux:
    tmux = _get_tmux_impl()
    if tmux is None:
        raise RuntimeError("Tmux initialization failed - is tmux installed?")
    return tmux


def get_pane(session: str) -> libtmux.Pane | None:
    tmux = get_tmux()
    s = tmux.get_session(session)
    if not s:
        return None
    return tmux._get_active_pane(s)


def capture_pane(session: str, lines: int = 50) -> list[str]:
    pane = get_pane(session)
    if not pane:
        return []
    all_lines = pane.capture_pane(start="-", join_wrapped=True, escape_sequences=True)
    return all_lines[-lines:] if len(all_lines) > lines else all_lines


def paste_text(session: str, text: str) -> bool:
    pane = get_pane(session)
    if not pane:
        return False
    if not text:
        return True
    buffer_name = f"gg-send-{os.getpid()}-{uuid.uuid4().hex[:12]}"
    fd = -1
    path: str | None = None
    consumed = False
    try:
        fd, path = tempfile.mkstemp(prefix="gg-send-", suffix=".txt")
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(text.encode("utf-8", "surrogateescape"))
        loaded = pane.cmd("load-buffer", "-b", buffer_name, path)
        if loaded.returncode != 0:
            logger.debug("load-buffer failed for %s: %s", session, " ".join(loaded.stderr))
            return False
        pasted = pane.cmd("paste-buffer", "-p", "-d", "-b", buffer_name, "-t", pane.pane_id)
        consumed = pasted.returncode == 0
        if not consumed:
            logger.debug("paste-buffer failed for %s: %s", session, " ".join(pasted.stderr))
        return consumed
    except (OSError, libtmux_exc.LibTmuxException) as e:
        logger.debug("paste into %s failed: %s", session, e)
        return False
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if path is not None:
            with contextlib.suppress(OSError):
                os.unlink(path)
        if not consumed:
            with contextlib.suppress(Exception):
                pane.cmd("delete-buffer", "-b", buffer_name)


def send_enter(session: str) -> bool:
    pane = get_pane(session)
    if not pane:
        return False
    try:
        pane.send_keys("Enter", literal=False, enter=False)
        return True
    except Exception:
        return False


def send_keys(session: str, keys: str, *, literal: bool = False) -> bool:
    pane = get_pane(session)
    if not pane:
        return False
    text = keys.rstrip("\r\n")
    if not text:
        return True
    try:
        pane.send_keys(text, literal=literal, enter=False)
        time.sleep(0.5)
        pane.send_keys("\r", literal=True, enter=False)
        return True
    except Exception:
        return False
