"""Request-scoped priority marker for user-facing work.

Browser requests run with this ContextVar set to True. Background scan, queue
and scheduler threads do not inherit the request context, so they see False.
MusicBrainz scheduling and mutation locks use it to yield to page work.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator

_FOREGROUND: ContextVar[bool] = ContextVar("popularr_foreground", default=False)


def is_foreground() -> bool:
    try:
        return bool(_FOREGROUND.get())
    except Exception:
        return False


def set_foreground(enabled: bool = True) -> Token[bool]:
    return _FOREGROUND.set(bool(enabled))


def reset_foreground(token: Token[bool]) -> None:
    try:
        _FOREGROUND.reset(token)
    except Exception:
        pass


@contextmanager
def foreground_mode(enabled: bool = True) -> Iterator[None]:
    token = set_foreground(enabled)
    try:
        yield
    finally:
        reset_foreground(token)
