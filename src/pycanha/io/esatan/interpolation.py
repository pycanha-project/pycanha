"""Interpolation calls in the expressions of a ``.d`` file, as calls of tables.

``INTRP1(x, A, N)`` and ``NODFN1(Tn, A, N)`` interpolate the pairs of the array
``A(2, n)`` at ``x``, and ``CNDFN1(Tn1, Tn2, A, N)`` at the mean of the two
temperatures. ``N`` is the order of the interpolation (1 is linear), and the
nearest value is taken outside the data.

A linear table of the model gives the same values, and a formula calls it as
``A(x)``. :class:`~pycanha.io.esatan_reader.ESATANReader` adds the tables, under
the names of their arrays; this module rewrites the calls.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["InterpolationError", "calls_as_tables"]

# The functions read, with their number of arguments.
_FUNCTIONS: Final[dict[str, int]] = {"INTRP1": 3, "NODFN1": 3, "CNDFN1": 4}

_CALL_RE = re.compile(rf"\b({'|'.join(_FUNCTIONS)})\s*\(", re.IGNORECASE)


class InterpolationError(ValueError):
    """An interpolation call that no table of the model can stand for."""


def calls_as_tables(expr: str) -> str:
    """``expr`` with each interpolation call written as the call of a table.

    The arguments are rewritten too, so a call may stand inside another one.
    """
    parts: list[str] = []
    position = 0
    while (match := _CALL_RE.search(expr, position)) is not None:
        arguments, end = _arguments(expr, match.end())
        parts.append(expr[position : match.start()])
        parts.append(_table_call(match.group(1).upper(), arguments))
        position = end
    parts.append(expr[position:])
    return "".join(parts)


def _table_call(function: str, arguments: list[str]) -> str:
    if len(arguments) != _FUNCTIONS[function]:
        msg = f"{function} takes {_FUNCTIONS[function]} arguments, not {len(arguments)}"
        raise InterpolationError(msg)
    *values, table, order = arguments
    if order != "1":
        msg = f"{function} of order {order} is not supported, only of order 1 (linear)"
        raise InterpolationError(msg)
    points = [calls_as_tables(value) for value in values]
    if function == "CNDFN1":
        return f"{table}((({points[0]}) + ({points[1]})) / 2.0)"
    return f"{table}({points[0]})"


def _arguments(expr: str, start: int) -> tuple[list[str], int]:
    """The arguments of the call whose list begins at ``start``, and where the call ends."""
    arguments: list[str] = []
    depth = 0
    first = start
    for index in range(start, len(expr)):
        char = expr[index]
        if char == "(":
            depth += 1
        elif char == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and char in ",)":
            arguments.append(expr[first:index].strip())
            first = index + 1
            if char == ")":
                return arguments, index + 1
    msg = f"unbalanced parentheses in {expr!r}"
    raise InterpolationError(msg)
