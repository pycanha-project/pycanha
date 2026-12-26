"""Narrowing for lookups that return ``None`` when nothing is found."""

from __future__ import annotations


def found[T](value: T | None) -> T:
    """``value``, which the test expects to exist."""
    assert value is not None
    return value
