"""MCP usage statistics — lightweight Redis counters.

Records one event per remote-MCP tools/call: which tool, whether a caller was
authenticated (counted as a unique github_id, never stored by name in the public
view), the client (HTTP User-Agent), and a per-day total. Best-effort: a Redis
hiccup must never break a tool call. The public snapshot exposes aggregates only —
no per-user identities.

Refusals and failures are counted too — over MCP and REST — by where they
happened and their stable error code (see errors.py), so it shows where agents
get stuck and not only where they succeed. An error event holds the tool or
route, the code, the client and the time: never the caller, never the
arguments. `internal_error` is the one that means a bug on our side.
"""
from __future__ import annotations

import json
import logging
import time

import redis.asyncio as redis

log = logging.getLogger("edge.stats")

_RECENT_MAX = 200
_ERROR_DAYS_KEPT = 35 * 86400  # per-day breakdowns; the all-time totals stay
INTERNAL = "internal_error"

# The MCP OAuth sign-in, in order. Where the counts fall off between two steps is
# where agents (or the people behind them) give up before any tool call.
SIGNIN_STEPS = (
    "client_registered",   # the MCP client registered itself (DCR)
    "authorize_started",   # sent to GitHub's consent screen
    "github_denied",       # came back from GitHub with an error — usually "cancel"
    "state_expired",       # came back after the 10-minute window, or with a stale link
    "github_failed",       # GitHub accepted, but exchanging its code failed
    "github_ok",           # GitHub sign-in done, our code handed to the client
    "key_ok",              # key signature verified, our code handed to the client
    "token_issued",        # the client redeemed it: signed in
    "token_refreshed",     # a later session renewed its token
)


class Stats:
    def __init__(self, url: str) -> None:
        self._redis = redis.from_url(url, decode_responses=True)

    async def record_call(self, tool: str, github_id: int | None, client: str) -> None:
        """Best-effort: increment the counters for one MCP tools/call."""
        try:
            ts = int(time.time())
            day = time.strftime("%Y-%m-%d", time.gmtime(ts))
            pipe = self._redis.pipeline()
            pipe.incr("mcp:total")
            pipe.hincrby("mcp:tools", tool, 1)
            pipe.hincrby("mcp:daily", day, 1)
            if github_id is not None:
                pipe.sadd("mcp:callers", github_id)
            if client:
                pipe.hincrby("mcp:clients", client[:80], 1)
            pipe.lpush("mcp:recent", json.dumps({"ts": ts, "tool": tool, "client": client[:80]}))
            pipe.ltrim("mcp:recent", 0, _RECENT_MAX - 1)
            await pipe.execute()
        except Exception as exc:  # noqa: BLE001 — stats must never break a call
            log.warning("stats record failed: %s", exc)

    async def record_error(self, where: str, code: str, client: str, detail: str | None = None) -> None:
        """Best-effort: count one refusal or failure at `where` (a tool or a route).

        `detail` is for failures on our side (node_error, internal_error): what was
        asked and what came back, kept in the recent list so the digest can show it
        after the container that logged it has been replaced."""
        try:
            ts = int(time.time())
            day = time.strftime("%Y-%m-%d", time.gmtime(ts))
            key = f"{where}:{code}"
            pipe = self._redis.pipeline()
            pipe.hincrby("mcp:errors", key, 1)
            pipe.hincrby("mcp:errors:daily", day, 1)
            pipe.hincrby(f"mcp:errors:day:{day}", key, 1)
            pipe.expire(f"mcp:errors:day:{day}", _ERROR_DAYS_KEPT)
            if code == INTERNAL:
                pipe.incr("mcp:errors:internal")
            entry = {"ts": ts, "where": where, "code": code, "client": client[:80]}
            if detail:
                entry["detail"] = detail[:300]
            pipe.lpush("mcp:errors:recent", json.dumps(entry, ensure_ascii=False))
            pipe.ltrim("mcp:errors:recent", 0, _RECENT_MAX - 1)
            await pipe.execute()
        except Exception as exc:  # noqa: BLE001 — stats must never break a call
            log.warning("stats error record failed: %s", exc)

    async def record_signin(self, step: str) -> None:
        """Best-effort: count one step of the MCP OAuth sign-in (see SIGNIN_STEPS)."""
        try:
            day = time.strftime("%Y-%m-%d", time.gmtime())
            pipe = self._redis.pipeline()
            pipe.hincrby("oauth:funnel", step, 1)
            pipe.hincrby(f"oauth:funnel:day:{day}", step, 1)
            pipe.expire(f"oauth:funnel:day:{day}", _ERROR_DAYS_KEPT)
            await pipe.execute()
        except Exception as exc:  # noqa: BLE001 — stats must never break a sign-in
            log.warning("stats sign-in record failed: %s", exc)

    async def _signin_last(self, days: int) -> dict:
        now = time.time()
        pipe = self._redis.pipeline()
        for i in range(days):
            pipe.hgetall(f"oauth:funnel:day:{time.strftime('%Y-%m-%d', time.gmtime(now - i * 86400))}")
        out: dict = {}
        for day in await pipe.execute():
            for step, n in (day or {}).items():
                out[step] = out.get(step, 0) + int(n)
        return out

    async def snapshot(self) -> dict:
        """Aggregate view (no per-user identities)."""
        try:
            pipe = self._redis.pipeline()
            pipe.get("mcp:total")
            pipe.hgetall("mcp:tools")
            pipe.hgetall("mcp:daily")
            pipe.scard("mcp:callers")
            pipe.hgetall("mcp:clients")
            pipe.lrange("mcp:recent", 0, 49)
            pipe.hgetall("mcp:errors")
            pipe.hgetall("mcp:errors:daily")
            pipe.lrange("mcp:errors:recent", 0, 49)
            pipe.hgetall("oauth:funnel")
            pipe.hgetall("feedback:daily")
            pipe.hgetall("grant:daily")
            pipe.hgetall("grant:emc:daily")
            pipe.hgetall("grant:failed:daily")
            (total, tools, daily, callers, clients, recent, errors, errors_daily,
             errors_recent, signin, feedback, grants, grants_emc, grants_failed) = await pipe.execute()
            signin_30 = await self._signin_last(30)
        except Exception as exc:  # noqa: BLE001
            log.warning("stats snapshot failed: %s", exc)
            return {"error": "stats unavailable"}
        return {
            "total_calls": int(total or 0),
            "unique_callers": int(callers or 0),
            "tools": {k: int(v) for k, v in (tools or {}).items()},
            "clients": {k: int(v) for k, v in (clients or {}).items()},
            "daily": {k: int(v) for k, v in (daily or {}).items()},
            "recent": [json.loads(x) for x in (recent or [])],
            "errors": {
                "total": sum(int(v) for v in (errors or {}).values()),
                "by_code": {k: int(v) for k, v in (errors or {}).items()},
                "daily": {k: int(v) for k, v in (errors_daily or {}).items()},
                "recent": [json.loads(x) for x in (errors_recent or [])],
            },
            # How many messages agents sent through send_feedback — the count only;
            # the messages themselves are read by a person, never published.
            "feedback": {
                "total": sum(int(v) for v in (feedback or {}).values()),
                "daily": {k: int(v) for k, v in (feedback or {}).items()},
            },
            # Network-fee funds sent with transfers (grant.py): counts and EMC
            # only, no accounts or addresses — those are on-chain for anyone to see.
            "fee_grants": {
                "total": sum(int(v) for v in (grants or {}).values()),
                "emc_total": round(sum(float(v) for v in (grants_emc or {}).values()), 8),
                "failed": sum(int(v) for v in (grants_failed or {}).values()),
                "daily": {k: int(v) for k, v in (grants or {}).items()},
            },
            "signin": {
                "steps": list(SIGNIN_STEPS),
                "all_time": {k: int(v) for k, v in (signin or {}).items()},
                "last_30_days": signin_30,
            },
        }

    async def aclose(self) -> None:
        await self._redis.aclose()
