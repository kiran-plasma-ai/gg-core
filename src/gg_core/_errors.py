from __future__ import annotations


class GGError(Exception):
    pass


class ValidationError(GGError):
    pass


class SessionError(GGError):
    pass


class SessionNotFound(SessionError):
    pass


class SessionExists(SessionError):
    pass


class TmuxError(GGError):
    pass


class QuotaExceeded(GGError):
    pass


class MessageTooLong(GGError):
    pass
