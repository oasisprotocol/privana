"""Was a withdrawal paid on its destination chain? Public reads only.

`resolveWithdrawal(index)` returns the payout transaction the contract signs for a
withdrawal. Its bytes give the payout's hash, chain, vault and nonce. The contract signs
with the gas price it stores for the chain at the block it is asked at.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import rlp
from eth_abi.abi import decode, encode
from eth_account import Account
from eth_utils.address import to_checksum_address
from eth_utils.crypto import keccak

from .chain import ChainError, Rpc

_WITHDRAWAL_COUNT = keccak(text="withdrawalCount()")[:4]
_WITHDRAWALS = keccak(text="withdrawals(uint256)")[:4]
_RESOLVE_WITHDRAWAL = keccak(text="resolveWithdrawal(uint256)")[:4]
_WITHDRAWAL = ["address", "address", "uint256", "uint256", "bytes32", "bool", "bytes"]
_TRANSFER_EVENT = "0x" + keccak(text="Transfer(address,address,uint256)").hex()


class Status(StrEnum):
    PAID = "paid"
    FAILED = "failed"
    PENDING = "pending"
    # The check could not tell. It says nothing about the payout.
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class Withdrawal:
    user: str
    to: str
    amount: int
    block: int
    token_id: str
    resolved: bool


@dataclass(frozen=True)
class Payout:
    index: int
    status: Status
    detail: str = ""
    chain_id: int | None = None
    tx_hash: str | None = None


@dataclass(frozen=True)
class _PayoutTx:
    hash: str
    vault: str
    chain_id: int
    nonce: int
    to: str
    value: int
    data: bytes


def _payout_tx(raw: bytes) -> _PayoutTx:
    nonce, _, _, to, value, data, v, _, _ = rlp.decode(raw)
    return _PayoutTx(
        hash="0x" + keccak(raw).hex(),
        vault=Account.recover_transaction(raw),
        chain_id=(int.from_bytes(v, "big") - 35) // 2,
        nonce=int.from_bytes(nonce, "big"),
        to=to_checksum_address(to),
        value=int.from_bytes(value, "big"),
        data=data,
    )


def _topic(address: str) -> str:
    return "0x" + address.lower().removeprefix("0x").rjust(64, "0")


def _transferred(receipt: dict[str, Any], tx: _PayoutTx, withdrawal: Withdrawal) -> bool:
    """A status 1 receipt does not prove an ERC-20 payout: a token can return false
    and not revert. The token's Transfer event does."""
    topics = [_TRANSFER_EVENT, _topic(tx.vault), _topic(withdrawal.to)]
    return any(
        log["address"].lower() == tx.to.lower()
        and [topic.lower() for topic in log["topics"]] == topics
        and int(log["data"], 16) == withdrawal.amount
        for log in receipt["logs"]
    )


def _status(
    receipt: dict[str, Any] | None, tx: _PayoutTx, withdrawal: Withdrawal
) -> tuple[Status, str]:
    if receipt is None:
        return Status.PENDING, "resolved" if withdrawal.resolved else "not resolved"
    if int(receipt["status"], 16) != 1:
        return Status.FAILED, "the payout transaction reverted"
    if tx.data:
        paid = _transferred(receipt, tx, withdrawal)
    else:
        paid = (tx.to, tx.value) == (withdrawal.to, withdrawal.amount)
    if not paid:
        return Status.FAILED, "the payout transaction does not pay the amount to the recipient"
    return Status.PAID, ""


class PayoutCheck:
    def __init__(self, sapphire: Rpc, accounting: str, chains: dict[int, Rpc]) -> None:
        self._sapphire = sapphire
        self._accounting = accounting
        self._chains = chains

    async def withdrawal_count(self) -> int:
        out = await self._sapphire.eth_call(self._accounting, _WITHDRAWAL_COUNT)
        return int(decode(["uint256"], out)[0])

    async def withdrawal(self, index: int) -> Withdrawal:
        out = await self._sapphire.eth_call(
            self._accounting, _WITHDRAWALS + encode(["uint256"], [index])
        )
        user, to, amount, block, token_id, resolved, _ = decode(_WITHDRAWAL, out)
        return Withdrawal(
            user=to_checksum_address(user),
            to=to_checksum_address(to),
            amount=amount,
            block=block,
            token_id="0x" + token_id.hex(),
            resolved=resolved,
        )

    async def find(
        self, first: int, user: str, token_id: str, amount: int
    ) -> tuple[int, Withdrawal] | None:
        """`user`'s withdrawal at or after `first`, with its index. Privana's pending list
        cannot serve this: a withdrawal leaves it as soon as it is resolved."""
        wanted = (to_checksum_address(user), token_id.lower(), amount)
        for index in range(first, await self.withdrawal_count()):
            withdrawal = await self.withdrawal(index)
            if (withdrawal.user, withdrawal.token_id, withdrawal.amount) == wanted:
                return index, withdrawal
        return None

    async def _signed(self, index: int, block: str) -> _PayoutTx:
        out = await self._sapphire.eth_call(
            self._accounting, _RESOLVE_WITHDRAWAL + encode(["uint256"], [index]), block
        )
        return _payout_tx(decode(["bytes"], out)[0])

    async def verify(self, index: int) -> Payout:
        """Never raises: a payout that cannot be read or decoded is `unverified`."""
        tx = None
        try:
            withdrawal = await self.withdrawal(index)
            tx = await self._signed(index, "latest")
            chain = self._chains.get(tx.chain_id)
            if chain is None:
                raise ChainError("no RPC for the chain")
            receipt = await chain.call("eth_getTransactionReceipt", tx.hash)
            if receipt is None and tx.nonce < int(
                await chain.call("eth_getTransactionCount", tx.vault, "latest"), 16
            ):
                # One block after the request the contract signs the payout as it was sent.
                tx = await self._signed(index, hex(withdrawal.block + 1))
                receipt = await chain.call("eth_getTransactionReceipt", tx.hash)
                if receipt is None:
                    raise ChainError(
                        f"the vault's nonce {tx.nonce} is used and the payout has no receipt"
                    )
            status, detail = _status(receipt, tx, withdrawal)
        except ChainError as exc:
            status, detail = Status.UNVERIFIED, str(exc)
        except Exception as exc:
            status, detail = Status.UNVERIFIED, type(exc).__name__
        if tx is None:
            return Payout(index, status, detail)
        return Payout(index, status, detail, tx.chain_id, tx.hash)
