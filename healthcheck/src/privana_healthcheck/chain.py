"""JSON-RPC to one chain. An error names the method and never the URL, which can
carry an API key."""

from __future__ import annotations

from typing import Any

import httpx


class ChainError(Exception):
    pass


class Rpc:
    def __init__(self, url: str, http: httpx.AsyncClient) -> None:
        self._url = url
        self._http = http

    async def call(self, method: str, *params: Any) -> Any:
        try:
            reply = await self._http.post(
                self._url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            )
            reply.raise_for_status()
            body = reply.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ChainError(f"{method}: {type(exc).__name__}") from None
        if not isinstance(body, dict) or "result" not in body:
            error = body.get("error") if isinstance(body, dict) else body
            raise ChainError(f"{method}: {str(error)[:200]}")
        return body["result"]

    async def eth_call(self, to: str, data: bytes, block: str = "latest") -> bytes:
        result = await self.call("eth_call", {"to": to, "data": "0x" + data.hex()}, block)
        out = bytes.fromhex(str(result).removeprefix("0x"))
        if not out:
            raise ChainError(f"eth_call to {to} returned nothing")
        return out
