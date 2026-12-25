"""Database errors that are the client's input, not the server's fault (`B-282`).

Shared by the HTTP app, which answers them with a 422, and the MCP tools, which answer with
a refusal the client can read. See docs/features/api-and-access.md#failure-modes-and-traps.
"""

from __future__ import annotations

#: What the driver says about input no column can store, matched in the exception chain.
_REFUSED_INPUT = (
    ("out of int16 range", "A number is out of range for its field."),
    ("out of int32 range", "A number is out of range for its field."),
    ("out of int64 range", "A number is out of range: ids and counts fit in 64 bits."),
    (
        'invalid byte sequence for encoding "UTF8": 0x00',
        "Text cannot contain a NUL character (\\u0000).",
    ),
)


def refused_input(exc: BaseException) -> str | None:
    """Why the database refused a request's input, or None when the error is the server's.

    Two kinds only: an integer past int64, and a NUL byte in text, which validation passes and
    Postgres cannot store. Either is the client's mistake and was a 500 (`B-282`).
    """
    visited: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        for needle, reason in _REFUSED_INPUT:
            if needle in str(current):
                return reason
        current = current.__cause__ or getattr(current, "orig", None)
    return None
