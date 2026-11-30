from __future__ import annotations

from typing import Any

import pytest
from fakes import ACCOUNTING, CHAIN_ID, OTHER, PROBE, TOKEN_ID, Chains

from privana_healthcheck.chain import Rpc
from privana_healthcheck.payout import PayoutCheck, Status

USER = PROBE.address


@pytest.mark.parametrize("native", [False, True])
async def test_payout_in_a_block_is_paid(check: PayoutCheck, chains: Chains, native: bool) -> None:
    index = chains.request(USER, 5, native=native)
    chains.pay(index)
    chains.old_blocks = False

    payout = await check.verify(index)

    assert (payout.status, payout.chain_id) == (Status.PAID, CHAIN_ID)
    assert payout.tx_hash == chains.payout_hash(index)


async def test_reverted_payout_is_failed(check: PayoutCheck, chains: Chains) -> None:
    index = chains.request(USER, 5)
    chains.pay(index, status=0)

    assert (await check.verify(index)).status is Status.FAILED


@pytest.mark.parametrize("log", [{"to": USER}, {"amount": 4}, {"address": OTHER}, {}])
async def test_payout_without_the_transfer_is_failed(
    check: PayoutCheck, chains: Chains, log: dict[str, Any]
) -> None:
    index = chains.request(USER, 5)
    chains.pay(index, log=log)

    assert (await check.verify(index)).status is Status.FAILED


@pytest.mark.parametrize("resolved, detail", [(False, "not resolved"), (True, "resolved")])
async def test_payout_not_in_a_block_is_pending(
    check: PayoutCheck, chains: Chains, resolved: bool, detail: str
) -> None:
    index = chains.request(USER, 5, resolved=resolved)
    chains.old_blocks = False

    payout = await check.verify(index)

    assert (payout.status, payout.detail) == (Status.PENDING, detail)


@pytest.mark.parametrize("field, value", [("to", OTHER), ("amount", 4)])
async def test_native_payout_of_another_address_or_amount_is_failed(
    check: PayoutCheck, chains: Chains, field: str, value: Any
) -> None:
    index = chains.request(USER, 5, native=True)
    chains.withdrawals[index][field] = value
    chains.pay(index)

    assert (await check.verify(index)).status is Status.FAILED


async def test_payout_sent_at_an_older_gas_price_is_paid(
    check: PayoutCheck, chains: Chains
) -> None:
    index = chains.request(USER, 5)
    chains.pay(index)
    sent = chains.payout_hash(index)
    chains.gas_price //= 10

    payout = await check.verify(index)

    assert (payout.status, payout.tx_hash) == (Status.PAID, sent)
    assert sent != chains.payout_hash(index)


async def test_payout_whose_old_block_is_not_served_is_unverified(
    check: PayoutCheck, chains: Chains
) -> None:
    index = chains.request(USER, 5)
    chains.pay(index)
    chains.gas_price //= 10
    chains.old_blocks = False

    payout = await check.verify(index)

    assert (payout.status, payout.tx_hash) == (Status.UNVERIFIED, chains.payout_hash(index))


async def test_used_nonce_without_a_receipt_is_unverified(
    check: PayoutCheck, chains: Chains
) -> None:
    index = chains.request(USER, 5)
    chains.pay(index)
    chains.receipts.clear()

    payout = await check.verify(index)

    assert payout.status is Status.UNVERIFIED
    assert "nonce 0 is used" in payout.detail


async def test_sapphire_that_cannot_be_read_is_unverified(
    check: PayoutCheck, chains: Chains
) -> None:
    index = chains.request(USER, 5)
    chains.pay(index)
    chains.down.add("sapphire")

    payout = await check.verify(index)

    assert (payout.status, payout.tx_hash) == (Status.UNVERIFIED, None)


async def test_chain_that_cannot_be_read_is_unverified(check: PayoutCheck, chains: Chains) -> None:
    index = chains.request(USER, 5)
    chains.pay(index)
    chains.down.add("chain")

    payout = await check.verify(index)

    assert (payout.status, payout.tx_hash) == (Status.UNVERIFIED, chains.payout_hash(index))


async def test_chain_without_an_rpc_is_unverified(chains: Chains, sapphire: Rpc) -> None:
    index = chains.request(USER, 5)
    chains.pay(index)
    check = PayoutCheck(sapphire, ACCOUNTING, {})

    payout = await check.verify(index)

    assert (payout.status, payout.chain_id) == (Status.UNVERIFIED, CHAIN_ID)


async def test_receipt_that_cannot_be_decoded_is_unverified(
    check: PayoutCheck, chains: Chains
) -> None:
    index = chains.request(USER, 5)
    chains.receipts[chains.payout_hash(index)] = {"status": "0x1"}

    payout = await check.verify(index)

    assert (payout.status, payout.detail) == (Status.UNVERIFIED, "KeyError")


async def test_payout_that_is_not_a_legacy_transaction_is_unverified(
    check: PayoutCheck, chains: Chains
) -> None:
    chains.typed_payouts = True
    index = chains.request(USER, 5)
    chains.pay(index)

    assert (await check.verify(index)).status is Status.UNVERIFIED


async def test_find_returns_the_first_match_at_or_after_first(
    check: PayoutCheck, chains: Chains
) -> None:
    chains.request(USER, 5)
    chains.request(OTHER, 5)
    chains.request(USER, 6)
    index = chains.request(USER, 5, resolved=True)

    assert await check.find(1, USER, TOKEN_ID, 5) == (index, await check.withdrawal(index))
    found = await check.find(0, USER.lower(), TOKEN_ID.upper().replace("0X", "0x"), 5)
    assert found == (0, await check.withdrawal(0))
    assert await check.find(index + 1, USER, TOKEN_ID, 5) is None
