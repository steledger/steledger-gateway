"""Write admission against a real Redis — the Lua script is the part worth testing.

    docker run -d --rm -p 6390:6379 redis:7
    EDGE_TEST_REDIS_URL=redis://localhost:6390/15 EDGE_JWT_SECRET=$(printf 'x%.0s' {1..40}) \
        python -m pytest edge/tests

Skipped without EDGE_TEST_REDIS_URL. The database it points at is flushed.
"""
from __future__ import annotations

import os
import time

import pytest
import redis.asyncio as redis
from fastapi import HTTPException

from app.auth import Principal, decode_token, issue_jwt
from app.config import settings
from app.github import parse_created
from app.ratelimit import DAY, RateLimiter

URL = os.environ.get("EDGE_TEST_REDIS_URL")
needs_redis = pytest.mark.skipif(not URL, reason="EDGE_TEST_REDIS_URL not set")

OLD = int(time.time()) - 400 * DAY


def who(gid: int, created: int | None = OLD) -> Principal:
    return Principal.github(gid, f"u{gid}", created=created)


@pytest.fixture
async def rl(monkeypatch):
    monkeypatch.setattr(settings, "free_tier_writes_per_min", 3)
    monkeypatch.setattr(settings, "free_tier_writes_per_day", 5)
    monkeypatch.setattr(settings, "global_writes_per_day", 8)
    monkeypatch.setattr(settings, "min_account_age_days", 30)
    r = redis.from_url(URL)
    await r.flushdb()
    limiter = RateLimiter(URL)
    yield limiter
    await limiter.aclose()
    await r.flushdb()
    await r.aclose()


async def zcard(key: str) -> int:
    r = redis.from_url(URL)
    try:
        return await r.zcard(key)
    finally:
        await r.aclose()


async def refused(coro) -> HTTPException:
    with pytest.raises(HTTPException) as exc:
        await coro
    return exc.value


@needs_redis
async def test_minute_limit_refuses_without_consuming_the_day(rl):
    for _ in range(3):
        await rl.admit_write(who(1))
    exc = await refused(rl.admit_write(who(1)))
    assert exc.status_code == 429 and exc.detail["error"] == "rate_limited"
    assert await zcard("rl:nvs:day:1") == 3
    assert await zcard("rl:nvs:day:all") == 3


@needs_redis
async def test_daily_limit_per_account(rl, monkeypatch):
    monkeypatch.setattr(settings, "free_tier_writes_per_min", 100)
    await rl.admit_write(who(1), 5)
    exc = await refused(rl.admit_write(who(1)))
    assert exc.status_code == 429 and exc.detail["error"] == "daily_limit"
    await rl.admit_write(who(2))  # another account is unaffected


@needs_redis
async def test_batch_counts_every_record(rl, monkeypatch):
    monkeypatch.setattr(settings, "free_tier_writes_per_min", 100)
    await rl.admit_write(who(1), 4)
    exc = await refused(rl.admit_write(who(1), 2))  # 4 + 2 > 5
    assert exc.status_code == 429
    await rl.admit_write(who(1), 1)  # exactly at the cap is fine


@needs_redis
async def test_global_ceiling_is_shared_and_refuses_with_503(rl, monkeypatch):
    monkeypatch.setattr(settings, "free_tier_writes_per_min", 100)
    await rl.admit_write(who(1), 5)
    await rl.admit_write(who(2), 3)  # 8 total: the ceiling
    exc = await refused(rl.admit_write(who(3)))
    assert exc.status_code == 503 and exc.detail["error"] == "service_capacity"
    assert exc.headers["Retry-After"]
    # the refused write took nothing from the account's own windows
    assert await zcard("rl:nvs:3") == 0
    assert await zcard("rl:nvs:day:3") == 0


@needs_redis
async def test_window_slides(rl, monkeypatch):
    await rl.admit_write(who(1), 3)
    later = time.time() + 61
    monkeypatch.setattr("app.ratelimit.time.time", lambda: later)
    await rl.admit_write(who(1))  # the minute window has emptied


@needs_redis
async def test_account_age(rl):
    now = int(time.time())
    exc = await refused(rl.admit_write(who(1, created=now - 29 * DAY)))
    assert exc.status_code == 403 and exc.detail["error"] == "account_too_new"
    assert exc.detail["retry_after"] > 0
    assert await zcard("rl:nvs:day:all") == 0  # refused before any window
    await rl.admit_write(who(2, created=now - 31 * DAY))
    await rl.admit_write(who(3, created=None))  # a GitHub token from before the claim


def test_created_claim_round_trips():
    tok = issue_jwt(7, "seven", github_created=1_300_000_000)
    assert decode_token(tok).account_created == 1_300_000_000
    assert decode_token(issue_jwt(7, "seven")).account_created is None


def test_parse_created():
    assert parse_created("2011-01-25T18:44:36Z") == 1295981076
    assert parse_created(None) is None
    assert parse_created("garbage") is None


@needs_redis
async def test_admission_reports_what_is_left(rl):
    quota = await rl.admit_write(who(1), 2)
    assert quota == {"writes_left_this_minute": 1, "writes_left_today": 3}
    assert await rl.remaining(who(1)) == quota  # the read-only view agrees
    assert await rl.remaining(who(2)) == {"writes_left_this_minute": 3, "writes_left_today": 5}


@needs_redis
async def test_remaining_names_the_day_a_young_account_can_write(rl):
    quota = await rl.remaining(who(1, created=int(time.time()) - DAY))
    assert quota["writes_open_on"]


def test_tokens_name_a_github_subject():
    p = decode_token(issue_jwt(7, "seven", github_created=1_300_000_000))
    assert (p.subject, p.provider, p.github_id, p.root) == ("gh:7", "gh", 7, "ai:gh:7")
    assert p.github_login == "seven" and not p.age_exempt
    # `sub` stays the bare id, so a rollback still reads tokens issued now
    import jwt
    assert jwt.decode(issue_jwt(7, "seven"), options={"verify_signature": False})["sub"] == "7"


def test_signature_login_tokens_are_marked():
    assert decode_token(issue_jwt(7, "seven", age_exempt=True)).age_exempt
    # the MCP path rebuilds the principal from the token's claims
    from app.auth import principal_from_payload
    assert principal_from_payload({"sub": "7", "login": "s", "via": "sig"}).age_exempt


def test_subjects_are_validated():
    for bad in ("7", "gh:", "gh:7x", "gh:7:mem:x", "x:7"):
        with pytest.raises(ValueError):
            Principal(bad, "u")


@needs_redis
async def test_other_providers_need_an_account_age(rl, monkeypatch):
    import re
    monkeypatch.setattr("app.auth.SUBJECT", re.compile(r"^(gh:[0-9]+|test:[a-z]+)$"))
    exc = await refused(rl.admit_write(Principal("test:abc", "abc")))
    assert exc.status_code == 403 and exc.detail["error"] == "account_age_unknown"
    assert await zcard("rl:nvs:day:all") == 0
    await rl.admit_write(Principal("test:sig", "sig", age_exempt=True))
    await rl.admit_write(Principal("test:old", "old", account_created=OLD))
    assert await zcard("rl:nvs:test:old") == 1  # keyed by subject, apart from GitHub ids
