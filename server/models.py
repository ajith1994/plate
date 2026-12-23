"""Shared data types passed between the pipeline layers.

Kept in their own module so handlers, dispatcher, and the confirmation gate
can all import them without circular imports (A importing B while B imports A).
"""

from dataclasses import dataclass
from typing import Any


class BrainError(Exception):
    """The language model can't be used right now; the same text may work later.
    The message is shown to the user."""


class UnusableReply(BrainError):
    """The model answered, but not usefully. Asking again won't help."""


@dataclass
class Context:
    """Bundle of shared services + the requesting user, given to every handler."""
    db: Any        # db.Database
    notify: Any    # messages.Messages (all user-facing strings)
    config: dict
    user: dict     # the authenticated user row ({"id": ..., "name": ...})


@dataclass
class Result:
    """What a handler returns: a user-facing message plus metadata."""
    message: str
    task_id: int | None = None
    ok: bool = True


def public(parsed: dict) -> dict:
    """Strip internal keys (prefixed with _) before logging parsed JSON."""
    return {k: v for k, v in parsed.items() if not k.startswith("_") and v is not None}
