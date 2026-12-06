"""Thin wrapper around libtmux.

Provides a clean interface for tmux operations.
"""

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
    """Thin wrapper around libtmux.

    This is NOT a full abstraction - it wraps libtmux with better
    error handling and convenience methods.
    """

    def __init__(self) -> None:
        self._server = libtmux.Server()

    # -------------------------------------------------------------------------
    # Session operations
    # -------------------------------------------------------------------------

    def has_session(self, name: str) -> bool:
        """Check if session exists."""
        return self._server.has_session(name)

    def list_sessions(self) -> list[str]:
        """List all session names."""
        return [s.session_name for s in self._server.sessions if s.session_name]

    def get_session(self, name: str) -> libtmux.Session | None:
        """Get session by name, or None if not found."""
        for s in self._server.sessions:
            if s.session_name == name:
                return s
        return None

    # -------------------------------------------------------------------------
    # Pane operations
    # -------------------------------------------------------------------------

    def capture_pane(self, session: str, lines: int = 50) -> list[str]:
        """Capture pane content.

        Args:
            session: Session name
            lines: Number of lines to capture

        Returns:
            List of lines from the pane

        Raises:
            TmuxError: If session not found or capture fails
        """
        s = self.get_session(session)
        if not s:
            raise TmuxError(f"Session not found: {session}")

        # Get active pane (prefer attached, fall back to first)
        pane = self._get_active_pane(s)
        if not pane:
            raise TmuxError(f"No pane found in session: {session}")

        try:
            return pane.capture_pane(
                start=-lines, join_wrapped=True, escape_sequences=True
            )
        except libtmux_exc.LibTmuxException as e:
            raise TmuxError(f"Failed to capture pane: {e}") from e

    def send_keys(self, session: str, keys: str, *, literal: bool = False) -> None:
        """Send keys to session.

        Args:
            session: Session name
            keys: Keys to send (Enter is automatically added)
            literal: If True, send keys literally without tmux key-name
                interpretation. Use this for multi-line text messages so
                newlines are not split into separate Enter-terminated inputs.

        Raises:
            TmuxError: If session not found or send fails
        """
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
            # Send text literally, then pause before sending the submit
            # carriage return. prompt_toolkit treats rapid consecutive
            # characters as a paste where embedded CR inserts a newline.
            # A small delay separates the key events so CR triggers
            # accept-line.
            pane.send_keys(text, literal=literal, enter=False)
            time.sleep(0.5)
            pane.send_keys("\r", literal=True, enter=False)
        except libtmux_exc.LibTmuxException as e:
            raise TmuxError(f"Failed to send keys: {e}") from e

    # -------------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------------

    def _get_active_pane(self, session: libtmux.Session) -> libtmux.Pane | None:
        """Get the active pane from a session."""
        # Prefer attached window/pane
        try:
            if session.active_window and session.active_window.active_pane:
                return session.active_window.active_pane
        except AttributeError:
            pass

        # Fall back to first window/pane
        try:
            if session.windows and session.windows[0].panes:
                return session.windows[0].panes[0]
        except (AttributeError, IndexError):
            pass

        return None

    def get_session_info(self, name: str, log_dir: Path) -> SessionInfo:
        """Get information about a session."""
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

        return SessionInfo(
            name=name,
            exists=exists,
            active=active,
            log_path=log_path,
            log_size=log_size,
        )


# Singleton with lru_cache for thread-safety
@lru_cache(maxsize=1)
def _get_tmux_impl() -> Tmux | None:
    """Get cached Tmux instance. Returns None on failure."""
    try:
        return Tmux()
    except Exception:
        logger.error("Failed to initialize Tmux")
        return None


def get_tmux() -> Tmux:
    """Get the singleton Tmux instance.

    Uses lru_cache for simple, safe singleton pattern.
    Raises RuntimeError if Tmux initialization failed.
    """
    tmux = _get_tmux_impl()
    if tmux is None:
        raise RuntimeError("Tmux initialization failed - is tmux installed?")
    return tmux


def get_pane(session: str) -> libtmux.Pane | None:
    """Get the active pane for a session.

    Use this to capture pane content directly:
        pane = get_pane("myproject")
        if pane:
            lines = pane.capture_pane(start='-', end='-')

    Args:
        session: Session name

    Returns:
        libtmux Pane object, or None if session/pane not found
    """
    tmux = get_tmux()
    s = tmux.get_session(session)
    if not s:
        return None
    return tmux._get_active_pane(s)


def capture_pane(session: str, lines: int = 50) -> list[str]:
    """Capture pane output for a session.

    Args:
        session: Session name
        lines: Number of lines to capture

    Returns:
        List of captured lines (from history, last N)
    """
    pane = get_pane(session)
    if not pane:
        return []

    all_lines = pane.capture_pane(start="-", join_wrapped=True, escape_sequences=True)
    return all_lines[-lines:] if len(all_lines) > lines else all_lines


def paste_text(session: str, text: str) -> bool:
    """Paste ``text`` into the pane without submitting it.

    Uses a tmux paste buffer instead of ``send-keys``: the text travels as
    UTF-8 through a private temp file and ``load-buffer``, so it never hits
    shell quoting or ARG_MAX and a multi-hundred-KB message arrives in one
    ``paste-buffer``. ``-p`` asks tmux for a bracketed paste where the agent
    supports it, keeping embedded newlines inside the composer.

    Keeping the paste and the submit separate lets the caller wait for a slow
    TUI to ingest a long block before deciding when (and whether) to press
    Enter.
    """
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
            fd = -1  # os.fdopen owns the descriptor now
            # stdin decodes with surrogateescape; preserve those bytes rather
            # than failing on a non-UTF-8 payload.
            fh.write(text.encode("utf-8", "surrogateescape"))

        loaded = pane.cmd("load-buffer", "-b", buffer_name, path)
        if loaded.returncode != 0:
            logger.debug(
                "load-buffer failed for %s: %s", session, " ".join(loaded.stderr)
            )
            return False

        pasted = pane.cmd(
            "paste-buffer", "-p", "-d", "-b", buffer_name, "-t", pane.pane_id
        )
        consumed = pasted.returncode == 0
        if not consumed:
            logger.debug(
                "paste-buffer failed for %s: %s", session, " ".join(pasted.stderr)
            )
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
            # A named buffer is exempt from buffer-limit; without this a
            # failed paste would leave the message in tmux's buffer stack.
            with contextlib.suppress(Exception):
                pane.cmd("delete-buffer", "-b", buffer_name)


def send_enter(session: str) -> bool:
    """Press Enter as a key event (not a pasted carriage return).

    A literal ``\r`` inside a pasted block can be swallowed by a TUI that is
    still ingesting the paste; a real key event is what a human's Enter is.
    """
    pane = get_pane(session)
    if not pane:
        return False
    try:
        pane.send_keys("Enter", literal=False, enter=False)
        return True
    except Exception:
        return False


def send_keys(session: str, keys: str, *, literal: bool = False) -> bool:
    """Send keys to a session.

    Args:
        session: Session name
        keys: Keys to send
        literal: If True, send keys literally without tmux key-name
            interpretation. Use this for multi-line text messages.

    Returns:
        True if successful
    """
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
