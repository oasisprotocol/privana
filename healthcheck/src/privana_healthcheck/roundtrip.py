"""One deposit and one withdrawal through Privana, the way a user's client does it.

Each transaction and each signed request goes out once. One with an unclear result
fails its stage and is not sent again.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar, cast

from eth_abi.abi import decode, encode
from eth_account.messages import encode_defunct
from eth_utils.address import to_checksum_address
from eth_utils.crypto import keccak
from privana import (
    AccountingApiError,
    DepositCheckRequest,
    NetworkError,
    PrivanaClient,
    SignWithdrawParams,
    WithdrawalRequest,
    WithdrawMessage,
    sign_withdraw_message,
)

from .chain import ChainError, Rpc
from .config import Probe
from .payout import Payout, PayoutCheck, Status

SAPPHIRE_TESTNET = 23295
SIWE_TTL_S = 3600
# An ERC-20 transfer stays below this. The probe pays up to twice the node's gas price.
TRANSFER_GAS = 100_000

_BALANCE_OF = keccak(text="balanceOf(address)")[:4]
_TRANSFER = keccak(text="transfer(address,uint256)")[:4]

T = TypeVar("T")


class StageError(Exception):
    pass


@dataclass(frozen=True)
class Stage:
    name: str
    ok: bool
    seconds: float
    detail: str


@dataclass(frozen=True)
class Waits:
    """Seconds a stage waits before it fails, and the pause between two reads."""

    mined: float = 120
    seen: float = 120
    credited: float = 900
    paid: float = 600
    poll: float = 5


def _safe(detail: Any) -> str:
    """An error detail fit for the terminal. FastAPI's validation errors echo each
    rejected `input`, which can be the whole signed body, so only where and why are
    kept. Long hex (signatures) and JWTs are masked."""
    if isinstance(detail, list):
        text = "; ".join(
            f"{e.get('loc')}: {e.get('msg')}" if isinstance(e, dict) else "?" for e in detail
        )
    else:
        text = str(detail)
    text = re.sub(r"[0-9a-fA-F]{100,}", "…", text)
    text = re.sub(r"eyJ[\w-]+\.[\w-]+\.[\w-]+", "<jwt>", text)
    return text[:600]


def _describe(exc: Exception) -> str:
    if isinstance(exc, AccountingApiError):
        return f"{exc.status_code} {_safe(exc.detail)}"
    if isinstance(exc, StageError | ChainError | NetworkError):
        return _safe(exc)
    return type(exc).__name__


def _read_again(exc: AccountingApiError | NetworkError | ChainError) -> bool:
    """Can a later read pass? Privana answers 404 for a deposit it just credited while
    its reader is a block behind."""
    if isinstance(exc, AccountingApiError):
        return exc.status_code == 404 or exc.status_code >= 500
    return True


def _siwe_message(domain: str, address: str, nonce: str, now: float) -> str:
    """The EIP-4361 text Privana accepts. The statement must name the Sapphire chain."""

    def iso(ts: float) -> str:
        return datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    return (
        f"{domain} wants you to sign in with your Ethereum account:\n{address}\n\n"
        f"Sign in to Privana on chain {SAPPHIRE_TESTNET}\n\n"
        f"URI: https://{domain}\nVersion: 1\nChain ID: {SAPPHIRE_TESTNET}\nNonce: {nonce}\n"
        f"Issued At: {iso(now)}\nExpiration Time: {iso(now + SIWE_TTL_S)}"
    )


class RoundTrip:
    _erc20: str
    _chain_id: int
    _chain: Rpc
    _before: int
    _credited: int
    _gas_price: int
    _deposit_address: str
    _index: int

    def __init__(
        self,
        client: PrivanaClient,
        sapphire: Rpc,
        chains: dict[int, Rpc],
        accounting: str,
        probe: Probe,
        waits: Waits | None = None,
    ) -> None:
        self._client = client
        self._check = PayoutCheck(sapphire, accounting, chains)
        self._chains = chains
        self._accounting = accounting
        self._account = probe.account
        self._token_id = probe.token_id
        self._amount = probe.amount
        self._waits = waits or Waits()

    async def run(self) -> AsyncIterator[Stage]:
        """Yield each stage as it ends. The first failed stage is the last one."""
        steps = (
            ("login", self._login),
            ("wallet", self._wallet),
            ("deposit", self._deposit),
            ("credit", self._credit),
            ("withdraw", self._withdraw),
            ("payout", self._payout),
        )
        for name, step in steps:
            start = time.monotonic()
            try:
                detail = await step()
            except Exception as exc:
                yield Stage(name, False, time.monotonic() - start, _describe(exc))
                return
            yield Stage(name, True, time.monotonic() - start, detail)

    async def _poll(self, read: Callable[[], Awaitable[T | None]], seconds: float) -> T | None:
        """Read until there is a value. None after `seconds` without one. A failed read
        counts as no value yet, and the last read's failure is raised."""
        deadline = time.monotonic() + seconds
        while True:
            last = time.monotonic() >= deadline
            try:
                if (value := await read()) is not None:
                    return value
            except (AccountingApiError, NetworkError, ChainError) as exc:
                if last or not _read_again(exc):
                    raise
            if last:
                return None
            await asyncio.sleep(self._waits.poll)

    async def _read(self, read: Callable[[], Awaitable[T]]) -> T:
        """A read that always has a value, read again while it fails."""
        return cast(T, await self._poll(read, self._waits.seen))

    async def _held(self, holder: str) -> int:
        out = await self._chain.eth_call(self._erc20, _BALANCE_OF + encode(["address"], [holder]))
        return int(decode(["uint256"], out)[0])

    async def _login(self) -> str:
        address = self._account.address
        domain = (await self._client.get_siwe_domain()).domains[0].lower()
        nonce = (await self._client.get_siwe_nonce(address)).nonce
        message = _siwe_message(domain, address, nonce, time.time())
        signature = self._account.sign_message(encode_defunct(text=message)).signature
        await self._client.authenticate_private_reads(message, "0x" + signature.hex())

        tokens = (await self._client.list_tokens()).tokens
        token = next((t for t in tokens if t.token_id.lower() == self._token_id), None)
        if token is None or token.token_address is None or token.chain_id is None:
            raise StageError("PROBE_TOKEN_ID is not an ERC-20 token that Privana lists")
        if token.chain_id not in self._chains:
            raise StageError(f"CHAIN_RPC_URLS has no RPC for chain {token.chain_id}")
        self._erc20 = token.token_address
        self._chain_id = token.chain_id
        self._chain = self._chains[token.chain_id]
        self._before = int((await self._client.get_balance(self._token_id)).balance)
        return f"{address}, balance {self._before}"

    async def _wallet(self) -> str:
        """Its own stage, so a probe wallet that ran dry does not read as a Privana failure."""
        address = self._account.address
        held = await self._held(address)
        if held < self._amount:
            raise StageError(f"the probe wallet holds {held} of the token and needs {self._amount}")
        self._gas_price = 2 * int(await self._chain.call("eth_gasPrice"), 16)
        wei = int(await self._chain.call("eth_getBalance", address, "latest"), 16)
        if wei < TRANSFER_GAS * self._gas_price:
            raise StageError(f"the probe wallet holds {wei} wei, too little gas for the deposit")
        return f"token {held}, gas {wei} wei"

    async def _deposit(self) -> str:
        reply = await self._client.get_deposit_address()
        minimum = int(reply.min_deposit.get(self._token_id, 0))
        if self._amount < minimum:
            raise StageError(f"PROBE_AMOUNT {self._amount} is below the minimum deposit {minimum}")
        self._deposit_address = reply.deposit_address
        nonce = await self._chain.call("eth_getTransactionCount", self._account.address, "pending")
        signed = self._account.sign_transaction(
            {
                "chainId": self._chain_id,
                "nonce": int(nonce, 16),
                "to": to_checksum_address(self._erc20),
                "value": 0,
                "gas": TRANSFER_GAS,
                "gasPrice": self._gas_price,
                "data": _TRANSFER
                + encode(["address", "uint256"], [self._deposit_address, self._amount]),
            }
        )
        tx_hash: str = await self._chain.call(
            "eth_sendRawTransaction", "0x" + signed.raw_transaction.hex()
        )
        receipt = await self._poll(
            lambda: self._chain.call("eth_getTransactionReceipt", tx_hash), self._waits.mined
        )
        if receipt is None:
            raise StageError(f"the deposit transaction {tx_hash} is not mined")
        if int(receipt["status"], 16) != 1:
            raise StageError(f"the deposit transaction {tx_hash} reverted")
        return tx_hash

    async def _credit(self) -> str:
        async def claimed() -> str | None:
            deposits = await self._client.check_deposit(DepositCheckRequest(self._token_id))
            return deposits[0].deposit_id if deposits else None

        deposit_id = await self._poll(claimed, self._waits.seen)
        if deposit_id is None:
            raise StageError("Privana does not see the deposit")

        async def credited() -> bool | None:
            status = await self._client.get_deposit_status(deposit_id)
            if status.status == "error":
                raise StageError(f"deposit {deposit_id}: {status.detail}")
            return True if status.status == "credited" else None

        if await self._poll(credited, self._waits.credited) is None:
            raise StageError(f"deposit {deposit_id} is not credited")

        wanted = self._before + self._amount

        async def arrived() -> int | None:
            balance = int((await self._client.get_balance(self._token_id)).balance)
            return balance if balance >= wanted else None

        balance = await self._poll(arrived, self._waits.seen)
        if balance is None:
            raise StageError(f"deposit {deposit_id} is credited and the balance is below {wanted}")
        self._credited = balance
        # Privana hands back an older deposit that is still in flight. Its credit passes
        # the balance check while this run's amount stays at the deposit address.
        unswept = await self._read(lambda: self._held(self._deposit_address))
        if unswept >= self._amount:
            raise StageError(
                f"deposit {deposit_id} is credited and {unswept} of the token is still at "
                "the deposit address"
            )
        return f"deposit {deposit_id}"

    async def _withdraw(self) -> str:
        address = self._account.address
        nonce = (await self._read(lambda: self._client.get_withdrawal_nonce(address))).nonce
        first = await self._read(self._check.withdrawal_count)
        signature = sign_withdraw_message(
            SignWithdrawParams(
                account=self._account,
                network="testnet",
                verifying_contract=self._accounting,
                message=WithdrawMessage(self._token_id, self._amount, nonce),
            )
        )
        await self._client.request_withdrawal(
            WithdrawalRequest(self._token_id, self._amount, nonce, signature)
        )
        found = await self._poll(
            lambda: self._check.find(first, address, self._token_id, self._amount),
            self._waits.seen,
        )
        if found is None:
            raise StageError("the withdrawal is not on Sapphire")
        index, withdrawal = found
        if withdrawal.to != address:
            raise StageError(f"withdrawal {index} pays {withdrawal.to}, not the probe wallet")
        left = self._credited - self._amount

        async def debited() -> bool | None:
            balance = int((await self._client.get_balance(self._token_id)).balance)
            return True if balance == left else None

        if await self._poll(debited, self._waits.seen) is None:
            raise StageError(f"withdrawal {index} is on Sapphire and the balance is not {left}")
        self._index = index
        return f"withdrawal {index}"

    async def _payout(self) -> str:
        async def settled() -> Payout | None:
            payout = await self._check.verify(self._index)
            return payout if payout.status in (Status.PAID, Status.FAILED) else None

        payout = await self._poll(settled, self._waits.paid) or await self._check.verify(
            self._index
        )
        if payout.status is not Status.PAID:
            raise StageError(
                f"withdrawal {self._index} is {payout.status}: {payout.detail} ({payout.tx_hash})"
            )
        return str(payout.tx_hash)
