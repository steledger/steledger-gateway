"""A record name must never reshape the adapter URL (path traversal, 2026-12-22)."""
from __future__ import annotations

import pytest

from app.client import AdapterError, _name_path


@pytest.mark.parametrize("name", [
    "x/../../wallet/balance", "..", "a/./b", "../info", "x/..", "", "a\nb", "a\x00b", "a\x7fb",
])
def test_unsafe_names_are_refused(name):
    with pytest.raises(AdapterError) as e:
        _name_path(name)
    assert e.value.status_code == 404


@pytest.mark.parametrize("name,expected", [
    ("ai:gh:3772563", "ai:gh:3772563"),
    ("ai:gh:3772563:mem:19f4d28b9ef79c22d132cc252f2a2fef02c94c7b91f9c1460990499b522d123b",
     "ai:gh:3772563:mem:19f4d28b9ef79c22d132cc252f2a2fef02c94c7b91f9c1460990499b522d123b"),
    ("dns:example.com", "dns:example.com"),
    ("a/b", "a/b"),
    ("a b", "a%20b"),
    # characters that would end or reshape a path are encoded, so the adapter
    # decodes back to exactly this name instead of misreading it
    ("a?b", "a%3Fb"), ("a#b", "a%23b"), ("a\\b", "a%5Cb"), ("a%2e%2e/b", "a%252e%252e/b"),
])
def test_normal_names_pass(name, expected):
    assert _name_path(name) == expected
