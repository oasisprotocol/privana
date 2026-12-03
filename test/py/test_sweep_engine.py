"""Tests for the sweep state machine.

Mocks AccountingContractService and web3 to test state transitions
without hitting real chains.
"""

import asyncio
import itertools
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fake_chain import (
    DEPOSIT_ADDRESS,
    FIRST_NONCE,
    REAL_SLEEP,
    START_HEAD,
    AwaitableValue,
    attach_chain,
    settle,
)
from web3 import Web3

import src.services.rpc_identity as rpc_identity
from src.clients.rofl import TransactionRevertedError
from src.config.chain_config import (
    GAS_FUNDING_AMOUNT_WEI,
    GAS_FUNDING_HEADROOM,
    MIN_SWEEP_GAS_PRICE_WEI,
    SWEEP_GAS_LIMIT_NATIVE,
    get_finality_depth,
)
from src.services.sweep_engine import (
    FINALITY_TIMEOUT_MARGIN,
    BalanceClaimStatus,
    FinalityProgress,
    FundingAction,
    FundingTx,
    GasFunding,
    SweepEngine,
    SweepRecord,
    SweepState,
    _bumped,
    _funding_action,
)

L2_FEE_PATCH = "src.services.sweep_engine.estimate_l1_data_fee"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    """Claims read the exempt accounts and the token's minimum from the settings."""
    settings = SimpleNamespace(
        limit_exempt_accounts=(),
        token_infos={"0x" + "11" * 32: {"min_deposit": 0}, "0x" + "22" * 32: {"min_deposit": 0}},
    )
    monkeypatch.setattr("src.services.sweep_engine.load_settings", lambda: settings)


@pytest.fixture(autouse=True)
def _mock_l2_fee():
    """Default: L1 chain behavior (no L1 data fee)."""
    with patch(L2_FEE_PATCH, new_callable=AsyncMock, return_value=0):
        yield


@pytest.fixture
def state_dir(tmp_path):
    return str(tmp_path)


@pytest.fixture
def mock_accounting():
    svc = AsyncMock()
    svc.generate_sweep_native = AsyncMock(return_value=b"\x01\x02\x03")
    svc.generate_sweep_erc20 = AsyncMock(return_value=b"\x04\x05\x06")
    svc.generate_gas_funding_tx = AsyncMock(return_value=b"\x07\x08\x09")
    svc.credit_deposit = AsyncMock()
    return svc


@pytest.fixture
def engine(state_dir, mock_accounting):
    chain_rpc_urls = {84532: "https://fake-rpc.example.com"}
    return SweepEngine(
        accounting_service=mock_accounting,
        chain_rpc_urls=chain_rpc_urls,
        state_dir=state_dir,
    )


def _plan(engine, token_address=None):
    """Save the record claim_balance() leaves: a scheduled sweep."""
    engine._save_record(
        SweepRecord(
            deposit_address="0x" + "aa" * 20,
            chain_id=84532,
            state=SweepState.SCHEDULED,
            beneficiary="0x" + "bb" * 20,
            chain_type="evm",
            version=0,
            token_id_hex="0x" + "11" * 32,
            token_address=token_address,
            deposit_id_hex="0x" + "22" * 32,
        )
    )


def test_initial_state_is_idle(engine):
    record = engine.get_record_by_deposit_id("0x" + "22" * 32)
    assert record is None  # no record = idle


def test_state_persistence(engine, state_dir):
    """Sweep records should survive engine restart."""
    record = SweepRecord(
        token_id_hex="0x" + "11" * 32,
        deposit_address="0x" + "aa" * 20,
        chain_id=84532,
        state=SweepState.SCHEDULED,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        deposit_id_hex="0x" + "22" * 32,
    )
    engine._save_record(record)

    # Create a new engine instance (simulates restart)
    engine2 = SweepEngine(
        accounting_service=engine._accounting,
        chain_rpc_urls={84532: "https://fake-rpc.example.com"},
        state_dir=state_dir,
    )
    loaded = engine2.get_record_by_deposit_id("0x" + "22" * 32)
    assert loaded is not None
    assert loaded.state == SweepState.SCHEDULED


@pytest.mark.asyncio
async def test_sweep_native_full_cycle(engine, mock_accounting):
    """Native sweep: IDLE → PENDING → SWEPT → credit → IDLE."""
    "0x" + "aa" * 20

    with patch.object(engine, "_get_web3") as mock_get_w3:
        w3 = AsyncMock()
        # Balance query
        w3.eth.get_balance = AsyncMock(return_value=10**18)
        w3.eth.get_transaction_count = AsyncMock(return_value=0)
        w3.eth.gas_price = AwaitableValue(1_000_000_000)  # 1 gwei
        w3.eth.get_block = AsyncMock(return_value={"number": 1000, "baseFeePerGas": 1_000_000_000})
        # Broadcast sweep tx
        w3.eth.send_raw_transaction = AsyncMock(return_value=b"\xdd" * 32)
        # Wait for sweep confirmation
        w3.eth.get_transaction_receipt = AsyncMock(return_value={"status": 1, "blockNumber": 100})
        mock_get_w3.return_value = w3

        _plan(engine)
        await engine.sweep(b"\x22" * 32)

    # Sweep signing was called
    mock_accounting.generate_sweep_native.assert_called_once()
    # Credit was called after sweep
    mock_accounting.credit_deposit.assert_called_once()
    # State is back to idle (record cleaned up)
    assert engine.get_record_by_deposit_id("0x" + "22" * 32) is None


@pytest.mark.asyncio
async def test_idempotent_credit_handles_already_processed(engine, mock_accounting):
    """_idempotent_credit treats DepositAlreadyProcessed revert as success."""
    mock_accounting.credit_deposit = AsyncMock(
        side_effect=TransactionRevertedError(
            "Transaction reverted: DepositAlreadyProcessed",
            error_name="DepositAlreadyProcessed",
        )
    )

    # Should NOT raise — DepositAlreadyProcessed is treated as success
    await engine._idempotent_credit(
        beneficiary="0x" + "bb" * 20,
        token_id=b"\x11" * 32,
        amount=10**18,
        deposit_id=b"\x22" * 32,
    )


@pytest.mark.asyncio
async def test_idempotent_credit_reraises_other_errors(engine, mock_accounting):
    """_idempotent_credit re-raises non-DepositAlreadyProcessed errors."""
    mock_accounting.credit_deposit = AsyncMock(
        side_effect=TransactionRevertedError(
            "Transaction reverted: InsufficientBalance",
            error_name="InsufficientBalance",
        )
    )

    with pytest.raises(TransactionRevertedError, match="InsufficientBalance"):
        await engine._idempotent_credit(
            beneficiary="0x" + "bb" * 20,
            token_id=b"\x11" * 32,
            amount=10**18,
            deposit_id=b"\x22" * 32,
        )


@pytest.mark.asyncio
async def test_sweep_erc20_full_cycle(engine, mock_accounting, monkeypatch):
    """ERC20 sweep: SCHEDULED → GAS_FUNDED → SWEEP_PREPARED → SWEPT → credit → record deleted."""
    chain = attach_chain(engine, mock_accounting, monkeypatch, auto_mine=True)
    _plan(engine, "0x" + "cc" * 20)

    sweep = asyncio.create_task(engine.sweep(b"\x22" * 32))
    await settle()
    await chain.advance(START_HEAD + FINALITY_DEPTH)
    await sweep

    mock_accounting.credit_deposit.assert_awaited_once()
    assert engine.get_record_by_deposit_id("0x" + "22" * 32) is None
    # The gas funding went out first, then the sweep; each was broadcast once.
    assert [raw.split(b":")[0] for raw in chain.broadcasts] == [b"fund", b"erc20"]


@pytest.mark.asyncio
@pytest.mark.parametrize("asset", ["native", "erc20"])
async def test_receipt_after_chain_drop_keeps_the_record_for_recovery(
    engine, mock_accounting, monkeypatch, asset
):
    """The sweep holds one client through its receipt wait. A success receipt that
    arrives after re-verification dropped the chain must not credit the deposit or
    delete the record: recovery re-reads it through an endpoint that passed."""
    url = "https://fake-rpc.example.com"
    answers = {url: 84532}

    async def probe(probed_url: str, _timeout: float) -> int:
        return answers[probed_url]

    monkeypatch.setattr(rpc_identity, "_probe_chain_id", probe)
    settings = SimpleNamespace(
        chain_rpc_urls={84532: url},
        sapphire_rpc_url="",
        sapphire_rpc_headers={},
        sapphire_chain_id=23295,
    )
    await rpc_identity.initialize_verified_chain_rpc_urls(settings)

    w3 = AsyncMock()
    w3.eth.get_balance = AsyncMock(return_value=10**18 if asset == "native" else 0)
    w3.eth.get_transaction_count = AsyncMock(return_value=0)
    w3.eth.gas_price = AwaitableValue(1_000_000_000)
    w3.eth.get_block = AsyncMock(return_value={"number": 1000, "baseFeePerGas": 1_000_000_000})
    w3.eth.send_raw_transaction = AsyncMock(side_effect=[b"\xaa" * 32, b"\xbb" * 32])
    # Drift only in the finality wait, so the guard before SWEPT is what stops the credit.
    receipt_waits = iter(["gas funding", "mined"])

    async def receipt(_tx_hash):
        if next(receipt_waits, "sweep") == "sweep" and answers[url] == 84532:
            answers[url] = 1  # the endpoint drifts to another chain mid-wait
            await rpc_identity.reverify_chain_rpc_urls(settings)
        return {"status": 1, "blockNumber": 100}

    w3.eth.get_transaction_receipt = receipt
    monkeypatch.setitem(rpc_identity._clients, url, w3)
    monkeypatch.setattr(engine, "_get_gas_tank_address", AsyncMock(return_value="0x" + "ff" * 20))
    monkeypatch.setattr(engine, "_get_erc20_balance", AsyncMock(return_value=1000 * 10**6))

    _plan(engine, None if asset == "native" else "0x" + "cc" * 20)
    sweep = engine.sweep
    with pytest.raises(ValueError, match="No verified RPC endpoint for chain 84532"):
        await sweep(b"\x22" * 32)

    mock_accounting.credit_deposit.assert_not_called()
    record = engine.get_record_by_deposit_id("0x" + "22" * 32)
    assert record.state == SweepState.SWEEP_PREPARED
    signed_tx = b"\x01\x02\x03" if asset == "native" else b"\x04\x05\x06"
    assert record.sweep_tx_hash == "0x" + Web3.keccak(signed_tx).hex()
    assert record.sweep_tx == "0x" + signed_tx.hex()


@pytest.mark.asyncio
async def test_wait_for_receipt_timeout(engine):
    """_wait_for_receipt raises TimeoutError when receipt never arrives."""
    w3 = AsyncMock()
    w3.eth.get_transaction_receipt = AsyncMock(return_value=None)

    with pytest.raises(TimeoutError, match="not mined"):
        await engine._wait_for_receipt(w3, b"\xaa" * 32, timeout=0)


@pytest.mark.asyncio
async def test_wait_for_receipt_survives_rpc_errors(engine, monkeypatch):
    """_wait_for_receipt continues polling after transient RPC errors."""
    monkeypatch.setattr("asyncio.sleep", AsyncMock())  # the poll delay is real time otherwise
    w3 = AsyncMock()
    # First call: RPC error. Second call: success.
    w3.eth.get_transaction_receipt = AsyncMock(
        side_effect=[ConnectionError("RPC down"), {"status": 1, "blockNumber": 42}]
    )

    receipt = await engine._wait_for_receipt(w3, b"\xaa" * 32, timeout=10)
    assert receipt["status"] == 1


@pytest.mark.asyncio
async def test_sweep_native_includes_l1_data_fee(engine, mock_accounting):
    """On L2 chains, gas funding should include the L1 data fee."""
    "0x" + "aa" * 20
    l1_fee = 50_000_000_000_000  # 0.00005 ETH

    with (
        patch.object(engine, "_get_web3") as mock_get_w3,
        patch(L2_FEE_PATCH, new_callable=AsyncMock, return_value=l1_fee) as mock_fee,
        patch.object(
            engine,
            "_get_gas_tank_address",
            new_callable=AsyncMock,
            return_value="0x" + "ff" * 20,
        ),
    ):
        w3 = AsyncMock()
        w3.eth.get_balance = AsyncMock(return_value=10**18)
        w3.eth.get_transaction_count = AsyncMock(return_value=0)
        w3.eth.gas_price = AwaitableValue(1_000_000_000)
        w3.eth.get_block = AsyncMock(return_value={"number": 1000, "baseFeePerGas": 1_000_000_000})
        w3.eth.send_raw_transaction = AsyncMock(return_value=b"\xdd" * 32)
        w3.eth.get_transaction_receipt = AsyncMock(return_value={"status": 1, "blockNumber": 100})
        mock_get_w3.return_value = w3

        _plan(engine)
        await engine.sweep(b"\x22" * 32)

    mock_fee.assert_called_with(w3, 84532, is_erc20=False)
    # gas_price = max(1.25 * 1 gwei base fee, 1 gwei rpc, floor) = 1.25 gwei;
    # gas_amount = native sweep gas * 1.25 gwei * 2 + l1_fee, under the 84532 cap
    call_kwargs = mock_accounting.generate_gas_funding_tx.call_args
    assert call_kwargs.kwargs["gas_amount"] == SWEEP_GAS_LIMIT_NATIVE * 1_250_000_000 * 2 + l1_fee


@pytest.mark.asyncio
async def test_sweep_erc20_includes_l1_data_fee(engine, mock_accounting, monkeypatch):
    """On L2 chains, ERC20 gas funding should include the L1 data fee."""
    chain = attach_chain(engine, mock_accounting, monkeypatch, auto_mine=True)
    l1_fee = 80_000_000_000_000  # ERC20 txs have more calldata
    _plan(engine, "0x" + "cc" * 20)

    with patch(L2_FEE_PATCH, new_callable=AsyncMock, return_value=l1_fee) as mock_fee:
        await engine._fund_gas_and_sign_sweep(engine.get_record_by_deposit_id("0x" + "22" * 32))

    mock_fee.assert_called_with(chain.w3, 84532, is_erc20=True)
    # Derived amount (65k gas * 1.25 gwei * 2 + l1_fee = 242.5e12) exceeds the
    # 84532 cap, so funding is clamped to GAS_FUNDING_AMOUNT_WEI.
    call_kwargs = mock_accounting.generate_gas_funding_tx.call_args
    assert call_kwargs.kwargs["gas_amount"] == 200_000_000_000_000


@pytest.mark.asyncio
async def test_safe_gas_price_edge_signals(engine):
    """Explicit-null baseFeePerGas is normalized; no signal at all raises."""
    floor = MIN_SWEEP_GAS_PRICE_WEI[8453]
    w3 = AsyncMock()

    # Explicit null baseFeePerGas must not TypeError on None * 5 // 4.
    w3.eth.get_block = AsyncMock(return_value={"baseFeePerGas": None})
    w3.eth.gas_price = AwaitableValue(1)
    assert await engine._get_safe_gas_price(w3, 8453) == floor

    # Base fee and RPC both zero: raise rather than broadcast a guessed price
    # that may never mine and wedge the shared gas-tank lock.
    w3.eth.get_block = AsyncMock(return_value={})
    w3.eth.gas_price = AwaitableValue(0)
    with pytest.raises(ValueError, match="no gas price signal"):
        await engine._get_safe_gas_price(w3, 8453)


def test_persist_error_skips_record_with_broadcast_sweep_tx(engine):
    """A broadcast sweep tx must never be flagged as terminally errored."""
    deposit_id_hex = "0x" + "dd" * 32
    record = SweepRecord(
        token_id_hex="0x" + "11" * 32,
        deposit_address="0x" + "aa" * 20,
        chain_id=84532,
        state=SweepState.GAS_FUNDED,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        deposit_id_hex=deposit_id_hex,
        sweep_tx_hash="0x" + "cc" * 32,
    )
    engine._save_record(record)

    engine.persist_error(deposit_id_hex, "receipt polling timed out")

    stored = engine.get_record_by_deposit_id(deposit_id_hex)
    assert stored is not None
    assert stored.error is None
    assert stored.sweep_tx_hash == "0x" + "cc" * 32


def test_persist_error_marks_record_without_sweep_tx(engine):
    deposit_id_hex = "0x" + "ee" * 32
    record = SweepRecord(
        token_id_hex="0x" + "11" * 32,
        deposit_address="0x" + "aa" * 20,
        chain_id=84532,
        state=SweepState.SCHEDULED,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        deposit_id_hex=deposit_id_hex,
    )
    engine._save_record(record)

    engine.persist_error(deposit_id_hex, "gas funding failed")

    stored = engine.get_record_by_deposit_id(deposit_id_hex)
    assert stored is not None
    assert stored.error == "gas funding failed"


def _same_address_record(deposit_id_hex: str, token_id_hex: str) -> SweepRecord:
    return SweepRecord(
        token_id_hex=token_id_hex,
        deposit_address="0x" + "aa" * 20,
        chain_id=84532,
        state=SweepState.SCHEDULED,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        deposit_id_hex=deposit_id_hex,
    )


ID_A, TOKEN_A = "0x" + "1a" * 32, "0x" + "a1" * 32
ID_B, TOKEN_B = "0x" + "2b" * 32, "0x" + "b2" * 32


def test_same_address_records_of_different_tokens_coexist(engine):
    """Records are keyed by (token, address): another token's sweep never shadows ours."""
    engine._save_record(_same_address_record(ID_A, TOKEN_A))
    engine._save_record(_same_address_record(ID_B, TOKEN_B))

    assert engine.get_record(TOKEN_A, "0x" + "aa" * 20).deposit_id_hex == ID_A
    assert engine.get_record_by_deposit_id(ID_B).deposit_id_hex == ID_B


def test_cleanup_record_leaves_same_address_sibling(engine):
    engine._save_record(_same_address_record(ID_A, TOKEN_A))
    engine._save_record(_same_address_record(ID_B, TOKEN_B))

    engine.cleanup_record(ID_A)

    assert engine.get_record_by_deposit_id(ID_A) is None
    assert engine.get_record_by_deposit_id(ID_B) is not None


def test_persist_error_targets_only_its_deposit(engine):
    """An error on one deposit must not land on a same-address sibling."""
    engine._save_record(_same_address_record(ID_A, TOKEN_A))
    engine._save_record(_same_address_record(ID_B, TOKEN_B))

    engine.persist_error(ID_A, "gas funding failed")

    assert engine.get_record_by_deposit_id(ID_A).error == "gas funding failed"
    assert engine.get_record_by_deposit_id(ID_B).error is None


def test_malformed_deposit_ids_are_not_found(engine):
    # Malformed ids on the read path are a client error, not ours: not-found.
    assert engine.get_record_by_deposit_id("0x../etc/passwd") is None


@pytest.mark.asyncio
async def test_claim_schedules_the_balance_without_amount_or_nonce(engine):
    w3 = AsyncMock()

    args = dict(
        deposit_address="0x" + "aa" * 20,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        chain_id=84532,
        token_address="0x" + "cc" * 20,
        token_id_hex="0x" + "11" * 32,
    )
    with (
        patch.object(engine, "_get_web3", return_value=w3),
        patch.object(engine, "_get_erc20_balance", AsyncMock(return_value=9_000_000)),
    ):
        claim = await engine.claim_balance(**args)
        again = await engine.claim_balance(**args)

    assert (claim.status, claim.amount) == (BalanceClaimStatus.STARTED, 9_000_000)
    assert (claim.record.amount, claim.record.sweep_tx) == (None, None)  # decided at signing
    assert (again.status, again.record.deposit_id_hex) == (
        BalanceClaimStatus.IN_FLIGHT,
        claim.record.deposit_id_hex,
    )


@pytest.mark.asyncio
async def test_claim_during_a_live_sweep_returns_its_deposit_id(engine):
    """A retry for the asset being swept gets its in-flight deposit, not BUSY; a claim
    for another asset at the same address still gets BUSY."""
    w3 = AsyncMock()
    w3.eth.get_balance = AsyncMock(return_value=10**18)
    args = dict(
        deposit_address="0x" + "aa" * 20,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        chain_id=84532,
        token_address=None,
        token_id_hex="0x" + "11" * 32,
    )
    with patch.object(engine, "_get_web3", return_value=w3):
        started = await engine.claim_balance(**args)
        lock = engine._get_address_lock(args["deposit_address"], args["chain_id"])
        async with lock:  # the sweep of that record is being funded, signed or mined
            retry = await engine.claim_balance(**args)
            other = await engine.claim_balance(**{**args, "token_id_hex": "0x" + "22" * 32})

    assert (retry.status, retry.record.deposit_id_hex) == (
        BalanceClaimStatus.IN_FLIGHT,
        started.record.deposit_id_hex,
    )
    assert other.status is BalanceClaimStatus.BUSY


@pytest.mark.asyncio
async def test_claim_does_not_replace_a_record_when_a_sweep_takes_the_lock_mid_claim(engine):
    """A sweep that takes the address during the balance read keeps its record: the claim
    returns BUSY, deletes nothing and schedules no second record."""
    w3 = AsyncMock()
    w3.eth.get_balance = AsyncMock(return_value=10**18)
    args = dict(
        deposit_address="0x" + "aa" * 20,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        chain_id=84532,
        token_address=None,
        token_id_hex="0x" + "11" * 32,
    )
    lock = engine._get_address_lock(args["deposit_address"], args["chain_id"])

    async def balance_read_while_sweep_starts(*_):
        await lock.acquire()  # recovery starts sweeping the errored record
        return 10**18

    with patch.object(engine, "_get_web3", return_value=w3):
        failed = (await engine.claim_balance(**args)).record
        engine.persist_error(failed.deposit_id_hex, "gas funding failed")
        with patch.object(engine, "_get_balance", balance_read_while_sweep_starts):
            retry = await engine.claim_balance(**args)
    lock.release()

    assert retry.status is BalanceClaimStatus.BUSY
    assert engine.get_record_by_deposit_id(failed.deposit_id_hex) is not None
    assert len(list(engine._state_dir.glob("sweep_*.json"))) == 1


@pytest.mark.asyncio
async def test_claim_reschedules_a_record_that_failed_before_broadcast(engine):
    w3 = AsyncMock()
    w3.eth.get_block = AsyncMock(return_value={"number": 1000})
    w3.eth.get_balance = AsyncMock(return_value=10**18)
    args = dict(
        deposit_address="0x" + "aa" * 20,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        chain_id=84532,
        token_address=None,
        token_id_hex="0x" + "11" * 32,
    )
    with patch.object(engine, "_get_web3", return_value=w3):
        failed = (await engine.claim_balance(**args)).record
        engine.persist_error(failed.deposit_id_hex, "gas funding failed")
        retry = await engine.claim_balance(**args)

        assert retry.status is BalanceClaimStatus.STARTED
        assert retry.record.deposit_id_hex != failed.deposit_id_hex
        assert engine.get_record_by_deposit_id(failed.deposit_id_hex) is None

        # Once a sweep tx may exist the record is kept for recovery.
        retry.record.error, retry.record.sweep_tx_hash = "timed out", "0x" + "dd" * 32
        engine._save_record(retry.record)
        kept = await engine.claim_balance(**args)

    assert (kept.status, kept.record.deposit_id_hex) == (
        BalanceClaimStatus.IN_FLIGHT,
        retry.record.deposit_id_hex,
    )


@pytest.mark.asyncio
async def test_sweep_receipt_is_awaited_until_its_block_is_final(engine):
    """A sweep is credited only once its block is finality_depth deep (250 on this chain)."""
    w3 = AsyncMock()
    w3.eth.get_block = AsyncMock(side_effect=[{"number": 100}, {"number": 200}, {"number": 350}])
    w3.eth.get_transaction_receipt = AsyncMock(return_value={"status": 1, "blockNumber": 100})

    record = _sweep_record(engine)
    saved_while_waiting = []

    async def sleep(_):
        stored = engine.get_record_by_deposit_id(record.deposit_id_hex)
        saved_while_waiting.append(stored.sweep_block_number)

    with patch("src.services.sweep_engine.asyncio.sleep", sleep):
        receipt = await engine._wait_for_final_receipt(w3, record)

    assert receipt["blockNumber"] == 100
    assert w3.eth.get_block.await_count == 3
    # The block is on disk as soon as the tx is mined, not only once it is final, so the
    # status endpoint can show progress during the wait.
    assert saved_while_waiting == [100, 100]
    assert engine.get_record_by_deposit_id(record.deposit_id_hex).sweep_block_number == 100


@pytest.mark.asyncio
async def test_final_receipt_deadline_scales_with_the_chains_block_time(engine):
    """The wait is finality_depth * block time + margin: 80s on Base (250 * 0.2s + 30s), not 250 * 12s."""
    ticks = itertools.count(0)  # one clock second per poll
    w3 = AsyncMock()
    w3.eth.get_block = AsyncMock(return_value={"number": 100})
    w3.eth.get_transaction_receipt = AsyncMock(return_value={"status": 1, "blockNumber": 100})

    record = _sweep_record(engine)

    with (
        patch("src.services.sweep_engine.asyncio.sleep", AsyncMock()),
        patch("src.services.sweep_engine.time", SimpleNamespace(time=lambda: next(ticks))),
        pytest.raises(TimeoutError),
    ):
        await engine._wait_for_final_receipt(w3, record)

    expected_polls = 250 * 0.2 + FINALITY_TIMEOUT_MARGIN  # one poll per clock second
    assert expected_polls - 5 <= w3.eth.get_block.await_count <= expected_polls + 5


FINALITY_DEPTH = get_finality_depth(84532)  # Base Sepolia: 250


def _sweep_record(engine, **changes):
    """The planned record, as a signed sweep in progress unless ``changes`` say otherwise."""
    _plan(engine)
    record = engine.get_record_by_deposit_id("0x" + "22" * 32)
    record.sweep_tx_hash = "0x" + "ee" * 32
    for name, value in changes.items():
        setattr(record, name, value)
    return record


def _w3_at_head(head):
    w3 = AsyncMock()
    w3.eth.get_block_number = AsyncMock(return_value=head)
    return w3


@pytest.mark.asyncio
async def test_finality_progress_is_none_without_a_sweep_tx(engine):
    record = _sweep_record(engine, sweep_tx_hash=None)

    with patch.object(engine, "_get_web3") as get_w3:
        assert await engine.get_finality_progress(record) is None

    get_w3.assert_not_called()


@pytest.mark.asyncio
async def test_finality_progress_is_zero_until_the_tx_is_seen_mined(engine):
    record = _sweep_record(engine, state=SweepState.SWEEP_PREPARED, sweep_block_number=None)

    with patch.object(engine, "_get_web3") as get_w3:
        progress = await engine.get_finality_progress(record)

    assert progress == FinalityProgress(0, FINALITY_DEPTH)
    get_w3.assert_not_called()  # no block to count from, so no need to ask the node


@pytest.mark.asyncio
async def test_finality_progress_is_complete_once_swept(engine):
    """SWEPT means the sweep tx is final, even for a record saved without its block."""
    record = _sweep_record(engine, state=SweepState.SWEPT, sweep_block_number=None)

    with patch.object(engine, "_get_web3") as get_w3:
        progress = await engine.get_finality_progress(record)

    assert progress == FinalityProgress(FINALITY_DEPTH, FINALITY_DEPTH)
    get_w3.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("head", "confirmations"),
    [
        (98, 0),  # head behind the saved block (stale cached head): never negative
        (100, 0),  # the tx's own block is 0
        (160, 60),
        (100 + FINALITY_DEPTH, FINALITY_DEPTH),
        (10_000, FINALITY_DEPTH),  # long final: capped at required
    ],
)
async def test_finality_progress_counts_from_the_saved_block_within_bounds(
    engine, head, confirmations
):
    record = _sweep_record(engine, state=SweepState.SWEEP_PREPARED, sweep_block_number=100)

    with patch.object(engine, "_get_web3", return_value=_w3_at_head(head)):
        progress = await engine.get_finality_progress(record)

    assert progress == FinalityProgress(confirmations, FINALITY_DEPTH)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionError("down"), TimeoutError(), RuntimeError("boom")])
async def test_finality_progress_is_none_when_the_rpc_fails(engine, error):
    """Progress is best effort: any node failure gives no progress, not an error."""
    record = _sweep_record(engine, state=SweepState.SWEEP_PREPARED, sweep_block_number=100)
    w3 = AsyncMock()
    w3.eth.get_block_number = AsyncMock(side_effect=error)

    with patch.object(engine, "_get_web3", return_value=w3):
        assert await engine.get_finality_progress(record) is None


@pytest.mark.asyncio
async def test_finality_progress_is_none_when_the_chain_is_not_served(engine):
    record = _sweep_record(engine, state=SweepState.SWEEP_PREPARED, sweep_block_number=100)

    with patch.object(engine, "_get_web3", side_effect=ValueError("No verified RPC endpoint")):
        assert await engine.get_finality_progress(record) is None


@pytest.mark.asyncio
async def test_claims_made_together_for_one_asset_schedule_a_single_sweep(engine):
    w3 = AsyncMock()
    w3.eth.get_block = AsyncMock(return_value={"number": 1000})
    w3.eth.get_balance = AsyncMock(return_value=10**18)
    args = dict(
        deposit_address="0x" + "aa" * 20,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        chain_id=84532,
        token_address=None,
        token_id_hex="0x" + "11" * 32,
    )
    with patch.object(engine, "_get_web3", return_value=w3):
        claims = await asyncio.gather(engine.claim_balance(**args), engine.claim_balance(**args))

    assert sorted(claim.status for claim in claims) == [
        BalanceClaimStatus.IN_FLIGHT,
        BalanceClaimStatus.STARTED,
    ]
    assert len({claim.record.deposit_id_hex for claim in claims}) == 1


@pytest.mark.asyncio
async def test_sweep_waiting_for_the_lock_skips_a_record_settled_meanwhile(engine, mock_accounting):
    """#299: a pass that queued behind a live sweep re-reads the record under the lock,
    finds it gone, and does not sweep again."""
    _plan(engine)
    lock = engine._get_address_lock("0x" + "aa" * 20, 84532)
    await lock.acquire()  # the live sweep
    stale_pass = asyncio.create_task(engine.sweep(b"\x22" * 32))
    await asyncio.sleep(0)
    engine.cleanup_record("0x" + "22" * 32)  # the live sweep settled and cleaned up
    lock.release()
    await stale_pass

    mock_accounting.generate_sweep_native.assert_not_called()


# A sweep holds the address lock until its tx is mined, then waits for finality without it.

NATIVE_TOKEN, ERC20_TOKEN = "0x" + "11" * 32, "0x" + "22" * 32
ASSETS = {
    "native": {"token_address": None, "token_id_hex": NATIVE_TOKEN},
    "erc20": {"token_address": "0x" + "cc" * 20, "token_id_hex": ERC20_TOKEN},
}


@pytest.fixture
def chain(engine, mock_accounting, monkeypatch):
    return attach_chain(engine, mock_accounting, monkeypatch)


def _claim(engine, asset):
    return engine.claim_balance(
        deposit_address=DEPOSIT_ADDRESS,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        chain_id=84532,
        **ASSETS[asset],
    )


def _id_bytes(record) -> bytes:
    return bytes.fromhex(record.deposit_id_hex.removeprefix("0x"))


async def _start(engine, asset):
    """Claim ``asset`` and run its sweep until it waits (for a receipt or for finality)."""
    claim = await _claim(engine, asset)
    assert claim.status is BalanceClaimStatus.STARTED
    task = asyncio.create_task(engine.sweep(_id_bytes(claim.record)))
    await settle()
    return claim.record, task


def _signed(mock_accounting, asset) -> dict:
    """The arguments of the one sweep signed for ``asset``."""
    signer = (
        mock_accounting.generate_sweep_native
        if asset == "native"
        else mock_accounting.generate_sweep_erc20
    )
    signer.assert_awaited_once()
    return signer.await_args.kwargs


def _credits(mock_accounting) -> list[tuple[bytes, int]]:
    return [
        (call.kwargs["deposit_id"], call.kwargs["amount"])
        for call in mock_accounting.credit_deposit.await_args_list
    ]


def _signed_sweep_record(engine, *, nonce, amount=10**18):
    """A native sweep signed by an earlier pass, as recovery finds it on disk."""
    raw = f"native:{nonce}:{amount}".encode()
    record = SweepRecord(
        deposit_address=DEPOSIT_ADDRESS,
        chain_id=84532,
        state=SweepState.SWEEP_PREPARED,
        beneficiary="0x" + "bb" * 20,
        chain_type="evm",
        version=0,
        amount=amount,
        token_id_hex=NATIVE_TOKEN,
        deposit_id_hex="0x" + "33" * 32,
        sweep_tx="0x" + raw.hex(),
        sweep_tx_hash="0x" + Web3.keccak(raw).hex(),
        sweep_nonce=nonce,
    )
    engine._save_record(record)
    return record, raw


@pytest.mark.asyncio
async def test_another_asset_is_claimed_while_the_first_sweep_waits_for_finality(
    engine, mock_accounting, chain
):
    """Once the sweep tx is mined the address is free: a second asset starts at once and
    signs the next nonce, while the first sweep is still waiting to be final."""
    lock = engine._get_address_lock(DEPOSIT_ADDRESS, 84532)
    a, task_a = await _start(engine, "native")
    assert lock.locked()  # funded, signed and sent, not mined yet
    assert len(chain.sweeps) == 1

    chain.mine(chain.sweeps[0], block=START_HEAD)
    await chain.advance()
    assert not task_a.done()  # parked in its finality wait, 250 blocks away
    assert not lock.locked()

    b, task_b = await _start(engine, "erc20")  # STARTED, not BUSY
    assert _signed(mock_accounting, "erc20")["nonce"] == FIRST_NONCE + 1
    assert mock_accounting.credit_deposit.await_count == 0

    chain.mine(chain.sweeps[1], block=START_HEAD + 1)
    await chain.advance(START_HEAD + 1 + FINALITY_DEPTH)
    await asyncio.gather(task_a, task_b)

    assert _credits(mock_accounting) == [
        (_id_bytes(a), _signed(mock_accounting, "native")["amount"]),
        (_id_bytes(b), _signed(mock_accounting, "erc20")["amount"]),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_reverts", [False, True], ids=["first ok", "first reverts"])
async def test_overlapping_sweeps_are_credited_when_each_is_final(
    engine, mock_accounting, chain, first_reverts
):
    """A is mined at N, B at N+2, both wait for finality: A is credited at N+depth with its
    own id and amount while B stays SWEEP_PREPARED; B follows at N+2+depth. A reverted tx
    is deleted and never credited."""
    first, second = "native", "erc20"
    a, task_a = await _start(engine, first)
    chain.mine(chain.sweeps[0], block=START_HEAD, ok=not first_reverts)
    await chain.advance()
    b, task_b = await _start(engine, second)
    chain.mine(chain.sweeps[1], block=START_HEAD + 2)
    await chain.advance()
    assert not task_a.done() and not task_b.done()

    await chain.advance(START_HEAD + FINALITY_DEPTH)  # A is final, B two blocks short
    assert task_a.done() and not task_b.done()
    assert engine.get_record_by_deposit_id(a.deposit_id_hex) is None
    assert engine.get_record_by_deposit_id(b.deposit_id_hex).state is SweepState.SWEEP_PREPARED
    expected_a = (
        [] if first_reverts else [(_id_bytes(a), _signed(mock_accounting, first)["amount"])]
    )
    assert _credits(mock_accounting) == expected_a

    await chain.advance(START_HEAD + 2 + FINALITY_DEPTH)
    await asyncio.gather(task_a, task_b)
    assert _credits(mock_accounting) == [
        *expected_a,
        (_id_bytes(b), _signed(mock_accounting, second)["amount"]),
    ]
    assert engine.get_record_by_deposit_id(b.deposit_id_hex) is None


@pytest.mark.asyncio
async def test_a_resent_sweep_holds_the_lock_for_the_receipt_wait_then_frees_it(
    engine, chain, monkeypatch
):
    """A resent tx that never mines holds the address lock for the whole 120 s receipt
    wait (real _wait_for_receipt, fake clock) and frees it after, without persisting an
    error."""
    lock = engine._get_address_lock(DEPOSIT_ADDRESS, 84532)
    started = chain.now
    lock_held_at = []

    async def sleep(delay):
        lock_held_at.append((chain.now - started, lock.locked()))
        chain.now += delay
        await REAL_SLEEP(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    record, raw = _signed_sweep_record(engine, nonce=FIRST_NONCE)

    await engine.resume_incomplete_sweeps()  # the tx is at the right nonce, never mined

    assert lock_held_at and all(held for _, held in lock_held_at)
    assert lock_held_at[-1][0] >= 118  # still waiting two seconds before the deadline
    assert chain.now - started >= 120
    assert not lock.locked()
    stored = engine.get_record_by_deposit_id(record.deposit_id_hex)
    assert (stored.state, stored.error) == (SweepState.SWEEP_PREPARED, None)
    assert chain.broadcasts == [raw]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["gap below the nonce", "nonce taken, not final"])
async def test_a_resent_sweep_whose_nonce_is_not_next_is_broadcast_but_not_waited_for(
    engine, chain, monkeypatch, case
):
    """The tx cannot mine now (a reorg left a gap below its nonce, or another tx took it and
    is not final yet): it is sent anyway, then the pass raises instead of holding the lock
    through a receipt wait."""
    nonce = FIRST_NONCE + 1 if case == "gap below the nonce" else FIRST_NONCE
    if case == "nonce taken, not final":
        chain.mine_foreign(block=START_HEAD)  # 250 blocks from final
    record, raw = _signed_sweep_record(engine, nonce=nonce)

    async def no_receipt_wait(_delay):
        raise AssertionError("waited for a receipt that cannot come")

    monkeypatch.setattr(asyncio, "sleep", no_receipt_wait)
    with pytest.raises(ValueError, match="has nonce"):
        await engine.sweep(_id_bytes(record))

    assert chain.broadcasts == [raw]
    assert not engine._get_address_lock(DEPOSIT_ADDRESS, 84532).locked()
    stored = engine.get_record_by_deposit_id(record.deposit_id_hex)
    assert (stored.state, stored.error) == (SweepState.SWEEP_PREPARED, None)


@pytest.mark.asyncio
async def test_a_resent_sweep_mined_during_its_nonce_check_goes_on_to_finality(
    engine, mock_accounting, chain
):
    """The tx mines after the receipt lookup and before the nonce read: the nonce is past
    it, yet the sweep is not 'not next' but done, so it waits for finality and is credited."""
    record, raw = _signed_sweep_record(engine, nonce=FIRST_NONCE)
    count = chain.w3.eth.get_transaction_count

    async def mine_at_the_final_nonce_read(address, block="latest"):
        if block != "latest" and not chain.nonce_blocks:
            chain.mine(raw, block=START_HEAD)
        return await count(address, block)

    chain.w3.eth.get_transaction_count = mine_at_the_final_nonce_read
    task = asyncio.create_task(engine.sweep(_id_bytes(record)))
    await settle()
    assert not task.done()  # parked in its finality wait, no "has nonce" error
    assert not engine._get_address_lock(DEPOSIT_ADDRESS, 84532).locked()

    await chain.advance(START_HEAD + FINALITY_DEPTH)
    await task
    assert _credits(mock_accounting) == [(_id_bytes(record), record.amount)]


@pytest.mark.asyncio
async def test_a_fresh_sweep_is_waited_for_even_if_the_node_reads_a_lagging_nonce(
    engine, mock_accounting, chain
):
    """A tx signed in this pass skips the nonce check: its nonce was just read, and a node
    that lags afterwards must not abort a healthy sweep before its receipt."""
    chain.lag_after_signing = 1
    record, task = await _start(engine, "native")

    assert not task.done()  # sent, waiting for its receipt
    assert len(chain.sweeps) == 1

    chain.mine(chain.sweeps[0], block=START_HEAD)
    await chain.advance(START_HEAD + FINALITY_DEPTH)
    await task
    assert _credits(mock_accounting) == [
        (_id_bytes(record), _signed(mock_accounting, "native")["amount"])
    ]


@pytest.mark.asyncio
async def test_a_sweep_mined_during_the_reads_leaves_the_next_on_a_taken_nonce(
    engine, mock_accounting, chain
):
    """A sweep that timed out earlier mines while this one reads its nonce and balance: this
    one is signed on the taken nonce, so it can never mine with the stale balance. It is
    deleted once that nonce is final, never credited, and the asset can be claimed again."""
    claim = await _claim(engine, "native")
    assert claim.status is BalanceClaimStatus.STARTED
    chain.on_balance_read = lambda: chain.mine_foreign(START_HEAD, native_out=10**17)

    first_pass = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    assert _signed(mock_accounting, "native")["nonce"] == FIRST_NONCE  # taken meanwhile
    await chain.advance(now=chain.now + 200)  # past the 120 s receipt wait
    await first_pass
    stored = engine.get_record_by_deposit_id(claim.record.deposit_id_hex)
    assert (stored.state, stored.error) == (SweepState.SWEEP_PREPARED, None)

    await chain.advance(START_HEAD + FINALITY_DEPTH)  # the other tx is final
    await engine.resume_incomplete_sweeps()

    assert engine.get_record_by_deposit_id(claim.record.deposit_id_hex) is None
    assert _credits(mock_accounting) == []
    again = await _claim(engine, "native")
    assert again.status is BalanceClaimStatus.STARTED


@pytest.mark.asyncio
async def test_assets_claimed_together_sweep_one_after_the_other_and_are_credited_when_final(
    engine, mock_accounting, chain
):
    """Both assets are claimed in the same instant and both sweeps start: B queues on the
    address lock while A is funded, signed and sent. Once A is mined at N, B takes the lock
    and signs the next nonce while A waits for finality (on master B signs only after A is
    credited). Each is credited once, at its own threshold, with its own amount."""
    lock = engine._get_address_lock(DEPOSIT_ADDRESS, 84532)
    claims = {asset: await _claim(engine, asset) for asset in ASSETS}
    assert all(c.status is BalanceClaimStatus.STARTED for c in claims.values())
    tasks = {
        asset: asyncio.create_task(engine.sweep(_id_bytes(claim.record)))
        for asset, claim in claims.items()
    }
    await settle()

    # Whichever task got the lock first is A; the other has signed nothing yet.
    assert lock.locked() and len(chain.sweeps) == 1
    first = chain.sweeps[0].decode().split(":")[0]
    second = next(asset for asset in ASSETS if asset != first)
    assert (
        mock_accounting.generate_sweep_native.await_count
        + mock_accounting.generate_sweep_erc20.await_count
    ) == 1
    assert _signed(mock_accounting, first)["nonce"] == FIRST_NONCE
    a, b = claims[first].record, claims[second].record

    chain.mine(chain.sweeps[0], block=START_HEAD)
    await chain.advance()
    assert not tasks[first].done()  # parked in its finality wait, 250 blocks away
    assert not tasks[second].done()  # signed and sent, waiting for its receipt
    assert lock.locked()  # B holds the lock now
    assert len(chain.sweeps) == 2
    assert _signed(mock_accounting, second)["nonce"] == FIRST_NONCE + 1
    assert mock_accounting.credit_deposit.await_count == 0

    chain.mine(chain.sweeps[1], block=START_HEAD + 1)
    await chain.advance()
    assert not lock.locked()
    assert mock_accounting.credit_deposit.await_count == 0

    await chain.advance(START_HEAD + FINALITY_DEPTH)  # A is final, B one block short
    assert tasks[first].done() and not tasks[second].done()
    assert _credits(mock_accounting) == [(_id_bytes(a), _signed(mock_accounting, first)["amount"])]

    await chain.advance(START_HEAD + 1 + FINALITY_DEPTH)
    await asyncio.gather(*tasks.values())
    assert _credits(mock_accounting) == [
        (_id_bytes(a), _signed(mock_accounting, first)["amount"]),
        (_id_bytes(b), _signed(mock_accounting, second)["amount"]),
    ]
    assert engine.get_record_by_deposit_id(a.deposit_id_hex) is None
    assert engine.get_record_by_deposit_id(b.deposit_id_hex) is None


# The funded amount, not the current gas price, decides the fee check and the native credit.

FUNDING_CAP = GAS_FUNDING_AMOUNT_WEI[84532]


def _save_funded(engine, chain, deposit_id_hex: str, value: int, nonce: int = 0) -> None:
    """A mined gas funding of ``value`` wei, as an earlier pass saved it."""
    chain.tank_blocks[nonce] = START_HEAD
    engine._save_funding(
        GasFunding(
            chain_id=84532,
            nonce=nonce,
            recipient=DEPOSIT_ADDRESS,
            deposit_id_hex=deposit_id_hex,
            value=value,
            signed_tx="0x" + f"fund:{nonce}:{value}".encode().hex(),
            status=1,
        )
    )


def _funded_record(engine, chain, funded: int) -> SweepRecord:
    """A native deposit funded by an earlier pass, as recovery finds it on disk."""
    _plan(engine)
    record = engine.get_record_by_deposit_id("0x" + "22" * 32)
    record.state = SweepState.GAS_FUNDED if funded else SweepState.SCHEDULED
    engine._save_record(record)
    if funded:
        _save_funded(engine, chain, record.deposit_id_hex, funded)
    return record


def _set_gas_price(chain, wei: int) -> None:
    chain.w3.eth.gas_price = AwaitableValue(wei)


@pytest.mark.asyncio
async def test_native_credit_leaves_the_funded_amount_after_the_price_falls(
    engine, mock_accounting, chain
):
    funded = 5 * SWEEP_GAS_LIMIT_NATIVE * 10**9  # funded at a far higher price
    record = _funded_record(engine, chain, funded)

    await engine._fund_gas_and_sign_sweep(record)

    mock_accounting.generate_gas_funding_tx.assert_not_called()
    assert _signed(mock_accounting, "native")["amount"] == chain.native - funded


@pytest.mark.asyncio
async def test_a_funding_saved_by_newer_code_still_counts(engine, mock_accounting, chain):
    """After a rollback, a funding file with fields this version doesn't know is still read."""
    funded = 5 * SWEEP_GAS_LIMIT_NATIVE * 10**9
    record = _funded_record(engine, chain, funded)
    [path] = engine._state_dir.glob("funding_*.json")
    path.write_text(json.dumps(json.loads(path.read_text()) | {"gas_price": 10**9}))

    await engine._fund_gas_and_sign_sweep(record)

    mock_accounting.generate_gas_funding_tx.assert_not_called()
    assert _signed(mock_accounting, "native")["amount"] == chain.native - funded


@pytest.mark.asyncio
async def test_further_round_tops_the_funded_amount_up_to_the_cap(engine, mock_accounting, chain):
    price = FUNDING_CAP // SWEEP_GAS_LIMIT_NATIVE  # the fee fits the cap, its budget does not
    funded = SWEEP_GAS_LIMIT_NATIVE * price // 2
    record = _funded_record(engine, chain, funded)
    _set_gas_price(chain, price)

    await engine._fund_gas_and_sign_sweep(record)

    mock_accounting.generate_gas_funding_tx.assert_awaited_once()
    assert (
        mock_accounting.generate_gas_funding_tx.await_args.kwargs["gas_amount"]
        == FUNDING_CAP - funded
    )
    saved = engine.get_record_by_deposit_id(record.deposit_id_hex)
    assert saved.state is SweepState.SWEEP_PREPARED
    assert engine._funded_amount(record.deposit_id_hex) == FUNDING_CAP
    assert _signed(mock_accounting, "native")["amount"] == chain.native - FUNDING_CAP


@pytest.mark.asyncio
async def test_native_sweep_leaves_the_gas_of_a_waiting_token_sweep(engine, mock_accounting, chain):
    """A token sweep that ended its pass after funding still needs that gas."""
    native_funded, token_funded = 10**14, 4 * 10**13  # native covers its fee: no round
    record = _funded_record(engine, chain, native_funded)
    token = SweepRecord.from_dict(
        {
            **record.to_dict(),
            "token_id_hex": ERC20_TOKEN,
            "token_address": "0x" + "cc" * 20,
            "deposit_id_hex": "0x" + "44" * 32,
        }
    )
    engine._save_record(token)
    _save_funded(engine, chain, token.deposit_id_hex, token_funded, nonce=1)

    await engine._fund_gas_and_sign_sweep(record)

    signed = _signed(mock_accounting, "native")["amount"]
    assert signed == chain.native - native_funded - token_funded


@pytest.mark.asyncio
@pytest.mark.parametrize("funded", [0, FUNDING_CAP // 2], ids=["new claim", "after a round"])
async def test_fee_above_the_cap_ends_the_pass_without_funding_or_error(
    engine, mock_accounting, chain, caplog, funded
):
    record = _funded_record(engine, chain, funded)
    _set_gas_price(chain, FUNDING_CAP // SWEEP_GAS_LIMIT_NATIVE + 1)

    await engine.sweep(_id_bytes(record))  # returns: recovery retries it

    mock_accounting.generate_gas_funding_tx.assert_not_called()
    mock_accounting.generate_sweep_native.assert_not_called()
    mock_accounting.credit_deposit.assert_not_called()
    saved = engine.get_record_by_deposit_id(record.deposit_id_hex)
    assert (saved.state, saved.error) == (record.state, None)
    assert engine._funded_amount(record.deposit_id_hex) == funded
    assert "exceeds the funding cap" in caplog.text

    _set_gas_price(chain, 10**9)  # the fee drops: the next pass funds and signs
    await engine._fund_gas_and_sign_sweep(saved)
    assert engine.get_record_by_deposit_id(record.deposit_id_hex).state is SweepState.SWEEP_PREPARED


@pytest.mark.asyncio
async def test_fee_rising_during_the_round_ends_the_pass_for_the_next_round(
    engine, mock_accounting, chain
):
    record = _funded_record(engine, chain, 0)
    fund = mock_accounting.generate_gas_funding_tx.side_effect

    async def fund_then_price_triples(**kwargs):
        _set_gas_price(chain, 3 * await engine._get_safe_gas_price(chain.w3, 84532))
        return await fund(**kwargs)

    mock_accounting.generate_gas_funding_tx.side_effect = fund_then_price_triples

    await engine.sweep(_id_bytes(record))

    mock_accounting.generate_sweep_native.assert_not_called()
    mock_accounting.credit_deposit.assert_not_called()
    saved = engine.get_record_by_deposit_id(record.deposit_id_hex)
    assert saved.state is SweepState.GAS_FUNDED
    assert saved.error is None
    first_round = engine._funded_amount(record.deposit_id_hex)

    # The next pass funds the rest of today's budget and signs.
    mock_accounting.generate_gas_funding_tx.side_effect = fund
    price = await engine._get_safe_gas_price(chain.w3, 84532)
    budget = SWEEP_GAS_LIMIT_NATIVE * price * GAS_FUNDING_HEADROOM
    await engine._fund_gas_and_sign_sweep(saved)

    assert mock_accounting.generate_gas_funding_tx.await_args.kwargs["gas_amount"] == (
        budget - first_round
    )
    assert _signed(mock_accounting, "native")["amount"] == chain.native - budget


@pytest.mark.asyncio
async def test_l1_fee_rising_during_the_round_ends_the_pass(engine, mock_accounting, chain):
    """The L1 data fee is read again after the round, not reused from before the wait."""
    record = _funded_record(engine, chain, 0)

    with patch(L2_FEE_PATCH, new_callable=AsyncMock, side_effect=[0, 10**14]):
        await engine._fund_gas_and_sign_sweep(record)

    mock_accounting.generate_sweep_native.assert_not_called()
    assert engine.get_record_by_deposit_id(record.deposit_id_hex).state is SweepState.GAS_FUNDED


# A funding is saved before it is broadcast, so a deposit is funded once across passes.


def _fundings_sent(mock_accounting) -> list[int]:
    """The gas tank nonce of each funding signed."""
    return [
        call.kwargs["gas_tank_nonce"]
        for call in mock_accounting.generate_gas_funding_tx.await_args_list
    ]


async def _finish(engine, chain, task):
    """Mine the sweep the task sent and let it reach the credit."""
    chain.mine(chain.sweeps[-1], block=chain.head)
    await chain.advance(chain.head + FINALITY_DEPTH)
    await task


@pytest.mark.asyncio
async def test_a_funding_without_receipt_is_resent_on_the_next_pass(engine, mock_accounting, chain):
    """The receipt wait times out (a restart is the same, the record is on disk): the next
    pass sends the saved tx again instead of a new funding."""
    chain.fundings_mine = False
    claim = await _claim(engine, "native")
    first = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    await chain.advance(now=chain.now + 200)  # past the 120 s receipt wait
    await first
    assert engine.get_record_by_deposit_id(claim.record.deposit_id_hex).error is None
    [raw] = chain.broadcasts

    second = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    assert chain.broadcasts == [raw, raw]
    chain.mine_funding(raw, block=chain.head)
    await chain.advance()
    await _finish(engine, chain, second)

    assert _fundings_sent(mock_accounting) == [0]
    assert _credits(mock_accounting) == [(_id_bytes(claim.record), 10**18)]
    assert engine._fundings() == []  # deleted with the sweep record


@pytest.mark.asyncio
async def test_a_failed_pass_after_funding_keeps_the_deposit_id(engine, mock_accounting, chain):
    sign = mock_accounting.generate_sweep_native.side_effect
    mock_accounting.generate_sweep_native.side_effect = ConnectionError("signer down")
    claim = await _claim(engine, "native")
    await engine.resume_incomplete_sweeps()  # funded, then signing fails

    again = await _claim(engine, "native")
    assert (again.status, again.record.deposit_id_hex) == (
        BalanceClaimStatus.IN_FLIGHT,
        claim.record.deposit_id_hex,
    )

    mock_accounting.generate_sweep_native.side_effect = sign
    task = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    await _finish(engine, chain, task)
    assert _fundings_sent(mock_accounting) == [0]
    assert _credits(mock_accounting) == [(_id_bytes(claim.record), 10**18)]


@pytest.mark.asyncio
async def test_a_funding_that_hit_a_network_error_keeps_its_nonce(engine, mock_accounting, chain):
    """The next funding takes the nonce after it and sends the saved one again first, so it
    is not stuck behind the gap. The failed deposit then finds its funding mined."""
    chain.funding_send_error = ConnectionError("RPC down")
    a = (await _claim(engine, "native")).record
    with pytest.raises(ConnectionError):
        await engine.sweep(_id_bytes(a))

    b = (await _claim(engine, "erc20")).record
    task_b = asyncio.create_task(engine.sweep(_id_bytes(b)))
    await settle()
    await _finish(engine, chain, task_b)

    task_a = asyncio.create_task(engine.sweep(_id_bytes(a)))
    await settle()
    await _finish(engine, chain, task_a)

    assert _fundings_sent(mock_accounting) == [0, 1]
    fundings = [raw for raw in chain.broadcasts if raw.startswith(b"fund")]
    assert fundings[1] == fundings[0]  # A's saved tx, sent again before B's
    assert len(fundings) == 3
    assert [deposit_id for deposit_id, _ in _credits(mock_accounting)] == [
        _id_bytes(b),
        _id_bytes(a),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_shows_up", [True, False], ids=["receipt lags", "no receipt"])
async def test_a_taken_funding_nonce_without_receipt(
    engine, mock_accounting, chain, caplog, receipt_shows_up
):
    """The funding mined but the receipt node lags: later passes wait for the receipt. Still
    no receipt once the nonce is final: a warning, and exactly one new funding."""
    chain.fundings_mine = False
    claim = await _claim(engine, "native")
    first = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    await chain.advance(now=chain.now + 200)
    await first
    [raw] = chain.broadcasts
    chain.mine_funding(raw, block=START_HEAD, receipt=False)

    await engine.resume_incomplete_sweeps()  # nonce taken, not final: raises, no new funding
    assert _fundings_sent(mock_accounting) == [0]
    assert chain.broadcasts == [raw]

    chain.fundings_mine = True
    if receipt_shows_up:
        chain.receipts["0x" + Web3.keccak(raw).hex()] = {"status": 1, "blockNumber": START_HEAD}
    else:
        await chain.advance(START_HEAD + FINALITY_DEPTH)
    task = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    await _finish(engine, chain, task)

    assert _fundings_sent(mock_accounting) == ([0] if receipt_shows_up else [0, 1])
    assert ("final nonce" in caplog.text) is not receipt_shows_up
    assert [deposit_id for deposit_id, _ in _credits(mock_accounting)] == [_id_bytes(claim.record)]


def test_fundings_without_a_sweep_record_are_deleted_on_load(engine, chain):
    _save_funded(engine, chain, "0x" + "55" * 32, 10**14)
    engine.load_incomplete_sweeps()
    assert engine._fundings() == []


def test_persist_error_skips_a_funded_record(engine, chain):
    """A funded record stays pending for the status endpoint, and a new claim keeps it."""
    _plan(engine)
    _save_funded(engine, chain, "0x" + "22" * 32, 10**14)
    engine.persist_error("0x" + "22" * 32, "receipt polling timed out")
    assert engine.get_record_by_deposit_id("0x" + "22" * 32).error is None


@pytest.mark.asyncio
async def test_a_sweep_after_a_resent_funding_is_signed_at_the_price_of_then(
    engine, mock_accounting, chain
):
    chain.fundings_mine = False
    claim = await _claim(engine, "native")
    first = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    await chain.advance(now=chain.now + 200)
    await first
    [raw] = chain.broadcasts

    second = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()  # resent, waiting for its receipt
    _set_gas_price(chain, 1_500_000_000)  # up from 1.25 gwei, still within the funded amount
    chain.mine_funding(raw, block=chain.head)
    await chain.advance()
    await _finish(engine, chain, second)

    assert _fundings_sent(mock_accounting) == [0]
    assert _signed(mock_accounting, "native")["gas_price"] == 1_500_000_000
    assert _credits(mock_accounting) == [(_id_bytes(claim.record), 10**18)]


@pytest.mark.asyncio
async def test_a_native_sweep_waits_while_another_funding_to_its_address_is_unmined(
    engine, mock_accounting, chain
):
    """The token's funding could mine during the native balance read and be swept as deposit."""
    chain.fundings_mine = False
    token = (await _claim(engine, "erc20")).record
    pass_ = asyncio.create_task(engine.sweep(_id_bytes(token)))
    await settle()
    await chain.advance(now=chain.now + 200)  # the token's funding receipt wait runs out
    with pytest.raises(TimeoutError):
        await pass_

    native = (await _claim(engine, "native")).record
    await engine.sweep(_id_bytes(native))

    mock_accounting.generate_sweep_native.assert_not_called()
    assert engine.get_record_by_deposit_id(native.deposit_id_hex).error is None


@pytest.mark.asyncio
async def test_a_lagging_pending_nonce_never_reuses_a_saved_fundings_nonce(
    engine, mock_accounting, chain
):
    """The node's pending count lags behind a mined funding: the next round takes the nonce
    after it instead of replacing its file."""
    funded = SWEEP_GAS_LIMIT_NATIVE * 10**9  # below today's fee: one further round
    record = _funded_record(engine, chain, funded)
    count = chain.w3.eth.get_transaction_count

    async def lagging_pending(address, block="latest"):
        return 0 if block == "pending" else await count(address, block)

    chain.w3.eth.get_transaction_count = lagging_pending

    await engine._fund_gas_and_sign_sweep(record)

    assert _fundings_sent(mock_accounting) == [1]
    assert engine._funded_amount(record.deposit_id_hex) > funded


@pytest.mark.asyncio
async def test_a_funding_whose_receipt_shows_up_by_finality_is_not_funded_again(
    engine, mock_accounting, chain
):
    chain.fundings_mine = False
    claim = await _claim(engine, "native")
    first = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    await chain.advance(now=chain.now + 200)
    await first
    [raw] = chain.broadcasts
    chain.mine_funding(raw, block=START_HEAD)
    await chain.advance(START_HEAD + FINALITY_DEPTH)  # final, and the receipt is there

    task = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    await _finish(engine, chain, task)

    assert _fundings_sent(mock_accounting) == [0]
    assert _credits(mock_accounting) == [(_id_bytes(claim.record), 10**18)]


@pytest.mark.asyncio
async def test_an_error_from_before_the_first_funding_is_cleared(engine, chain):
    """The status endpoint must not show a funded deposit that recovery drives as failed."""
    record = (await _claim(engine, "native")).record
    engine.persist_error(record.deposit_id_hex, "RPC down")
    task = asyncio.create_task(engine.sweep(_id_bytes(record)))
    await settle()  # funded, signed, waiting for the sweep receipt
    assert engine.get_record_by_deposit_id(record.deposit_id_hex).error is None
    await _finish(engine, chain, task)


@pytest.mark.asyncio
async def test_settling_a_funding_sends_lower_lost_ones_first(engine, mock_accounting, chain):
    """B's funding (nonce 1) is driven before A's (nonce 0), and the node lost both: B's pass
    sends A's first, so B's mines instead of waiting behind the gap."""
    a = (await _claim(engine, "native")).record
    b = (await _claim(engine, "erc20")).record
    for nonce, record in enumerate((a, b)):
        record.state = SweepState.GAS_FUNDED
        engine._save_record(record)
        engine._save_funding(
            GasFunding(
                chain_id=84532,
                nonce=nonce,
                recipient=DEPOSIT_ADDRESS,
                deposit_id_hex=record.deposit_id_hex,
                value=FUNDING_CAP,
                signed_tx="0x" + f"fund:{nonce}:{FUNDING_CAP}".encode().hex(),
                gas_price=1_250_000_000,  # the safe gas price: resent, not replaced
            )
        )

    task = asyncio.create_task(engine.sweep(_id_bytes(b)))
    await settle()
    await _finish(engine, chain, task)

    mock_accounting.generate_gas_funding_tx.assert_not_called()
    assert [raw.split(b":")[1] for raw in chain.broadcasts if raw.startswith(b"fund")] == [
        b"0",
        b"1",
    ]
    assert [deposit_id for deposit_id, _ in _credits(mock_accounting)] == [_id_bytes(b)]


@pytest.mark.asyncio
async def test_a_mined_funding_reorged_out_is_sent_again_before_the_next(
    engine, mock_accounting, chain
):
    """A funding saved as mined is no longer on the chain: the next funding sends it again
    first instead of waiting behind its nonce."""
    _funded_record(engine, chain, 10**14)  # saved with status 1 at nonce 0
    chain.tank_blocks.pop(0)  # reorged out, the node dropped it
    token = (await _claim(engine, "erc20")).record

    task = asyncio.create_task(engine.sweep(_id_bytes(token)))
    await settle()
    await _finish(engine, chain, task)

    assert [raw.split(b":")[1] for raw in chain.broadcasts if raw.startswith(b"fund")] == [
        b"0",
        b"1",
    ]
    assert _fundings_sent(mock_accounting) == [1]


# A funding priced below the safe gas price is replaced at its nonce (#381).

SAFE, CEILING = 100, 1000


@pytest.mark.parametrize(
    ("gas_price", "state", "action"),
    [
        (50, {"mined": True, "nonce_used": True, "nonce_final": True}, FundingAction.FUNDED),
        (50, {"nonce_used": True, "nonce_final": True}, FundingAction.VOID),
        (50, {"nonce_used": True}, FundingAction.WAIT),
        (50, {}, FundingAction.REPLACE),
        (SAFE, {}, FundingAction.RESEND),
        (SAFE, {"underpriced": True}, FundingAction.REPLACE),
        (950, {"safe_gas_price": 2000}, FundingAction.RESEND_AT_CEILING),
        (950, {"underpriced": True}, FundingAction.RESEND_AT_CEILING),
    ],
    ids=[
        "receipt",
        "final nonce",
        "used nonce",
        "below safe",
        "at safe",
        "underpriced",
        "bump above ceiling",
        "underpriced at ceiling",
    ],
)
def test_funding_action(gas_price, state, action):
    state = {
        "mined": False,
        "nonce_used": False,
        "nonce_final": False,
        "safe_gas_price": SAFE,
        **state,
    }
    assert _funding_action(gas_price, ceiling=CEILING, **state) is action


def _funding_raw(nonce: int, value: int, gas_price: int) -> bytes:
    return f"fund:{nonce}:{value}:{gas_price}".encode()


def _to_signed(raw: bytes) -> str:
    return "0x" + raw.hex()


def _save_unmined(engine, record, value: int, gas_price: int, *replacements) -> GasFunding:
    """A funding at gas tank nonce 0 an earlier pass broadcast, no receipt seen yet."""
    funding = GasFunding(
        chain_id=84532,
        nonce=0,
        recipient=DEPOSIT_ADDRESS,
        deposit_id_hex=record.deposit_id_hex,
        value=value,
        signed_tx=_to_signed(_funding_raw(0, value, gas_price)),
        gas_price=gas_price,
        replacements=[FundingTx(v, p, _to_signed(_funding_raw(0, v, p))) for v, p in replacements],
    )
    engine._save_funding(funding)
    return funding


SAFE_GWEI = 1_250_000_000  # the fake chain's safe gas price: 1.25 × its 1 gwei base fee


@pytest.mark.asyncio
@pytest.mark.parametrize("mines", ["replacement", "original"])
async def test_a_funding_below_the_safe_gas_price_is_replaced(
    engine, mock_accounting, chain, mines
):
    """A base-fee spike leaves the funding unmined: the next pass replaces it at the same
    nonce, saved before broadcast. The deposit is funded at the value of whichever mines."""
    chain.fundings_mine = False
    claim = await _claim(engine, "native")
    first = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    await chain.advance(now=chain.now + 200)  # past the 120 s receipt wait
    await first

    send = chain.w3.eth.send_raw_transaction
    saved_at_send = []

    async def note_saved_txs(raw):
        saved_at_send.append([tx.signed_tx for f in engine._fundings() for tx in f.txs])
        return await send(raw)

    chain.w3.eth.send_raw_transaction = note_saved_txs
    _set_gas_price(chain, 2 * 10**9)
    second = asyncio.create_task(engine.resume_incomplete_sweeps())
    await settle()
    [funding] = engine._fundings()
    original, replacement = funding.txs
    assert (original.gas_price, replacement.gas_price) == (SAFE_GWEI, 2 * 10**9)
    assert replacement.value == SWEEP_GAS_LIMIT_NATIVE * 2 * 10**9 * GAS_FUNDING_HEADROOM
    assert chain.broadcasts[-1] == bytes.fromhex(replacement.signed_tx[2:])
    assert replacement.signed_tx in saved_at_send[-1]

    mined = replacement if mines == "replacement" else original
    chain.mine_funding(bytes.fromhex(mined.signed_tx[2:]), block=chain.head)
    await chain.advance()
    await _finish(engine, chain, second)

    assert _fundings_sent(mock_accounting) == [0, 0]
    # The sweep leaves exactly the mined value behind, so the deposit is credited whole.
    assert _credits(mock_accounting) == [(_id_bytes(claim.record), 10**18)]


@pytest.mark.asyncio
async def test_a_replacement_tops_up_to_the_gas_amount_at_a_price_within_the_ceiling(
    engine, mock_accounting, chain
):
    """The deposit has a mined round already: the replacement sends the rest of the gas
    amount, and the safe gas price above the ceiling is clamped to the ceiling."""
    ceiling = GAS_FUNDING_AMOUNT_WEI[84532] // SWEEP_GAS_LIMIT_NATIVE
    record = _funded_record(engine, chain, 10**13)  # mined at nonce 0
    stuck = ceiling * 9 // 10 - 1  # its 10% bump stays within the ceiling
    engine._save_funding(
        GasFunding(
            chain_id=84532,
            nonce=1,
            recipient=DEPOSIT_ADDRESS,
            deposit_id_hex=record.deposit_id_hex,
            value=10**13,
            signed_tx=_to_signed(_funding_raw(1, 10**13, stuck)),
            gas_price=stuck,
        )
    )
    _set_gas_price(chain, ceiling + 1)

    await engine._fund_gas_and_sign_sweep(
        record
    )  # replaced and mined, then the fee is above the cap

    sent = mock_accounting.generate_gas_funding_tx.await_args.kwargs
    assert (sent["gas_tank_nonce"], sent["gas_price"]) == (1, ceiling)
    assert sent["gas_amount"] == FUNDING_CAP - 10**13


@pytest.mark.asyncio
async def test_a_funding_replaced_twice_is_funded_at_the_tx_that_mined(
    engine, mock_accounting, chain
):
    """A, then B, then C: B mines, so the native sweep leaves B's value behind, not C's."""
    record = _funded_record(engine, chain, 0)
    a, b, c = (10**14, 10**9), (2 * 10**14, 2 * 10**9), (3 * 10**14, 3 * 10**9)
    _save_unmined(engine, record, *a, b, c)
    chain.mine_funding(_funding_raw(0, *b), block=chain.head)

    await engine._fund_gas_and_sign_sweep(record)

    [funding] = engine._fundings()
    assert (funding.funded, len(funding.txs)) == (b[0], 2)
    assert _signed(mock_accounting, "native")["amount"] == chain.native - b[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("safe_above_ceiling", "error"),
    [(True, "already known"), (False, "transaction underpriced")],
    ids=["below the safe gas price", "underpriced"],
)
async def test_a_funding_at_the_ceiling_is_resent_unchanged(
    engine, mock_accounting, chain, caplog, safe_above_ceiling, error
):
    """A replacement would be priced above the ceiling: resent once as is and the pass ends,
    critical logged once, then a warning on each pass."""
    ceiling = GAS_FUNDING_AMOUNT_WEI[84532] // SWEEP_GAS_LIMIT_NATIVE
    record = _funded_record(engine, chain, 0)
    funding = _save_unmined(engine, record, 10**14, ceiling - 1)
    if safe_above_ceiling:
        _set_gas_price(chain, ceiling + 1)

    async def reject(raw):
        chain.broadcasts.append(bytes(raw))
        raise ValueError(error)

    chain.w3.eth.send_raw_transaction = reject

    for _ in range(2):
        with pytest.raises(ValueError, match="will retry"):
            await engine._fund_gas_and_sign_sweep(record)

    mock_accounting.generate_gas_funding_tx.assert_not_called()
    assert chain.broadcasts == [bytes.fromhex(funding.signed_tx[2:])] * 2
    assert engine._fundings()[0].replacements == []
    ceiling_logs = [r.levelname for r in caplog.records if "ceiling" in r.getMessage()]
    assert ceiling_logs == ["CRITICAL", "WARNING"]


@pytest.mark.asyncio
async def test_a_resend_the_node_rejects_as_underpriced_is_replaced(engine, mock_accounting, chain):
    record = _funded_record(engine, chain, 0)
    _save_unmined(engine, record, 10**14, SAFE_GWEI)  # at the safe gas price: a plain resend
    chain.funding_send_error = ValueError("replacement transaction underpriced")

    await engine._fund_gas_and_sign_sweep(record)

    [funding] = engine._fundings()
    assert funding.latest.gas_price == _bumped(SAFE_GWEI)
    assert funding.funded == funding.latest.value
    assert _signed(mock_accounting, "native")["amount"] == chain.native - funding.latest.value


@pytest.mark.asyncio
async def test_a_rejected_resend_reads_a_taken_nonce_whatever_the_wording(
    engine, mock_accounting, chain
):
    """Sapphire says "invalid nonce", geth "nonce too low": another tx took the nonce. No
    receipt and not final: wait. Final with still no receipt: fund again."""
    record = _funded_record(engine, chain, 0)
    _save_unmined(engine, record, 10**14, SAFE_GWEI)
    send = chain.w3.eth.send_raw_transaction

    async def taken_by_another_tx(raw):
        chain.tank_blocks[0] = chain.head
        chain.w3.eth.send_raw_transaction = send
        raise ValueError("invalid nonce")

    chain.w3.eth.send_raw_transaction = taken_by_another_tx

    with pytest.raises(ValueError, match="will retry"):
        await engine._fund_gas_and_sign_sweep(record)
    mock_accounting.generate_gas_funding_tx.assert_not_called()

    await chain.advance(chain.head + FINALITY_DEPTH)
    await engine._fund_gas_and_sign_sweep(record)
    assert _fundings_sent(mock_accounting) == [1]


@pytest.mark.asyncio
async def test_a_receipt_showing_up_after_the_nonce_reads_is_funded_not_voided(
    engine, mock_accounting, chain
):
    """The receipt node catches up between the final-nonce read and the receipt read:
    receipts are read last, so the funding counts and is not funded again."""
    record = _funded_record(engine, chain, 0)
    _save_unmined(engine, record, 10**14, SAFE_GWEI)
    raw = _funding_raw(0, 10**14, SAFE_GWEI)
    chain.mine_funding(raw, block=START_HEAD, receipt=False)
    await chain.advance(START_HEAD + FINALITY_DEPTH)
    count = chain.w3.eth.get_transaction_count

    async def receipt_catches_up(address, block="latest"):
        result = await count(address, block)
        chain.receipts["0x" + Web3.keccak(raw).hex()] = {"status": 1, "blockNumber": START_HEAD}
        return result

    chain.w3.eth.get_transaction_count = receipt_catches_up

    await engine._fund_gas_and_sign_sweep(record)

    mock_accounting.generate_gas_funding_tx.assert_not_called()
    assert engine._funded_amount(record.deposit_id_hex) == 10**14
