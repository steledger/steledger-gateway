"""Emercoin node adapter — RPC↔REST.

Translates the node's JSON-RPC into a plain HTTP REST surface so other services
never have to speak RPC. It does NO user authorization: it trusts its callers
(the internal docker network, or the edge service). The only gate is an optional
shared `X-Internal-Key` for when the adapter is reachable beyond a trusted
network. Browse the surface at `/docs`.
"""
from __future__ import annotations

import asyncio
import hmac
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from . import nvs, payout
from .config import settings
from .rpc import EmercoinRPC, RPCError


def require_internal_key(
    request: Request, x_internal_key: str | None = Header(default=None)
) -> None:
    """Shared-secret gate. No-op when `internal_key` is unset (dev). `/healthz`
    stays open for liveness probes."""
    if not settings.internal_key or request.url.path == "/healthz":
        return
    if not hmac.compare_digest((x_internal_key or "").encode(), settings.internal_key.encode()):
        raise HTTPException(status_code=401, detail="missing or invalid X-Internal-Key")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.rpc = EmercoinRPC(settings.rpc_url, settings.rpc_user, settings.rpc_password)
    yield
    await app.state.rpc.aclose()


app = FastAPI(
    title="Emercoin Node Adapter",
    version="0.0.1",
    lifespan=lifespan,
    dependencies=[Depends(require_internal_key)],
)


def get_rpc(request: Request) -> EmercoinRPC:
    return request.app.state.rpc


# Public reads — open to anyone, no sign-in — share the node with the gateway's
# writes and the swap's payouts, and the node serves RPC on a few threads (4 by
# default, 16 queued). One read is a cheap key lookup; a flood of them would still
# fill that queue. So at most READ_SLOTS run at once, the rest wait here, and a
# read that cannot start within READ_WAIT seconds is turned away with 503 rather
# than left hanging. Lookups that writes depend on (/holder, /valid) stay outside.
READ_SLOTS = 3
READ_WAIT = 5.0
_read_slots = asyncio.Semaphore(READ_SLOTS)


async def public_read_slot():
    try:
        await asyncio.wait_for(_read_slots.acquire(), READ_WAIT)
    except TimeoutError:
        raise HTTPException(status_code=503, detail="node busy: too many reads at once, retry shortly")
    try:
        yield
    finally:
        _read_slots.release()


# --- schemas ---------------------------------------------------------------

class WriteRequest(BaseModel):
    name: str
    value: object = Field(..., description="dict (JSON-encoded for you) or a raw string")
    days: int | None = Field(default=None, description="lifetime; defaults to node policy")


class WriteOp(BaseModel):
    name: str
    value: object
    days: int | None = None


class BatchWriteRequest(BaseModel):
    operations: list[WriteOp] = Field(..., min_length=1, max_length=100)


class TransferRequest(BaseModel):
    names: list[str] = Field(..., min_length=1, max_length=100)
    toaddress: str = Field(..., description="destination Emercoin address; any valid one")
    days: int = Field(..., gt=0, description="days added to each name's remaining term")


class VerifyRequest(BaseModel):
    address: str
    signature: str
    message: str


class SendRequest(BaseModel):
    address: str = Field(..., description="destination EMC address")
    amount: float = Field(..., gt=0, description="amount in EMC")
    comment: str | None = Field(default=None, description="local wallet memo (not on-chain)")
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=200,
        description="send at most once per key; a retry returns the earlier txid. "
                    "Stored as the wallet comment (replaces `comment`).",
    )


# --- health / status -------------------------------------------------------

@app.get("/")
async def root(rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Aggregated node + wallet state. Never 500s — probed independently."""
    node: dict = {"ok": False}
    wallet: dict = {"ok": False}
    try:
        info = await rpc.call("getinfo")
        node["ok"] = True
        node["version"] = info.get("fullversion")
        node["connections"] = info.get("connections")
        try:
            chain = await rpc.call("getblockchaininfo")
            progress = chain.get("verificationprogress")
            node["blocks"] = chain.get("blocks")
            node["headers"] = chain.get("headers")
            node["verificationprogress"] = progress
            node["synced"] = bool(progress is not None and progress > 0.9999)
        except Exception:
            node["blocks"] = info.get("blocks")
            node["synced"] = None

        wallet["ok"] = True
        wallet["encrypted"] = info.get("encrypted")
        wallet["balance"] = info.get("balance")
        try:
            winfo = await rpc.call("getwalletinfo")
            wallet["unconfirmed"] = winfo.get("unconfirmed_balance")
            if not info.get("encrypted"):
                wallet["locked"] = None
            else:
                wallet["locked"] = winfo.get("unlocked_until", 0) == 0
        except Exception:
            wallet["locked"] = None
    except Exception as exc:
        node["error"] = str(exc) or exc.__class__.__name__

    status = "ok" if node.get("synced") else ("syncing" if node["ok"] else "down")
    return {
        "service": "emercoin-node-adapter",
        "version": app.version,
        "status": status,
        "node": node,
        "wallet": wallet,
        "docs": "/docs",
    }


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.get("/info")
async def info(rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    try:
        return await rpc.call("getinfo")
    except RPCError as exc:
        raise HTTPException(status_code=502, detail=f"node rpc error: {exc.message}")


@app.get("/status")
async def status(rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Node sync status — while syncing, `synced` is false and progress < 1."""
    try:
        info_res = await rpc.call("getinfo")
        chain = await rpc.call("getblockchaininfo")
    except RPCError as exc:
        raise HTTPException(status_code=502, detail=f"node rpc error: {exc.message}")
    progress = chain.get("verificationprogress")
    return {
        "version": info_res.get("fullversion"),
        "blocks": chain.get("blocks"),
        "headers": chain.get("headers"),
        "verificationprogress": progress,
        "connections": info_res.get("connections"),
        "synced": bool(progress is not None and progress > 0.9999),
    }


# --- NVS (generic) ---------------------------------------------------------

@app.post("/nvs")
async def write(req: WriteRequest, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Create or update one NVS name (name_new / name_update chosen for you)."""
    days = req.days if req.days is not None else settings.nvs_default_days
    try:
        result = await nvs.write_record(rpc, req.name, req.value, days)
    except RPCError as exc:
        raise _name_op_error("nvs write failed", exc)
    return {"name": req.name, "result": result}


@app.post("/nvs/batch")
async def write_batch(req: BatchWriteRequest, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Atomically store many NVS records in one transaction (name_updatemany)."""
    ops = [
        {
            "name": op.name,
            "value": op.value,
            "days": op.days if op.days is not None else settings.nvs_default_days,
        }
        for op in req.operations
    ]
    try:
        txid = await nvs.write_batch(rpc, ops)
    except RPCError as exc:
        raise _name_op_error("batch write failed", exc)
    return {"txid": txid, "count": len(ops), "names": [op["name"] for op in ops]}


@app.post("/nvs/transfer")
async def transfer(req: TransferRequest, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Move names this wallet holds to another address, in one transaction
    (name_updatemany with `toaddress`). Irreversible: afterwards this wallet can
    neither change nor renew them. Values are kept byte for byte."""
    if len(set(req.names)) != len(req.names):
        raise HTTPException(status_code=400, detail="a name may appear only once per transfer")
    try:
        txid = await nvs.transfer(rpc, req.names, req.toaddress, req.days)
    except nvs.TransferError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    except RPCError as exc:
        raise _name_op_error("transfer failed", exc)
    return {"txid": txid, "count": len(req.names), "names": req.names, "toaddress": req.toaddress}


# Node refusals that are the caller's situation, not a fault: 409 so the edge can
# tell an agent what to do instead of reporting a gateway error.
_CONFLICTS = ("pending operations", "is not yours", "on an inactive name", "on an unexpired name")


def _name_op_error(what: str, exc: RPCError) -> HTTPException:
    status = 409 if any(c in exc.message for c in _CONFLICTS) else 502
    return HTTPException(status_code=status, detail=f"{what}: {exc.message}")


@app.get("/holder/{name:path}")
async def holder(name: str, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Whether this wallet can still write a name: free, ours, or foreign."""
    try:
        return await nvs.holder(rpc, name)
    except RPCError as exc:
        raise HTTPException(status_code=502, detail=f"node rpc error: {exc.message}")


@app.get("/history/{name:path}", dependencies=[Depends(public_read_slot)])
async def name_history(name: str, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Value history of an NVS name (name_history)."""
    try:
        return {"name": name, "history": await nvs.show_history(rpc, name)}
    except RPCError as exc:
        raise HTTPException(status_code=404, detail=f"name not found: {exc.message}")


@app.get("/addresses/{address}/valid")
async def address_valid(address: str, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Whether the node accepts this as an address (validateaddress). Costs no fee."""
    try:
        return {"address": address, "isvalid": await nvs.address_is_valid(rpc, address)}
    except RPCError as exc:
        raise HTTPException(status_code=502, detail=f"node rpc error: {exc.message}")


@app.get("/addresses/{address}/names", dependencies=[Depends(public_read_slot)])
async def address_names(address: str, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """All names owned by an address (name_scan_address) — basis for record export.

    Requires the node's name-address index (`nameaddress=1` in emercoin.conf);
    reported as 501 when it isn't enabled.

    The node answers "found nothing" (code -4) both for an address that holds no
    names and for one that isn't an address at all, so validateaddress tells them
    apart: an empty list for the first, 400 for the second.
    """
    try:
        return {"address": address, "names": await nvs.names_for_address(rpc, address)}
    except RPCError as exc:
        if exc.code == -20 or "index is not available" in exc.message:
            raise HTTPException(
                status_code=501,
                detail=f"name-address index disabled on the node: {exc.message}",
            )
        if exc.message != "found nothing":
            raise HTTPException(status_code=502, detail=f"node rpc error: {exc.message}")
    try:
        valid = await nvs.address_is_valid(rpc, address)
    except RPCError as exc:
        raise HTTPException(status_code=502, detail=f"node rpc error: {exc.message}")
    if not valid:
        raise HTTPException(status_code=400, detail=f"{address!r} is not a valid Emercoin address")
    return {"address": address, "names": []}


@app.get("/names/filter")
async def filter_names(regex: str, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Names matching a regular expression (name_filter). Policy-free: the edge
    decides which expressions it ever sends. Slow by nature — see nvs.filter_names."""
    try:
        return {"names": await nvs.filter_names(rpc, regex)}
    except RPCError as exc:
        raise HTTPException(status_code=502, detail=f"name_filter failed: {exc.message}")


@app.get("/nvs/{name:path}", dependencies=[Depends(public_read_slot)])
async def read(name: str, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Read an NVS record. A confirmed value comes from the name DB; a name written
    but not yet mined is reported as `pending` from the mempool.

    A name can be confirmed AND have an unmined update sitting in the mempool (e.g.
    right after a re-register / key rotation). In that case `name_show` still
    returns the OLD value, so we flag `pending_update` and attach the in-flight
    mempool entry — otherwise a caller would mistake the stale value for the latest.
    """
    try:
        record = await nvs.show_record(rpc, name)
    except RPCError:
        pending = await nvs.find_in_mempool(rpc, name)
        if pending is not None:
            return {"status": "pending", **pending}
        raise HTTPException(status_code=404, detail=f"name not found: {name}")
    record["status"] = "confirmed"
    pending = await nvs.find_in_mempool(rpc, name)
    if pending is not None:
        record["pending_update"] = True
        record["pending"] = pending
    return record


# --- crypto / wallet -------------------------------------------------------

@app.post("/verify")
async def verify(req: VerifyRequest, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Verify a signed message (verifymessage) — pure crypto, works while syncing.

    A malformed address (-3) or a signature that isn't base64 (-5) is a signature
    that doesn't verify, not a node fault: it answers `valid: false`.
    """
    try:
        valid = await rpc.call("verifymessage", req.address, req.signature, req.message)
    except RPCError as exc:
        if exc.code in (-3, -5):
            return {"valid": False}
        raise HTTPException(status_code=502, detail=f"verify failed: {exc.message}")
    return {"valid": bool(valid)}


@app.get("/wallet/address")
async def wallet_address(label: str = "gateway", rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Fresh receive address for funding the hot-wallet with EMC."""
    try:
        address = await rpc.call("getnewaddress", label)
    except RPCError as exc:
        raise HTTPException(status_code=502, detail=f"node rpc error: {exc.message}")
    return {"address": address, "label": label}


@app.get("/wallet/balance")
async def wallet_balance(rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Hot-wallet balance — confirm funds arrived before testing NVS writes."""
    try:
        return {
            "balance": await rpc.call("getbalance"),
            "unconfirmed": await rpc.call("getunconfirmedbalance"),
        }
    except RPCError as exc:
        raise HTTPException(status_code=502, detail=f"node rpc error: {exc.message}")


@app.post("/wallet/send")
async def wallet_send(req: SendRequest, rpc: EmercoinRPC = Depends(get_rpc)) -> dict:
    """Send EMC from the hot-wallet (sendtoaddress). Internal payout primitive —
    the only thing gating it is `X-Internal-Key`, so keep this adapter off any
    untrusted network. Returns the spending txid.

    Caller-facing errors are mapped from the node: a locked wallet (encrypted and
    not unlocked) is 409, insufficient funds / invalid address are 400."""
    try:
        if req.idempotency_key:
            try:
                done = await payout.send_once(rpc, req.address, req.amount, req.idempotency_key)
            except payout.KeyConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc))
            return {"address": req.address, "amount": req.amount, **done}
        txid = await rpc.call("sendtoaddress", req.address, req.amount, req.comment or "")
    except RPCError as exc:
        if exc.code == -13:  # wallet locked (encrypted, walletpassphrase needed)
            raise HTTPException(status_code=409, detail=f"wallet locked: {exc.message}")
        if exc.code in (-6, -5, -3):  # insufficient funds / invalid address / invalid amount
            raise HTTPException(status_code=400, detail=exc.message)
        raise HTTPException(status_code=502, detail=f"send failed: {exc.message}")
    return {"txid": txid, "address": req.address, "amount": req.amount}
