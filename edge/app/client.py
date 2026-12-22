"""HTTP client for the node adapter.

The edge speaks plain REST to the adapter and never touches RPC. Adapter errors
are surfaced as `AdapterError` (status + detail) so edge routes can either let
them propagate (a global handler maps them to HTTP responses) or special-case
them (e.g. a 404 identity lookup during agent-login).
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx


class AdapterError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"adapter {status_code}: {detail}")


def _name_path(name: str) -> str:
    """A record name as one safe path under an adapter route.

    The name is user input and is appended to the adapter URL; httpx resolves
    `..` segments, so `/nvs/x/../../wallet/balance` used to reach other adapter
    routes (carrying the internal key). Dot segments and control characters are
    refused; everything else, including `% ? # \\`, is percent-encoded so the
    adapter decodes back to exactly the name that was asked for.
    """
    if (
        not name
        or any(seg in (".", "..") for seg in name.split("/"))
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
    ):
        raise AdapterError(404, "no such name")
    return quote(name, safe=":/@")


class AdapterClient:
    def __init__(self, base_url: str, internal_key: str = "", timeout: float = 30.0) -> None:
        headers = {"X-Internal-Key": internal_key} if internal_key else {}
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout)

    async def _request(self, method: str, path: str, **kw: Any) -> Any:
        try:
            resp = await self._client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise AdapterError(502, f"adapter unreachable: {exc}")
        if resp.status_code >= 400:
            detail = resp.json().get("detail") if "application/json" in resp.headers.get("content-type", "") else resp.text
            raise AdapterError(resp.status_code, detail or resp.reason_phrase)
        return resp.json()

    # node passthrough
    async def info(self) -> dict:
        return await self._request("GET", "/info")

    async def status(self) -> dict:
        return await self._request("GET", "/status")

    async def state(self) -> dict:
        return await self._request("GET", "/")

    # nvs
    async def write(self, name: str, value: Any, days: int) -> dict:
        return await self._request("POST", "/nvs", json={"name": name, "value": value, "days": days})

    async def write_batch(self, operations: list[dict]) -> dict:
        return await self._request("POST", "/nvs/batch", json={"operations": operations})

    async def transfer(self, names: list[str], toaddress: str, days: int) -> dict:
        return await self._request(
            "POST", "/nvs/transfer", json={"names": names, "toaddress": toaddress, "days": days}
        )

    async def read(self, name: str) -> dict:
        return await self._request("GET", f"/nvs/{_name_path(name)}")

    async def holder(self, name: str) -> dict:
        return await self._request("GET", f"/holder/{_name_path(name)}")

    async def history(self, name: str) -> dict:
        return await self._request("GET", f"/history/{_name_path(name)}")

    async def filter_names(self, regex: str) -> list[dict]:
        return (await self._request("GET", "/names/filter", params={"regex": regex}))["names"]

    async def address_is_valid(self, address: str) -> bool:
        return bool((await self._request("GET", f"/addresses/{quote(address, safe='')}/valid"))["isvalid"])

    async def address_names(self, address: str) -> dict:
        return await self._request("GET", f"/addresses/{quote(address, safe='')}/names")

    # wallet
    async def send(self, address: str, amount: float, comment: str) -> dict:
        return await self._request(
            "POST", "/wallet/send", json={"address": address, "amount": amount, "comment": comment}
        )

    # crypto
    async def verify(self, address: str, signature: str, message: str) -> bool:
        res = await self._request(
            "POST", "/verify",
            json={"address": address, "signature": signature, "message": message},
        )
        return bool(res.get("valid"))

    async def get_identity(self, name: str) -> dict:
        """Read an identity record, returning {} if it doesn't exist yet."""
        try:
            return await self.read(name)
        except AdapterError as exc:
            if exc.status_code == 404:
                return {}
            raise

    async def aclose(self) -> None:
        await self._client.aclose()
