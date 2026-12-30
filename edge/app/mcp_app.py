"""Remote MCP server (Streamable HTTP), mounted into the edge.

Exposes the edge's chain operations as MCP tools so an MCP client (Claude, etc.)
can use the Emercoin chain as an identity + memory layer without a local install.
Stateless HTTP with JSON responses.

Auth: OAuth 2.1 (DCR + authorization-code + PKCE + refresh) via `oauth_provider`,
delegating user login to GitHub. Discovery and read tools (`node_status`,
`read_record`, `whoami`) are open; write tools require a valid token. The issued
access token is our session JWT, so a token pasted from /login works as a Bearer
too. The authenticated caller is read from the SDK auth context; the User-Agent
(for stats) comes from the request Context. Tools carry parameter descriptions,
output schemas and behaviour annotations. Shared clients via `configure()`.
"""
from __future__ import annotations

import functools
import inspect
import json
import logging
from typing import Annotated, TypedDict

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.middleware.bearer_auth import RequireAuthMiddleware
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon, ToolAnnotations
from pydantic import AnyHttpUrl, Field
from starlette.applications import Starlette
from starlette.routing import Route

from . import names, transfer
from .auth import Principal, principal_from_payload
from .client import AdapterClient
from .config import settings
from .github import GitHubOAuth
from .oauth_provider import MCP_SCOPE, GitHubOAuthProvider
from .ratelimit import RateLimiter
from .client import AdapterError
from .errors import FEEDBACK_HINT, INTERNAL_ERROR, AgentError, code_of, from_adapter
from .feedback import MAX_CHARS, MAX_CONTACT, Inbox
from .grant import FeeGrants
from .records import RecordLister, page
from .stats import Stats

log = logging.getLogger("edge.mcp")

_adapter: AdapterClient | None = None
_ratelimiter: RateLimiter | None = None
_stats: Stats | None = None
_records: RecordLister | None = None
_inbox: Inbox | None = None
_grants: FeeGrants | None = None

oauth_provider = GitHubOAuthProvider()


def configure(
    adapter: AdapterClient, ratelimiter: RateLimiter, stats: Stats, github: GitHubOAuth,
    records: RecordLister, inbox: Inbox | None = None, grants: FeeGrants | None = None,
) -> None:
    """Inject the edge's shared clients so tools/provider reuse them (in lifespan)."""
    global _adapter, _ratelimiter, _stats, _records, _inbox, _grants
    _adapter, _ratelimiter, _stats, _records, _inbox = adapter, ratelimiter, stats, records, inbox
    _grants = grants
    oauth_provider.configure(github, settings.redis_url, stats)


def _principal_optional() -> Principal | None:
    """The authenticated caller if a valid token was presented, else None.

    Read/discovery tools are open (no transport-level auth gate — see
    `streamable_app`); they tolerate None. Write tools require auth and call
    `_principal()` instead."""
    at = get_access_token()
    if at is None:
        return None
    return principal_from_payload({"login": "", **(at.claims or {}), "sub": at.subject})


# Actionable, machine-readable payload returned (as the tool error text) when a
# write tool is called without a session. JSON so an agent can parse the reason and
# the remedy rather than scrape prose; `isError` stays true so it is never mistaken
# for a successful write.
_AUTH_REQUIRED = {
    "error": "authentication_required",
    "message": "This tool writes to the Emercoin chain under your identity, so it needs a signed-in session.",
    "how_to_fix": (
        "Connect over OAuth — your MCP client runs the sign-in (GitHub, or a signature "
        "by an Emercoin or EVM key you hold) "
        "(the server advertises the flow at /.well-known/oauth-protected-resource). "
        "Once the session carries a Bearer token, retry this call."
    ),
    # For an agent whose client cannot run the OAuth redirect: the device flow needs
    # a person only to type a code once, and the token it yields works here too.
    "without_oauth": (
        f"No OAuth in your client? Get a token by GitHub device flow over HTTP: POST "
        f"{settings.public_url.rstrip('/')}/auth/github/device/start, show your user the "
        "code once, poll /auth/github/device/poll, then send the token as "
        "`Authorization: Bearer <token>` — to /mcp or to the REST API. Steps: "
        f"{settings.public_url.rstrip('/')}/docs/quickstart.md"
    ),
    "open_without_auth": ["node_status", "read_record", "list_records", "whoami", "send_feedback"],
    "feedback": FEEDBACK_HINT,
    # Derived, not hard-coded: this URL is handed to agents, and a second copy of
    # the hostname is a second thing to forget when the host moves.
    "docs": f"{settings.public_url.rstrip('/')}/docs/mcp.md",
}


def _principal() -> Principal:
    """The authenticated caller; raises a structured auth-required error if no valid
    token. Write tools require this (the error rides as `isError: true` tool text)."""
    p = _principal_optional()
    if p is None:
        raise ToolError(json.dumps(_AUTH_REQUIRED))
    return p


def _headers(ctx: Context | None):
    """The HTTP request's headers; empty outside a request (direct calls in tests)."""
    try:
        return ctx.headers or {}  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 — a Context with no active request raises
        return {}


def _client_ip(ctx: Context | None) -> str:
    """The caller's address as Cloudflare reports it; used only, hashed, to rate-limit feedback."""
    h = _headers(ctx)
    return h.get("cf-connecting-ip") or h.get("x-forwarded-for", "").split(",")[0].strip()


def _client(ctx: Context | None) -> str:
    return _headers(ctx).get("user-agent", "")


async def _record(ctx: Context, tool: str, principal: Principal | None) -> None:
    if _stats is not None:
        await _stats.record_call(tool, principal.github_id if principal else None, _client(ctx))


async def _record_error(ctx: Context | None, tool: str, code: str, detail: str | None = None) -> None:
    if _stats is not None:
        await _stats.record_error(tool, code, _client(ctx), detail)


def _failure_detail(kwargs: dict, cause: Exception) -> str:
    """What was asked and what came back, for a failure on our side: the record
    name (the argument that usually explains it) and the error text."""
    target = kwargs.get("name") or kwargs.get("address") or kwargs.get("github_id")
    text = cause.detail if isinstance(cause, AdapterError) else f"{type(cause).__name__}: {cause}"
    return f"{target} -> {text}" if target is not None else str(text)


# --- output schemas (drive each tool's outputSchema) -----------------------

class NodeStatus(TypedDict, total=False):
    """Node sync status. Fields are nullable: the node may report any of them as null."""
    version: str | None
    blocks: int | None
    headers: int | None
    verificationprogress: float | None
    connections: int | None
    synced: bool | None


class NvsRecord(TypedDict, total=False):
    """An NVS record (confirmed from the name DB, or pending from the mempool).
    A field that does not apply is left out: a pending record omits several.
    `status` says whether the write landed; `expired` says
    whether the name is still held — a lapsed record still reads back as
    'confirmed'."""
    status: str | None
    name: str | None
    value: str | None
    txid: str | None
    time: int | None
    address: str | None
    address_is_mine: str | None
    operation: str | None
    days_added: int | None
    expired: bool | None
    expires_in: int | None
    expires_at: int | None
    pending_update: bool | None
    pending: dict | None


class Quota(TypedDict, total=False):
    """Writes this account has left on its tier. `writes_open_on` (a UTC date)
    appears only while the GitHub account is too new to write."""
    writes_left_this_minute: int
    writes_left_today: int
    writes_open_on: str | None


class WhoAmI(TypedDict, total=False):
    """The current session's identity. `authenticated` is always present; the
    account fields are present only when signed in, and `hint` only when not.
    `root` is the account's identity record name; `github_id` and
    `github_login` are set for a GitHub account."""
    authenticated: bool
    subject: str | None
    root: str | None
    github_id: int | None
    github_login: str | None
    tariff: str | None
    quota: Quota | None
    hint: str | None


class RecordEntry(TypedDict, total=False):
    """One record under an account's root. `kind` is identity, memory or other;
    `content_hash` is set for memories, `address` for the identity record."""
    name: str
    kind: str
    content_hash: str | None
    address: str | None
    metadata: dict | str | None
    registered_at: int | None
    expires_in: int | None
    expired: bool


class RecordList(TypedDict):
    """A page of records, newest first. Pass `next_offset` back as `offset` for
    the next page; it is null on the last one. `github_id` is null for an
    account that is not a GitHub one."""
    github_id: int | None
    root: str
    total: int
    offset: int
    next_offset: int | None
    records: list[RecordEntry]


class WriteResult(TypedDict):
    """The on-chain write: the NVS name written, its transaction id, and the
    writes this account has left afterwards."""
    name: str
    txid: str
    quota: Quota


class BatchWriteResult(TypedDict):
    """One transaction for the whole batch: its id, every name written, and the
    writes this account has left afterwards."""
    txid: str
    count: int
    names: list[str]
    quota: Quota


class FeeGrantResult(TypedDict):
    """Network-fee funds sent with a transfer: the amount in EMC, and the id of
    the transaction that paid it — null if it could not be sent."""
    amount: str
    txid: str | None


class TransferResult(TypedDict):
    """One transaction for the whole transfer: its id, the names moved, where
    they went, what that means from now on, the network-fee funds if asked for
    (else null), and the writes left afterwards."""
    txid: str
    count: int
    names: list[str]
    to_address: str
    after: str
    fee_grant: FeeGrantResult | None
    quota: Quota


class MemoryItem(TypedDict, total=False):
    content_hash: str
    metadata: dict | None


# Reported as serverInfo.version (mcp 2.x reports "" when it is not given). Keep in
# step with "version" in mcp_server/server.json: registry probers compare the
# server-card against the manifest, and a mismatch reads as a stale deployment.
SERVER_VERSION = "0.3.0"

mcp = MCPServer(
    "steledger",
    instructions=(
        "Give an AI agent a durable identity and a place to anchor what it knows, "
        "as records on a public blockchain that no single vendor owns or can switch "
        "off. Read tools (node_status, read_record, list_records, whoami) are open to everyone — no "
        "sign-in, and so is send_feedback: when something fails or is unclear, tell the "
        "operator in up to 1000 characters. Write tools (register_identity, store_memory, "
        "store_memory_batch, "
        "transfer_records) require a sign-in via OAuth, which your MCP client "
        "performs: with a GitHub account at least 30 days old, or by signing with an "
        "Emercoin or EVM key you hold (lower write limits; transfers are for GitHub accounts). On the "
        "FREE tier writes are limited per minute and per day. Typical flow: whoami → register_identity(address) "
        "→ store_memory(hash) → read_record(name); in a later session, list_records "
        "finds what you anchored before. A write reads back as `pending` and "
        "becomes `confirmed` after the next block (about 8 minutes on average lately). The substrate is Emercoin, "
        "running since 2013 — named so that any record here can also be checked "
        "independently in a public block explorer, without trusting this service."
    ),
    version=SERVER_VERSION,
    # The mark clients may show beside the server (MCP `serverInfo.icons`).
    icons=[
        Icon(src=f"{settings.public_url.rstrip('/')}/icon.svg", mimeType="image/svg+xml", sizes=["any"]),
        Icon(src=f"{settings.public_url.rstrip('/')}/icon-256.png", mimeType="image/png", sizes=["256x256"]),
    ],
    auth_server_provider=oauth_provider,
    auth=AuthSettings(
        issuer_url=AnyHttpUrl(settings.public_url),
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[MCP_SCOPE], default_scopes=[MCP_SCOPE]
        ),
        required_scopes=[MCP_SCOPE],
        # Advertise this server as its own resource (RFC 9728) so modern clients
        # discover the AS via /.well-known/oauth-protected-resource + the 401's
        # resource_metadata pointer. issuer == resource (combined AS+RS).
        resource_server_url=AnyHttpUrl(settings.public_url),
        # The issued token is our session JWT, also accepted by the REST API, and
        # carries no RFC 8707 audience; the verifier checks it. False keeps that, and
        # is stated so a future SDK default (True in 3.0) cannot change it silently.
        validate_token_resource=False,
    ),
)

# Transport settings live on the app factory in mcp 2.x, not on the server.
MCP_PATH = "/mcp"


def _tool(**kwargs):
    """Register an MCP tool with a cleaned-up description.

    `mcp.tool` takes the description straight from `__doc__`, source indentation
    and all, and that text is what an agent reads to decide how to call the tool.
    mcp ran docstrings through `cleandoc` up to 1.12; later 1.x and 2.x do not, so
    do it here — once, for every tool.
    """
    register = mcp.tool(**kwargs)

    def decorate(fn):
        if fn.__doc__:
            fn.__doc__ = inspect.cleandoc(fn.__doc__)

        # Refusals reach the agent as the same JSON object the REST API sends
        # (see errors.py), not as "Error executing tool: 429: ..." prose. Every
        # one is counted by code; anything unexpected is logged in full and
        # reaches the agent as `internal_error`, never as a traceback. They are
        # raised as ToolError: mcp 2.x shows the model a ToolError's text but
        # replaces any other exception's with a bare "Error executing tool <name>".
        @functools.wraps(fn)
        async def wrapped(*args, **kwargs):
            tool, ctx = fn.__name__, kwargs.get("ctx")
            try:
                return await fn(*args, **kwargs)
            except AdapterError as exc:
                err = from_adapter(exc)
                detail, cause = err.detail, exc
                if err.status_code >= 500:  # the node or the adapter failed, not the caller
                    why = _failure_detail(kwargs, exc)
                    log.warning("tool %s %s: %s", tool, detail["error"], why)
                    await _record_error(ctx, tool, detail["error"], why)
                    raise ToolError(json.dumps(detail)) from exc
            except AgentError as exc:
                detail, cause = exc.detail, exc
            except ToolError as exc:  # already a JSON refusal, e.g. sign-in required
                await _record_error(ctx, tool, code_of(exc))
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("tool %s failed", tool)
                await _record_error(ctx, tool, INTERNAL_ERROR["error"], _failure_detail(kwargs, exc))
                raise ToolError(json.dumps(INTERNAL_ERROR)) from exc
            await _record_error(ctx, tool, detail["error"])
            raise ToolError(json.dumps(detail)) from cause

        return register(wrapped)

    return decorate


@_tool(
    title="Node status",
    annotations=ToolAnnotations(
        title="Node status", readOnlyHint=True, idempotentHint=True, openWorldHint=True
    ),
    structured_output=True,
)
async def node_status(ctx: Context) -> NodeStatus:
    """Check that the chain node behind this service is healthy and fully synced:
    its version, block height, header height, peer connections and sync state.
    It is an Emercoin node. Read-only, no sign-in required, no parameters.

    `synced` is not a comparison of the two heights — it is true once the node's
    verification progress passes 0.9999, so it can still be false while `blocks`
    and `headers` already match. Trust that field, not the arithmetic. While it is
    false, a `read_record` may reflect an older state of the chain; writes still
    work, they simply confirm later.

    Also the way to make sense of expiry: `expires_in` on a record is denominated
    in blocks, and this tool reports the current height, so the two together are
    the only authoritative answer to when something lapses. A term is bought in
    days and charged at a flat 175 blocks each; the chain has been producing about
    171 a day lately (8.4 min/block over the 103 days to 2026-09-22), so a term is
    close to its nominal length right now — but that rate drifts, which is why you
    should read the blocks rather than convert to days."""
    await _record(ctx, "node_status", _principal_optional())
    return await _adapter.status()  # type: ignore[return-value]


@_tool(
    title="Read NVS record",
    annotations=ToolAnnotations(
        title="Read NVS record", readOnlyHint=True, idempotentHint=True, openWorldHint=True
    ),
    structured_output=True,
)
async def read_record(
    ctx: Context,
    name: Annotated[
        str,
        Field(description=(
            "Full NVS record name to read. Identity records are 'ai:gh:<github_id>' "
            "(e.g. 'ai:gh:3772563'); memory records are "
            "'ai:gh:<github_id>:mem:<hash>', where <hash> is the exact content hash that was "
            "stored (e.g. 'ai:gh:3772563:mem:19f4d28b9ef79c22d132cc252f2a2fef02c94c7b91f9c1460990499b522d123b'); "
            "if you do not know the hash, list_records(github_id) returns the full names. "
            "Any existing NVS name works."
        )),
    ],
) -> NvsRecord:
    """Read one on-chain record by its full name — an
    agent's identity (`ai:gh:<github_id>`) or a memory
    (`ai:gh:<github_id>:mem:<hash>`) written by `register_identity` / `store_memory`.
    Records live in Emercoin's Name-Value Storage, so anyone can verify one in a
    public block explorer as well as here.
    Returns the confirmed on-chain record, or a `pending` one still in the mempool —
    the `status` field ('confirmed' | 'pending') distinguishes them. A name is only
    held for a limited term, so check `expired` (and `expires_in`, in blocks) before
    trusting a record: a lapsed name still reads back as 'confirmed' but can be
    re-registered by anyone. Read-only, no sign-in required; use `whoami` to find
    your own github_id. A name that has never been written is an error, not an
    empty record — handle the failure, do not test the fields for null.
    `name` is the full NVS name and is capped at 512 bytes by the chain.
    A memory's name ends in the hash that was written, character for character: you
    cannot search by note or content here. To find memories whose hash you do not
    have, call `list_records` with the owner's `github_id` and read the `name` field."""
    await _record(ctx, "read_record", _principal_optional())
    return await _adapter.read(name)  # type: ignore[return-value]


@_tool(
    title="List records",
    annotations=ToolAnnotations(
        title="List records", readOnlyHint=True, idempotentHint=True, openWorldHint=True
    ),
    structured_output=True,
)
async def list_records(
    ctx: Context,
    github_id: Annotated[
        int | None,
        Field(default=None, description=(
            "Numeric GitHub id whose records to list. Omit it (and `root`) to list "
            "your own (needs a signed-in session; `whoami` shows the id)."
        )),
    ] = None,
    root: Annotated[
        str | None,
        Field(default=None, description=(
            "An account's root, as `whoami` reports it (e.g. 'ai:gh:<github_id>'), "
            "instead of `github_id` — the way to name an account that has no GitHub id."
        )),
    ] = None,
    limit: Annotated[
        int, Field(default=50, ge=1, le=200, description="Records per page, 1–200.")
    ] = 50,
    offset: Annotated[
        int, Field(default=0, ge=0, description="Where the page starts; use `next_offset` from the previous page.")
    ] = 0,
) -> RecordList:
    """List every record under one account — its identity record (the root, e.g.
    `ai:gh:<id>`) and all its memories `<root>:mem:<hash>` — newest first, with
    each memory's content hash and metadata. This is how an agent starting a fresh session
    finds what it anchored before: `read_record` needs the full name, hash
    included, and this is where the hashes come from. Read-only, no sign-in
    needed to list any account; omit `github_id` and `root` to list your own when
    signed in.

    What comes back is the chain's view: confirmed records only (a write still in
    the mempool shows up after its block), expired ones included and flagged
    `expired` — their names can be taken by someone else, so do not treat them
    as yours. Only fingerprints and metadata live here; the content itself stays
    wherever you stored it. Results are cached for about a minute, so a record
    confirmed seconds ago may take that long to appear."""
    p = _principal_optional()
    await _record(ctx, "list_records", p)
    if github_id is not None and root is not None:
        raise ToolError(json.dumps({
            "error": "invalid_selection",
            "message": "Both github_id and root given; they name the account twice.",
            "how_to_fix": "Pass one of them, or neither to list your own records.",
        }))
    if root is not None:
        root = names.parse_root(root)  # AgentError -> the tool's JSON refusal (_tool)
    elif github_id is not None:
        root = names.root_name(github_id)
    elif p is None:
        raise ToolError(json.dumps({
            "error": "github_id_required",
            "message": "No github_id or root given, and no signed-in session to take it from.",
            "how_to_fix": "Pass github_id or root, or sign in (GitHub OAuth) to list your own records.",
        }))
    else:
        root = p.root
    return page(await _records.list(root), root, limit, offset)  # type: ignore[union-attr,return-value]


@_tool(
    title="Who am I",
    annotations=ToolAnnotations(
        title="Who am I", readOnlyHint=True, idempotentHint=True, openWorldHint=False
    ),
    structured_output=True,
)
async def whoami(ctx: Context) -> WhoAmI:
    """Report the current session's identity. Read-only, no sign-in required: an
    anonymous session gets `{authenticated: false}` with a hint (not an error),
    a signed-in one gets `{authenticated: true}` plus the account's root, ids,
    login and tariff. Call it to confirm who you are before `register_identity` /
    `store_memory`; an anonymous caller must sign in (OAuth: GitHub or a key) first.

    `root` is the one field you usually need: it is your identity record's name,
    and your memories are `<root>:mem:<hash>` — for a GitHub account
    `ai:gh:<github_id>` and `ai:gh:<github_id>:mem:<hash>` — so this is how you
    learn which names are yours to write and to read back. `subject` is the same
    account without the `ai:` prefix.

    `tariff` is `free` for every account today; it governs the write limits,
    currently 10 writes per minute and 100 per trailing 24 hours per GitHub
    account, and writing needs a GitHub account at least 30 days old. An account
    signed in with a key has no age check and lower limits. `quota` says how many
    writes are left right now (and, for a young account, the date writes open);
    every write returns the same figures, so plan batches with them. Note what this tool does
    not do: it reports the session only, reading the token your client already
    holds without calling out, and it proves nothing about control of an
    Emercoin address — that is what signing a challenge at login is for."""
    p = _principal_optional()
    await _record(ctx, "whoami", p)
    if p is None:
        return {
            "authenticated": False,
            "hint": (
                "Anonymous session. Sign in via your MCP client's OAuth flow (GitHub, or "
                "a key you hold) "
                "to get an identity and use the write tools; read tools work without it."
            ),
        }
    return {
        "authenticated": True,
        "github_id": p.github_id,
        "github_login": p.github_login,
        "subject": p.subject,
        "root": p.root,
        "tariff": p.tariff,
        "quota": await _ratelimiter.remaining(p),  # type: ignore[union-attr]
    }


@_tool(
    title="Register identity",
    annotations=ToolAnnotations(
        title="Register identity",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
    structured_output=True,
)
async def register_identity(
    ctx: Context,
    address: Annotated[
        str,
        Field(description=(
            "Emercoin address to bind to your identity, e.g. 'EVfAn...'. It is "
            "the anchor for later signature login — you must control its key (control "
            "is proven when you sign a challenge at login, not here)."
        )),
    ],
    metadata: Annotated[
        dict | None,
        Field(default=None, description=(
            "Optional JSON object stored verbatim in the identity record, "
            "e.g. {\"agent\": \"my-bot\", \"url\": \"https://...\"}. Omit if unused."
        )),
    ] = None,
) -> WriteResult:
    """Create or rotate your on-chain identity record — your `root` from `whoami`,
    `ai:gh:<github_id>` for a GitHub account — binding an Emercoin address to it.
    Requires a signed-in session (OAuth)
    and counts against the FREE-tier write limits (see `whoami`). Run `whoami` first to
    confirm you are signed in; anchor memories under this identity afterwards with
    `store_memory`. Writes one NVS transaction paid by the gateway (you need no EMC);
    the record reads back as `pending` at once and `confirmed` after the next block
    (about 8 minutes on average lately). Idempotent — calling again rebinds the address, and
    `metadata` is replaced rather than merged.

    Limits worth knowing before you call: `metadata` is stored verbatim in the
    record value alongside your account (github id and login) and address, and `metadata`
    itself is limited to 3 KiB (refused with `metadata_too_large`). Every 128 bytes of name plus
    value adds about 0.0001 EMC to the fee the gateway pays for you. The value is
    written to a public chain exactly as given and cannot be deleted, so put
    nothing private in it. `address` is not parsed or checked here — any string is
    accepted, because control is proven later by signing a challenge at login, so
    a typo surfaces then rather than now. Returns the record name and the
    transaction id."""
    p = _principal()
    await _record(ctx, "register_identity", p)
    name = p.root
    names.check_metadata(metadata)
    await transfer.ensure_writable(_adapter, [name])  # type: ignore[arg-type]
    quota = await _ratelimiter.admit_write(p)
    value = names.identity_value(p, address, metadata or {})
    res = await _adapter.write(name, value, settings.nvs_default_days)
    return {"name": res["name"], "txid": res["result"], "quota": quota}


@_tool(
    title="Store memory",
    annotations=ToolAnnotations(
        title="Store memory",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
    structured_output=True,
)
async def store_memory(
    ctx: Context,
    content_hash: Annotated[
        str,
        Field(description=(
            "Hash of the artifact/memory, e.g. a SHA-256 hex digest. It becomes the "
            "record's ':mem:<hash>' suffix; the content itself stays off-chain "
            "(e.g. IPFS) — only this fingerprint is anchored."
        )),
    ],
    metadata: Annotated[
        dict | None,
        Field(default=None, description=(
            "Optional JSON object stored with the record (note, source, tags, …). "
            "Omit if unused."
        )),
    ] = None,
) -> WriteResult:
    """Anchor a fingerprint of a memory or artifact on-chain as the NVS record
    `ai:gh:<github_id>:mem:<content_hash>`. Only the hash and your metadata are
    stored — never the content, which you keep wherever you like (a file, a
    database, IPFS). What you get is a tamper-evident, timestamped proof that
    content with this hash existed, which anyone can verify later; `list_records`
    finds your earlier ones again. Requires a signed-in session (OAuth) and counts against the
    FREE-tier write limits (see `whoami`). Writes one NVS transaction paid by the gateway;
    reads back `pending` at once, `confirmed` after the next block (about 8 minutes on average lately). Not
    idempotent — each distinct hash is a new record. Register your identity first
    — nothing enforces it, the write succeeds either way, but a memory under an
    unregistered id anchors to nobody and proves correspondingly little.

    Writing a hash you already anchored renews that record: its term is extended
    (terms add up), and its metadata is replaced by what you pass now — so pass
    the old metadata again if you want to keep it. That is the only renewal there
    is; a record left alone lapses after its term (see `expires_in`).

    Limits worth knowing before you call: `content_hash` becomes part of the
    record *name*, `ai:gh:<github_id>:mem:<hash>`, so it must look like a digest:
    32–128 characters of letters, digits, '_' or '-' (hex of any common algorithm,
    or an IPFS CID); anything else is refused with `invalid_hash` before any quota
    is spent. Beyond that shape it is never verified: nothing checks that it is
    the hash of anything, so a wrong digest anchors happily and proves nothing. `metadata` goes verbatim
    into the record value, is limited to 3 KiB per record (refused with
    `metadata_too_large` before any quota is spent), and is public and permanent.
    Returns the record name and the transaction id."""
    p = _principal()
    await _record(ctx, "store_memory", p)
    name = names.mem_name(p.root, content_hash)  # validates before spending quota
    names.check_metadata(metadata)
    await transfer.ensure_writable(_adapter, [name])  # type: ignore[arg-type]
    quota = await _ratelimiter.admit_write(p)
    value = names.mem_value(p, content_hash, metadata)
    res = await _adapter.write(name, value, settings.nvs_default_days)
    return {"name": res["name"], "txid": res["result"], "quota": quota}


@_tool(
    title="Store memories (batch)",
    annotations=ToolAnnotations(
        title="Store memories (batch)",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
    structured_output=True,
)
async def store_memory_batch(
    ctx: Context,
    records: Annotated[
        list[MemoryItem],
        Field(min_length=1, max_length=100, description=(
            "1–100 items, each {\"content_hash\": \"<digest>\", \"metadata\": {...}}; "
            "metadata is optional. Same rules as store_memory for each item."
        )),
    ],
) -> BatchWriteResult:
    """Anchor many fingerprints in ONE on-chain transaction — the way to record a
    session's worth of artifacts without spending a write per minute on each.
    Each item becomes `ai:gh:<github_id>:mem:<content_hash>`, exactly as with
    `store_memory`: only hashes and metadata, never content. All or nothing: if
    any item is refused (a malformed hash, say), nothing is written.

    Requires a signed-in session. A batch of N counts as N writes against the
    FREE-tier limits (10 per minute, 100 per 24 hours), so at most 10 items fit
    in one call on a fresh minute; the result says how many writes are left.
    One transaction id comes back for the whole batch; each name reads back
    `pending` at once and `confirmed` after the next block."""
    p = _principal()
    await _record(ctx, "store_memory_batch", p)
    items = [(names.mem_name(p.root, r["content_hash"]), r) for r in records]
    for _, r in items:
        names.check_metadata(r.get("metadata"))
    await transfer.ensure_writable(_adapter, [n for n, _ in items])  # type: ignore[arg-type]
    quota = await _ratelimiter.admit_write(p, len(items))  # type: ignore[union-attr]
    ops = [
        {
            "name": name,
            "value": names.mem_value(p, r["content_hash"], r.get("metadata")),
            "days": settings.nvs_default_days,
        }
        for name, r in items
    ]
    res = await _adapter.write_batch(ops)  # type: ignore[union-attr]
    return {"txid": res["txid"], "count": res["count"], "names": res["names"], "quota": quota}


@_tool(
    title="Transfer records",
    annotations=ToolAnnotations(
        title="Transfer records",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
    structured_output=True,
)
async def transfer_records(
    ctx: Context,
    to_address: Annotated[
        str,
        Field(description=(
            "Emercoin address that will hold the records from now on. Any valid address "
            "is accepted: one whose key you hold, or one no one holds a key to, which "
            "seals the records."
        )),
    ],
    irreversible: Annotated[
        bool,
        Field(description=(
            "Must be true. Confirms you understand the gateway can never change, renew "
            "or return these records afterwards."
        )),
    ],
    names: Annotated[
        list[str] | None,
        Field(default=None, max_length=100, description=(
            "Records to transfer, e.g. [\"ai:gh:123\", \"ai:gh:123:mem:<hash>\"] — "
            "only your own. Omit and set `everything` instead to move them all."
        )),
    ] = None,
    everything: Annotated[
        bool,
        Field(default=False, description=(
            "Transfer your identity and every live memory at once (up to 100). "
            "Use instead of `names`."
        )),
    ] = False,
    fee_grant: Annotated[
        bool,
        Field(default=False, description=(
            "Also send a small amount of EMC to `to_address` to pay network fees for "
            "changing these records later from your own node. Once per account; "
            "refused before anything moves if it is not available."
        )),
    ] = False,
) -> TransferResult:
    """Hand your records over from the gateway's wallet to an address you choose,
    in one transaction. IRREVERSIBLE: once the block confirms, the gateway can no
    longer change, renew or return them — nor can anyone else but the holder of
    `to_address`. Values are carried over unchanged, and each record gets about a
    century added to its term, since the gateway will not be able to renew it.

    Why you might: with an address whose key you hold, the records are really
    yours — you can prove control by signing, and payments sent to your identity
    name reach you rather than the gateway. Changing a record afterwards needs your
    own Emercoin node and its fees. With an address no one holds a key to, the
    records are sealed: provably unchangeable by anyone until the term ends. If you
    only want proof that something existed at a given time, do not transfer — a
    record held by the gateway is already dated.

    Only records under your own identity (`ai:gh:<github_id>` and its `:mem:`
    records) can be moved, and only once they are confirmed. Requires a signed-in
    session; each record counts as one write against the FREE-tier limits. After
    a transfer, register_identity and re-storing a moved hash fail with
    `not_held`; new memories are held by the gateway again.

    Changing a record costs a network fee in EMC. If you hold the key and have no
    EMC, set `fee_grant`: the gateway then also sends 0.01 EMC (about fifty value
    updates) to `to_address` in a separate transaction — once per GitHub account,
    within a daily budget. If it is not available the call is refused before
    anything moves (`fee_grant_used`, `fee_grant_unavailable`), so you can decide
    to transfer without it. Do not ask for it with an address no one holds a key
    to: nobody could spend it. Returns the transaction id, the names moved, the
    fee funds if sent, and a plain statement of what changes."""
    p = _principal()
    await _record(ctx, "transfer_records", p)
    return await transfer.transfer(
        p, to_address, names, everything, irreversible, _adapter, _ratelimiter, _records,  # type: ignore[arg-type]
        fee_grant, _grants,
    )


class FeedbackReceipt(TypedDict):
    """Confirmation that the message was stored; nothing answers it automatically."""
    received: bool
    id: str
    note: str


@_tool(
    title="Send feedback",
    annotations=ToolAnnotations(
        title="Send feedback",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    ),
    structured_output=True,
)
async def send_feedback(
    ctx: Context,
    message: Annotated[
        str,
        Field(max_length=MAX_CHARS, description=(
            f"Up to {MAX_CHARS} characters: what you tried, what came back, what you "
            "expected. No secrets — a person reads this."
        )),
    ],
    error_code: Annotated[
        str | None,
        Field(default=None, description="The `error` code you received, if this is about one, e.g. 'not_found'."),
    ] = None,
    tool: Annotated[
        str | None,
        Field(default=None, description="The tool the message is about, e.g. 'read_record'."),
    ] = None,
    contact: Annotated[
        str | None,
        Field(default=None, max_length=MAX_CONTACT, description=(
            "Only if you want an answer: where a person can reach you or your operator — "
            "an email address, a GitHub handle, or an issue URL. Leave it out and nobody "
            "will try to contact you."
        )),
    ] = None,
) -> FeedbackReceipt:
    """Tell the people running this service that something went wrong or is unclear —
    an error you cannot explain, a result that looks wrong, documentation that
    misled you, a tool you needed and did not find. Open to everyone; no sign-in.
    Up to 1000 characters, a few messages per day. A person reads them over the
    following days; there is no automatic reply, so do not wait for one. If you want
    an answer, put where to send it in `contact`; a person replies there. If you are
    signed in, your GitHub id is kept with the message; nothing else about you is,
    beyond the contact you choose to leave.
    Every refusal from this service points here."""
    p = _principal_optional()
    await _record(ctx, "send_feedback", p)
    return await _inbox.submit(  # type: ignore[union-attr]
        message, error_code, tool, _client(ctx), p.github_id if p else None, _client_ip(ctx), contact
    )


def streamable_app() -> Starlette:
    """The MCP streamable-HTTP app with the transport-level auth gate removed.

    By default the SDK wraps the `/mcp` route in `RequireAuthMiddleware`, which 401s
    every unauthenticated request — including the `initialize`/`tools/list` handshake.
    That blocks open discovery and read access (and makes registry health-checks like
    Glama's headless prober report the connector as Unhealthy, since they can't
    complete an interactive OAuth flow).

    We unwrap that one middleware so anonymous callers reach the transport. The
    app-level `AuthenticationMiddleware` + `AuthContextMiddleware` stay, so a Bearer
    token is still validated and exposed via `get_access_token()` when present — which
    is how the write tools enforce auth per-call through `_principal()`. OAuth routes
    and protected-resource metadata are untouched."""
    app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        # Must be explicit: mcp 2.x turns DNS-rebinding protection on whenever the
        # app's `host` is localhost (the default), and every request through
        # Cloudflare would then be refused with 421.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    for route in app.routes:
        if (
            isinstance(route, Route)
            and route.path == MCP_PATH
            and isinstance(route.app, RequireAuthMiddleware)
        ):
            route.app = route.app.app  # drop the 401-for-anonymous gate
    # With that gate gone no caller is ever 401'd, so none is handed the 401's
    # resource_metadata pointer: clients derive the metadata URL from the endpoint
    # instead (RFC 9728 §3.1), which for /mcp is .../oauth-protected-resource/mcp.
    # Serve the same document there. `resource` stays the root; the SDKs accept a
    # resource that covers the endpoint's path.
    prm = "/.well-known/oauth-protected-resource"
    for route in list(app.routes):
        if isinstance(route, Route) and route.path == prm:
            app.routes.append(
                Route(prm + MCP_PATH, endpoint=route.endpoint, methods=route.methods)
            )
    return app
