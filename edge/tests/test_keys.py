"""Sign-in with a key (keys.py): account forms, signatures, sessions, limits."""
from __future__ import annotations

import os

import pytest
import redis.asyncio as redis
from coincurve import PrivateKey
from fastapi import HTTPException

from app import keys, main, names
from app.auth import Principal, decode_token, issue_key_jwt
from app.challenge import ChallengeStore
from app.config import settings
from app.errors import AgentError
from app.ratelimit import RateLimiter

EMC = "EVfAn1J4ZxodpN1bHMYT4Wc9GvFfVh2MjV"  # shape only: the node does the checking
EMC_ID = f"{keys.EMERCOIN_CHAIN}:{EMC}"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "key_login_enabled", True)


# --- account forms -----------------------------------------------------------

def test_published_eip55_vectors():
    for a in ("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359",
              "0xdbF03B407c01E7cD3CBea99509d93f8DDDC8C6FB", "0xD1220A0cf47c7B9Be7A2E6BA89F429762e7b9aDb"):
        assert keys.evm_checksum(a.lower()) == a


def test_one_evm_key_is_one_account_on_every_chain_and_in_any_case():
    canonical = "eip155:0:0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"
    for raw in ("0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed", "0x5AAEB6053F3E94C9B9A09F33669435E7EF1BEAED",
                "eip155:1:0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",
                "eip155:137:0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed", canonical):
        assert keys.parse_account(raw).caip10 == canonical


EMC_BECH32 = "em1qkfpqms4lkcap7850nk73qek78dgt63dgh2whd8"  # made by a node, 2026-12-30


def test_emercoin_accounts():
    assert keys.parse_account(EMC).caip10 == EMC_ID
    assert keys.parse_account(EMC_ID).subject == f"key:{EMC_ID}"
    for raw in (EMC_BECH32, EMC_BECH32.upper(), f"{keys.EMERCOIN_CHAIN}:{EMC_BECH32}"):
        assert keys.parse_account(raw).caip10 == f"{keys.EMERCOIN_CHAIN}:{EMC_BECH32}"


@pytest.mark.parametrize("bad", [
    "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAeD",  # checksum typo
    "0x5aaeb6053f3e94c9b9a09f33669435e7ef1bea",  # short
    "bip122:000000000019d6689c085ae165831e93:1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa",  # Bitcoin
    "eip155:x:0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed",
    "em1qxyz", "eVfAn1J4ZxodpN1bHMYT4Wc9GvFfVh2MjV", "", "gh:1",
    "eG4AP1oeYbb58WTthw5PiMbEfb3EbikmXw",  # P2SH: the node cannot sign with it
    "em1pkfpqms4lkcap7850nk73qek78dgt63dgh2whd8", "Em1qkfpqms4lkcap7850nk73qek78dgt63dgh2whd8",
    EMC + ":mem:" + "a" * 64,
])
def test_other_strings_are_refused(bad):
    with pytest.raises(AgentError) as cm:
        keys.parse_account(bad)
    assert cm.value.detail["error"] == "invalid_account"


def test_key_subjects_are_valid_principals_and_root_the_records():
    for raw in (EMC, EMC_BECH32, "0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed"):
        acct = keys.parse_account(raw)
        p = Principal(acct.subject, acct.address)
        assert p.provider == "key" and p.github_id is None
        assert p.root == f"ai:key:{acct.caip10}"
        assert len(names.mem_name(p.root, "a" * 128)) < 512  # MAX_NAME_LENGTH on the node
    for bad in ("key:eip155:1:0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", "key:" + EMC, "key:"):
        with pytest.raises(ValueError):
            Principal(bad, "x")


def test_record_values_name_their_owner():
    gh = Principal.github(7, "octo")
    k = Principal(f"key:{EMC_ID}", EMC)
    assert names.identity_value(gh, "EAddr", {}) == {
        "github_id": 7, "github_login": "octo", "address": "EAddr", "metadata": {}}
    assert names.identity_value(k, "EAddr", {"a": 1}) == {
        "subject": f"key:{EMC_ID}", "address": "EAddr", "metadata": {"a": 1}}
    assert names.mem_value(gh, "h", None) == {"github_id": 7, "content_hash": "h", "metadata": {}}
    assert names.mem_value(k, "h", {}) == {"subject": f"key:{EMC_ID}", "content_hash": "h", "metadata": {}}


# --- signatures --------------------------------------------------------------

def personal_sign(key: PrivateKey, message: str) -> str:
    data = message.encode()
    digest = keys.keccak256(b"\x19Ethereum Signed Message:\n" + str(len(data)).encode() + data)
    sig = key.sign_recoverable(digest, hasher=None)
    return "0x" + (sig[:64] + bytes([sig[64] + 27])).hex()


def evm_address(key: PrivateKey) -> str:
    return keys.evm_checksum("0x" + keys.keccak256(key.public_key.format(compressed=False)[1:])[-20:].hex())


def test_published_personal_sign_vector():
    sig = ("0xe6ca9bba58c88611fad66a6ce8f996908195593807c4b38bd528d2cff09d4eb3"
           "3e5bfbbf4d3e39b1a2fd816a7680c19ebebaf3a141b239934ad43cb33fcec8ce1c")
    assert keys.recover_evm("I♥SF", sig) == "0x5ce9454909639D2D17A3F753ce7d93fa0b9aB12E"


@pytest.mark.parametrize("bad", ["", "0x", "zz" * 65, "00" * 64, "00" * 64 + "05", "00" * 66])
def test_malformed_evm_signatures_recover_nothing(bad):
    assert keys.recover_evm("hello", bad) is None


def test_the_evm_message_is_eip4361():
    acct = keys.parse_account("0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed")
    lines = keys.sign_in_message(acct, "api.example", "https://api.example", "abcd1234ef", 0, 300).split("\n")
    assert lines[0] == "api.example wants you to sign in with your Ethereum account:"
    assert lines[1] == acct.address and lines[2] == "" and lines[4] == ""
    assert lines[5:] == [
        "URI: https://api.example", "Version: 1", "Chain ID: 1", "Nonce: abcd1234ef",
        "Issued At: 1970-01-01T00:00:00Z", "Expiration Time: 1970-01-01T00:05:00Z",
    ]


# --- the sign-in routes ------------------------------------------------------

class FakeRedis:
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


def store() -> ChallengeStore:
    s = ChallengeStore.__new__(ChallengeStore)
    s._redis, s._ttl = FakeRedis(), 300
    return s


class Node:
    def __init__(self, valid=True):
        self.valid, self.calls = valid, []

    async def verify(self, address, signature, message):
        self.calls.append((address, signature, message))
        return self.valid


async def test_evm_sign_in_end_to_end():
    key, s = PrivateKey(), store()
    addr = evm_address(key)
    ch = await main.key_challenge(main.KeyChallengeRequest(account=addr.lower()), challenges=s)
    assert ch.account == f"eip155:0:{addr}" and addr in ch.message
    again = await main.key_challenge(main.KeyChallengeRequest(account=addr), challenges=s)
    assert again.message == ch.message  # asking again cannot replace a live challenge

    node = Node()
    tok = await main.key_login(
        main.KeyLoginRequest(account=f"eip155:8453:{addr}", signature=personal_sign(key, ch.message)),
        adapter=node, challenges=s,
    )
    assert tok.subject == f"key:eip155:0:{addr}" and tok.root == f"ai:key:eip155:0:{addr}"
    assert node.calls == []  # EVM is verified here, not by the node
    p = decode_token(tok.access_token)
    assert p.subject == tok.subject and p.root == tok.root and p.login == addr

    with pytest.raises(HTTPException) as cm:  # single use
        await main.key_login(
            main.KeyLoginRequest(account=addr, signature=personal_sign(key, ch.message)),
            adapter=node, challenges=s,
        )
    assert cm.value.status_code == 401


async def test_a_signature_from_another_key_fails_and_keeps_the_challenge():
    key, other, s = PrivateKey(), PrivateKey(), store()
    addr = evm_address(key)
    ch = await main.key_challenge(main.KeyChallengeRequest(account=addr), challenges=s)
    with pytest.raises(HTTPException) as cm:
        await main.key_login(
            main.KeyLoginRequest(account=addr, signature=personal_sign(other, ch.message)),
            adapter=Node(), challenges=s,
        )
    assert cm.value.status_code == 401
    ok = await main.key_login(
        main.KeyLoginRequest(account=addr, signature=personal_sign(key, ch.message)),
        adapter=Node(), challenges=s,
    )
    assert ok.subject.endswith(addr)


async def test_emercoin_sign_in_is_verified_by_the_node():
    s = store()
    ch = await main.key_challenge(main.KeyChallengeRequest(account=EMC), challenges=s)
    assert "sign in with your Emercoin account:\n" + EMC in ch.message
    assert "Chain ID: 00000000bcccd459d036a588d1008fce" in ch.message
    with pytest.raises(HTTPException):
        await main.key_login(main.KeyLoginRequest(account=EMC, signature="b64"),
                             adapter=Node(valid=False), challenges=s)
    node = Node()
    tok = await main.key_login(main.KeyLoginRequest(account=EMC_ID, signature="b64"),
                               adapter=node, challenges=s)
    assert node.calls == [(EMC, "b64", ch.message)]
    assert tok.subject == f"key:{EMC_ID}"


async def test_switched_off_it_refuses_and_ends_its_sessions(monkeypatch):
    token = issue_key_jwt(f"key:{EMC_ID}", EMC)
    assert decode_token(token) is not None
    monkeypatch.setattr(settings, "key_login_enabled", False)
    assert decode_token(token) is None
    for call in (main.key_challenge(main.KeyChallengeRequest(account=EMC), challenges=store()),
                 main.key_login(main.KeyLoginRequest(account=EMC, signature="x"),
                                adapter=Node(), challenges=store())):
        with pytest.raises(AgentError) as cm:
            await call
        assert cm.value.status_code == 404 and cm.value.detail["error"] == "key_login_disabled"


async def test_mcp_refuses_key_tokens_while_switched_off(monkeypatch):
    from app.oauth_provider import GitHubOAuthProvider

    token = issue_key_jwt(f"key:{EMC_ID}", EMC)
    provider = GitHubOAuthProvider.__new__(GitHubOAuthProvider)
    assert (await provider.load_access_token(token)).subject == f"key:{EMC_ID}"
    monkeypatch.setattr(settings, "key_login_enabled", False)
    assert await provider.load_access_token(token) is None


async def test_key_accounts_cannot_transfer_yet():
    from app import transfer

    with pytest.raises(AgentError) as cm:
        await transfer.transfer(Principal(f"key:{EMC_ID}", EMC), EMC, None, True, True,
                                None, None, None)
    assert cm.value.detail["error"] == "transfer_unavailable"


# --- write limits ------------------------------------------------------------

URL = os.environ.get("EDGE_TEST_REDIS_URL")
needs_redis = pytest.mark.skipif(not URL, reason="EDGE_TEST_REDIS_URL not set")


@pytest.fixture
async def rl(monkeypatch):
    for k, v in {"free_tier_writes_per_min": 100, "free_tier_writes_per_day": 100,
                 "global_writes_per_day": 100, "key_writes_per_min": 2,
                 "key_writes_per_day": 3, "key_pool_writes_per_day": 4}.items():
        monkeypatch.setattr(settings, k, v)
    r = redis.from_url(URL)
    await r.flushdb()
    limiter = RateLimiter(URL)
    yield limiter
    await limiter.aclose()
    await r.flushdb()
    await r.aclose()


def key_principal() -> Principal:
    return Principal(f"key:eip155:0:{evm_address(PrivateKey())}", "x")


@needs_redis
async def test_key_accounts_write_under_their_own_limits_and_pool(rl):
    a, b, c = key_principal(), key_principal(), key_principal()
    assert await rl.admit_write(a) == {"writes_left_this_minute": 1, "writes_left_today": 2}
    await rl.admit_write(a)
    with pytest.raises(HTTPException) as cm:
        await rl.admit_write(a)
    assert cm.value.detail["error"] == "rate_limited" and "key accounts allow" in cm.value.detail["message"]

    await rl.admit_write(b, 2)  # the pool (4) is now full
    with pytest.raises(HTTPException) as cm:
        await rl.admit_write(c)
    assert cm.value.status_code == 503 and cm.value.detail["error"] == "key_capacity"

    # GitHub accounts are outside the pool, and keys need no account age.
    await rl.admit_write(Principal.github(1, "u", created=None))
    assert await rl.remaining(c) == {"writes_left_this_minute": 2, "writes_left_today": 3}
