from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from fakes import ACCOUNTING, CHAIN_ID, CHAIN_URL, SAPPHIRE_URL, Chains

from privana_healthcheck.chain import Rpc
from privana_healthcheck.payout import PayoutCheck


@pytest.fixture
def chains() -> Chains:
    return Chains()


@pytest.fixture
async def http(chains: Chains) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(chains.handle)) as client:
        yield client


@pytest.fixture
def sapphire(http: httpx.AsyncClient) -> Rpc:
    return Rpc(SAPPHIRE_URL, http)


@pytest.fixture
def chain(http: httpx.AsyncClient) -> Rpc:
    return Rpc(CHAIN_URL, http)


@pytest.fixture
def check(sapphire: Rpc, chain: Rpc) -> PayoutCheck:
    return PayoutCheck(sapphire, ACCOUNTING, {CHAIN_ID: chain})
