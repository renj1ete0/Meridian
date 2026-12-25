"""Which database errors are the client's input and which are the server's (`B-282`).

The handler turns the first kind into a 422. The second must stay a 500: a server bug
reported as "your input was wrong" would never be looked at.
"""

from __future__ import annotations

import pytest
from sqlalchemy.exc import DBAPIError

from api.refusals import refused_input


def wrapped(message: str) -> DBAPIError:
    """A DBAPIError the way SQLAlchemy raises one: the driver's error as `orig`, with a cause."""
    driver = Exception(f"invalid input for query argument $1: {message}")
    try:
        try:
            raise OverflowError(message)
        except OverflowError as cause:
            raise driver from cause
    except Exception as exc:
        return DBAPIError("SELECT 1", {}, exc)


@pytest.mark.parametrize("width", ["int16", "int32", "int64"])
def test_an_integer_out_of_range_is_the_clients(width) -> None:
    assert refused_input(wrapped(f"value out of {width} range")) is not None


def test_a_nul_byte_is_the_clients() -> None:
    error = DBAPIError("INSERT", {}, Exception('invalid byte sequence for encoding "UTF8": 0x00'))
    assert "NUL" in (refused_input(error) or "")


@pytest.mark.parametrize(
    "message",
    [
        "division by zero",
        'relation "nowhere" does not exist',
        'invalid byte sequence for encoding "UTF8": 0xc3 0x28',
        "deadlock detected",
    ],
)
def test_anything_else_stays_the_servers(message) -> None:
    assert refused_input(DBAPIError("SELECT 1", {}, Exception(message))) is None


def test_a_cycle_in_the_chain_ends() -> None:
    head, first, second = Exception("head"), Exception("first"), Exception("second")
    head.__cause__ = first
    first.__cause__, second.__cause__ = second, first
    assert refused_input(head) is None
