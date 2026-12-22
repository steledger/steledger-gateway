"""Signature-login nonce handling and the content-hash shape (audit 2026-12-22)."""
from __future__ import annotations

import pytest

from app.challenge import ChallengeStore
from app.errors import AgentError
from app.names import mem_name


class Redis:
    def __init__(self):
        self.d = {}

    async def set(self, k, v, ex=None, nx=False):
        if nx and k in self.d:
            return None
        self.d[k] = v
        return True

    async def get(self, k):
        return self.d.get(k)

    async def getdel(self, k):
        return self.d.pop(k, None)


def store():
    s = ChallengeStore.__new__(ChallengeStore)
    s._redis, s._ttl = Redis(), 300
    return s


async def test_asking_again_does_not_replace_a_live_nonce():
    s = store()
    first = await s.issue("42")
    assert await s.issue("42") == first  # an outsider cannot invalidate the owner's nonce
    assert await s.issue("43") != first


async def test_a_nonce_survives_peeking_and_is_spent_once():
    s = store()
    n = await s.issue("42")
    assert await s.peek("42") == n and await s.peek("42") == n
    assert await s.consume("42") == n
    assert await s.consume("42") is None and await s.peek("42") is None


@pytest.mark.parametrize("bad", ["a" * 40 + "\n", "a" * 40 + " ", "a" * 31, "a" * 129, "a:" + "b" * 40, ""])
def test_content_hash_must_match_in_full(bad):
    with pytest.raises(AgentError):
        mem_name(1, bad)


def test_a_normal_hash_passes():
    h = "19f4d28b9ef79c22d132cc252f2a2fef02c94c7b91f9c1460990499b522d123b"
    assert mem_name(3772563, h) == f"ai:gh:3772563:mem:{h}"


async def _login(record):
    """agent_login with a good signature and the given on-chain identity record."""
    from app import main

    class Adapter:
        async def verify(self, *a):
            return True

        async def get_identity(self, name):
            return record

    s = store()
    await s.issue("42")
    req = main.AgentLoginRequest(github_id=42, address="EdAddr", signature="sig")
    return await main.agent_login(req, adapter=Adapter(), challenges=s)


async def test_an_expired_identity_does_not_sign_in():
    from fastapi import HTTPException

    value = '{"github_id":42,"github_login":"x","address":"EdAddr"}'
    ok = await _login({"value": value})
    assert ok.github_id == 42
    with pytest.raises(HTTPException) as cm:
        await _login({"value": value, "expired": True})
    assert cm.value.status_code == 404
