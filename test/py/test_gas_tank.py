"""Tests for the gas tank funder: batched rounds, dropped and taken nonces, failed sends."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fake_chain import GAS_TANK_ADDRESS, settle
from web3 import Web3
from web3.exceptions import TransactionNotFound, Web3RPCError

from src.services import gas_tank
from src.services.gas_tank import FundingStatus


def _address(n: int) -> str:
    return "0x" + f"{n:02x}" * 20


def _deposit(n: int) -> str:
    return "0x" + f"{n:02x}" * 32


def _raw(nonce: int, to: str, gas_amount: int) -> bytes:
    return f"fund:{nonce}:{to}:{gas_amount}".encode()


def _hash(raw: bytes) -> str:
    return "0x" + Web3.keccak(raw).hex()


class TankNode:
    """One chain as the gas tank sees it. Raw fundings read ``fund:<nonce>:<to>:<amount>``.

    A sent funding stays pending until ``mine()``, or, with ``auto_mine``, until its receipt
    is asked for. A send at a pending nonce replaces the pending tx.
    """

    def __init__(self, *, auto_mine: bool = False):
        self.auto_mine = auto_mine
        self.count = 0  # nonces used
        self.held: dict[str, tuple[int, str, int]] = {}  # tx hash -> (nonce, to, amount)
        self.receipts: dict[str, dict] = {}
        self.sends: list[tuple[int, int]] = []  # (nonce, amount) of every funding sent
        self.funded: dict[str, int] = {}  # address -> wei received from mined fundings
        self.reject: set[int] = set()
        self.revert: set[int] = set()
        self.lose_reply: set[int] = set()
        self.w3 = SimpleNamespace(
            eth=SimpleNamespace(
                get_transaction_count=self._count,
                get_transaction_receipt=self._receipt,
                send_raw_transaction=self._send,
            )
        )

    def mine(self) -> None:
        for tx_hash, (nonce, to, amount) in sorted(self.held.items(), key=lambda item: item[1]):
            if nonce == self.count:
                status = 0 if nonce in self.revert else 1
                if status:
                    self.funded[to] = self.funded.get(to, 0) + amount
                self.receipts[tx_hash] = {"status": status, "blockNumber": 1}
                del self.held[tx_hash]
                self.count += 1

    async def _count(self, address, _block="latest") -> int:
        assert address == GAS_TANK_ADDRESS
        return self.count

    async def _receipt(self, tx_hash):
        if self.auto_mine:
            self.mine()
        if tx_hash not in self.receipts:
            raise TransactionNotFound(tx_hash)
        return self.receipts[tx_hash]

    async def _send(self, raw: bytes):
        _, nonce, to, amount = raw.decode().split(":")
        tx = (int(nonce), to, int(amount))
        if tx[0] in self.reject:
            self.reject.remove(tx[0])
            raise Web3RPCError("insufficient funds")
        self.held = {h: held for h, held in self.held.items() if held[0] != tx[0]}
        self.held[_hash(raw)] = tx
        self.sends.append((tx[0], tx[2]))
        if tx[0] in self.lose_reply:
            self.lose_reply.remove(tx[0])
            raise ConnectionError("connection reset")
        return Web3.keccak(raw)


class Clock:
    """The funder's monotonic time. A sleep parks until ``advance()``."""

    def __init__(self):
        self.now = 1_000_000.0
        self._sleepers: list[asyncio.Future] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, _delay) -> None:
        wake = asyncio.get_running_loop().create_future()
        self._sleepers.append(wake)
        await wake

    async def advance(self, seconds: float) -> None:
        self.now += seconds
        sleepers, self._sleepers = self._sleepers, []
        for wake in sleepers:
            if not wake.done():
                wake.set_result(None)
        await settle()


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(gas_tank, "time", clock)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    # A stalled funder then fails the test within a second instead of hanging for 300 s.
    monkeypatch.setattr(gas_tank, "FUNDING_WAIT_SECONDS", 1)
    return clock


async def _sign(*, to_deposit_address, chain_id, gas_amount, gas_tank_nonce, gas_price) -> bytes:
    return _raw(gas_tank_nonce, to_deposit_address, gas_amount)


def _funder(node: TankNode, *, batch_size: int = 16) -> gas_tank.GasFunder:
    return gas_tank.GasFunder(
        1,
        batch_size,
        web3=lambda: node.w3,
        tank_address=AsyncMock(return_value=GAS_TANK_ADDRESS),
        gas_price=AsyncMock(return_value=10**9),
        sign=_sign,
    )


def _fund(funder: gas_tank.GasFunder, n: int, gas_amount: int) -> asyncio.Task:
    return asyncio.create_task(funder.fund(_deposit(n), _address(n), gas_amount))


async def test_fundings_scheduled_during_a_round_go_out_together_in_the_next(clock):
    """A round sends up to the batch size back to back, at consecutive nonces."""
    node = TankNode()
    funder = _funder(node, batch_size=2)
    first = _fund(funder, 1, 101)
    await settle()  # the first round sent it and waits for its receipt
    later = [_fund(funder, n, 100 + n) for n in (2, 3, 4)]
    await settle()

    node.mine()
    await clock.advance(1)  # the first round ends, the next sends two of the scheduled three
    sent_by_second_round = len(node.sends)
    node.mine()
    await clock.advance(1)
    node.mine()
    await clock.advance(1)
    results = await asyncio.gather(first, *later)

    assert node.sends == [(0, 101), (1, 102), (2, 103), (3, 104)]
    assert sent_by_second_round == 3  # two of the three scheduled
    assert [r.status for r in results] == [FundingStatus.COMPLETED] * 4
    assert node.funded == {_address(n): 100 + n for n in (1, 2, 3, 4)}


async def test_a_deposit_has_one_funding_until_its_sweep_forgets_it(clock):
    node = TankNode(auto_mine=True)
    funder = _funder(node)

    first = await funder.fund(_deposit(1), _address(1), 7)
    again = await funder.fund(_deposit(1), _address(1), 9)
    funder.forget(_deposit(1))
    top_up = await funder.fund(_deposit(1), _address(1), 3)

    assert again is first
    assert (first.status, top_up.status) == (FundingStatus.COMPLETED, FundingStatus.COMPLETED)
    assert node.sends == [(0, 7), (1, 3)]


async def test_a_funding_goes_on_after_its_sweep_stops_waiting(clock, monkeypatch):
    monkeypatch.setattr(gas_tank, "FUNDING_WAIT_SECONDS", 0)
    node = TankNode()
    funder = _funder(node)

    assert await funder.fund(_deposit(1), _address(1), 7) is None
    await settle()
    assert await funder.fund(_deposit(1), _address(1), 9) is None  # the next pass, still unmined
    node.mine()
    await clock.advance(1)
    monkeypatch.setattr(gas_tank, "FUNDING_WAIT_SECONDS", 1)
    funded = await funder.fund(_deposit(1), _address(1), 9)

    assert (funded.status, funded.gas_amount) == (FundingStatus.COMPLETED, 7)
    assert node.sends == [(0, 7)]


async def test_a_funding_the_node_dropped_is_broadcast_again(clock):
    node = TankNode()
    task = _fund(_funder(node), 1, 7)
    await settle()
    node.held.clear()  # dropped from the node's mempool

    await clock.advance(gas_tank.RECEIPT_TIMEOUT_SECONDS)
    node.mine()
    await clock.advance(1)

    assert node.sends == [(0, 7), (0, 7)]
    assert task.done()
    assert task.result().status is FundingStatus.COMPLETED
    assert node.funded == {_address(1): 7}


async def test_a_funding_whose_nonce_another_tx_took_fails(clock):
    """The next funding of the deposit goes at the next nonce."""
    node = TankNode()
    funder = _funder(node)
    task = _fund(funder, 1, 7)
    await settle()
    node.held.clear()
    node.count = 1  # a funding sent before a restart took the nonce

    await clock.advance(gas_tank.RECEIPT_TIMEOUT_SECONDS)
    assert task.done()
    failed = task.result()
    node.auto_mine = True
    funded = await funder.fund(_deposit(1), _address(1), 8)

    assert (failed.status, failed.error) == (FundingStatus.FAILED, "nonce used by another tx")
    assert funded.status is FundingStatus.COMPLETED
    assert node.sends == [(0, 7), (1, 8)]


async def test_a_failed_send_fails_its_funding_and_the_rest_go_at_its_nonce(clock):
    node = TankNode(auto_mine=True)
    node.reject = {0}
    funder = _funder(node)
    tasks = [_fund(funder, n, 100 + n) for n in (1, 2, 3)]
    await settle()

    assert all(task.done() for task in tasks)
    results = [task.result() for task in tasks]
    assert [(r.status, r.error) for r in results] == [
        (FundingStatus.FAILED, "insufficient funds"),
        (FundingStatus.COMPLETED, None),
        (FundingStatus.COMPLETED, None),
    ]
    assert node.sends == [(0, 102), (1, 103)]


async def test_a_reverted_funding_fails_and_the_deposit_funds_again(clock):
    node = TankNode(auto_mine=True)
    node.revert = {0}
    funder = _funder(node)

    reverted = await funder.fund(_deposit(1), _address(1), 7)
    funded = await funder.fund(_deposit(1), _address(1), 8)

    assert reverted.status is FundingStatus.FAILED
    assert reverted.error.startswith("reverted")
    assert funded.status is FundingStatus.COMPLETED
    assert node.sends == [(0, 7), (1, 8)]
    assert node.funded == {_address(1): 8}


async def test_a_send_that_got_no_answer_is_not_signed_again(clock):
    node = TankNode(auto_mine=True)
    node.lose_reply = {0}
    funder = _funder(node)
    task = _fund(funder, 1, 7)
    await settle()

    assert task.done()
    assert task.result().status is FundingStatus.COMPLETED
    assert node.sends == [(0, 7)]


async def test_a_receipt_seen_by_the_round_is_enough_to_settle(clock):
    node = TankNode(auto_mine=True)
    receipt = node.w3.eth.get_transaction_receipt

    async def lookup(tx_hash):
        if tx_hash in node.receipts:
            raise TransactionNotFound(tx_hash)  # the next lookup hits a lagging node
        return await receipt(tx_hash)

    node.w3.eth.get_transaction_receipt = lookup
    funding = await _funder(node).fund(_deposit(1), _address(1), 7)

    assert funding is not None and funding.status is FundingStatus.COMPLETED


async def test_a_missed_receipt_in_a_mined_batch_is_looked_up_again(clock):
    """Its nonce is used, but the round saw the batch mined, so the funding isn't failed."""
    node = TankNode(auto_mine=True)
    receipt = node.w3.eth.get_transaction_receipt
    missed = {_hash(_raw(0, _address(1), 101))}

    async def lookup(tx_hash):
        if tx_hash in missed:
            missed.discard(tx_hash)
            raise TransactionNotFound(tx_hash)  # the lookup hits a lagging node
        return await receipt(tx_hash)

    node.w3.eth.get_transaction_receipt = lookup
    funder = _funder(node)
    tasks = [_fund(funder, n, 100 + n) for n in (1, 2)]
    await settle()

    assert all(task.done() for task in tasks)
    assert [task.result().status for task in tasks] == [FundingStatus.COMPLETED] * 2
