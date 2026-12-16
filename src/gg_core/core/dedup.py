from __future__ import annotations

import hashlib
from collections import deque

__all__ = ["Deduplicator", "get_dedup"]


class Deduplicator:
    def __init__(self, max_size: int = 128) -> None:
        self._max_size = max_size
        self._seen: dict[str, deque[str]] = {}

    def _hash(self, content: str) -> str:
        return hashlib.md5(content.encode(), usedforsecurity=False).hexdigest()[:32]

    def check_and_add(self, session: str, content: str) -> bool:
        if session not in self._seen:
            self._seen[session] = deque(maxlen=self._max_size)
        h = self._hash(content)
        if h in self._seen[session]:
            return False
        self._seen[session].append(h)
        return True

    def get_new_lines(self, session: str, lines: list[str]) -> list[str]:
        new_lines: list[str] = []
        for line in lines:
            if self.check_and_add(session, line):
                new_lines.append(line)
        return new_lines

    def reset(self, session: str) -> None:
        if session in self._seen:
            self._seen[session].clear()

    def has_session(self, session: str) -> bool:
        return session in self._seen


_dedup = Deduplicator()


def get_dedup() -> Deduplicator:
    return _dedup
