"""Tests for the sweep state machine.

Mocks AccountingContractService and web3 to test state transitions
without hitting real chains.
"""

import asyncio
import itertools
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fake_chain import (
    DEPOSIT_ADDRESS,
    FIRST_NONCE,
    REAL_SLEEP,
    START_HEAD,
    SWEEP_FEE,
    AwaitableValue,
    attach_chain,
    block_timestamp,
    settle,
)
from web3 import Web3

import src.services.gas_tank as gas_tank
import src.services.rpc_identity as rpc_identity
from src.clients.kyt import KytVerdict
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
    SweepEngine,
    SweepRecord,
    SweepState,
)

L2_FEE_PATCH = "src.services.sweep_engine.estimate_l1_data_fee"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    """Claims read the exempt accounts and the token's minimum from the settings."""
    settings = SimpleNamespace(
        limit_exempt_accounts=(),
        kyt_exempt_accounts={},
        token_infos={"0x" + "11" * 32: {"min_deposit": 0}, "0x" + "22" * 32: {"min_deposit": 0}},
    )
    monkeypatch.setattr("src.services.sweep_engine.load_settings", lambda: settings)
    return settings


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
    svc.get_gas_tank_address.return_value = "0x" + "ff" * 20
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


def _plan(engine, token_address=None, amount=None):
    """Save the record claim_balance() leaves: a scheduled sweep of ``amount``, by default
    above the native dust limit."""
    if amount is None:
        amount = 10**6 if token_address else 10**17
    engine._save_record(
        SweepRecord(
            deposit_address="0x" + "aa" * 20,
            chain_id=84532,
            state=SweepState.SCHEDULED,
            beneficiary="0x" + "bb" * 20,
            chain_type="evm",
            version=0,
            amount=amount,
            token_id_hex="0x" + "11" * 32,
            token_address=token_address,
            deposit_id_hex="0x" + "22" * 32,
            incoming_txes=[
                {"tx_hash": "0x" + "ee" * 32, "from_address": "0x" + "cc" * 20, "amount": amount}
            ],
        )
    )


def _mock_w3() -> AsyncMock:
    """A node whose head is 1000 and that lists no transfers."""
    w3 = AsyncMock()
    w3.eth.get_block_number = AsyncMock(return_value=1000)
    w3.provider.make_request = AsyncMock(return_value={"result": {"transfers": []}})
    return w3


def _serve_deposit(w3, amount, block=1):
    """``w3`` serves one deposit of ``amount`` at ``block``, with the head at 1000."""
    w3.eth.get_block_number = AsyncMock(return_value=1000)
    transfer = {
        "hash": "0x" + "ee" * 32,
        "from": "0x" + "cc" * 20,
        "blockNum": hex(block),
        "rawContract": {"value": hex(amount)},
        "metadata": {"blockTimestamp": block_timestamp(block)},
    }

    async def transfers(_method, params):
        if "toAddress" in params[0]:
            assert params[0]["withMetadata"] is True
        return {"result": {"transfers": [] if "fromAddress" in params[0] else [transfer]}}

    w3.provider.make_request = AsyncMock(side_effect=transfers)
    return transfer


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
        w3 = _mock_w3()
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
    # A record without a scanned block (claimed before the upgrade) leaves the next claim to
    # start after the sweep, not from block 0.
    assert "scanned_to_block" not in engine._load_scan("0x" + "11" * 32, "0x" + "aa" * 20)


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

    w3 = _mock_w3()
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
    w3 = _mock_w3()
    w3.eth.get_transaction_receipt = AsyncMock(return_value=None)

    with pytest.raises(TimeoutError, match="not mined"):
        await engine._wait_for_receipt(w3, b"\xaa" * 32, timeout=0)


@pytest.mark.asyncio
async def test_wait_for_receipt_survives_rpc_errors(engine, monkeypatch):
    """_wait_for_receipt continues polling after transient RPC errors."""
    monkeypatch.setattr("asyncio.sleep", AsyncMock())  # the poll delay is real time otherwise
    w3 = _mock_w3()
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
        w3 = _mock_w3()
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
    w3 = _mock_w3()

    # Explicit null baseFeePerGas must not TypeError on None * 5 // 4.
    w3.eth.get_block = AsyncMock(return_value={"baseFeePerGas": None})
    w3.eth.gas_price = AwaitableValue(1)
    assert await engine._get_safe_gas_price(w3, 8453) == floor

    # Base fee and RPC both zero: raise rather than broadcast a guessed price
    # that may never mine and hold up the chain's gas fundings behind it.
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
async def test_claim_schedules_the_transfers_with_their_amount(engine):
    """The record carries the transfers it sweeps and their sum, read up to a final block."""
    w3 = _mock_w3()
    _serve_deposit(w3, 9_000_000)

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
    assert claim.record.amount == 9_000_000
    assert claim.record.incoming_txes == [
        {
            "tx_hash": "0x" + "ee" * 32,
            "from_address": "0x" + "cc" * 20,
            "amount": 9_000_000,
            "block": 1,
            "timestamp": 1,
        }
    ]
    assert claim.record.scanned_to_block == 1000 - get_finality_depth(84532)
    assert (again.status, again.record.deposit_id_hex) == (
        BalanceClaimStatus.IN_FLIGHT,
        claim.record.deposit_id_hex,
    )


@pytest.mark.asyncio
async def test_claim_during_a_live_sweep_returns_its_deposit_id(engine):
    """A retry for the asset being swept gets its in-flight deposit, not BUSY; a claim
    for another asset at the same address still gets BUSY."""
    w3 = _mock_w3()
    _serve_deposit(w3, 10**18)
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
    w3 = _mock_w3()
    _serve_deposit(w3, 10**18)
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
    w3 = _mock_w3()
    _serve_deposit(w3, 10**18)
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
        # Saved over the failed one: a crash never leaves two records of the same transfers.
        assert retry.record.deposit_id_hex == failed.deposit_id_hex
        assert [r.error for r in engine._records()] == [None]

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
    w3 = _mock_w3()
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
    w3 = _mock_w3()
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
    w3 = _mock_w3()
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
    w3 = _mock_w3()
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
    w3 = _mock_w3()
    _serve_deposit(w3, 10**18)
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
    await settle()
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
        gas_funding_tx_hash="0x" + "99" * 32,
        sweep_tx="0x" + raw.hex(),
        sweep_tx_hash="0x" + Web3.keccak(raw).hex(),
        sweep_nonce=nonce,
    )
    engine._save_record(record)
    return record, raw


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
    deleted once that nonce is final and never credited. The transfers it claimed are now
    above the balance, so they are skipped, and a later deposit is claimed on its own."""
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
    assert (await _claim(engine, "native")).status is BalanceClaimStatus.NONE

    chain.deposit(10**17)
    await chain.advance(chain.head + FINALITY_DEPTH)
    again = await _claim(engine, "native")
    assert again.status is BalanceClaimStatus.STARTED
    assert again.record.amount == 10**17


@pytest.mark.asyncio
async def test_assets_claimed_together_sweep_one_after_the_other_and_are_credited_when_final(
    engine, mock_accounting, chain
):
    """Both assets are claimed in the same instant and both sweeps start: B queues on the
    address lock while A is funded, signed and sent. B signs only once A's tx is
    finality_depth blocks old, on the next nonce. Each is credited once, with its own amount."""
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
    assert _signed(mock_accounting, first)["nonce"] == FIRST_NONCE
    a, b = claims[first].record, claims[second].record

    chain.mine(chain.sweeps[0], block=START_HEAD)
    await chain.advance()
    assert tasks[second].done()  # A's tx is not old enough yet: B ends its pass unsigned
    assert len(chain.sweeps) == 1
    assert engine.get_record_by_deposit_id(b.deposit_id_hex).sweep_tx is None

    await chain.advance(START_HEAD + FINALITY_DEPTH)
    await tasks[first]
    assert _credits(mock_accounting) == [(_id_bytes(a), _signed(mock_accounting, first)["amount"])]

    task_b = asyncio.create_task(engine.sweep(_id_bytes(b)))  # the next recovery pass
    await settle()
    assert _signed(mock_accounting, second)["nonce"] == FIRST_NONCE + 1
    chain.mine(chain.sweeps[1], block=chain.head)
    await chain.advance(chain.head + FINALITY_DEPTH)
    await task_b
    assert _credits(mock_accounting) == [
        (_id_bytes(a), _signed(mock_accounting, first)["amount"]),
        (_id_bytes(b), _signed(mock_accounting, second)["amount"]),
    ]
    assert engine.get_record_by_deposit_id(a.deposit_id_hex) is None
    assert engine.get_record_by_deposit_id(b.deposit_id_hex) is None


# The funded amount, not the current gas price, decides the fee check and the native credit.

FUNDING_CAP = GAS_FUNDING_AMOUNT_WEI[84532]


def _funded_record(engine, chain, funded: int) -> SweepRecord:
    """A claim of the chain's native deposit, funded by an earlier pass as recovery finds it."""
    _plan(engine, amount=chain.native)
    chain.native += funded
    record = engine.get_record_by_deposit_id("0x" + "22" * 32)
    record.state = SweepState.GAS_FUNDED if funded else SweepState.SCHEDULED
    record.gas_funded_sum_wei = funded
    engine._save_record(record)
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
    assert saved.gas_funded_sum_wei == FUNDING_CAP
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
            "gas_funded_sum_wei": token_funded,
        }
    )
    engine._save_record(token)
    chain.native += token_funded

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
    assert (saved.state, saved.gas_funded_sum_wei, saved.error) == (record.state, funded, None)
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
    first_round = saved.gas_funded_sum_wei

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


@pytest.mark.asyncio
async def test_credited_transfers_are_never_claimed_again(engine, mock_accounting, chain):
    """A deposit landing during a sweep is not in it; once the sweep is credited, the next
    claim sweeps only that deposit."""
    first, task = await _start(engine, "erc20")
    chain.deposit(5 * 10**6, native=False)  # at the head, not final yet
    chain.mine(chain.sweeps[0], block=START_HEAD)
    await chain.advance(START_HEAD + FINALITY_DEPTH)
    await task

    assert [t["amount"] for t in first.incoming_txes] == [1000 * 10**6]
    assert _credits(mock_accounting) == [(_id_bytes(first), 1000 * 10**6)]
    second = await _claim(engine, "erc20")
    assert second.status is BalanceClaimStatus.STARTED
    assert [t["amount"] for t in second.record.incoming_txes] == [5 * 10**6]
    assert second.record.amount == 5 * 10**6
    # The record is gone, the scan file still maps the deposit to its incoming txes.
    assert engine.get_record_by_deposit_id(first.deposit_id_hex) is None
    entry = engine.get_finished_deposit(first.deposit_id_hex, first.beneficiary)
    assert entry["incoming_txes"] == [{**t, "kyt": "clean"} for t in first.incoming_txes]
    assert engine.get_finished_deposit(first.deposit_id_hex, "0x" + "ee" * 20) is None
    # Both deposits are found by an incoming tx hash: credited from the scan file, in flight
    # from the record. Not for another beneficiary.
    for claimed in (first, second.record):
        tx_hash = claimed.incoming_txes[0]["tx_hash"]
        assert engine.get_deposit_ids_by_tx_hash(tx_hash, first.beneficiary) == [
            claimed.deposit_id_hex
        ]
        assert engine.get_deposit_ids_by_tx_hash(tx_hash, "0x" + "ee" * 20) == []


@pytest.mark.asyncio
async def test_gas_funding_is_not_claimed_as_a_deposit(engine, mock_accounting, chain):
    """Our gas funding lands in the same blocks as the next deposit; only the deposit is
    swept and credited."""
    first, task = await _start(engine, "native")  # funded at the head
    chain.deposit(10**17)  # also at the head
    chain.mine(chain.sweeps[0], block=START_HEAD)
    await chain.advance(START_HEAD + FINALITY_DEPTH)
    await task

    assert _credits(mock_accounting) == [(_id_bytes(first), 10**18)]
    second = await _claim(engine, "native")
    assert second.record.amount == 10**17


@pytest.mark.asyncio
async def test_a_deposit_after_funds_left_the_address_is_claimed_alone(
    engine, mock_accounting, chain
):
    """Without a scan file (first claim after an upgrade), transfers before the address's
    last outgoing transfer are taken as gone: only the later deposit is claimed."""
    chain.mine_foreign(500, native_out=chain.native - SWEEP_FEE)  # an earlier sweep or withdraw
    chain.deposit(10**17, block=600)

    claim = await _claim(engine, "native")

    assert claim.status is BalanceClaimStatus.STARTED
    assert [t["amount"] for t in claim.record.incoming_txes] == [10**17]


@pytest.mark.asyncio
async def test_an_erc20_sweep_does_not_hide_earlier_native_deposits(engine, chain):
    """Without a scan file, the native transfer of 0 an ERC20 sweep is listed as took no
    native funds, so a native deposit before it is still claimed."""
    chain.mine_foreign(500, native_out=chain.native - SWEEP_FEE)  # the last native sweep
    chain.deposit(10**17, block=600)
    chain._log_transfer("external", 0, 700, DEPOSIT_ADDRESS, "0x" + "cc" * 20)

    claim = await _claim(engine, "native")

    assert claim.status is BalanceClaimStatus.STARTED
    assert [t["amount"] for t in claim.record.incoming_txes] == [10**17]


@pytest.mark.asyncio
async def test_a_withdraw_after_a_credited_sweep_does_not_strand_later_deposits(
    engine, mock_accounting, chain
):
    first, task = await _start(engine, "erc20")
    chain.mine(chain.sweeps[0], block=START_HEAD)
    await chain.advance(START_HEAD + FINALITY_DEPTH)
    await task
    chain.deposit(7 * 10**6, native=False, block=START_HEAD + 1)
    chain.token -= 7 * 10**6  # emergency withdraw of it
    chain._log_transfer("erc20", 7 * 10**6, START_HEAD + 2, DEPOSIT_ADDRESS, "0x" + "dd" * 20)
    chain.deposit(3 * 10**6, native=False, block=START_HEAD + 3)
    await chain.advance(START_HEAD + 3 + FINALITY_DEPTH)

    claim = await _claim(engine, "erc20")
    assert [t["amount"] for t in claim.record.incoming_txes] == [3 * 10**6]


@pytest.mark.asyncio
async def test_a_claim_racing_a_credit_does_not_reclaim_its_transfers(engine, chain):
    read_balance = engine._get_balance

    async def credit_lands_during_the_read(*args):
        engine._save_scan(NATIVE_TOKEN, DEPOSIT_ADDRESS, START_HEAD)
        return await read_balance(*args)

    engine._save_scan(NATIVE_TOKEN, DEPOSIT_ADDRESS, 0)
    with patch.object(engine, "_get_balance", credit_lands_during_the_read):
        claim = await _claim(engine, "native")

    assert claim.status is BalanceClaimStatus.NONE


@pytest.mark.asyncio
async def test_a_funding_from_an_earlier_pass_is_counted_once_at_its_own_amount(
    engine, mock_accounting, chain
):
    """A top-up mined after its sweep stopped waiting is counted, even after the price fell.

    At today's price the record alone needs no funding.
    """
    record = _funded_record(engine, chain, 10**14)
    funder = engine._get_gas_funder(84532)
    top_up = await funder.fund(record.deposit_id_hex, DEPOSIT_ADDRESS, 5 * 10**13)
    assert top_up is not None and top_up.status is gas_tank.FundingStatus.COMPLETED

    await engine._fund_gas_and_sign_sweep(record)

    mock_accounting.generate_gas_funding_tx.assert_awaited_once()  # the top-up, nothing new
    saved = engine.get_record_by_deposit_id(record.deposit_id_hex)
    assert saved.gas_funded_sum_wei == 15 * 10**13
    assert not funder.pending(record.deposit_id_hex)
    assert _signed(mock_accounting, "native")["amount"] == chain.native - 15 * 10**13


@pytest.mark.asyncio
async def test_a_deposit_with_pending_funding_is_not_reclaimed(engine, chain, monkeypatch):
    monkeypatch.setattr(gas_tank, "FUNDING_WAIT_SECONDS", 0)
    record = _funded_record(engine, chain, 0)
    engine.persist_error(record.deposit_id_hex, "RPC timeout")

    await engine.sweep(_id_bytes(record))
    engine.persist_error(record.deposit_id_hex, "RPC timeout")
    claim = await _claim(engine, "native")
    await settle()

    assert claim.status is BalanceClaimStatus.IN_FLIGHT
    assert claim.record.deposit_id_hex == record.deposit_id_hex


@pytest.mark.asyncio
async def test_one_tx_funding_an_address_twice_is_one_deposit_of_both_transfers(engine, chain):
    """A tx with two transfers to the address: both are claimed and summed, and the tx hash
    finds the one deposit."""
    tx_hash = "0x" + "ab" * 32
    for amount in (3 * 10**6, 4 * 10**6):
        chain.token += amount
        chain._log_transfer("erc20", amount, 2, tx_hash=tx_hash)

    claim = await _claim(engine, "erc20")

    assert [t["amount"] for t in claim.record.incoming_txes] == [1000 * 10**6, 3 * 10**6, 4 * 10**6]
    assert claim.record.amount == 1007 * 10**6
    assert engine.get_deposit_ids_by_tx_hash(tx_hash, claim.record.beneficiary) == [
        claim.record.deposit_id_hex
    ]


def _tx_hash(n: int) -> str:
    """Hash of the fake chain's n-th logged transfer: 1 and 2 are the starting deposits."""
    return "0x" + f"{n:064x}"


async def _sweep_until_credited(engine, chain, record):
    task = asyncio.create_task(engine.sweep(_id_bytes(record)))
    await settle()
    chain.mine(chain.sweeps[-1], block=chain.head)
    await chain.advance(chain.head + FINALITY_DEPTH)
    await task


def _withdraw(chain, amount, block):
    """An emergency withdraw of ``amount`` tokens out of the deposit address at ``block``."""
    chain.token -= amount
    chain._log_transfer("erc20", amount, block, DEPOSIT_ADDRESS, "0x" + "dd" * 20)


async def _credit_first_sweep(engine, chain):
    """Sweep and credit the starting tokens, then hold more at the address behind the scan
    file, as funds the next claims don't cover."""
    claim = await _claim(engine, "erc20")
    await _sweep_until_credited(engine, chain, claim.record)
    chain.token += 100 * 10**6


@pytest.mark.asyncio
async def test_a_withdrawn_deposit_is_not_claimed_against_funds_held_at_the_address(
    engine, mock_accounting, chain
):
    await _credit_first_sweep(engine, chain)
    chain.deposit(50 * 10**6, native=False, block=chain.head + 1)
    _withdraw(chain, 50 * 10**6, chain.head + 2)
    await chain.advance(chain.head + 2 + FINALITY_DEPTH)

    assert (await _claim(engine, "erc20")).status is BalanceClaimStatus.NONE


@pytest.mark.asyncio
async def test_only_clean_txes_are_swept_and_held_ones_are_never_claimed_again(
    engine, mock_accounting, chain, kyt_provider
):
    chain.deposit(5 * 10**6, native=False, block=2)
    kyt_provider.verdicts[_tx_hash(3)] = KytVerdict.FLAGGED

    claim = await _claim(engine, "erc20")
    await _sweep_until_credited(engine, chain, claim.record)

    assert _signed(mock_accounting, "erc20")["amount"] == 1000 * 10**6
    assert _credits(mock_accounting) == [(_id_bytes(claim.record), 1000 * 10**6)]
    entry = engine.get_finished_deposit(claim.record.deposit_id_hex, claim.record.beneficiary)
    assert [t["kyt"] for t in entry["incoming_txes"]] == ["clean", "flagged"]
    assert (await _claim(engine, "erc20")).status is BalanceClaimStatus.NONE


@pytest.mark.asyncio
async def test_a_withdraw_after_the_claim_stops_the_sweep_before_it_is_signed(
    engine, mock_accounting, chain
):
    await _credit_first_sweep(engine, chain)
    chain.deposit(50 * 10**6, native=False, block=chain.head + 1)
    await chain.advance(chain.head + 1 + FINALITY_DEPTH)
    claim = await _claim(engine, "erc20")
    assert claim.status is BalanceClaimStatus.STARTED
    _withdraw(chain, 50 * 10**6, chain.head)

    with pytest.raises(ValueError, match="claim again"):
        await engine.sweep(_id_bytes(claim.record))

    assert mock_accounting.generate_sweep_erc20.await_count == 1  # the first sweep only
    assert engine.get_record_by_deposit_id(claim.record.deposit_id_hex) is None


@pytest.mark.asyncio
async def test_a_sweep_waits_until_the_addresss_last_tx_is_old_enough_to_be_listed(
    engine, mock_accounting, chain
):
    """A tx the address just sent may be a withdraw alchemy_getAssetTransfers doesn't list
    yet: the sweep signs only once that tx is finality_depth blocks old."""
    claim = await _claim(engine, "erc20")
    chain.mine_foreign(block=chain.head)

    await engine.sweep(_id_bytes(claim.record))
    mock_accounting.generate_sweep_erc20.assert_not_called()
    saved = engine.get_record_by_deposit_id(claim.record.deposit_id_hex)
    assert (saved.sweep_tx, saved.error) == (None, None)

    await chain.advance(chain.head + FINALITY_DEPTH)
    await _sweep_until_credited(engine, chain, claim.record)
    assert _signed(mock_accounting, "erc20")["nonce"] == FIRST_NONCE + 1


@pytest.mark.asyncio
async def test_a_zero_value_transfer_out_is_not_a_withdraw(engine, chain):
    """An ERC20 sweep is also listed as a native transfer of 0 out of the address."""
    engine._save_scan(NATIVE_TOKEN, DEPOSIT_ADDRESS, 1)
    chain.deposit(10**17, block=2)
    chain._log_transfer("external", 0, 3, DEPOSIT_ADDRESS, "0x" + "cc" * 20)

    claim = await _claim(engine, "native")

    assert [t["amount"] for t in claim.record.incoming_txes] == [10**17]


@pytest.mark.asyncio
async def test_a_deposit_waiting_on_kyt_takes_in_later_transfers_and_passes_on_pending_ones(
    engine, mock_accounting, chain, kyt_provider
):
    """KYT may take minutes, or much longer: nothing is funded while no tx is clean,
    a later transfer joins the waiting deposit instead of waiting behind it, and once one is
    clean it is swept while the pending one becomes a deposit of its own that recovery
    drives."""
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.PENDING
    claim = await _claim(engine, "erc20")
    await engine.sweep(_id_bytes(claim.record))
    mock_accounting.generate_gas_funding_tx.assert_not_called()

    chain.deposit(5 * 10**6, native=False, block=START_HEAD + 1)
    await chain.advance(START_HEAD + 1 + FINALITY_DEPTH)
    joined = await _claim(engine, "erc20")
    assert joined.record.deposit_id_hex == claim.record.deposit_id_hex
    assert [t["tx_hash"] for t in joined.record.incoming_txes] == [_tx_hash(2), _tx_hash(3)]

    await _sweep_until_credited(engine, chain, joined.record)
    assert _credits(mock_accounting) == [(_id_bytes(claim.record), 5 * 10**6)]

    (successor,) = engine._records()
    assert [t["tx_hash"] for t in successor.incoming_txes] == [_tx_hash(2)]
    assert engine.get_deposit_ids_by_tx_hash(_tx_hash(2), successor.beneficiary) == [
        successor.deposit_id_hex
    ]

    # A later transfer joins the successor; its pending tx, behind the cursor, stays in it.
    chain.deposit(7 * 10**6, native=False, block=chain.head - FINALITY_DEPTH + 1)
    await chain.advance(chain.head + 1)
    joined = await _claim(engine, "erc20")
    assert joined.record.deposit_id_hex == successor.deposit_id_hex
    later = chain.transfers[-1]["hash"]
    assert [t["tx_hash"] for t in joined.record.incoming_txes] == [_tx_hash(2), later]
    kyt_provider.verdicts[later] = KytVerdict.PENDING
    (successor,) = engine._records()

    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.CLEAN
    await _sweep_until_credited(engine, chain, successor)
    assert _credits(mock_accounting)[-1] == (_id_bytes(successor), 1000 * 10**6)


@pytest.mark.asyncio
async def test_with_every_tx_held_nothing_is_funded_and_a_later_deposit_is_claimed_alone(
    engine, mock_accounting, chain, kyt_provider
):
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.REVIEW
    claim = await _claim(engine, "erc20")

    await engine.sweep(_id_bytes(claim.record))

    mock_accounting.generate_gas_funding_tx.assert_not_called()
    mock_accounting.credit_deposit.assert_not_called()
    assert engine.get_record_by_deposit_id(claim.record.deposit_id_hex) is None
    entry = engine.get_finished_deposit(claim.record.deposit_id_hex, claim.record.beneficiary)
    assert [t["kyt"] for t in entry["incoming_txes"]] == ["review"]

    chain.deposit(3 * 10**6, native=False, block=START_HEAD + 1)
    await chain.advance(START_HEAD + 1 + FINALITY_DEPTH)
    again = await _claim(engine, "erc20")
    assert [t["amount"] for t in again.record.incoming_txes] == [3 * 10**6]


@pytest.mark.asyncio
@pytest.mark.parametrize("exempt", [False, True], ids=["below the minimum", "exempt"])
async def test_each_tx_must_meet_the_minimum_to_be_claimed(
    engine, mock_accounting, chain, kyt_provider, _settings, exempt
):
    """A tx below the minimum is never claimed or screened, even next to a bigger one: it
    stays at the address for an emergency withdraw."""
    _settings.token_infos[ERC20_TOKEN]["min_deposit"] = 10 * 10**6
    if exempt:
        _settings.limit_exempt_accounts = (Web3.to_checksum_address("0x" + "bb" * 20),)
    chain.deposit(10**6, native=False, block=2)
    claim = await _claim(engine, "erc20")

    await _sweep_until_credited(engine, chain, claim.record)

    claimed = [_tx_hash(2), _tx_hash(3)] if exempt else [_tx_hash(2)]
    assert [t["tx_hash"] for t in claim.record.incoming_txes] == claimed
    assert kyt_provider.asked == claimed
    amount = 1001 * 10**6 if exempt else 1000 * 10**6
    assert _credits(mock_accounting) == [(_id_bytes(claim.record), amount)]


@pytest.mark.asyncio
async def test_a_claim_never_replaces_a_record_a_task_is_driving(engine, chain, kyt_provider):
    """A driver waiting on KYT saves its record back after: a replacement under it would
    leave two records sweeping the same transfers."""
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.PENDING
    claim = await _claim(engine, "erc20")
    engine.persist_error(claim.record.deposit_id_hex, "RPC timeout")
    chain.deposit(5 * 10**6, native=False, block=START_HEAD + 1)
    await chain.advance(START_HEAD + 1 + FINALITY_DEPTH)

    async with engine._get_deposit_id_lock(claim.record.deposit_id_hex):
        again = await _claim(engine, "erc20")

    assert again.status is BalanceClaimStatus.IN_FLIGHT
    assert [r.deposit_id_hex for r in engine._records()] == [claim.record.deposit_id_hex]


def test_only_txes_kyt_is_deciding_pass_to_one_successor(engine):
    """A tx swept before KYT existed has no verdict and must never be swept again. A crash
    before the credited record is deleted saves the same successor again, not a second one."""
    _plan(engine)
    record = engine.get_record_by_deposit_id("0x" + "22" * 32)
    tx = {"from_address": "0x" + "cc" * 20, "amount": 10**17, "block": 1}
    record.incoming_txes = [
        {**tx, "tx_hash": "0x" + "01" * 32},  # swept before KYT
        {**tx, "tx_hash": "0x" + "02" * 32, "kyt": "clean"},
        {**tx, "tx_hash": "0x" + "03" * 32, "kyt": "pending"},
    ]

    engine._save_pending_as_successor(record)
    successor = next(r for r in engine._records() if r.deposit_id_hex != record.deposit_id_hex)
    engine.persist_error(successor.deposit_id_hex, "RPC timeout")  # progress since
    engine._save_pending_as_successor(record)
    engine._delete_record(record.deposit_id_hex)

    (kept,) = engine._records()
    assert [t["tx_hash"] for t in kept.incoming_txes] == ["0x" + "03" * 32]
    assert kept.error == "RPC timeout"


def test_a_finished_successor_is_not_saved_again(engine):
    """After a crash recovery drives a credited deposit and its successor: one KYT flagged
    meanwhile must not come back as pending."""
    _plan(engine)
    record = engine.get_record_by_deposit_id("0x" + "22" * 32)
    tx = {"tx_hash": "0x" + "03" * 32, "from_address": "0x" + "cc" * 20, "amount": 1, "block": 1}
    record.incoming_txes = [{**tx, "kyt": "pending"}]
    engine._save_pending_as_successor(record)
    successor = next(r for r in engine._records() if r.deposit_id_hex != record.deposit_id_hex)
    successor.incoming_txes[0]["kyt"] = "flagged"
    engine._save_scan(successor.token_id_hex, successor.deposit_address, None, finished=successor)
    engine._delete_record(successor.deposit_id_hex)

    engine._save_pending_as_successor(record)

    assert engine.get_record_by_deposit_id(successor.deposit_id_hex) is None


@pytest.mark.asyncio
async def test_a_successors_sweep_does_not_make_the_one_before_it_a_withdraw(
    engine, chain, kyt_provider
):
    """A transfer that landed between the claim and the first sweep is still credited after the
    successor was swept too."""
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.PENDING
    chain.deposit(5 * 10**6, native=False, block=2)
    parent = (await _claim(engine, "erc20")).record
    chain.deposit(7 * 10**6, native=False, block=parent.scanned_to_block + 1)
    await _sweep_until_credited(engine, chain, parent)
    (successor,) = engine._records()
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.CLEAN
    await _sweep_until_credited(engine, chain, successor)
    await chain.advance(chain.head + FINALITY_DEPTH)

    claim = await _claim(engine, "erc20")

    assert claim.status is BalanceClaimStatus.STARTED
    assert [t["amount"] for t in claim.record.incoming_txes] == [7 * 10**6]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["error", "missing"])
async def test_no_answer_from_kyt_is_never_clean(
    engine, mock_accounting, chain, kyt_provider, answer
):
    """The KYT service down, or a tx left out of its answer: nothing is swept."""
    claim = await _claim(engine, "erc20")
    if answer == "error":
        kyt_provider.verdicts[_tx_hash(2)] = OSError("service down")
    else:
        kyt_provider.verdicts[_tx_hash(2)] = None  # left out

    await engine.sweep(_id_bytes(claim.record))

    mock_accounting.generate_gas_funding_tx.assert_not_called()
    saved = engine.get_record_by_deposit_id(claim.record.deposit_id_hex)
    assert saved.incoming_txes[0].get("kyt") in (None, "pending")


@pytest.mark.asyncio
async def test_a_withdraw_drops_the_pending_tx_a_credited_deposit_passed_on(
    engine, mock_accounting, chain, kyt_provider
):
    """The user emergency-withdraws the tx KYT is still deciding: a later claim doesn't take
    it along, though it lies behind the cursor."""
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.PENDING
    chain.deposit(5 * 10**6, native=False, block=2)
    claim = await _claim(engine, "erc20")
    await _sweep_until_credited(engine, chain, claim.record)  # tx 3 credited, tx 2 passed on

    _withdraw(chain, 1000 * 10**6, chain.head + 1)
    chain.deposit(7 * 10**6, native=False, block=chain.head + 2)
    await chain.advance(chain.head + 2 + FINALITY_DEPTH)
    joined = await _claim(engine, "erc20")

    assert [t["amount"] for t in joined.record.incoming_txes] == [7 * 10**6]
    assert _listed(engine) == {
        _tx_hash(2): "rejected",
        _tx_hash(3): "credited",
        chain.transfers[-1]["hash"]: "pending",
    }


@pytest.mark.asyncio
async def test_a_withdraw_drops_the_pending_tx_of_the_first_deposit(engine, chain, kyt_provider):
    """With no deposit finished yet, the claim starts after the withdraw: the tx KYT is still
    deciding was withdrawn, so it must not be swept out of other funds at the address."""
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.PENDING
    claim = await _claim(engine, "erc20")
    await engine.sweep(_id_bytes(claim.record))  # waits on KYT
    chain.token += 1000 * 10**6  # never claimed, like transfers below the minimum

    _withdraw(chain, 1000 * 10**6, chain.head + 1)
    chain.deposit(7 * 10**6, native=False, block=chain.head + 2)
    await chain.advance(chain.head + 2 + FINALITY_DEPTH)
    joined = await _claim(engine, "erc20")

    assert [t["amount"] for t in joined.record.incoming_txes] == [7 * 10**6]


@pytest.mark.asyncio
async def test_a_claim_that_stops_early_keeps_the_record_it_would_replace(engine, chain):
    """A failed record is deleted only once its replacement is saved: a claim that finds funds
    missing leaves it as it is."""
    claim = await _claim(engine, "erc20")
    engine.persist_error(claim.record.deposit_id_hex, "RPC timeout")
    chain.token -= 1  # funds missing that no withdraw explains

    assert (await _claim(engine, "erc20")).status is BalanceClaimStatus.NONE
    assert [r.deposit_id_hex for r in engine._records()] == [claim.record.deposit_id_hex]


@pytest.mark.asyncio
async def test_a_clean_tx_is_swept_while_the_kyt_service_is_down(
    engine, mock_accounting, chain, kyt_provider
):
    chain.deposit(5 * 10**6, native=False, block=2)
    claim = await _claim(engine, "erc20")
    record = engine.get_record_by_deposit_id(claim.record.deposit_id_hex)
    record.incoming_txes[0]["kyt"] = "clean"  # decided on an earlier pass
    engine._save_record(record)
    kyt_provider.verdicts[_tx_hash(3)] = OSError("service down")

    await _sweep_until_credited(engine, chain, record)

    assert _credits(mock_accounting) == [(_id_bytes(record), 1000 * 10**6)]


@pytest.mark.asyncio
async def test_only_exempt_senders_skip_kyt(engine, chain, kyt_provider, _settings):
    sender = "0x" + "ab" * 20
    chain.deposit(5 * 10**6, native=False, block=2, sender=sender)
    record = (await _claim(engine, "erc20")).record
    _settings.kyt_exempt_accounts = {
        record.chain_id: (
            Web3.to_checksum_address(sender),
            Web3.to_checksum_address(record.beneficiary),
        ),
        1: (Web3.to_checksum_address(record.incoming_txes[0]["from_address"]),),
    }
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.FLAGGED

    assert await engine._screen(record)
    assert kyt_provider.asked == [_tx_hash(2)]
    assert record.amount == 5 * 10**6
    assert [t["kyt"] for t in record.incoming_txes] == ["flagged", "clean"]


@pytest.mark.asyncio
async def test_exempt_deposit_skips_kyt_call(engine, chain, _settings):
    record = (await _claim(engine, "erc20")).record
    sender = record.incoming_txes[0]["from_address"]
    _settings.kyt_exempt_accounts = {record.chain_id: (Web3.to_checksum_address(sender),)}
    with patch("src.services.sweep_engine.kyt.screen") as screen:
        assert await engine._screen(record)
        screen.assert_not_called()
    saved = engine.get_record_by_deposit_id(record.deposit_id_hex)
    assert saved.incoming_txes[0]["kyt"] == "clean"


def _listed(engine, beneficiary="0x" + "bb" * 20) -> dict[str, str]:
    """Status by tx hash; fails on a transfer listed twice."""
    transfers = engine.get_transfers(beneficiary)
    statuses = {t["tx_hash"]: t["status"].value for t in transfers}
    assert len(statuses) == len(transfers)
    return statuses


@pytest.mark.asyncio
async def test_a_withdrawal_does_not_change_finished_transfer_statuses(engine, chain, kyt_provider):
    chain.deposit(5 * 10**6, native=False, block=2)
    kyt_provider.verdicts[_tx_hash(3)] = KytVerdict.FLAGGED
    claim = await _claim(engine, "erc20")
    assert _listed(engine) == {_tx_hash(2): "pending", _tx_hash(3): "pending"}

    await _sweep_until_credited(engine, chain, claim.record)
    engine._save_record(claim.record)  # a credit that stopped before deleting its record
    assert _listed(engine) == {_tx_hash(2): "credited", _tx_hash(3): "rejected"}
    assert [t["timestamp"] for t in engine.get_transfers(claim.record.beneficiary)] == [2, 1]
    assert _listed(engine, "0x" + "ee" * 20) == {}
    engine._delete_record(claim.record.deposit_id_hex)

    _withdraw(chain, 5 * 10**6, chain.head + 1)
    await chain.advance(chain.head + 1 + FINALITY_DEPTH)
    await _claim(engine, "erc20")
    assert _listed(engine) == {_tx_hash(2): "credited", _tx_hash(3): "rejected"}

    # Held after the withdraw, so not taken by it.
    chain.deposit(7 * 10**6, native=False, block=chain.head + 1)
    later = chain.transfers[-1]["hash"]
    kyt_provider.verdicts[later] = KytVerdict.FLAGGED
    await chain.advance(chain.head + 1 + FINALITY_DEPTH)
    await engine.sweep(_id_bytes((await _claim(engine, "erc20")).record))
    assert _listed(engine)[later] == "rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize("seen_by", ["claim", "sweep"])
async def test_a_tx_withdrawn_before_its_deposit_finished_stays_listed(
    engine, chain, kyt_provider, seen_by
):
    """The record loses the tx, whether a claim or the sweep sees the withdraw first."""
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.PENDING
    record = (await _claim(engine, "erc20")).record
    await engine.sweep(_id_bytes(record))  # waits on KYT
    _withdraw(chain, 1000 * 10**6, chain.head + 1)
    await chain.advance(chain.head + 1 + FINALITY_DEPTH)

    if seen_by == "sweep":
        kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.CLEAN
        with pytest.raises(ValueError, match="claim again"):
            await engine.sweep(_id_bytes(record))
    else:
        await _claim(engine, "erc20")  # nothing new: the record stays as it is
    assert _listed(engine) == {_tx_hash(2): "rejected"}

    chain.deposit(7 * 10**6, native=False, block=chain.head)
    await chain.advance(chain.head + FINALITY_DEPTH)
    await _claim(engine, "erc20")
    assert _listed(engine) == {_tx_hash(2): "rejected", chain.transfers[-1]["hash"]: "pending"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata", [None, {}, {"blockTimestamp": None}, {"blockTimestamp": "invalid"}]
)
async def test_a_bad_timestamp_does_not_block_a_claim(engine, chain, metadata):
    chain.transfers[1]["metadata"] = metadata
    claim = await _claim(engine, "erc20")
    assert claim.status is BalanceClaimStatus.STARTED
    assert engine.get_transfers(claim.record.beneficiary)[0]["timestamp"] is None


@pytest.mark.asyncio
async def test_partial_withdrawals_are_recorded_separately_once(engine, chain, kyt_provider):
    chain.deposit(5 * 10**6, native=False, block=2)
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.FLAGGED
    kyt_provider.verdicts[_tx_hash(3)] = KytVerdict.REVIEW
    record = (await _claim(engine, "erc20")).record
    await engine.sweep(_id_bytes(record))

    block = chain.head + 1
    _withdraw(chain, 1000 * 10**6, block)
    _withdraw(chain, 1, block)
    await chain.advance(block + FINALITY_DEPTH)
    await _claim(engine, "erc20")
    await _claim(engine, "erc20")  # overlapping range
    assert _listed(engine) == {_tx_hash(2): "rejected", _tx_hash(3): "rejected"}
    scan = engine._load_scan(record.token_id_hex, record.deposit_address)
    events = scan["withdrawals"][str(block)]
    assert [event["amount"] for event in events] == [1000 * 10**6, 1]
    assert [event["tx_hash"] for event in events] == [t["hash"] for t in chain.transfers[-2:]]
    for row in engine.get_transfers(record.beneficiary):
        assert "withdrawn_amount" not in row and "withdrawal_block" not in row

    _withdraw(chain, 5 * 10**6 - 1, chain.head + 1)
    await chain.advance(chain.head + 1 + FINALITY_DEPTH)
    await _claim(engine, "erc20")
    assert _listed(engine) == {_tx_hash(2): "rejected", _tx_hash(3): "rejected"}


@pytest.mark.asyncio
async def test_releasing_a_record_is_idempotent_and_keeps_repeated_logs(engine, chain, monkeypatch):
    record = (await _claim(engine, "erc20")).record
    record.incoming_txes *= 2
    engine._save_record(record)
    withdraws = [{"amount": record.amount * 2, "block": chain.head}]
    with monkeypatch.context() as m:
        m.setattr(engine, "_delete_record", lambda _: None)  # interrupted after the scan write
        engine._release_record(record, withdraws)
        assert len(engine.get_transfers(record.beneficiary)) == 2
    engine._release_record(record, withdraws)
    rows = engine.get_transfers(record.beneficiary)
    assert [t["status"] for t in rows] == ["rejected", "rejected"]
    assert engine.get_transfers("0x" + "ee" * 20) == []


@pytest.mark.asyncio
async def test_a_lost_nonce_does_not_erase_the_withdrawn_tx(engine, chain):
    record, task = await _start(engine, "erc20")
    chain.mine_foreign(chain.head)
    _withdraw(chain, record.amount, chain.head)
    await chain.advance(chain.head + FINALITY_DEPTH, now=chain.now + 200)
    with pytest.raises(TimeoutError):
        await task
    await engine.resume_incomplete_sweeps()
    assert engine.get_record_by_deposit_id(record.deposit_id_hex) is None
    assert _listed(engine) == {_tx_hash(2): "pending"}
    await _claim(engine, "erc20")
    assert _listed(engine) == {_tx_hash(2): "rejected"}


@pytest.mark.asyncio
async def test_a_reverted_transfer_is_listed_once_after_reclaim(engine, chain):
    record, task = await _start(engine, "erc20")
    chain.mine(chain.sweeps[0], block=chain.head, ok=False)
    await chain.advance(chain.head + FINALITY_DEPTH)
    await task
    assert _listed(engine) == {_tx_hash(2): "pending"}
    again = await _claim(engine, "erc20")
    assert again.record.deposit_id_hex != record.deposit_id_hex
    assert _listed(engine) == {_tx_hash(2): "pending"}
    await _sweep_until_credited(engine, chain, again.record)
    assert _listed(engine) == {_tx_hash(2): "credited"}


@pytest.mark.asyncio
async def test_native_withdrawal_excludes_only_earlier_transfers_from_credit(
    engine, chain, kyt_provider
):
    kyt_provider.verdicts[_tx_hash(1)] = KytVerdict.PENDING
    record = (await _claim(engine, "native")).record
    await engine.sweep(_id_bytes(record))
    chain.mine_foreign(chain.head, native_out=chain.native - SWEEP_FEE)
    assert chain.native == 0
    await chain.advance(chain.head + FINALITY_DEPTH)
    await _claim(engine, "native")
    assert _listed(engine) == {_tx_hash(1): "rejected"}
    chain.deposit(10**17, block=chain.head + 1)
    await chain.advance(chain.head + 1 + FINALITY_DEPTH)
    await _claim(engine, "native")
    assert _listed(engine) == {_tx_hash(1): "rejected", chain.transfers[-1]["hash"]: "pending"}


@pytest.mark.asyncio
async def test_a_reverted_successor_behind_the_cursor_is_not_waiting_for_credit(
    engine, chain, kyt_provider
):
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.PENDING
    chain.deposit(5 * 10**6, native=False, block=2)
    parent = (await _claim(engine, "erc20")).record
    await _sweep_until_credited(engine, chain, parent)
    (successor,) = engine._records()
    kyt_provider.verdicts[_tx_hash(2)] = KytVerdict.CLEAN
    task = asyncio.create_task(engine.sweep(_id_bytes(successor)))
    await settle()
    chain.mine(chain.sweeps[-1], block=chain.head, ok=False)
    await chain.advance(chain.head + FINALITY_DEPTH)
    await task
    assert (await _claim(engine, "erc20")).status is BalanceClaimStatus.NONE
    assert _listed(engine) == {_tx_hash(2): "rejected", _tx_hash(3): "credited"}
