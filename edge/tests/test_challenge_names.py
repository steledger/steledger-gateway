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
        mem_name("ai:gh:1", bad)


def test_a_normal_hash_passes():
    h = "19f4d28b9ef79c22d132cc252f2a2fef02c94c7b91f9c1460990499b522d123b"
    assert mem_name("ai:gh:3772563", h) == f"ai:gh:3772563:mem:{h}"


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


def test_metadata_over_3_kib_is_refused_before_anything_is_spent():
    from app.names import MAX_METADATA_BYTES, check_metadata

    check_metadata({})
    check_metadata(None)
    check_metadata({"k": "x" * (MAX_METADATA_BYTES - 10)})
    with pytest.raises(AgentError) as cm:
        check_metadata({"k": "x" * MAX_METADATA_BYTES})
    assert cm.value.detail["error"] == "metadata_too_large"
    with pytest.raises(AgentError):
        check_metadata({"k": "я" * 2000})  # counted in bytes, not characters


def test_mcp_tokens_are_short_lived_others_are_not():
    import jwt as pyjwt
    from app.auth import issue_jwt
    from app.config import settings

    def life(t):
        d = pyjwt.decode(t, settings.jwt_secret, algorithms=["HS256"])
        return d["exp"] - d["iat"]

    assert life(issue_jwt(1, "x")) == settings.jwt_ttl_seconds
    assert life(issue_jwt(1, "x", ttl_seconds=settings.mcp_jwt_ttl_seconds)) == 86400
