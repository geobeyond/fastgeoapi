"""Settings that hold a comma-separated list."""

from __future__ import annotations

import pytest

from fastgeoapi.config.app import split_comma_separated


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Location,ETag", ["Location", "ETag"]),
        (" Location , X-Custom ", ["Location", "X-Custom"]),
        ("a,,b,", ["a", "b"]),
        (" , ,", []),
        ("", []),
        (None, []),
    ],
)
def test_split_comma_separated_keeps_the_non_empty_items_in_order(value, expected):
    """Spaces around an item go, empty items are dropped, order is kept."""
    assert split_comma_separated(value) == expected
