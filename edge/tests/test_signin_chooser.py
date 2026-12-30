"""The MCP sign-in chooser: GitHub or a key, ending in an ordinary OAuth code."""
from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from coincurve import PrivateKey
from fastapi.testclient import TestClient

from app import main
from app.auth import decode_token
from app.config import settings
from test_keys import EMC, EMC_ID, Node, evm_address, personal_sign, store
from test_signin_funnel import CLIENT, PARAMS, provider


@pytest.fixture
def flow(monkeypatch):
    monkeypatch.setattr(settings, "key_login_enabled", True)
    p, s, node = provider(), store(), Node()
    monkeypatch.setattr(main, "mcp_oauth", p)
    main.app.dependency_overrides[main.get_challenges] = lambda: s
    main.app.dependency_overrides[main.get_adapter] = lambda: node
    yield p, s, node, TestClient(main.app, follow_redirects=False)
    main.app.dependency_overrides.clear()


async def start(p) -> str:
    await p.register_client(CLIENT)
    url = await p.authorize(CLIENT, PARAMS)
    assert url.startswith(f"{settings.public_url}/auth/signin?state=")
    return parse_qs(urlsplit(url).query)["state"][0]


async def test_evm_sign_in_through_the_chooser_ends_in_tokens(flow, monkeypatch):
    p, s, node, c = flow
    state = await start(p)

    page = c.get("/auth/signin", params={"state": state})
    assert page.status_code == 200 and f"https://github.com/login/oauth/authorize?state={state}" in page.text
    assert page.headers["cache-control"] == "no-store" and page.headers["x-frame-options"] == "DENY"

    key = PrivateKey()
    addr = evm_address(key)
    page = c.post("/auth/signin/key", data={"state": state, "account": addr.lower()})
    assert page.status_code == 200
    message = await s.peek(f"key:eip155:0:{addr}")
    assert message.split("\n")[1] == addr and f'data-address="{addr}"' in page.text

    done = c.post("/auth/signin/key/verify",
                  data={"state": state, "account": f"eip155:0:{addr}", "signature": personal_sign(key, message)})
    assert done.status_code == 303
    back = urlsplit(done.headers["location"])
    assert back.netloc == "client.example" and parse_qs(back.query)["state"] == ["s1"]

    ac = await p.load_authorization_code(CLIENT, parse_qs(back.query)["code"][0])
    assert ac.subject == f"key:eip155:0:{addr}"
    tokens = await p.exchange_authorization_code(CLIENT, ac)
    who = decode_token(tokens.access_token)
    assert who.root == f"ai:key:eip155:0:{addr}" and who.login == addr
    assert p._stats.steps == ["client_registered", "authorize_started", "key_ok", "token_issued"]

    rt = await p.load_refresh_token(CLIENT, tokens.refresh_token)
    again = await p.exchange_refresh_token(CLIENT, rt, [])
    assert decode_token(again.access_token).subject == who.subject

    # Switched off, refreshing stops too, and the access token is no longer one.
    monkeypatch.setattr(settings, "key_login_enabled", False)
    with pytest.raises(ValueError):
        await p.exchange_refresh_token(CLIENT, await p.load_refresh_token(CLIENT, again.refresh_token), [])
    assert await p.load_access_token(again.access_token) is None


async def test_a_wrong_signature_shows_the_same_text_again(flow):
    p, s, node, c = flow
    state = await start(p)
    key = PrivateKey()
    addr = evm_address(key)
    c.post("/auth/signin/key", data={"state": state, "account": addr})
    message = await s.peek(f"key:eip155:0:{addr}")
    bad = c.post("/auth/signin/key/verify",
                 data={"state": state, "account": addr, "signature": personal_sign(PrivateKey(), message)})
    assert bad.status_code == 401 and "does not match" in bad.text
    assert await s.peek(f"key:eip155:0:{addr}") == message  # still signable
    ok = c.post("/auth/signin/key/verify",
                data={"state": state, "account": addr, "signature": personal_sign(key, message)})
    assert ok.status_code == 303


async def test_emercoin_signatures_over_crlf_text_are_accepted(flow):
    p, s, node, c = flow
    state = await start(p)
    c.post("/auth/signin/key", data={"state": state, "account": EMC})
    message = await s.peek(f"key:{EMC_ID}")

    class CrlfNode:
        calls = []

        async def verify(self, address, signature, msg):
            self.calls.append(msg)
            return msg == message.replace("\n", "\r\n")

    main.app.dependency_overrides[main.get_adapter] = lambda: CrlfNode()
    done = c.post("/auth/signin/key/verify", data={"state": state, "account": EMC, "signature": " sig\n"})
    assert done.status_code == 303
    assert CrlfNode.calls == [message, message.replace("\n", "\r\n")]


async def test_bad_input_and_stale_states(flow):
    p, s, node, c = flow
    state = await start(p)
    page = c.post("/auth/signin/key", data={"state": state, "account": "not-an-address"})
    assert page.status_code == 400 and "not an Emercoin address" in page.text
    assert 'value="not-an-address"' in page.text  # the field keeps what was typed

    gone = c.post("/auth/signin/key/verify", data={"state": state, "account": EMC, "signature": "x"})
    assert gone.status_code == 401 and "expired" in gone.text  # no challenge was issued

    for r in (c.get("/auth/signin", params={"state": "nope"}),
              c.post("/auth/signin/key", data={"state": "nope", "account": EMC})):
        assert r.status_code == 400 and "Start the sign-in again" in r.text


async def test_switched_off_the_client_goes_straight_to_github(flow, monkeypatch):
    p, s, node, c = flow
    monkeypatch.setattr(settings, "key_login_enabled", False)
    await p.register_client(CLIENT)
    assert (await p.authorize(CLIENT, PARAMS)).startswith("https://github.com/login/oauth/authorize")
    assert c.get("/auth/signin", params={"state": "x"}).status_code == 404


async def test_github_codes_and_refresh_records_keep_their_shape(flow):
    p, s, node, c = flow
    state = await start(p)
    back = urlsplit(await p.complete_github("ghcode", state))
    assert parse_qs(back.query)["state"] == ["s1"]
    ac = await p.load_authorization_code(CLIENT, parse_qs(back.query)["code"][0])
    assert ac.subject == "7"
    tokens = await p.exchange_authorization_code(CLIENT, ac)
    record = json.loads(p._redis.d[f"oauth:rt:{tokens.refresh_token}"])
    assert record["github_id"] == 7 and "subject" not in record  # what a rollback reads
    assert decode_token(tokens.access_token).subject == "gh:7"
