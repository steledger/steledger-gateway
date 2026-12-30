"""Steledger — edge (agent-facing IAM).

The single authorization boundary for AI agents: GitHub-rooted login, session
JWTs, challenge-response agent login, and per-tier rate limiting. It owns no node
access of its own — every chain operation is delegated over HTTP to the node
adapter. Agents use the chain as an identity + memory layer through this API.
"""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import keys, names, transfer, web
from .auth import Principal, current_principal, issue_jwt, issue_key_jwt, resolve_github_token
from .mcp_app import configure as mcp_configure
from .mcp_app import mcp as mcp_server
from .mcp_app import oauth_provider as mcp_oauth
from .mcp_app import streamable_app as mcp_streamable_app
from .challenge import ChallengeStore
from .client import AdapterClient, AdapterError
from .config import settings
from .github import GitHubOAuth
from .oauth_provider import StaleState
from .oauth_state import OAuthStateStore
from .ratelimit import RateLimiter
from .errors import INTERNAL_ERROR, AgentError, from_adapter
from .feedback import MAX_CHARS, MAX_CONTACT, Inbox
from .grant import FeeGrants
from .records import RecordLister, page
from .stats import Stats


# httpx logs every outbound request at INFO, so each call the edge makes to the
# adapter prints a line nobody reads. Keep the library quiet; edge.* loggers and
# uvicorn's access log carry what matters.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("edge")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.adapter = AdapterClient(settings.adapter_url, settings.adapter_key)
    app.state.ratelimiter = RateLimiter(settings.redis_url)
    app.state.challenges = ChallengeStore(settings.redis_url)
    app.state.github = GitHubOAuth(
        settings.github_client_id, settings.github_client_secret, settings.github_redirect_uri
    )
    app.state.oauth = OAuthStateStore(settings.redis_url)
    app.state.stats = Stats(settings.redis_url)
    app.state.inbox = Inbox(settings.redis_url)
    app.state.grants = FeeGrants(settings.redis_url)
    app.state.records = RecordLister(app.state.adapter, settings.redis_url)
    # Remote MCP (/mcp) reuses the same adapter + rate limiter + stats; its session
    # manager must run for the streamable-http transport to work.
    mcp_configure(
        app.state.adapter, app.state.ratelimiter, app.state.stats, app.state.github, app.state.records,
        app.state.inbox, app.state.grants,
    )
    async with mcp_server.session_manager.run():
        yield
    await app.state.adapter.aclose()
    await app.state.ratelimiter.aclose()
    await app.state.challenges.aclose()
    await app.state.github.aclose()
    await app.state.oauth.aclose()
    await app.state.stats.aclose()
    await app.state.inbox.aclose()
    await app.state.grants.aclose()
    await app.state.records.aclose()
    await mcp_oauth.aclose()


app = FastAPI(title="Steledger (edge)", version="0.0.1", lifespan=lifespan)


class _StripMcpSlash:
    """Serve `/mcp/` exactly as `/mcp`. Some MCP gateways (e.g. Smithery) POST to
    the trailing-slash form; the default 307 slash-redirect breaks the streamable
    HTTP session handshake (the gateway loops on it → 502). Rewrite the path before
    routing so both forms hit the transport with no redirect."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/mcp/":
            scope = dict(scope)
            scope["path"] = "/mcp"
            raw = scope.get("raw_path")
            if raw:
                scope["raw_path"] = raw.split(b"?", 1)[0].rstrip(b"/") or b"/mcp"
        await self.app(scope, receive, send)


app.add_middleware(_StripMcpSlash)


async def _count_error(request: Request, code: str, detail: str | None = None) -> None:
    """Count a refusal on a matched API route; stray paths (scanners) are not ours."""
    route = request.scope.get("route")
    if route is None or not hasattr(request.app.state, "stats"):
        return
    await request.app.state.stats.record_error(
        f"{request.method} {route.path}", code, request.headers.get("user-agent", ""), detail
    )


def _as_sent(request: Request) -> str:
    """The path exactly as the client sent it, still percent-encoded, to reproduce a failure."""
    raw = request.scope.get("raw_path")
    return raw.decode("latin-1") if raw else request.url.path


@app.exception_handler(AdapterError)
async def _adapter_error(request: Request, exc: AdapterError) -> JSONResponse:
    err = from_adapter(exc)
    detail = None
    if err.status_code >= 500:  # the node or the adapter failed, not the caller
        detail = f"{_as_sent(request)} -> {exc.detail}"
        log.warning("%s %s: %s", request.method, err.detail["error"], detail)
    await _count_error(request, err.detail["error"], detail)
    return JSONResponse(status_code=err.status_code, content={"detail": err.detail}, headers=err.headers)


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = exc.detail
    await _count_error(request, detail["error"] if isinstance(detail, dict) and "error" in detail
                       else f"http_{exc.status_code}")
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def _invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    await _count_error(request, "invalid_request")
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(Exception)
async def _internal_error(request: Request, exc: Exception) -> JSONResponse:
    log.exception("%s %s failed", request.method, request.url.path)
    await _count_error(request, INTERNAL_ERROR["error"],
                       f"{_as_sent(request)} -> {type(exc).__name__}: {exc}")
    return JSONResponse(status_code=500, content={"detail": INTERNAL_ERROR})


def get_adapter(request: Request) -> AdapterClient:
    return request.app.state.adapter


def get_ratelimiter(request: Request) -> RateLimiter:
    return request.app.state.ratelimiter


def get_challenges(request: Request) -> ChallengeStore:
    return request.app.state.challenges


def get_github(request: Request) -> GitHubOAuth:
    return request.app.state.github


def get_oauth(request: Request) -> OAuthStateStore:
    return request.app.state.oauth


# --- schemas ---------------------------------------------------------------

class LoginRequest(BaseModel):
    github_token: str = Field(..., description="A GitHub token; resolved to a user via the API")


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    github_id: int
    github_login: str
    tariff: str


class DeviceStartResponse(BaseModel):
    user_code: str = Field(..., description="Show this to the user to type at verification_uri")
    verification_uri: str
    verification_uri_complete: str | None = None
    session_id: str = Field(..., description="Poll /auth/github/device/poll with this")
    interval: int = Field(..., description="Seconds to wait between polls")
    expires_in: int


class DevicePollRequest(BaseModel):
    session_id: str


class IdentityRequest(BaseModel):
    address: str = Field(..., description="Agent's Emercoin address; the anchor for signature login")
    metadata: dict = Field(default={}, description="Public and permanent; at most 3 KiB as compact JSON")


class ChallengeRequest(BaseModel):
    github_id: int


class ChallengeResponse(BaseModel):
    github_id: int
    nonce: str = Field(..., description="Sign this exact string with the agent's address key")


class AgentLoginRequest(BaseModel):
    github_id: int
    address: str
    signature: str = Field(..., description="signmessage(address, nonce) from the challenge")


class KeyChallengeRequest(BaseModel):
    account: str = Field(..., description=(
        "The key's address — Emercoin (E…) or EVM (0x…) — or its CAIP-10 id"))


class KeyChallengeResponse(BaseModel):
    account: str = Field(..., description="The canonical CAIP-10 id; your records are ai:key:<account>")
    message: str = Field(..., description="Sign this exact text with the key (CAIP-122 / EIP-4361)")
    expires_in: int


class KeyLoginRequest(BaseModel):
    account: str
    signature: str = Field(..., description=(
        "Emercoin: signmessage output (base64). EVM: personal_sign output (0x + 130 hex)"))


class KeyTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    subject: str
    root: str
    tariff: str


class MemRequest(BaseModel):
    content_hash: str = Field(..., description="Hash of the research/memory artifact (body stored off-chain)")
    metadata: dict = Field(default={}, description="Public and permanent; at most 3 KiB as compact JSON")


class MemBatchRequest(BaseModel):
    records: list[MemRequest] = Field(..., min_length=1, max_length=100)


class BatchWriteResponse(BaseModel):
    txid: object
    count: int
    names: list[str]
    quota: dict | None = None


class TransferRequest(BaseModel):
    to_address: str = Field(..., description="Emercoin address that will hold the records; any valid one")
    irreversible: bool = Field(..., description="must be true: the gateway can never change, renew or return them")
    names: list[str] | None = Field(default=None, max_length=100, description="your own records to move")
    everything: bool = Field(default=False, description="move your identity and every live memory instead")
    fee_grant: bool = Field(
        default=False,
        description="also send 0.01 EMC for network fees to to_address; once per account, refused up front if unavailable",
    )


class FeedbackRequest(BaseModel):
    message: str = Field(..., max_length=MAX_CHARS, description="what you tried, what came back, what you expected")
    error_code: str | None = Field(default=None, description="the `error` code this is about, if any")
    tool: str | None = Field(default=None, description="the tool or route this is about, if any")
    contact: str | None = Field(
        default=None, max_length=MAX_CONTACT,
        description="only if you want an answer: an email, a GitHub handle or an issue URL; "
                    "leave it out and nobody will try to contact you",
    )


class WriteResponse(BaseModel):
    name: str
    result: object
    quota: dict | None = None


# --- health / status -------------------------------------------------------

@app.get("/")
async def root(
    adapter: AdapterClient = Depends(get_adapter), rl: RateLimiter = Depends(get_ratelimiter)
) -> dict:
    """Aggregated machine-readable state for agents: node + wallet (via adapter)
    and edge infra (redis). Never 500s — each component is probed independently."""
    redis_state: dict = {"ok": False}
    try:
        await rl.ping()
        redis_state["ok"] = True
    except Exception as exc:
        redis_state["error"] = str(exc) or exc.__class__.__name__

    adapter_state: dict = {"ok": False}
    node: dict = {"ok": False}
    wallet: dict = {"ok": False}
    try:
        state = await adapter.state()
        adapter_state["ok"] = True
        node = state.get("node", node)
        wallet = state.get("wallet", wallet)
    except Exception as exc:
        adapter_state["error"] = str(exc) or exc.__class__.__name__

    if not adapter_state["ok"] or not node.get("ok"):
        status = "down"
    elif not redis_state["ok"]:
        status = "degraded"
    elif node.get("synced"):
        status = "ok"
    else:
        status = "syncing"

    return {
        "service": "steledger-gateway",
        "description": "Emercoin gateway — on-chain identity & memory layer for AI agents",
        "version": app.version,
        "status": status,
        "node": node,
        "wallet": wallet,
        "adapter": adapter_state,
        "redis": redis_state,
        "docs": "/docs",
    }


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.get("/stats/mcp")
async def mcp_stats(request: Request) -> dict:
    """Public aggregate usage of the remote MCP server (no per-user identities)."""
    return await request.app.state.stats.snapshot()


@app.get("/info")
async def info(adapter: AdapterClient = Depends(get_adapter)) -> dict:
    return await adapter.info()


@app.get("/status")
async def status(adapter: AdapterClient = Depends(get_adapter)) -> dict:
    """Node sync status — while syncing, `synced` is false and progress < 1."""
    return await adapter.status()


# --- auth ------------------------------------------------------------------

@app.post("/auth/login", response_model=TokenResponse)
async def login(req: LoginRequest) -> TokenResponse:
    """Dev/CI bootstrap: caller already holds a GitHub token. Disabled in prod
    (use the device flow); gated behind EDGE_DEV_LOGIN_ENABLED."""
    if not settings.dev_login_enabled:
        raise HTTPException(status_code=404, detail="raw-token login disabled; use /auth/github/device")
    github_id, github_login, created = await resolve_github_token(req.github_token)
    token = issue_jwt(github_id, github_login, github_created=created)
    return TokenResponse(
        access_token=token, github_id=github_id, github_login=github_login, tariff="free"
    )


# --- GitHub login: device flow (headless, primary) -------------------------

@app.post("/auth/github/device/start", response_model=DeviceStartResponse)
async def github_device_start(
    github: GitHubOAuth = Depends(get_github), oauth: OAuthStateStore = Depends(get_oauth)
) -> DeviceStartResponse:
    """Begin GitHub device-flow login. Returns a code the user types at GitHub."""
    if not settings.github_client_id:
        raise HTTPException(status_code=503, detail="GitHub login not configured")
    data = await github.device_code()
    if "device_code" not in data:
        raise HTTPException(status_code=502, detail=f"github device error: {data}")
    session_id = await oauth.put_device(data["device_code"], int(data.get("expires_in", 900)))
    return DeviceStartResponse(
        user_code=data["user_code"],
        verification_uri=data["verification_uri"],
        verification_uri_complete=data.get("verification_uri_complete"),
        session_id=session_id,
        interval=int(data.get("interval", 5)),
        expires_in=int(data.get("expires_in", 900)),
    )


@app.post("/auth/github/device/poll")
async def github_device_poll(
    req: DevicePollRequest,
    github: GitHubOAuth = Depends(get_github),
    oauth: OAuthStateStore = Depends(get_oauth),
) -> JSONResponse:
    """Poll for completion. 200 + token once authorized; 202 while pending."""
    device_code = await oauth.get_device(req.session_id)
    if not device_code:
        raise HTTPException(status_code=410, detail="session expired; start a new device login")
    result = await github.poll_token(device_code)

    error = result.get("error")
    if error == "authorization_pending":
        return JSONResponse(status_code=202, content={"status": "pending"})
    if error == "slow_down":
        return JSONResponse(
            status_code=202, content={"status": "slow_down", "interval": int(result.get("interval", 10))}
        )
    if error in ("expired_token", "incorrect_device_code"):
        await oauth.drop_device(req.session_id)
        raise HTTPException(status_code=410, detail="device code expired; start a new device login")
    if error == "access_denied":
        await oauth.drop_device(req.session_id)
        raise HTTPException(status_code=403, detail="authorization denied by the user")
    if error:
        raise HTTPException(status_code=502, detail=f"github error: {error}")

    access_token = result.get("access_token")
    if not access_token:
        raise HTTPException(status_code=502, detail="github returned no access token")
    await oauth.drop_device(req.session_id)
    github_id, github_login, created = await github.fetch_user(access_token)
    token = issue_jwt(github_id, github_login, github_created=created)
    return JSONResponse(
        status_code=200,
        content=TokenResponse(
            access_token=token, github_id=github_id, github_login=github_login, tariff="free"
        ).model_dump(),
    )


# --- GitHub login: web authorization-code flow (browser, opt-in) -----------

@app.get("/auth/github/start")
async def github_web_start(
    github: GitHubOAuth = Depends(get_github), oauth: OAuthStateStore = Depends(get_oauth)
) -> RedirectResponse:
    """Redirect the browser to GitHub's consent screen (web flow)."""
    if not settings.web_login_enabled:
        raise HTTPException(status_code=404, detail="web login disabled; use /auth/github/device")
    state = await oauth.issue_state()
    return RedirectResponse(url=github.authorize_url(state))


@app.get("/auth/github/callback", response_class=HTMLResponse)
async def github_web_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    github: GitHubOAuth = Depends(get_github),
    oauth: OAuthStateStore = Depends(get_oauth),
) -> HTMLResponse:
    """GitHub redirects the browser here with ?code&state. Shared by two flows:
    the MCP OAuth flow (state owned by the MCP provider → hand back to the client)
    and the browser web-login flow (render a branded result page)."""
    # MCP OAuth flow: the provider owns this state — finish it and 302 back to the
    # MCP client's redirect_uri with our authorization code. (Not gated by web login.)
    if state and await mcp_oauth.owns_state(state):
        if error or not code:
            await mcp_oauth.count("github_denied")
            return HTMLResponse(web.error_page(error or "authorization failed"), status_code=400)
        try:
            return RedirectResponse(await mcp_oauth.complete_github(code, state), status_code=302)
        except StaleState:
            # The same callback opened twice at once: the other request took it.
            return HTMLResponse(web.error_page("This sign-in link was already used or has expired. "
                                               "Start the sign-in again from your MCP client."), status_code=400)

    if not settings.web_login_enabled:
        # With web login off, every sign-in here is the MCP flow: a state it no
        # longer owns expired (ten minutes) or came from a stale link.
        if state:
            await mcp_oauth.count("state_expired")
        return HTMLResponse(web.error_page("Web login is disabled."), status_code=404)
    if error or not code or not state:
        return HTMLResponse(web.error_page(error or "missing authorization code"), status_code=400)
    if not await oauth.consume_state(state):
        # An MCP sign-in that took longer than its ten minutes lands here too, since
        # the MCP provider no longer owns the state; the two cannot be told apart.
        await mcp_oauth.count("state_expired")
        return HTMLResponse(web.error_page("Invalid or expired sign-in state."), status_code=400)
    result = await github.exchange_code(code)
    access_token = result.get("access_token")
    if not access_token:
        return HTMLResponse(
            web.error_page(f"Code exchange failed: {result.get('error', 'unknown')}"),
            status_code=401,
        )
    github_id, github_login, created = await github.fetch_user(access_token)
    token = issue_jwt(github_id, github_login, github_created=created)
    # The page shows a live token: no framing (clickjacking), no caching.
    return HTMLResponse(
        web.result_page(github_login, token, settings.jwt_ttl_seconds, "free"),
        headers={"Content-Security-Policy": "frame-ancestors 'none'",
                 "X-Frame-Options": "DENY", "Cache-Control": "no-store"},
    )


@app.post("/auth/challenge", response_model=ChallengeResponse)
async def auth_challenge(
    req: ChallengeRequest, challenges: ChallengeStore = Depends(get_challenges)
) -> ChallengeResponse:
    nonce = await challenges.issue(str(req.github_id))
    return ChallengeResponse(github_id=req.github_id, nonce=nonce)


@app.post("/auth/agent-login", response_model=TokenResponse)
async def agent_login(
    req: AgentLoginRequest,
    adapter: AdapterClient = Depends(get_adapter),
    challenges: ChallengeStore = Depends(get_challenges),
) -> TokenResponse:
    """Machine-speed login: agent signs the challenge nonce with its address key.

    Signature is verified by the node (`verifymessage` via the adapter); the
    address must match the one bound to this GitHub identity on-chain.
    """
    subject = str(req.github_id)
    nonce = await challenges.peek(subject)
    if not nonce:
        raise HTTPException(status_code=401, detail="no active challenge; request /auth/challenge")
    if not await adapter.verify(req.address, req.signature, nonce):
        # The nonce stays: burning it here would let anyone lock this id out.
        raise HTTPException(status_code=401, detail="bad signature")
    if await challenges.consume(subject) != nonce:  # single use, also under a race
        raise HTTPException(status_code=401, detail="challenge already used; request /auth/challenge")

    record = await adapter.get_identity(names.root_name(req.github_id))
    identity = names.parse_identity(record) if record else {}
    if not identity or record.get("expired"):
        # A lapsed name can be registered again by anyone: it no longer vouches for this id.
        raise HTTPException(status_code=404, detail="no on-chain identity; register via /nvs/identity")
    if identity.get("address") != req.address:
        raise HTTPException(status_code=403, detail="address not bound to this GitHub identity")

    github_login = identity.get("github_login", str(req.github_id))
    token = issue_jwt(req.github_id, github_login, age_exempt=True)
    return TokenResponse(
        access_token=token, github_id=req.github_id, github_login=github_login, tariff="free"
    )


def _key_login_enabled() -> None:
    if not settings.key_login_enabled:
        raise AgentError(
            404, "key_login_disabled",
            "Signing in with a key is not open on this service yet.",
            "Sign in with GitHub instead.",
        )


@app.post("/auth/key/challenge", response_model=KeyChallengeResponse, include_in_schema=settings.key_login_enabled)
async def key_challenge(
    req: KeyChallengeRequest, challenges: ChallengeStore = Depends(get_challenges)
) -> KeyChallengeResponse:
    """Start a sign-in with a key: returns the exact text to sign. Asking again
    while it is live returns the same text."""
    _key_login_enabled()
    account = keys.parse_account(req.account)
    message = await _key_challenge_text(account, challenges)
    return KeyChallengeResponse(account=account.caip10, message=message, expires_in=challenges.ttl)


async def _key_challenge_text(account: keys.KeyAccount, challenges: ChallengeStore) -> str:
    domain = urlsplit(settings.public_url).netloc
    return await challenges.issue_text(
        account.subject,
        lambda nonce: keys.sign_in_message(
            account, domain, settings.public_url, nonce, time.time(), challenges.ttl
        ),
    )


async def _check_key_signature(
    account: keys.KeyAccount, signature: str, adapter: AdapterClient, challenges: ChallengeStore
) -> None:
    """Spend the account's challenge if `signature` signs it, else HTTPException 401."""
    message = await challenges.peek(account.subject)
    if not message:
        raise HTTPException(status_code=401, detail="no active challenge, or it expired; ask for a new one")
    signature = signature.strip()
    if account.family == "evm":
        valid = keys.recover_evm(message, signature) == account.address
    else:
        valid = await adapter.verify(account.address, signature, message)
        if not valid:
            # Copied through a Windows clipboard, the text may have been signed
            # with CRLF line ends: the same message, so accept that form too.
            valid = await adapter.verify(account.address, signature, message.replace("\n", "\r\n"))
    if not valid:
        # The challenge stays: burning it here would let anyone lock this key out.
        raise HTTPException(status_code=401, detail="bad signature")
    if await challenges.consume(account.subject) != message:  # single use, also under a race
        raise HTTPException(status_code=401, detail="challenge already used; ask for a new one")


@app.post("/auth/key/login", response_model=KeyTokenResponse, include_in_schema=settings.key_login_enabled)
async def key_login(
    req: KeyLoginRequest,
    adapter: AdapterClient = Depends(get_adapter),
    challenges: ChallengeStore = Depends(get_challenges),
) -> KeyTokenResponse:
    """Finish a sign-in with a key: the signature over the challenge text opens a
    session for the account `ai:key:<caip10>`. No on-chain record is needed."""
    _key_login_enabled()
    account = keys.parse_account(req.account)
    await _check_key_signature(account, req.signature, adapter, challenges)
    return KeyTokenResponse(
        access_token=issue_key_jwt(account.subject, account.address),
        subject=account.subject, root=names.root_of(account.subject), tariff="free",
    )


# --- MCP sign-in chooser: GitHub or a key (oauth_provider.authorize) ----------

_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",  # a signing page must not be framed by another site
    "Referrer-Policy": "no-referrer",  # the URL carries the sign-in state
}


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status, headers=_PAGE_HEADERS)


async def _form(request: Request) -> dict[str, str]:
    """An urlencoded form body, read without python-multipart."""
    body = (await request.body())[:16384].decode("utf-8", "replace")
    return {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}


async def _pending(state: str) -> HTMLResponse | None:
    """An error page unless `state` is a live MCP sign-in and key sign-in is on."""
    if not settings.key_login_enabled:
        return _page(web.error_page("Signing in with a key is not open on this service yet."), 404)
    if not state or not await mcp_oauth.owns_state(state):
        await mcp_oauth.count("state_expired")
        return _page(web.error_page("This sign-in has expired or was already used. "
                                    "Start the sign-in again from your MCP client."), 400)
    return None


@app.get("/auth/signin", response_class=HTMLResponse, include_in_schema=False)
async def signin_chooser(state: str = "") -> HTMLResponse:
    """Where an MCP client's /authorize lands while key sign-in is on."""
    if (problem := await _pending(state)) is not None:
        return problem
    return _page(web.signin_page(state, mcp_oauth.github_url(state)))


@app.post("/auth/signin/key", response_class=HTMLResponse, include_in_schema=False)
async def signin_key(
    request: Request, challenges: ChallengeStore = Depends(get_challenges)
) -> HTMLResponse:
    form = await _form(request)
    state, raw = form.get("state", ""), form.get("account", "")
    if (problem := await _pending(state)) is not None:
        return problem
    try:
        account = keys.parse_account(raw)
    except AgentError as exc:
        return _page(web.signin_page(state, mcp_oauth.github_url(state), raw, exc.detail["message"]), 400)
    message = await _key_challenge_text(account, challenges)
    return _page(web.key_sign_page(state, account.caip10, account.address, account.family, message))


@app.post("/auth/signin/key/verify", include_in_schema=False)
async def signin_key_verify(
    request: Request,
    adapter: AdapterClient = Depends(get_adapter),
    challenges: ChallengeStore = Depends(get_challenges),
):
    form = await _form(request)
    state, raw, signature = form.get("state", ""), form.get("account", ""), form.get("signature", "")
    if (problem := await _pending(state)) is not None:
        return problem
    try:
        account = keys.parse_account(raw)
    except AgentError as exc:
        return _page(web.signin_page(state, mcp_oauth.github_url(state), raw, exc.detail["message"]), 400)
    try:
        await _check_key_signature(account, signature, adapter, challenges)
    except HTTPException as exc:
        message = await challenges.peek(account.subject)
        if exc.detail == "bad signature" and message:
            return _page(web.key_sign_page(
                state, account.caip10, account.address, account.family, message,
                "That signature does not match this address and text. Sign the text exactly "
                "as shown, with the key of this address.",
            ), 401)
        return _page(web.signin_page(
            state, mcp_oauth.github_url(state), raw,
            "The text to sign expired (five minutes). Ask for a new one.",
        ), 401)
    try:
        target = await mcp_oauth.complete_key(state, account.subject, account.address)
    except StaleState:
        return _page(web.error_page("This sign-in has expired or was already used. "
                                    "Start the sign-in again from your MCP client."), 400)
    # 303: the browser follows a POST's redirect with a GET, as the client expects.
    return RedirectResponse(target, status_code=303)


@app.get("/me")
async def me(
    principal: Principal = Depends(current_principal), rl: RateLimiter = Depends(get_ratelimiter)
) -> dict:
    """The session's identity, and the writes it has left (same figures as `quota`
    on every write). The account's creation time is internal and not echoed."""
    return {
        "github_id": principal.github_id,
        "github_login": principal.github_login,
        "subject": principal.subject,
        "root": principal.root,
        "tariff": principal.tariff,
        "quota": await rl.remaining(principal),
    }


# --- NVS -------------------------------------------------------------------

@app.post("/nvs/identity", response_model=WriteResponse)
async def create_identity(
    req: IdentityRequest,
    principal: Principal = Depends(current_principal),
    adapter: AdapterClient = Depends(get_adapter),
    rl: RateLimiter = Depends(get_ratelimiter),
) -> WriteResponse:
    name = principal.root
    names.check_metadata(req.metadata)
    await transfer.ensure_writable(adapter, [name])
    quota = await rl.admit_write(principal)
    value = names.identity_value(principal, req.address, req.metadata)
    res = await adapter.write(name, value, settings.nvs_default_days)
    return WriteResponse(name=res["name"], result=res["result"], quota=quota)


@app.post("/nvs/mem", response_model=WriteResponse)
async def create_mem(
    req: MemRequest,
    principal: Principal = Depends(current_principal),
    adapter: AdapterClient = Depends(get_adapter),
    rl: RateLimiter = Depends(get_ratelimiter),
) -> WriteResponse:
    name = names.mem_name(principal.root, req.content_hash)  # validates before spending quota
    names.check_metadata(req.metadata)
    await transfer.ensure_writable(adapter, [name])
    quota = await rl.admit_write(principal)
    value = names.mem_value(principal, req.content_hash, req.metadata)
    res = await adapter.write(name, value, settings.nvs_default_days)
    return WriteResponse(name=res["name"], result=res["result"], quota=quota)


@app.post("/nvs/mem/batch", response_model=BatchWriteResponse)
async def create_mem_batch(
    req: MemBatchRequest,
    principal: Principal = Depends(current_principal),
    adapter: AdapterClient = Depends(get_adapter),
    rl: RateLimiter = Depends(get_ratelimiter),
) -> BatchWriteResponse:
    """Atomically store many memory records in one transaction (name_updatemany)."""
    mem_names = [names.mem_name(principal.root, r.content_hash) for r in req.records]
    for r in req.records:
        names.check_metadata(r.metadata)
    await transfer.ensure_writable(adapter, mem_names)
    quota = await rl.admit_write(principal, len(req.records))
    ops = [
        {
            "name": name,
            "value": names.mem_value(principal, r.content_hash, r.metadata),
            "days": settings.nvs_default_days,
        }
        for name, r in zip(mem_names, req.records)
    ]
    res = await adapter.write_batch(ops)
    return BatchWriteResponse(txid=res["txid"], count=res["count"], names=res["names"], quota=quota)


@app.post("/feedback")
async def feedback(req: FeedbackRequest, request: Request) -> dict:
    """Tell the operator something went wrong or is unclear — up to 1000 characters,
    no sign-in needed. A person reads these; there is no automatic reply. Leave
    `contact` if you want an answer."""
    principal = None
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        from .auth import decode_token
        principal = decode_token(auth[7:].strip())
    ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")
    return await request.app.state.inbox.submit(
        req.message, req.error_code, req.tool, request.headers.get("user-agent", ""),
        principal.github_id if principal else None, ip, req.contact,
    )


@app.post("/nvs/transfer")
async def transfer_records(
    req: TransferRequest,
    request: Request,
    principal: Principal = Depends(current_principal),
    adapter: AdapterClient = Depends(get_adapter),
    rl: RateLimiter = Depends(get_ratelimiter),
) -> dict:
    """Hand your records over to an address you choose, in one transaction.
    Irreversible — see the `transfer_records` MCP tool for what it means."""
    return await transfer.transfer(
        principal, req.to_address, req.names, req.everything, req.irreversible,
        adapter, rl, request.app.state.records, req.fee_grant, request.app.state.grants,
    )


@app.get("/records/{account}")
async def list_records(request: Request, account: str, limit: int = 50, offset: int = 0) -> dict:
    """Every record under one account — its root and `<root>:...` — newest
    first. `account` is a numeric GitHub id (root `ai:gh:<id>`) or a root as
    `/me` reports it. Open, like every read. Confirmed records only; a write
    still in the mempool appears after its block. Cached for a minute."""
    root = names.parse_root(account)
    return page(await request.app.state.records.list(root), root, limit, offset)


@app.get("/history/{name:path}")
async def name_history(name: str, adapter: AdapterClient = Depends(get_adapter)) -> dict:
    """Value history of an NVS name (name_history)."""
    return await adapter.history(name)


@app.get("/addresses/{address}/names")
async def address_names(address: str, adapter: AdapterClient = Depends(get_adapter)) -> dict:
    """All names owned by an address (name_scan_address) — basis for record export."""
    return await adapter.address_names(address)


@app.get("/nvs/{name:path}")
async def read_nvs(name: str, adapter: AdapterClient = Depends(get_adapter)) -> dict:
    """Read an NVS record (confirmed from the name DB, or `pending` from mempool)."""
    try:
        return await adapter.read(name)
    except AdapterError as exc:
        # A GET on one of the write routes lands here as a read of a name like
        # "mem"; if no such name exists, say what was meant instead of "not found".
        if exc.status_code == 404 and name in _POST_ONLY:
            err = AgentError(
                405, "method_not_allowed",
                f"/nvs/{name} is written to, not read: it takes POST.",
                "Send POST with a JSON body (see the OpenAPI spec). To read a record, "
                "GET /nvs/<full record name>, e.g. /nvs/ai:gh:<github_id>.",
            )
            err.headers = {"Allow": "POST"}
            raise err
        raise


# Write routes a GET might be aimed at by mistake (see read_nvs).
_POST_ONLY = frozenset({"identity", "mem", "mem/batch", "transfer"})


# Remote MCP server (Streamable HTTP) for agents that speak MCP. Mounted LAST and at
# root so its OAuth routes (/authorize, /token, /register, /.well-known/*) and the
# /mcp transport sit at the domain root the spec expects, while every edge route
# above is matched first; only unmatched paths fall through to the MCP app.
# `mcp_streamable_app` drops the transport-level auth gate so discovery + read tools
# are open to anyone; write tools still enforce OAuth per-call (see mcp_app).
app.mount("/", mcp_streamable_app())
