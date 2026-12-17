"""The request privana sends to the KYT service and how it reads the answer."""

import functools
import json
from types import SimpleNamespace

import httpx
import pytest

import src.clients.kyt as kyt

real_screen = kyt.screen  # conftest replaces kyt.screen in every test


@pytest.mark.asyncio
async def test_screen_posts_the_txes_with_the_api_key_and_reads_the_verdicts(monkeypatch):
    seen = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), auth=request.headers["authorization"])
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"verdicts": {"0xaa": "flagged", "0xbb": "pending"}})

    monkeypatch.setattr(
        kyt,
        "load_settings",
        lambda: SimpleNamespace(kyt_api_url="https://kyt.example", kyt_api_key="key"),
    )
    monkeypatch.setattr(
        kyt.httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    txes = [
        {"tx_hash": "0xaa", "from_address": "0xcc", "amount": 5, "block": 1},
        {"tx_hash": "0xbb", "from_address": "0xdd", "amount": 7, "block": 2},
    ]

    verdicts = await real_screen(8453, None, "0xee", txes)

    assert verdicts == {"0xaa": kyt.KytVerdict.FLAGGED, "0xbb": kyt.KytVerdict.PENDING}
    assert seen["url"] == "https://kyt.example/screen"
    assert seen["auth"] == "Bearer key"
    assert seen["body"] == {
        "chain_id": 8453,
        "token_address": None,
        "beneficiary": "0xee",
        "txes": [
            {"tx_hash": "0xaa", "from_address": "0xcc", "amount": 5},
            {"tx_hash": "0xbb", "from_address": "0xdd", "amount": 7},
        ],
    }
