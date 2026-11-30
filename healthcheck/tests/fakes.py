"""A fake Sapphire, a fake destination chain and a fake Privana API.

The two chains answer JSON-RPC behind one httpx transport, so the real Rpc and
PayoutCheck run in every test.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
from eth_abi.abi import decode, encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils.crypto import keccak
from privana import AccountingApiError

SAPPHIRE_URL = "http://sapphire"
CHAIN_URL = "http://chain"
CHAIN_ID = 84532
ACCOUNTING = "0x910CFfe4e8B27bc367F6E34D6D8e3C31DED68B6f"
ERC20 = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
TOKEN_ID = "0x" + "c7" * 32
DEPOSIT_ADDRESS = "0x" + "dD" * 20
DEPOSIT_ID = "0x" + "ab" * 32
OTHER = "0x" + "0E" * 20
RECIPIENT = Account.from_key("0x" + "33" * 32).address
AMOUNT = 1_000_000
VAULT = Account.from_key("0x" + "11" * 32)
PROBE = Account.from_key("0x" + "22" * 32)

_WITHDRAWAL = ["address", "address", "uint256", "uint256", "bytes32", "bool", "bytes"]
_TRANSFER_TOPIC = "0x" + keccak(text="Transfer(address,address,uint256)").hex()


def _selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def _topic(address: str) -> str:
    return "0x" + address.lower().removeprefix("0x").rjust(64, "0")


class _Revert(Exception):
    pass


class Chains:
    def __init__(self) -> None:
        self.sapphire_chain_id = 23295
        # What the contract signs payouts with at the latest block.
        self.gas_price = 10**9
        # Sapphire answers calls at an old block.
        self.old_blocks = True
        self.typed_payouts = False
        self.withdrawals: list[dict[str, Any]] = []
        self.receipts: dict[str, dict[str, Any]] = {}
        self.tx_counts: dict[str, int] = {}
        self.probe_tokens = AMOUNT
        self.probe_wei = 10**18
        # Tokens at the deposit address that no sweep took.
        self.unswept = 0
        self.sent: list[bytes] = []
        # What the deposit's receipt says, or None for a deposit that is never mined.
        self.deposit_status: int | None = 1
        self.down: set[str] = set()
        # After the deposit is sent, each read fails the first time it is asked.
        self.flaky = False
        self._failed: set[tuple[str, bytes]] = set()

    def request(
        self,
        user: str,
        amount: int,
        *,
        to: str = RECIPIENT,
        resolved: bool = False,
        native: bool = False,
    ) -> int:
        self.withdrawals.append(
            {
                "user": user,
                "to": to,
                "amount": amount,
                # What the payout pays. A test changes "to" or "amount" to tell them apart.
                "pays": (to, amount),
                "block": 100 + len(self.withdrawals),
                "gas_price": self.gas_price,
                "resolved": resolved,
                "native": native,
            }
        )
        return len(self.withdrawals) - 1

    def payout_raw(self, index: int, block: str = "latest") -> bytes:
        """The payout as the contract signs it at `block`: with the gas price of the
        request at an old block, and never at the request's own block."""
        withdrawal = self.withdrawals[index]
        gas_price = self.gas_price
        if block != "latest":
            if not self.old_blocks or int(block, 16) <= withdrawal["block"]:
                raise _Revert
            gas_price = withdrawal["gas_price"]
        to, amount = withdrawal["pays"]
        tx: dict[str, Any] = {"chainId": CHAIN_ID, "nonce": index, "gas": 100_000}
        if withdrawal["native"]:
            tx |= {"to": to, "value": amount, "data": b""}
        else:
            data = _selector("transfer(address,uint256)") + encode(
                ["address", "uint256"], [to, amount]
            )
            tx |= {"to": ERC20, "value": 0, "data": data}
        if self.typed_payouts:
            tx |= {"maxFeePerGas": gas_price, "maxPriorityFeePerGas": 1}
        else:
            tx |= {"gasPrice": gas_price}
        return bytes(VAULT.sign_transaction(tx).raw_transaction)

    def payout_hash(self, index: int) -> str:
        return "0x" + keccak(self.payout_raw(index)).hex()

    def pay(self, index: int, *, status: int = 1, log: dict[str, Any] | None = None) -> None:
        """Put the payout in a block. `log` overrides fields of its Transfer event,
        and an empty `log` leaves the event out."""
        withdrawal = self.withdrawals[index]
        withdrawal["resolved"] = True
        self.tx_counts[VAULT.address] = index + 1
        event = {"address": ERC20, "to": withdrawal["to"], "amount": withdrawal["amount"]}
        logs = []
        if not withdrawal["native"] and log != {}:
            event |= log or {}
            logs.append(
                {
                    "address": event["address"],
                    "topics": [_TRANSFER_TOPIC, _topic(VAULT.address), _topic(event["to"])],
                    "data": hex(event["amount"]),
                }
            )
        self.receipts[self.payout_hash(index)] = {"status": hex(status), "logs": logs}

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in self.down:
            return httpx.Response(503)
        read = (request.url.host, request.content)
        if self.flaky and self.sent and read not in self._failed:
            self._failed.add(read)
            return httpx.Response(503)
        body = json.loads(request.content)
        answer = self._sapphire if request.url.host == "sapphire" else self._chain
        try:
            reply = {"result": answer(body["method"], body["params"])}
        except _Revert:
            reply = {"error": {"code": 3, "message": "execution reverted"}}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1} | reply)

    def _sapphire(self, method: str, params: list[Any]) -> str:
        if method == "eth_chainId":
            return hex(self.sapphire_chain_id)
        data = bytes.fromhex(params[0]["data"].removeprefix("0x"))
        if data[:4] == _selector("withdrawalCount()"):
            return "0x" + encode(["uint256"], [len(self.withdrawals)]).hex()
        index = decode(["uint256"], data[4:])[0]
        if index >= len(self.withdrawals):
            raise _Revert
        if data[:4] == _selector("resolveWithdrawal(uint256)"):
            return "0x" + encode(["bytes"], [self.payout_raw(index, params[1])]).hex()
        if data[:4].hex() != "5cc07076":
            raise _Revert
        withdrawal = self.withdrawals[index]
        fields = [
            withdrawal["user"],
            withdrawal["to"],
            withdrawal["amount"],
            withdrawal["block"],
            bytes.fromhex(TOKEN_ID.removeprefix("0x")),
            withdrawal["resolved"],
            encode(["uint64"], [index]),
        ]
        return "0x" + encode(_WITHDRAWAL, fields).hex()

    def _chain(self, method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt":
            return self.receipts.get(params[0])
        if method == "eth_getTransactionCount":
            return hex(self.tx_counts.get(params[0], 0))
        if method == "eth_gasPrice":
            return hex(10**6)
        if method == "eth_getBalance":
            return hex(self.probe_wei)
        if method == "eth_call":
            data = bytes.fromhex(params[0]["data"].removeprefix("0x"))
            assert (params[0]["to"], data[:4]) == (ERC20, _selector("balanceOf(address)"))
            holder = decode(["address"], data[4:])[0]
            held = {PROBE.address.lower(): self.probe_tokens, DEPOSIT_ADDRESS.lower(): self.unswept}
            return "0x" + encode(["uint256"], [held[holder]]).hex()
        assert method == "eth_sendRawTransaction", method
        raw = bytes.fromhex(params[0].removeprefix("0x"))
        self.sent.append(raw)
        tx_hash = "0x" + keccak(raw).hex()
        if self.deposit_status is not None:
            self.receipts[tx_hash] = {"status": hex(self.deposit_status), "logs": []}
        return tx_hash


def _withdraw_signer(request: Any) -> str:
    """Who signed the request, under the testnet Accounting contract's EIP-712 domain."""
    domain = {
        "name": "AccountingModule",
        "version": "1",
        "verifyingContract": ACCOUNTING,
        "salt": (23295).to_bytes(32, "big"),
    }
    types = {
        "Withdraw": [
            {"name": "tokenId", "type": "bytes32"},
            {"name": "amount", "type": "uint256"},
            {"name": "nonce", "type": "uint256"},
        ]
    }
    message = {
        "tokenId": request.token_id,
        "amount": int(request.amount),
        "nonce": int(request.nonce),
    }
    signable = encode_typed_data(domain, types, message)
    signer: str = Account.recover_message(signable, signature=request.signature)
    return signer


class Privana:
    """The SDK client's methods that the round trip calls."""

    def __init__(self, chains: Chains) -> None:
        self._chains = chains
        self.balance = 0
        # What a credit adds to the balance.
        self.credit = AMOUNT
        # Balance reads after a change that still show the balance before it.
        self.stale_balance_reads = 0
        self._shown = 0
        self._stale_reads = 0
        self.min_deposit: dict[str, str] = {}
        self.sees_deposit = True
        # One per status read, a status or an error to raise. The last one repeats.
        self.deposit_statuses: list[Any] = ["credited"]
        # What the payout's receipt says, or None for a payout that never lands.
        self.payout_status: int | None = 1
        self.login_error: Exception | None = None
        # Raised by the first read of the withdrawal nonce.
        self.nonce_error: Exception | None = None
        self.withdraw_error: Exception | None = None
        self.lists_withdrawal = True
        self.withdraws_to = PROBE.address
        # How many times the withdrawal takes its amount off the balance.
        self.debits = 1
        self.withdraw_requests = 0

    async def __aenter__(self) -> Privana:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass

    async def get_siwe_domain(self) -> Any:
        return SimpleNamespace(domains=["api.test"])

    async def get_siwe_nonce(self, address: str) -> Any:
        return SimpleNamespace(nonce="nonce")

    async def authenticate_private_reads(self, message: str, signature: str) -> None:
        if self.login_error:
            raise self.login_error

    async def list_tokens(self) -> Any:
        token = SimpleNamespace(token_id=TOKEN_ID, token_address=ERC20, chain_id=CHAIN_ID)
        return SimpleNamespace(tokens=[token])

    async def get_balance(self, token_id: str) -> Any:
        if self.balance != self._shown:
            self._stale_reads += 1
            if self._stale_reads <= self.stale_balance_reads:
                return SimpleNamespace(balance=str(self._shown))
            self._shown, self._stale_reads = self.balance, 0
        return SimpleNamespace(balance=str(self.balance))

    async def get_deposit_address(self) -> Any:
        return SimpleNamespace(deposit_address=DEPOSIT_ADDRESS, min_deposit=self.min_deposit)

    async def check_deposit(self, request: Any) -> list[Any]:
        if not self.sees_deposit:
            return []
        return [SimpleNamespace(deposit_id=DEPOSIT_ID)]

    async def get_deposit_status(self, deposit_id: str) -> Any:
        statuses = self.deposit_statuses
        status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
        if isinstance(status, Exception):
            raise status
        if status == "credited":
            self.balance = self.credit
        return SimpleNamespace(status=status, detail="sweep failed")

    async def get_withdrawal_nonce(self, address: str) -> Any:
        if self.nonce_error:
            error, self.nonce_error = self.nonce_error, None
            raise error
        return SimpleNamespace(nonce=0)

    async def request_withdrawal(self, request: Any) -> None:
        self.withdraw_requests += 1
        if self.withdraw_error:
            raise self.withdraw_error
        if _withdraw_signer(request) != PROBE.address:
            raise AccountingApiError("refused", 401, "Invalid signature")
        if not self.lists_withdrawal:
            return
        # Resolved at once, as when the processor is faster than the first lookup.
        amount = int(request.amount)
        self.balance -= self.debits * amount
        index = self._chains.request(PROBE.address, amount, to=self.withdraws_to, resolved=True)
        if self.payout_status is not None:
            self._chains.pay(index, status=self.payout_status)
