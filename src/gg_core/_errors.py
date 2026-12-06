"""Custom exceptions for gg-core."""

from __future__ import annotations


class GGError(Exception):
    """Base exception for gg-core."""

    pass


class ValidationError(GGError):
    """Invalid input provided."""

    pass


class SessionError(GGError):
    """Session operation failed."""

    pass


class SessionNotFound(SessionError):
    """Session does not exist."""

    pass


class SessionExists(SessionError):
    """Session already exists."""

    pass


class TmuxError(GGError):
    """Tmux operation failed."""

    pass


class QuotaExceeded(GGError):
    """Agent provider quota or usage limit reached."""

    pass


class MessageTooLong(GGError):
    """Retained for API compatibility; ``gg send`` no longer enforces a limit.

    Messages travel through a tmux paste buffer, which is bounded only by
    memory, so the old 10,000-character guard was removed in 0.5.0. Code
    that still catches this exception keeps working but will not see it.
    """

    pass
