"""Listing the records under one identity — the index of an agent's memory.

`read_record` needs a full name, hash included, so an agent starting a fresh
session could learn its github_id from `whoami` and still have no way to find
what it anchored before. This lists `ai:gh:<id>` and every `ai:gh:<id>:...`.

Deliberately narrow: the only expression ever sent to the node is that fixed
prefix, built from a validated root (names.root_name / Principal.root) and
escaped — never free caller input — because each scan walks the node's whole
name index. Results are cached per root for a minute, and the adapter runs at
most two scans at once.
"""
from __future__ import annotations

import json
import re

import redis.asyncio as redis

from .client import AdapterClient
from .names import github_id_of

CACHE_SECONDS = 60


def _parse(raw: dict, root: str) -> dict:
    name = raw["name"]
    try:
        value = json.loads(raw.get("value") or "")
    except ValueError:
        value = raw.get("value")
    prefix = root + ":mem:"
    content_hash = name[len(prefix):] if name.startswith(prefix) and len(name) > len(prefix) else None
    record = {
        "name": name,
        "kind": "memory" if content_hash else "identity" if name == root else "other",
        "registered_at": raw.get("registered_at"),
        "expires_in": raw.get("expires_in"),
        # The node omits `expired` on live names; say it outright either way.
        "expired": bool(raw.get("expired")),
    }
    if content_hash:
        record["content_hash"] = content_hash
    if isinstance(value, dict):
        # Records written by this gateway keep the caller's part under "metadata";
        # anything else (early test writes) is shown whole rather than guessed at.
        record["metadata"] = value.get("metadata", value)
        if record["kind"] == "identity":
            record["address"] = value.get("address")
    else:
        record["metadata"] = value
    return record


class RecordLister:
    def __init__(self, adapter: AdapterClient, redis_url: str) -> None:
        self._adapter = adapter
        self._redis = redis.from_url(redis_url, decode_responses=True)

    async def list(self, root: str) -> list[dict]:
        """Every record under identity `root` (e.g. "ai:gh:<id>"), newest first by
        the block it was written in."""
        key = f"records:{root}"
        cached = await self._redis.get(key)
        if cached is not None:
            return json.loads(cached)
        raw = await self._adapter.filter_names(f"^{re.escape(root)}(:|$)")
        records = sorted((_parse(r, root) for r in raw), key=lambda r: r["registered_at"] or 0, reverse=True)
        await self._redis.set(key, json.dumps(records), ex=CACHE_SECONDS)
        return records

    async def aclose(self) -> None:
        await self._redis.aclose()


def page(records: list[dict], root: str, limit: int, offset: int) -> dict:
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    chunk = records[offset:offset + limit]
    nxt = offset + len(chunk)
    return {
        "github_id": github_id_of(root),
        "root": root,
        "total": len(records),
        "offset": offset,
        "next_offset": nxt if nxt < len(records) else None,
        "records": chunk,
    }
