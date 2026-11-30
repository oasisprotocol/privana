from __future__ import annotations

from typing import Any

import pytest
import rlp
from eth_abi.abi import decode
from eth_account import Account
from fakes import (
    ACCOUNTING,
    AMOUNT,
    CHAIN_ID,
    DEPOSIT_ADDRESS,
    DEPOSIT_ID,
    ERC20,
    OTHER,
    PROBE,
    TOKEN_ID,
    Chains,
    Privana,
)
from privana import AccountingApiError, NetworkError

from privana_healthcheck.chain import Rpc
from privana_healthcheck.config import Probe
from privana_healthcheck.roundtrip import RoundTrip, Stage, Waits, _describe

STAGES = ["login", "wallet", "deposit", "credit", "withdraw", "payout"]
ONE_READ = Waits(mined=0, seen=0, credited=0, paid=0, poll=0)
REFUSED = AccountingApiError("refused", 401, "Invalid signature")
UNCLEAR = AccountingApiError("conflict", 409, "outcome unknown")
NOT_FOUND = AccountingApiError("not found", 404, "No deposit found")
BAD_GATEWAY = AccountingApiError("bad gateway", 502, "Bad Gateway")


@pytest.fixture
def privana(chains: Chains) -> Privana:
    return Privana(chains)


def _trip(
    privana: Privana,
    sapphire: Rpc,
    chain: Rpc,
    accounting: str = ACCOUNTING,
    waits: Waits = ONE_READ,
) -> RoundTrip:
    probe = Probe("http://api", TOKEN_ID, AMOUNT, PROBE)
    return RoundTrip(privana, sapphire, {CHAIN_ID: chain}, accounting, probe, waits)


@pytest.fixture
def trip(privana: Privana, sapphire: Rpc, chain: Rpc) -> RoundTrip:
    return _trip(privana, sapphire, chain)


async def _run(trip: RoundTrip) -> list[Stage]:
    return [stage async for stage in trip.run()]


async def test_round_trip_passes_every_stage(
    trip: RoundTrip, chains: Chains, privana: Privana
) -> None:
    stages = await _run(trip)

    assert [(stage.name, stage.ok) for stage in stages] == [(name, True) for name in STAGES]
    assert stages[3].detail == f"deposit {DEPOSIT_ID}"
    assert stages[4].detail == "withdrawal 0"
    assert stages[5].detail == chains.payout_hash(0)
    assert privana.withdraw_requests == 1


async def test_deposit_is_one_token_transfer_to_the_deposit_address(
    trip: RoundTrip, chains: Chains
) -> None:
    await _run(trip)

    (raw,) = chains.sent
    _, _, _, to, value, data, v, _, _ = rlp.decode(raw)
    assert Account.recover_transaction(raw) == PROBE.address
    assert (int.from_bytes(v, "big") - 35) // 2 == CHAIN_ID
    assert ("0x" + to.hex(), value) == (ERC20.lower(), b"")
    assert data[:4].hex() == "a9059cbb"
    assert decode(["address", "uint256"], data[4:]) == (DEPOSIT_ADDRESS.lower(), AMOUNT)


@pytest.mark.parametrize(
    "fake, knob, value, failed, detail, deposits, withdraw_requests",
    [
        ("privana", "login_error", REFUSED, "login", "401 Invalid signature", 0, 0),
        ("chains", "probe_tokens", AMOUNT - 1, "wallet", "holds 999999 of the token", 0, 0),
        ("chains", "probe_wei", 0, "wallet", "too little gas", 0, 0),
        ("privana", "min_deposit", {TOKEN_ID: str(AMOUNT + 1)}, "deposit", "minimum", 0, 0),
        ("chains", "deposit_status", 0, "deposit", "reverted", 1, 0),
        ("chains", "deposit_status", None, "deposit", "is not mined", 1, 0),
        ("privana", "sees_deposit", False, "credit", "does not see the deposit", 1, 0),
        ("privana", "deposit_statuses", ["error"], "credit", "sweep failed", 1, 0),
        ("privana", "deposit_statuses", ["pending"], "credit", "is not credited", 1, 0),
        ("privana", "deposit_statuses", [BAD_GATEWAY], "credit", "502 Bad Gateway", 1, 0),
        ("privana", "credit", AMOUNT - 1, "credit", "the balance is below 1000000", 1, 0),
        ("chains", "unswept", AMOUNT, "credit", "still at the deposit address", 1, 0),
        ("privana", "withdraw_error", UNCLEAR, "withdraw", "409 outcome unknown", 1, 1),
        ("privana", "lists_withdrawal", False, "withdraw", "is not on Sapphire", 1, 1),
        ("privana", "withdraws_to", OTHER, "withdraw", "not the probe wallet", 1, 1),
        ("privana", "debits", 0, "withdraw", "the balance is not 0", 1, 1),
        ("privana", "debits", 2, "withdraw", "the balance is not 0", 1, 1),
        ("privana", "payout_status", 0, "payout", "is failed: the payout transaction", 1, 1),
        ("privana", "payout_status", None, "payout", "is pending: resolved", 1, 1),
    ],
)
async def test_failed_stage_ends_the_run_and_nothing_is_sent_again(
    request: pytest.FixtureRequest,
    trip: RoundTrip,
    chains: Chains,
    privana: Privana,
    fake: str,
    knob: str,
    value: Any,
    failed: str,
    detail: str,
    deposits: int,
    withdraw_requests: int,
) -> None:
    setattr(request.getfixturevalue(fake), knob, value)

    stages = await _run(trip)

    assert [stage.name for stage in stages] == STAGES[: STAGES.index(failed) + 1]
    assert [stage.ok for stage in stages] == [True] * (len(stages) - 1) + [False]
    assert detail in stages[-1].detail
    assert (len(chains.sent), privana.withdraw_requests) == (deposits, withdraw_requests)


async def test_failed_read_after_the_deposit_is_read_again(
    privana: Privana, chains: Chains, sapphire: Rpc, chain: Rpc
) -> None:
    privana.deposit_statuses = ["pending", NOT_FOUND, BAD_GATEWAY, NetworkError("x"), "credited"]
    privana.stale_balance_reads = 1
    privana.nonce_error = BAD_GATEWAY
    chains.flaky = True
    patient = Waits(mined=5, seen=5, credited=5, paid=5, poll=0)

    stages = await _run(_trip(privana, sapphire, chain, waits=patient))

    assert [stage.ok for stage in stages] == [True] * len(STAGES)
    assert (len(chains.sent), privana.withdraw_requests) == (1, 1)


async def test_older_deposit_credited_with_this_one_does_not_fail_the_run(
    trip: RoundTrip, privana: Privana
) -> None:
    privana.credit = 2 * AMOUNT

    assert [stage.ok for stage in await _run(trip)] == [True] * len(STAGES)


async def test_refused_read_ends_the_stage_at_once(
    privana: Privana, sapphire: Rpc, chain: Rpc
) -> None:
    privana.deposit_statuses = [REFUSED, "credited"]
    patient = Waits(mined=0, seen=5, credited=5, paid=0, poll=0)

    stages = await _run(_trip(privana, sapphire, chain, waits=patient))

    assert (stages[-1].name, stages[-1].ok) == ("credit", False)
    assert stages[-1].detail == "401 Invalid signature"


async def test_withdrawal_is_signed_for_the_accounting_contract(
    privana: Privana, sapphire: Rpc, chain: Rpc
) -> None:
    stages = await _run(_trip(privana, sapphire, chain, accounting=OTHER))

    assert (stages[-1].name, stages[-1].detail) == ("withdraw", "401 Invalid signature")
    assert privana.withdraw_requests == 1


def test_error_detail_hides_signatures_and_tokens() -> None:
    echoed = [{"loc": ["body", "signature"], "msg": "bad", "input": "0x" + "ab" * 65}]

    assert _describe(AccountingApiError("x", 422, echoed)) == "422 ['body', 'signature']: bad"
    assert _describe(AccountingApiError("x", 400, "sig 0x" + "ab" * 65)) == "400 sig 0x…"
    assert _describe(AccountingApiError("x", 400, "sig " + "ab" * 65)) == "400 sig …"
    assert _describe(AccountingApiError("x", 401, "eyJhbGci.eyJzdWIi.c2ln")) == "401 <jwt>"
    assert _describe(NetworkError("Request timeout after 90.0s")) == "Request timeout after 90.0s"
    assert _describe(KeyError("0x" + "22" * 32)) == "KeyError"
