"""Per-chain gas funder: sends gas fundings from the gas tank.

A sweep schedules a funding with ``fund`` and waits for it. One task per chain owns the gas
tank nonce: each round signs up to ``batch_size`` scheduled fundings at consecutive nonces,
broadcasts them back to back and waits for the last receipt. The task exits when nothing
is scheduled or in flight.

Fundings live in memory. A restart, or a send whose reply timed out, can cost one extra
funding per deposit. Fundings are not repriced, so an underpriced transaction can hold up its
chain.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from itertools import islice
from typing import Awaitable, Callable

from eth_typing import HexStr
from web3 import AsyncWeb3, Web3
from web3.exceptions import TransactionNotFound, Web3RPCError
from web3.types import TxReceipt

from src.clients.web3_provider import redact_urls

logger = logging.getLogger(__name__)

# Pause after a failed round. Long enough that a provider outage logs a few warnings a minute
# per chain, not one every poll.
RETRY_SECONDS = 10.0
# Base and HyperEVM mine every second or faster, so a round there ends within a poll of its block.
RECEIPT_POLL_SECONDS = 1.0
# How long a round waits for its last receipt before it checks every funding it sent. Ten
# Ethereum blocks: a receipt still missing then means a dropped, underpriced or taken tx.
RECEIPT_TIMEOUT_SECONDS = 120.0
# How long ``fund`` waits before returning None. Covers the round ahead and the funding's own
# round, two receipt waits, so the sweep still sees a funding whose nonce was taken fail. The
# funding goes on, and the sweep's next pass waits for it again.
FUNDING_WAIT_SECONDS = 300.0


class FundingStatus(str, Enum):
    SCHEDULED = "scheduled"
    SENT = "sent"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class Funding:
    to: str
    gas_amount: int  # wei
    status: FundingStatus = FundingStatus.SCHEDULED
    nonce: int = -1
    raw: bytes = b""  # the signed tx, broadcast again if a node drops it
    tx_hash: HexStr = HexStr("")
    error: str | None = None
    settled: asyncio.Event = field(default_factory=asyncio.Event)


class GasFunder:
    """Sends one chain's gas fundings and owns the gas tank nonce there.

    A deposit has one funding at a time. It stays after it settles until its sweep has
    counted it and calls ``forget``, so a sweep that stopped waiting finds it on its next pass.
    """

    def __init__(
        self,
        chain_id: int,
        batch_size: int,
        *,
        web3: Callable[[], AsyncWeb3],
        tank_address: Callable[[], Awaitable[str]],
        gas_price: Callable[[AsyncWeb3], Awaitable[int]],
        sign: Callable[..., Awaitable[bytes]],
    ) -> None:
        """Set up the funder. Nothing is sent until ``fund`` is called.

        Args:
            web3: Returns the chain's client. Called again before every broadcast, so a
                chain dropped by re-verification raises instead of sending.
        """
        self.chain_id = chain_id
        self._batch_size = batch_size
        self._web3 = web3
        self._tank_address = tank_address
        self._gas_price = gas_price
        self._sign = sign
        # Deposit id -> its funding, until the sweep forgets it.
        self._fundings: dict[str, Funding] = {}
        # The round in flight, by nonce.
        self._sent: list[Funding] = []
        self._task: asyncio.Task[None] | None = None

    def pending(self, deposit_id_hex: str) -> bool:
        """Whether the deposit has a funding its sweep hasn't counted: scheduled, in flight, or
        mined and not forgotten."""
        funding = self._fundings.get(deposit_id_hex.lower())
        return funding is not None and funding.status is not FundingStatus.FAILED

    def forget(self, deposit_id_hex: str) -> None:
        """Drop the deposit's settled funding once its sweep has counted it."""
        self._fundings.pop(deposit_id_hex.lower(), None)

    async def fund(self, deposit_id_hex: str, to: str, gas_amount: int) -> Funding | None:
        """Schedule a funding for the deposit, unless it has a pending one, and wait until it
        settles.

        Returns:
            The settled funding, or None while it is still in flight after FUNDING_WAIT_SECONDS.
        """
        key = deposit_id_hex.lower()
        funding = self._fundings.get(key)
        if funding is None or funding.status is FundingStatus.FAILED:
            funding = self._fundings[key] = Funding(to, gas_amount)
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(funding.settled.wait(), FUNDING_WAIT_SECONDS)
        except TimeoutError:
            return None
        return funding

    async def _run(self) -> None:
        """Run rounds while a funding is scheduled or in flight."""
        while True:
            self._sent = [f for f in self._sent if f.status is FundingStatus.SENT]
            scheduled = self._scheduled() if not self._sent else []
            if not self._sent and not scheduled:
                return
            try:
                await self._round(scheduled)
            except Exception as exc:
                # Only this loop sends fundings on the chain: an RPC error must not end it.
                logger.warning(
                    "Gas funding round on chain %d failed: %s",
                    self.chain_id,
                    redact_urls(exc) or type(exc).__name__,
                )
                await asyncio.sleep(RETRY_SECONDS)

    def _scheduled(self) -> list[Funding]:
        scheduled = (f for f in self._fundings.values() if f.status is FundingStatus.SCHEDULED)
        return list(islice(scheduled, self._batch_size))

    async def _round(self, scheduled: list[Funding]) -> None:
        """Send a batch unless one is in flight, wait for its last receipt and settle it."""
        w3 = self._web3()
        tank = await self._tank_address()
        if not self._sent:
            self._sent = await self._send_batch(w3, tank, scheduled)
            if not self._sent:
                return
        last = self._sent[-1]
        receipt = await self._await_receipt(w3, last)
        # Give a missing receipt a full wait before treating its nonce as taken.
        used = await w3.eth.get_transaction_count(tank, "latest") if receipt is None else None
        for funding in self._sent:
            await self._settle(w3, funding, used, receipt if funding is last else None)

    async def _send_batch(
        self, w3: AsyncWeb3, tank: str, scheduled: list[Funding]
    ) -> list[Funding]:
        """Send consecutive nonces, stopping at the first failed submission."""
        nonce = await w3.eth.get_transaction_count(tank, "pending")
        price = await self._gas_price(w3)
        sent: list[Funding] = []
        for funding in scheduled:
            funding.nonce = nonce
            try:
                funding.raw = await self._sign(
                    to_deposit_address=funding.to,
                    chain_id=self.chain_id,
                    gas_amount=funding.gas_amount,
                    gas_tank_nonce=nonce,
                    gas_price=price,
                )
                w3 = self._web3()  # raises if re-verification dropped the chain since
            except Exception as exc:
                self._finish(funding, FundingStatus.FAILED, redact_urls(exc) or type(exc).__name__)
                break
            funding.tx_hash = Web3.to_hex(Web3.keccak(funding.raw))
            funding.status = FundingStatus.SENT
            sent.append(funding)
            try:
                await w3.eth.send_raw_transaction(funding.raw)
            except Web3RPCError as exc:
                sent.pop()
                self._finish(funding, FundingStatus.FAILED, redact_urls(exc) or type(exc).__name__)
                break
            except Exception as exc:
                # The provider gave up without an answer, so the node may still have the tx.
                logger.warning(
                    "Gas funding submission unconfirmed: chain=%d nonce=%d tx=%s: %s",
                    self.chain_id,
                    funding.nonce,
                    funding.tx_hash,
                    redact_urls(exc) or type(exc).__name__,
                )
                break
            logger.info(
                "Gas funding broadcast: chain=%d tx=%s nonce=%d",
                self.chain_id,
                funding.tx_hash,
                nonce,
            )
            nonce += 1
        return sent

    async def _settle(
        self, w3: AsyncWeb3, funding: Funding, used: int | None, receipt: TxReceipt | None
    ) -> None:
        """Save the funding's result once mined, or fail it if another tx took its nonce."""
        if receipt is None:
            try:
                receipt = await w3.eth.get_transaction_receipt(funding.tx_hash)
            except TransactionNotFound:
                pass
        if receipt is not None:
            if receipt["status"] == 1:
                self._finish(funding, FundingStatus.COMPLETED)
            else:
                self._finish(funding, FundingStatus.FAILED, f"reverted: {funding.tx_hash}")
        elif used is None:
            return  # the next round waits for this missing receipt
        elif funding.nonce < used:
            # A funding sent before a restart, for example. The deposit funds again on its
            # next pass.
            self._finish(funding, FundingStatus.FAILED, "nonce used by another tx")
        else:
            w3 = self._web3()
            try:
                await w3.eth.send_raw_transaction(funding.raw)  # in case the node dropped it
            except Exception as exc:
                logger.debug(
                    "Gas funding %s not broadcast again: %s",
                    funding.tx_hash,
                    redact_urls(exc) or type(exc).__name__,
                )

    async def _await_receipt(self, w3: AsyncWeb3, funding: Funding) -> TxReceipt | None:
        """Poll for the funding's receipt for up to RECEIPT_TIMEOUT_SECONDS."""
        deadline = time.monotonic() + RECEIPT_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            try:
                return await w3.eth.get_transaction_receipt(funding.tx_hash)
            except TransactionNotFound:
                pass
            except Exception as exc:
                logger.warning(
                    "RPC error polling gas funding receipt: chain=%d nonce=%d tx=%s: %s",
                    self.chain_id,
                    funding.nonce,
                    funding.tx_hash,
                    redact_urls(exc) or type(exc).__name__,
                )
            await asyncio.sleep(RECEIPT_POLL_SECONDS)
        logger.warning(
            "Gas funding not mined yet, the next round looks again: chain=%d nonce=%d tx=%s",
            self.chain_id,
            funding.nonce,
            funding.tx_hash,
        )
        return None

    def _finish(self, funding: Funding, status: FundingStatus, error: str | None = None) -> None:
        """Save the result and wake the sweep waiting for it."""
        funding.status, funding.error = status, error
        log = logger.info if status is FundingStatus.COMPLETED else logger.warning
        log(
            "Gas funding %s: chain=%d to=%s nonce=%d tx=%s%s",
            status.value,
            self.chain_id,
            funding.to,
            funding.nonce,
            funding.tx_hash or "-",
            f": {error}" if error else "",
        )
        funding.settled.set()
