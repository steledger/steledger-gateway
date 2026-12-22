"""Send EMC at most once per idempotency key.

A caller that times out cannot know whether the node already broadcast the
payment. Retrying blindly pays twice. So a keyed send first asks the wallet
whether a payment carrying that key already exists, and only sends if none does.

The wallet is the record, not the caller's database: `sendtoaddress` writes the
transaction (with its comment) into the wallet before it returns, and
`listtransactions` lists wallet transactions from the mempool and from mined
blocks alike. So a payment is found the moment the node has created it, with no
wait for propagation or for a block. Peers learning of it ~10 minutes later does
not matter here, because we are asking our own wallet, not the network.

Two things still have to be handled:
  * two calls with the same key in the same instant: a per-key lock makes the
    second wait for the first and then find its payment;
  * a call that is still inside the node's `sendtoaddress` when the retry
    arrives: the node holds the wallet lock for the whole send, so the retry's
    `listtransactions` queues behind it and sees the result.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from .rpc import EmercoinRPC

# How far back to look. A retry comes seconds to minutes after the first try;
# this is far more transactions than the wallet makes in that time.
LOOKBACK = 2000

_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


class KeyConflict(Exception):
    """The key was used before for a different address or amount."""


def _same_amount(a: float, b: float) -> bool:
    return abs(abs(a) - abs(b)) < 1e-6


async def find_payment(rpc: EmercoinRPC, key: str) -> dict[str, Any] | None:
    """The wallet's own outgoing payment carrying `key` as its comment, if any."""
    txs = await rpc.call("listtransactions", "*", LOOKBACK, 0)
    for tx in reversed(txs):
        if tx.get("category") == "send" and tx.get("comment") == key:
            return tx
    return None


async def send_once(rpc: EmercoinRPC, address: str, amount: float, key: str) -> dict[str, Any]:
    """Pay `address` once for `key`. Returns the txid and whether it was already sent."""
    async with _locks[key]:
        found = await find_payment(rpc, key)
        if found is not None:
            if found.get("address") != address or not _same_amount(found.get("amount", 0), amount):
                raise KeyConflict(f"key {key!r} was already used for another payment")
            return {"txid": found["txid"], "already_sent": True}
        # The key is the wallet comment: that is what makes the next lookup work.
        txid = await rpc.call("sendtoaddress", address, amount, key)
        return {"txid": txid, "already_sent": False}
