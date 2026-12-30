"""Short-lived challenge nonces for agent signature login (stored in Redis)."""
from __future__ import annotations

import secrets

import redis.asyncio as redis


class ChallengeStore:
    def __init__(self, url: str, ttl_seconds: int = 300) -> None:
        self._redis = redis.from_url(url, decode_responses=True)
        self._ttl = ttl_seconds

    async def issue(self, subject: str) -> str:
        """The subject's live nonce, or a fresh one. Never replaces a live nonce:
        the route is open, and replacing would let anyone lock a github_id out of
        signature login by asking for a new challenge before it could answer."""
        nonce = secrets.token_hex(16)
        if await self._redis.set(f"chal:{subject}", nonce, ex=self._ttl, nx=True):
            return nonce
        return await self._redis.get(f"chal:{subject}") or nonce

    async def issue_text(self, subject: str, build) -> str:
        """Like `issue`, but what is stored and signed is `build(nonce)` — the
        whole sign-in message, whose timestamps must not change on a re-ask."""
        text = build(secrets.token_hex(16))
        if await self._redis.set(f"chal:{subject}", text, ex=self._ttl, nx=True):
            return text
        return await self._redis.get(f"chal:{subject}") or text

    @property
    def ttl(self) -> int:
        return self._ttl

    async def peek(self, subject: str) -> str | None:
        """The live nonce, left in place: it is spent only by a valid signature."""
        return await self._redis.get(f"chal:{subject}")

    async def consume(self, subject: str) -> str | None:
        """Atomically fetch and delete the nonce (single use)."""
        return await self._redis.getdel(f"chal:{subject}")

    async def aclose(self) -> None:
        await self._redis.aclose()
