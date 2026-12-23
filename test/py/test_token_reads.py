"""GET /tokens and GET /tokens/{token_id} over a fake Sapphire and fake source chains."""

import asyncio
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from web3 import Web3

import src.api.routes as routes
import src.services.accounting_contract as accounting_contract
import src.services.cache as cache
from src.services.accounting_contract import AccountingContractService

BASE = 8453
ETH_ID = "0x" + "e1" * 32
USDC_ID = "0x" + "c2" * 32
LINK_ID = "0x" + "d3" * 32
UNKNOWN_ID = "0x" + "99" * 32
USDC = Web3.to_checksum_address("0x" + "aa" * 20)
LINK = Web3.to_checksum_address("0x" + "bb" * 20)
METADATA = {
    USDC: {"symbol": "USDC", "name": "USD Coin", "decimals": 6},
    LINK: {"symbol": "LINK", "name": "ChainLink Token", "decimals": 18},
}

MINUTE = 60
HOUR = 60 * MINUTE


def _erc20_data(address: str) -> bytes:
    return BASE.to_bytes(32, "big") + bytes.fromhex(address[2:])


class FakeChains:
    """The token registry on Sapphire and the ERC-20s on the source chain."""

    def __init__(self) -> None:
        self.registry = {
            ETH_ID: (0, BASE.to_bytes(32, "big")),
            USDC_ID: (1, _erc20_data(USDC)),
        }
        self.sapphire_reads: list[str] = []
        self.metadata_reads: Counter = Counter()
        self.failing: set[str] = set()  # "ids", token IDs or metadata fields
        self.hanging = False
        self.running = self.most_running = 0

    async def read_sapphire(self, key, answer):
        self.sapphire_reads.append(key)
        if key in self.failing:
            raise ConnectionError("sapphire unreachable")
        return answer

    async def read_metadata(self, address, field):
        self.metadata_reads[address, field] += 1
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        try:
            await asyncio.sleep(1 if self.hanging else 0)
        finally:
            self.running -= 1
        if field in self.failing:
            raise ConnectionError("source chain unreachable")
        return METADATA[address][field]


def _call(read, *args):
    return SimpleNamespace(call=lambda: read(*args))


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(cache, "time", clock)
    return clock


@pytest.fixture
def chains():
    return FakeChains()


@pytest.fixture
def service(chains, clock, monkeypatch):
    settings = SimpleNamespace(
        accounting_contract_address="0x" + "11" * 20,
        sapphire_rpc_url="https://sapphire.example",
        sapphire_rpc_headers={},
        sapphire_chain_id=23295,
        accounting_gas_limit=500_000,
        chain_rpc_urls={},
    )
    with patch("src.services.accounting_contract.RoflAppdClient"):
        service = AccountingContractService(settings)

    def registered_ids():
        ids = [bytes.fromhex(token_id[2:]) for token_id in chains.registry]
        return _call(chains.read_sapphire, "ids", ids)

    def token(token_id):
        key = Web3.to_hex(token_id)
        return _call(chains.read_sapphire, key, chains.registry[key])

    def erc20(address, abi):
        field = abi[0]["name"]
        return SimpleNamespace(
            functions={field: lambda: _call(chains.read_metadata, address, field)}
        )

    service.contract_reader = SimpleNamespace(
        functions=SimpleNamespace(getRegisteredTokens=registered_ids, tokens=token)
    )
    source_chain = SimpleNamespace(eth=SimpleNamespace(contract=erc20))
    monkeypatch.setattr(accounting_contract, "require_verified_web3", lambda *_: source_chain)
    return service


@pytest.fixture
def client(service, monkeypatch):
    monkeypatch.setattr(routes, "_service", service)
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def _get(client, token_id=None):
    return client.get("/v1/accounting/tokens" + (f"/{token_id}" if token_id else ""))


def test_both_routes_describe_registered_tokens(client):
    eth = {
        "token_id": ETH_ID,
        "token_type": 0,
        "token_type_name": "NativeEVM",
        "data": "0x" + "00" * 30 + "2105",
        "chain_id": BASE,
        "chain_name": "Base",
        "token_address": None,
        "symbol": "ETH",
        "name": "Ether",
        "decimals": 18,
    }
    usdc = {
        "token_id": USDC_ID,
        "token_type": 1,
        "token_type_name": "ERC20",
        "data": "0x" + "00" * 30 + "2105" + "aa" * 20,
        "chain_id": BASE,
        "chain_name": "Base",
        "token_address": USDC,
        "symbol": "USDC",
        "name": "USD Coin",
        "decimals": 6,
    }

    assert _get(client).json() == {"tokens": [eth, usdc]}
    assert _get(client, ETH_ID).json() == eth
    assert _get(client, USDC_ID.upper().replace("0X", "0x")).json() == usdc


def test_known_and_unknown_ids_need_no_sapphire_read_once_cached(client, chains):
    assert _get(client).status_code == 200
    chains.sapphire_reads.clear()

    assert _get(client, USDC_ID).status_code == 200
    assert _get(client, UNKNOWN_ID).status_code == 404
    assert _get(client).status_code == 200

    assert chains.sapphire_reads == []


def test_a_new_registration_shows_up_when_the_id_list_expires(client, chains, clock):
    assert _get(client, LINK_ID).status_code == 404
    chains.registry[LINK_ID] = (1, _erc20_data(LINK))

    clock.now += 5 * MINUTE + 1

    assert _get(client, LINK_ID).json()["symbol"] == "LINK"


def test_a_malformed_id_is_a_client_error(client):
    assert _get(client, "0x1234").status_code == 400


@pytest.mark.parametrize("failing_read", ["ids", USDC_ID])
@pytest.mark.parametrize("token_id", [None, USDC_ID])
def test_a_failed_sapphire_read_is_a_503_and_is_not_cached(client, chains, failing_read, token_id):
    chains.failing = {failing_read}
    assert _get(client, token_id).status_code == 503

    chains.failing = set()
    assert _get(client, token_id).status_code == 200


def test_paused_sapphire_reads_are_a_503(client, monkeypatch):
    """The identity check raises ValueError, which must not read as a malformed ID."""
    monkeypatch.setattr(accounting_contract, "is_url_verified", lambda *_: False)

    assert _get(client, USDC_ID).status_code == 503


def test_an_unreadable_field_is_null_and_waits_30_seconds(client, chains, clock, caplog):
    chains.failing = {"decimals"}
    usdc = _get(client, USDC_ID).json()
    assert (usdc["symbol"], usdc["name"], usdc["decimals"]) == ("USDC", "USD Coin", None)
    assert f"Failed to read decimals of token {USDC} on chain {BASE}" in caplog.text

    chains.failing = set()
    clock.now += 29
    assert _get(client, USDC_ID).json()["decimals"] is None
    assert _get(client).json()["tokens"][1]["decimals"] is None
    assert chains.metadata_reads[USDC, "decimals"] == 1

    clock.now += 2
    assert _get(client, USDC_ID).json()["decimals"] == 6


def test_decimals_outlive_an_outage_and_names_expire(client, chains, clock):
    assert _get(client, USDC_ID).status_code == 200
    chains.failing = {"symbol", "name", "decimals"}

    clock.now += HOUR + 1

    usdc = _get(client, USDC_ID).json()
    assert (usdc["symbol"], usdc["name"], usdc["decimals"]) == (None, None, 6)


def test_a_hanging_source_chain_costs_one_time_limit(client, chains, monkeypatch):
    chains.registry[LINK_ID] = (1, _erc20_data(LINK))
    chains.hanging = True
    monkeypatch.setattr(accounting_contract, "_TOKEN_METADATA_READ_TIMEOUT", 0.05)

    tokens = _get(client).json()["tokens"]

    assert [token["decimals"] for token in tokens] == [18, None, None]
    assert chains.most_running == 6  # symbol, name and decimals of both ERC-20s
