"""Sweep engine: state machine for sweeping deposit addresses to the encumbered wallet.

State machine per deposit (one record per token and deposit address, with a random
32-byte deposit_id):
    (no record) → SCHEDULED → GAS_FUNDED → SWEEP_PREPARED → SWEPT → (credit) → record deleted

    Funding, signing and sending a sweep hold the per-address lock until the sweep tx is
    mined, so the next sweep of the address signs with the nonce after it. The wait until
    the tx is final and the credit run without the lock: another asset at the same address
    can be claimed and swept meanwhile. One task at a time drives a deposit_id.

    SWEPT is only set after the sweep tx is final (receipt status=1, finality_depth deep).
    On ROFL restart / periodic recovery every record is driven again from its saved state:
      - SCHEDULED / GAS_FUNDED → settle a saved funding without a receipt (resend it, or
        replace it at a higher price when it is priced below the safe gas price), fund
        a round if the sweep gas cost exceeds the funded amount, then sign a fresh sweep.
        A cost above the funding cap ends the pass without an error.
      - SWEEP_PREPARED, mined → wait until final without the lock, then credit.
      - SWEEP_PREPARED the node does not know → under the lock: if another tx used its
        nonce and is final, the record is deleted; otherwise the same signed tx is
        broadcast again. The hash is never cleared and the sweep never re-signed.
      - SWEPT → retry credit (idempotent via DepositAlreadyProcessed).
    A final reverted sweep deletes the record; the next claim starts from the balance.

State persisted to JSON files so sweeps survive ROFL restarts: a sweep record per deposit,
and a funding record per gas funding tx, saved before it is broadcast.
"""

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, NamedTuple, Optional, Protocol, runtime_checkable

from web3 import AsyncWeb3, Web3
from web3.exceptions import TransactionNotFound

from src.clients.rofl import TransactionRevertedError
from src.clients.web3_provider import redact_urls
from src.config import load_settings
from src.config.chain_config import (
    GAS_FUNDING_AMOUNT_WEI,
    GAS_FUNDING_HEADROOM,
    MIN_SWEEP_GAS_PRICE_WEI,
    SWEEP_GAS_LIMIT_ERC20,
    SWEEP_GAS_LIMIT_NATIVE,
    get_block_time_seconds,
    get_finality_depth,
)
from src.services.cache import AsyncTTLCache
from src.services.l2_fee_estimator import estimate_l1_data_fee
from src.services.rpc_identity import require_verified_web3

logger = logging.getLogger(__name__)


class SweepCreditPendingError(Exception):
    """Sweep succeeded but on-chain credit failed — funds are safe, credit will be retried."""

    def __init__(self, deposit_id_hex: str, original_error: Exception):
        self.deposit_id_hex = deposit_id_hex
        super().__init__(
            f"Deposit swept successfully but credit pending — "
            f"funds are safe and will be credited automatically "
            f"(deposit_id={deposit_id_hex})"
        )


# Interval for periodic retry of SWEPT records whose credit failed.
# Longer than withdrawal polling (12s) because stuck sweeps are rare edge cases.
SWEEP_RECOVERY_INTERVAL = 60

# Slack in seconds added to the finality wait for RPC lag, networking issues and slow block
# production.
FINALITY_TIMEOUT_MARGIN = 30


@runtime_checkable
class DepositAccountingProtocol(Protocol):
    """Interface expected by deposit processing from AccountingContractService.

    Formalizes the 8 methods used by SweepEngine and DepositProcessor.
    """

    async def generate_sweep_native(
        self,
        beneficiary: str,
        chain_type: str,
        version: int,
        chain_id: int,
        amount: int,
        nonce: int,
        gas_price: int,
    ) -> bytes: ...

    async def generate_sweep_erc20(
        self,
        beneficiary: str,
        chain_type: str,
        version: int,
        chain_id: int,
        token_address: str,
        amount: int,
        nonce: int,
        gas_price: int,
    ) -> bytes: ...

    async def generate_gas_funding_tx(
        self,
        to_deposit_address: str,
        chain_id: int,
        gas_amount: int,
        gas_tank_nonce: int,
        gas_price: int,
    ) -> bytes: ...

    async def get_gas_tank_address(self) -> str: ...

    async def credit_deposit(
        self,
        beneficiary: str,
        token_id: bytes,
        amount: int,
        deposit_id: bytes,
    ) -> Any: ...

    async def get_deposit_address(
        self,
        chain_type: str,
        version: int,
        siwe_token: bytes,
    ) -> str: ...

    async def is_deposit_processed(self, deposit_id: bytes) -> bool: ...


def _to_hex(value) -> str:
    """Convert bytes or str to 0x-prefixed hex string."""
    if isinstance(value, bytes):
        return "0x" + value.hex()
    return value


class BalanceClaimStatus(str, Enum):
    """Outcome of claim_balance().

    STARTED:   a new sweep record was created; the caller drives it.
    IN_FLIGHT: an unfinished sweep of this asset already exists.
    BUSY:      another sweep of the address is being funded, signed or sent (it holds
               the address lock until the sweep tx is mined); try again shortly.
    NONE:      nothing claimable.
    """

    STARTED = "started"
    IN_FLIGHT = "in_flight"
    BUSY = "busy"
    NONE = "none"


@dataclass(frozen=True)
class BalanceClaim:
    """Result of claim_balance().

    ``amount`` is the balance seen, for the response only (the sweep decides
    its own).
    """

    status: BalanceClaimStatus
    record: Optional["SweepRecord"] = None
    amount: int = 0


class FinalityProgress(NamedTuple):
    """How deep a sweep tx is buried, against the depth the credit waits for."""

    confirmations: int
    required: int


DEFAULT_STATE_DIR = os.getenv("SWEEP_STATE_DIR", "/data/sweep-engine")

# Status polls ask for the chain head only to show confirmations, so a few seconds
# of staleness doesn't matter and a block number is shared between all polling users.
LATEST_BLOCK_NUMBER_CACHE_TTL_SECONDS = 2
# A slow node must not hold up status polls: they give up and show no progress.
LATEST_BLOCK_NUMBER_TIMEOUT_SECONDS = 5


class SweepState(str, Enum):
    SCHEDULED = "scheduled"
    GAS_FUNDED = "gas_funded"
    SWEEP_PREPARED = "sweep_prepared"  # sweep tx signed and saved, maybe broadcast
    SWEPT = "swept"  # sweep tx is final; the credit is left


@dataclass
class SweepRecord:
    """Persistent state for a sweep in progress."""

    deposit_address: str
    chain_id: int
    state: SweepState
    beneficiary: str
    chain_type: str
    version: int
    amount: Optional[int] = None  # populated when the sweep is complete
    token_id_hex: str = ""  # hex-encoded bytes32
    token_address: Optional[str] = None  # None for native
    deposit_id_hex: str = ""  # hex-encoded bytes32
    source_tx_hash: str = ""  # deposit tx on source chain
    deposit_index: int = 0
    sweep_tx: Optional[str] = None  # signed raw sweep tx, rebroadcast if the node loses it
    sweep_tx_hash: Optional[str] = None  # hash of sweep_tx; used for convenience
    sweep_nonce: int = 0  # nonce of sweep_tx; used for convenience
    sweep_block_number: Optional[int] = None
    created_at: float = field(default_factory=time.time)
    retry_count: int = 0
    error: Optional[str] = None

    def __post_init__(self):
        if self.chain_id <= 0:
            raise ValueError("chain_id must be positive")
        if not self.deposit_address:
            raise ValueError("deposit_address required")
        if not self.beneficiary:
            raise ValueError("beneficiary required")

    def to_dict(self) -> dict:
        d = asdict(self)
        d["state"] = self.state.value
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "SweepRecord":
        data = dict(data)
        data["state"] = SweepState(data["state"])
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class FundingTx:
    """One signed tx of a gas funding: the first one or a replacement at its nonce."""

    value: int
    gas_price: int
    signed_tx: str

    @property
    def tx_hash(self) -> str:
        return _to_hex(Web3.keccak(hexstr=self.signed_tx))


@dataclass
class GasFunding:
    """A gas tank tx funding a deposit address, saved before it is broadcast.

    Its own file, apart from the sweep record: a batch (#384) funds several deposits, and
    one writer per file keeps a funding sender from overwriting the sweep's record. One file
    per funding, not one for all: a pass saves its copy after a receipt wait of up to 120 s,
    which in a shared file would write back a stale copy of every other funding.
    """

    chain_id: int
    nonce: int  # gas tank nonce
    recipient: str
    deposit_id_hex: str
    value: int
    signed_tx: str
    status: Optional[int] = None  # receipt status of the mined tx, None until mined
    gas_price: int = 0
    # Same nonce, a higher price, oldest first. Once one tx mines, the later ones are dropped.
    replacements: list[FundingTx] = field(default_factory=list)

    def __post_init__(self):
        self.replacements = [
            r if isinstance(r, FundingTx) else FundingTx(**r) for r in self.replacements
        ]

    @property
    def txs(self) -> list[FundingTx]:
        return [FundingTx(self.value, self.gas_price, self.signed_tx), *self.replacements]

    @property
    def latest(self) -> FundingTx:
        return self.txs[-1]

    @property
    def tx_hash(self) -> str:
        return self.latest.tx_hash

    @property
    def funded(self) -> int:
        """What it sent to the address: the value of the tx that mined, the latest one."""
        return self.latest.value if self.status == 1 else 0


class FundingAction(str, Enum):
    FUNDED = "funded"  # a receipt for one of its txs
    VOID = "void"  # nonce final, no receipt: fund again
    WAIT = "wait"  # nonce used, no receipt yet
    REPLACE = "replace"
    RESEND = "resend"
    RESEND_AT_CEILING = "resend_at_ceiling"  # a replacement would be priced above the ceiling


def _bumped(gas_price: int) -> int:
    """The lowest price a node accepts to replace a tx at ``gas_price``: 10% more."""
    return gas_price * 11 // 10 + 1


def _gas_price_ceiling(chain_id: int) -> int:
    """The highest gas price at which the funding cap still pays a native sweep."""
    return GAS_FUNDING_AMOUNT_WEI[chain_id] // SWEEP_GAS_LIMIT_NATIVE


def _gas_amount(chain_id: int, gas_limit: int, gas_price: int, l1_data_fee: int) -> int:
    """The gas budget funded to a deposit address, within the funding cap."""
    return min(
        gas_limit * gas_price * GAS_FUNDING_HEADROOM + l1_data_fee, GAS_FUNDING_AMOUNT_WEI[chain_id]
    )


def _funding_action(
    gas_price: int,
    *,
    mined: bool,
    nonce_used: bool,
    nonce_final: bool,
    safe_gas_price: int,
    ceiling: int,
    underpriced: bool = False,
) -> FundingAction:
    """What to do with a funding no receipt was saved for, first match wins.

    ``gas_price`` is its latest tx's, ``mined`` whether any of its txs has a receipt,
    ``nonce_used`` and ``nonce_final`` whether the gas tank's nonce count is past it at the
    latest block and ``finality_depth`` blocks back, ``underpriced`` whether the node just
    rejected it as underpriced.
    """
    if mined:
        return FundingAction.FUNDED
    if nonce_final:
        return FundingAction.VOID
    if nonce_used:
        return FundingAction.WAIT
    if gas_price < safe_gas_price or underpriced:
        if _bumped(gas_price) <= ceiling:
            return FundingAction.REPLACE
        return FundingAction.RESEND_AT_CEILING
    return FundingAction.RESEND

    @classmethod
    def from_dict(cls, data: dict) -> "GasFunding":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


class SweepEngine:
    """Manages sweep lifecycle: fund gas, sign, send, wait until final, credit.

    Concurrency model: one asyncio.Lock per (deposit_address, chain_id), held from gas
    funding until the sweep tx is mined; the finality wait and the credit run without it,
    so sweeps of one address follow each other mined tx by mined tx. One task at a time
    drives a deposit_id: another sweep() of the same deposit returns at once.
    """

    def __init__(
        self,
        accounting_service: DepositAccountingProtocol,
        chain_rpc_urls: Dict[int, str],
        state_dir: str = DEFAULT_STATE_DIR,
    ):
        self._accounting = accounting_service
        self._chain_rpc_urls = chain_rpc_urls
        self._state_dir = Path(state_dir)
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._web3_cache: Dict[int, AsyncWeb3] = {}
        # Chain head per chain id, for get_finality_progress.
        self._latest_block_number_cache: AsyncTTLCache[int, int] = AsyncTTLCache(
            maxsize=max(len(chain_rpc_urls), 1), ttl=LATEST_BLOCK_NUMBER_CACHE_TTL_SECONDS
        )
        # Per-address lock: prevents concurrent sweeps for the same deposit address
        self._address_locks: Dict[str, asyncio.Lock] = {}
        # Global lock: serializes gas tank nonce reads across all concurrent sweeps
        self._gas_tank_lock = asyncio.Lock()
        # Per-deposit lock: one task at a time drives a deposit_id
        self._deposit_id_locks: Dict[str, asyncio.Lock] = {}
        # Recovery loop state
        self._recovery_running = False
        self._recovery_task: Optional[asyncio.Task] = None
        # (chain id, nonce) of the fundings stuck at the gas price ceiling, logged critical once
        self._at_ceiling: set[tuple[int, int]] = set()

    def _get_address_lock(self, deposit_address: str, chain_id: int) -> asyncio.Lock:
        """Get or create the per-address lock for concurrent sweep protection."""
        key = f"{deposit_address.lower()}_{chain_id}"
        if key not in self._address_locks:
            self._address_locks[key] = asyncio.Lock()
        return self._address_locks[key]

    def _get_deposit_id_lock(self, deposit_id_hex: str) -> asyncio.Lock:
        """Get or create the per-deposit lock that keeps a deposit to one driver."""
        key = deposit_id_hex.lower()
        if key not in self._deposit_id_locks:
            self._deposit_id_locks[key] = asyncio.Lock()
        return self._deposit_id_locks[key]

    def _get_web3(self, chain_id: int) -> AsyncWeb3:
        """Get the chain's startup-verified client (see `rpc_identity`).

        Sweeps broadcast signed transactions, so serving an excluded chain would move
        funds on a chain the signature was never meant for.
        """
        return require_verified_web3(chain_id, self._chain_rpc_urls, self._web3_cache)

    def _recheck_served(self, chain_id: int) -> None:
        """Raise if re-verification dropped ``chain_id`` while a sweep held its client.

        A sweep keeps one client across the gas-tank lock and receipt waits. Checked
        before each broadcast and before a receipt promotes the record to SWEPT: a
        receipt from a dropped endpoint would otherwise credit the deposit and delete
        the record. Raising leaves the record for the next recovery pass.
        """
        self._get_web3(chain_id)

    async def _get_safe_gas_price(self, w3: AsyncWeb3, chain_id: int) -> int:
        """Gas price safe from underpricing: max of 1.25x baseFeePerGas,
        eth_gasPrice (stale/low on L2s), and a per-chain floor.

        Legacy txs have no fee-bump path, so 1.25x buys one max-full block of
        base-fee drift before inclusion. The floor covers a partial signal;
        with none at all we raise rather than broadcast a price that may never
        mine and wedge the shared gas-tank lock.
        """
        latest_block = await w3.eth.get_block("latest")
        base_fee = latest_block.get("baseFeePerGas") or 0  # explicit null on some RPCs
        rpc_gas_price = await w3.eth.gas_price
        if base_fee == 0 and rpc_gas_price == 0:
            raise ValueError(f"chain {chain_id}: RPC returned no gas price signal")
        gas_price = max(base_fee * 5 // 4, rpc_gas_price, MIN_SWEEP_GAS_PRICE_WEI[chain_id])
        logger.debug(
            "Gas price: chain=%d base_fee=%d rpc=%d chosen=%d",
            chain_id,
            base_fee,
            rpc_gas_price,
            gas_price,
        )
        return gas_price

    def _record_path(self, deposit_id_hex: str) -> Path:
        # deposit_id is the unique 32-byte id, so one file per deposit: two
        # deposits to the same address can never clobber each other's state.
        # Concurrency stays with the per-address lock and one driver per
        # deposit_id, not the file key.
        # Strict validation keeps caller-supplied ids from escaping the
        # state dir via path separators in the filename.
        key = deposit_id_hex.lower().removeprefix("0x")
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError(f"deposit_id_hex must be 32 bytes of hex, got {deposit_id_hex!r}")
        return self._state_dir / f"sweep_{key}.json"

    def _write_json(self, path: Path, data: dict) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(str(tmp), str(path))

    def _save_record(self, record: SweepRecord) -> None:
        self._write_json(self._record_path(record.deposit_id_hex), record.to_dict())

    def _delete_record(self, deposit_id_hex: str) -> None:
        """Delete the sweep record, then its fundings.

        A crash in between leaves only fundings without a deposit, which the next load deletes.
        """
        self._record_path(deposit_id_hex).unlink(missing_ok=True)
        for funding in self._fundings(deposit_id_hex):
            self._delete_funding(funding)

    def _funding_path(self, funding: GasFunding) -> Path:
        return self._state_dir / f"funding_{funding.chain_id}_{funding.nonce}.json"

    def _save_funding(self, funding: GasFunding) -> None:
        self._write_json(self._funding_path(funding), asdict(funding))

    def _delete_funding(self, funding: GasFunding) -> None:
        self._funding_path(funding).unlink(missing_ok=True)

    def _fundings(self, deposit_id_hex: Optional[str] = None) -> list[GasFunding]:
        """Saved fundings, of one deposit if given, in nonce order."""
        found = []
        for path in self._state_dir.glob("funding_*.json"):
            try:
                funding = GasFunding.from_dict(json.loads(path.read_text()))
            except Exception:
                logger.critical("Unreadable gas funding %s", path)
                continue
            if deposit_id_hex is None or funding.deposit_id_hex.lower() == deposit_id_hex.lower():
                found.append(funding)
        return sorted(found, key=lambda f: (f.chain_id, f.nonce))

    def _funded_amount(self, deposit_id_hex: str) -> int:
        """What the deposit's mined fundings sent to its address."""
        return sum(f.funded for f in self._fundings(deposit_id_hex))

    def _resumable(self, record: SweepRecord) -> bool:
        """Whether the record keeps its deposit id.

        True if it never failed, or a sweep tx or a gas funding of it may be on-chain.
        """
        return not record.error or bool(
            record.sweep_tx_hash or self._fundings(record.deposit_id_hex)
        )

    def _records(self) -> Iterator[SweepRecord]:
        """Every readable record on disk."""
        for path in self._state_dir.glob("sweep_*.json"):
            try:
                yield SweepRecord.from_dict(json.loads(path.read_text()))
            except Exception:
                continue  # load_incomplete_sweeps quarantines corrupt files

    def get_record(self, token_id_hex: str, deposit_address: str) -> Optional[SweepRecord]:
        """The unfinished sweep of one token at one deposit address, if any."""
        for record in self._records():
            if (
                record.token_id_hex.lower() == token_id_hex.lower()
                and record.deposit_address.lower() == deposit_address.lower()
            ):
                return record
        return None

    def get_record_by_deposit_id(self, deposit_id_hex: str) -> Optional[SweepRecord]:
        """Look up a SweepRecord by deposit_id_hex (used by polling endpoint).

        Malformed ids read as not-found rather than raising: this sits on the
        status-polling path, where a bad id is a client error, not ours.
        """
        try:
            path = self._record_path(deposit_id_hex)
        except ValueError:
            return None
        if not path.exists():
            return None
        data = json.loads(path.read_text())
        return SweepRecord.from_dict(data)

    def cleanup_record(self, deposit_id_hex: str) -> None:
        """Delete a sweep record by deposit_id (public API for DepositProcessor)."""
        try:
            self._delete_record(deposit_id_hex)
        except ValueError:
            return

    def persist_error(self, deposit_id_hex: str, error: str) -> None:
        """Mark a sweep record as failed (public API for DepositProcessor).

        Skip if a sweep tx was signed or gas was funded: the record is still recoverable
        (the next sweep() pass picks it up), so it must not be flagged as terminally
        errored, which would let the next claim replace it and fund again.
        """
        record = self.get_record_by_deposit_id(deposit_id_hex)
        if record is None:
            return
        if record.sweep_tx_hash or self._fundings(deposit_id_hex):
            logger.warning(
                "Skipping error persist for a funded or signed sweep: deposit_id=%s error=%s",
                deposit_id_hex,
                error,
            )
            return
        record.error = error
        self._save_record(record)

    async def _get_balance(self, w3: AsyncWeb3, token_address: Optional[str], holder: str) -> int:
        """Balance of ``holder``; ``token_address`` None is the native balance."""
        if token_address is None:
            return await w3.eth.get_balance(holder)
        return await self._get_erc20_balance(w3, token_address, holder)

    async def claim_balance(
        self,
        *,
        deposit_address: str,
        beneficiary: str,
        chain_type: str,
        version: int,
        chain_id: int,
        token_address: Optional[str],  # None for the native token
        token_id_hex: str,
    ) -> BalanceClaim:
        """Schedule a sweep of the whole balance of one asset at a deposit address."""
        in_flight = self.get_record(token_id_hex, deposit_address)
        if in_flight is not None and self._resumable(in_flight):
            return BalanceClaim(BalanceClaimStatus.IN_FLIGHT, in_flight)

        w3 = self._get_web3(chain_id)
        sweepable = await self._get_balance(w3, token_address, deposit_address)

        if self._get_address_lock(deposit_address, chain_id).locked():
            return BalanceClaim(BalanceClaimStatus.BUSY)

        # No sweep lock; clear any stale records. No await from here to the save, so no
        # other claim can schedule the same asset meanwhile.
        existing = self.get_record(token_id_hex, deposit_address)
        if existing is not None:
            if self._resumable(existing):
                return BalanceClaim(BalanceClaimStatus.IN_FLIGHT, existing)
            # Failed before any tx existed: nothing on-chain to orphan, clean it up and create a new one below.
            self._delete_record(existing.deposit_id_hex)

        settings = load_settings()
        is_exempt = Web3.to_checksum_address(beneficiary) in settings.limit_exempt_accounts
        min_amount = settings.token_infos[token_id_hex]["min_deposit"]
        if (
            sweepable == 0
            or (not is_exempt and sweepable < min_amount)
            or (
                # Avoid infinite deposits of dust for undefined minimums and exempt accounts.
                token_address is None and sweepable <= GAS_FUNDING_AMOUNT_WEI[chain_id]
            )
        ):
            return BalanceClaim(BalanceClaimStatus.NONE, amount=sweepable)

        record = SweepRecord(
            deposit_address=deposit_address,
            chain_id=chain_id,
            state=SweepState.SCHEDULED,
            beneficiary=beneficiary,
            chain_type=chain_type,
            version=version,
            token_id_hex=token_id_hex,
            token_address=token_address,
            deposit_id_hex=_to_hex(os.urandom(32)),
        )
        self._save_record(record)
        return BalanceClaim(BalanceClaimStatus.STARTED, record, amount=sweepable)

    async def sweep(self, deposit_id: bytes) -> None:
        """Drive a deposit from its saved state to the credit.

        Possible states and subsequent actions:
        - SCHEDULED -> fund gas
        - GAS_FUNDED -> prepare and sign sweep tx
        - SWEEP_PREPARED -> send sweep tx until mined, then wait until it is final
        - SWEPT -> credit assets to the user in Privana

        Everything up to the mined sweep tx holds the address lock; a sweep already mined
        is finished without it. Returns at once if another task drives this deposit.
        """
        deposit_id_hex = _to_hex(deposit_id)
        lock = self._get_deposit_id_lock(deposit_id_hex)
        # Skip rather than wait: a waiting caller would sit through the other driver's
        # finality wait, and a recovery pass would stall behind every live sweep.
        if lock.locked():
            return
        async with lock:
            record = self.get_record_by_deposit_id(deposit_id_hex)
            if record is None:
                return
            try:
                if not await self._is_mined(record):
                    async with self._get_address_lock(record.deposit_address, record.chain_id):
                        # Re-read under the lock: the record may have changed while waiting.
                        record = self.get_record_by_deposit_id(deposit_id_hex)
                        if record is None:
                            return
                        signed_now = record.state in (SweepState.SCHEDULED, SweepState.GAS_FUNDED)
                        if signed_now:
                            await self._fund_gas_and_sign_sweep(record)
                            if record.state is not SweepState.SWEEP_PREPARED:
                                return  # waiting for the gas cost to fit the funded amount
                        if (
                            record.state is SweepState.SWEEP_PREPARED
                            and not await self._broadcast_sweep(record, resend=not signed_now)
                        ):
                            return
                if record.state is SweepState.SWEEP_PREPARED and not await self._wait_until_final(
                    record
                ):
                    return

                try:
                    await self._idempotent_credit(
                        beneficiary=record.beneficiary,
                        token_id=bytes.fromhex(record.token_id_hex.removeprefix("0x")),
                        amount=record.amount,
                        deposit_id=deposit_id,
                    )
                except Exception as exc:
                    logger.exception(
                        "Credit failed after successful sweep for %s on chain %d",
                        record.deposit_address,
                        record.chain_id,
                    )
                    raise SweepCreditPendingError(record.deposit_id_hex, exc) from exc

                logger.info(
                    "Deposit credited after sweep: beneficiary=%s amount=%d",
                    record.beneficiary,
                    record.amount,
                )

                # Only clean up on full success — partial failures (sweep ok, credit failed)
                # leave the record for recovery
                self._delete_record(deposit_id_hex)

            except SweepCreditPendingError:
                raise
            except Exception:
                logger.exception(
                    "Sweep failed for %s on chain %d", record.deposit_address, record.chain_id
                )
                raise

    async def _is_mined(self, record: SweepRecord) -> bool:
        """Whether the record's sweep tx is on-chain, so finishing it needs no address lock.

        The node decides, not ``sweep_block_number``: a sweep reorged out goes through the
        locked resend again. An RPC error reads as not mined: taking the lock is slower,
        never unsafe.
        """
        if record.state is SweepState.SWEPT:
            return True
        if record.state is not SweepState.SWEEP_PREPARED:
            return False
        try:
            w3 = self._get_web3(record.chain_id)
            return await self._get_receipt(w3, record.sweep_tx_hash) is not None
        except Exception as exc:
            logger.warning(
                "Can't tell if sweep tx %s on chain %d is mined: %s",
                record.sweep_tx_hash,
                record.chain_id,
                redact_urls(exc) or type(exc).__name__,
            )
            return False

    async def _get_receipt(self, w3: AsyncWeb3, tx_hash):
        """The tx receipt, or None while the node knows of no mined tx with this hash."""
        try:
            return await w3.eth.get_transaction_receipt(tx_hash)
        except TransactionNotFound:
            return None

    async def _settle_funding(
        self, w3: AsyncWeb3, funding: GasFunding, gas_limit: int, is_native: bool
    ) -> None:
        """Resolve a saved funding no receipt was seen for, under the gas tank lock.

        Acts on `_funding_action`: saves the receipt, drops the funding with a warning so the
        caller funds again, raises to wait for a later pass, or sends it again, replaced at a
        higher price when it is priced below the safe gas price, and awaits a receipt for any
        of its txs. Resent at the ceiling, it raises instead of waiting. A send the node
        rejects reads the chain once more: "underpriced" replaces it, and a used nonce shows
        up as one (the wording differs per node, so only "underpriced" is read).
        """
        chain_id = funding.chain_id
        tank = await self._get_gas_tank_address()
        ceiling = _gas_price_ceiling(chain_id)
        underpriced = False
        for attempt in range(2):
            latest = (await w3.eth.get_block("latest"))["number"]
            final_count = await w3.eth.get_transaction_count(
                tank, max(0, latest - get_finality_depth(chain_id))
            )
            count = await w3.eth.get_transaction_count(tank)
            # Receipts after the nonces: a tx mined in between shows as mined, never as a
            # used nonce without a receipt.
            mined = await self._funding_receipt(w3, funding)
            safe_gas_price = await self._get_safe_gas_price(w3, chain_id)
            action = _funding_action(
                funding.latest.gas_price,
                mined=mined is not None,
                nonce_used=funding.nonce < count,
                nonce_final=funding.nonce < final_count,
                safe_gas_price=safe_gas_price,
                ceiling=ceiling,
                underpriced=underpriced,
            )
            if mined is not None:
                self._save_mined(funding, *mined)
                return
            if action is FundingAction.VOID:
                self._recheck_served(chain_id)
                logger.warning(
                    "Gas funding %s has a final nonce %d but no receipt on chain %d; "
                    "funding deposit %s again",
                    funding.tx_hash,
                    funding.nonce,
                    chain_id,
                    funding.deposit_id_hex,
                )
                self._delete_funding(funding)
                return
            if action is FundingAction.WAIT:
                raise ValueError(
                    f"Gas funding {funding.tx_hash} nonce {funding.nonce} is taken but has no "
                    f"receipt yet on chain {chain_id}; will retry"
                )
            if action is FundingAction.REPLACE:
                await self._replace_funding(w3, funding, safe_gas_price, gas_limit, is_native)
            elif attempt:
                break  # same tx as the first send: a node that already has it rejects it again
            await self._resend_lost_fundings(w3, chain_id, below=funding.nonce)
            error = await self._resend_funding(w3, funding)
            if error is None:
                break
            underpriced = "underpriced" in str(error).lower()
        if action is FundingAction.RESEND_AT_CEILING:
            log = logger.warning
            if (chain_id, funding.nonce) not in self._at_ceiling:
                self._at_ceiling.add((chain_id, funding.nonce))
                log = logger.critical
            log(
                "Gas funding %s at %d wei needs a replacement, but its 10%% bump would pass the "
                "ceiling %d wei on chain %d (safe gas price %d wei); resent as is, later "
                "fundings on the chain wait behind it",
                funding.tx_hash,
                funding.latest.gas_price,
                ceiling,
                chain_id,
                safe_gas_price,
            )
            # Very likely futile while the base fee stays up: end the pass, free the lock.
            raise ValueError(
                f"Gas funding {funding.tx_hash} needs a replacement above the ceiling on chain "
                f"{chain_id}; will retry"
            )
        # Any of its txs may mine: an older one that a miner still had, after a replacement.
        deadline = time.time() + 120
        while (mined := await self._funding_receipt(w3, funding)) is None:
            if time.time() >= deadline:
                raise TimeoutError(f"Gas funding {funding.tx_hash} not mined within 120s")
            await asyncio.sleep(2)
        self._save_mined(funding, *mined)

    async def _funding_receipt(self, w3: AsyncWeb3, funding: GasFunding):
        """The index in ``funding.txs`` of the tx with a receipt, and that receipt, or None."""
        for index, tx in enumerate(funding.txs):
            receipt = await self._get_receipt(w3, tx.tx_hash)
            if receipt is not None:
                return index, receipt
        return None

    async def _replace_funding(
        self,
        w3: AsyncWeb3,
        funding: GasFunding,
        safe_gas_price: int,
        gas_limit: int,
        is_native: bool,
    ) -> None:
        """Sign a replacement at the same nonce and save it, before anything broadcasts it.

        Its value tops the deposit's funded amount up to the gas amount at the safe gas price.
        """
        chain_id = funding.chain_id
        gas_price = min(
            max(safe_gas_price, _bumped(funding.latest.gas_price)), _gas_price_ceiling(chain_id)
        )
        l1_data_fee = await estimate_l1_data_fee(w3, chain_id, is_erc20=not is_native)
        gas_amount = _gas_amount(chain_id, gas_limit, safe_gas_price, l1_data_fee)
        value = max(gas_amount - self._funded_amount(funding.deposit_id_hex), 0)
        signed_tx = await self._accounting.generate_gas_funding_tx(
            to_deposit_address=funding.recipient,
            chain_id=chain_id,
            gas_amount=value,
            gas_tank_nonce=funding.nonce,
            gas_price=gas_price,
        )
        funding.replacements.append(FundingTx(value, gas_price, _to_hex(signed_tx)))
        self._save_funding(funding)
        logger.info(
            "Gas funding replaced: chain=%d nonce=%d gas_price=%d tx=%s",
            chain_id,
            funding.nonce,
            gas_price,
            funding.tx_hash,
        )

    async def _resend_lost_fundings(
        self, w3: AsyncWeb3, chain_id: int, below: Optional[int] = None
    ) -> None:
        """Send every saved funding the chain hasn't mined again, lowest nonce first, up to
        the nonce ``below`` if given.

        A funding is stuck behind a lower nonce the node lost, and one seen mined may have
        been reorged out, so the status doesn't matter, only the gas tank's mined count.
        """
        mined = await w3.eth.get_transaction_count(await self._get_gas_tank_address())
        for funding in self._fundings():
            if (
                funding.chain_id == chain_id
                and funding.nonce >= mined
                and (below is None or funding.nonce < below)
            ):
                await self._resend_funding(w3, funding)

    async def _resend_funding(self, w3: AsyncWeb3, funding: GasFunding) -> Optional[Exception]:
        """Send a saved funding's latest tx again, returning the node's error if it rejects it.

        A node that already has it just says so.
        """
        self._recheck_served(funding.chain_id)
        try:
            await w3.eth.send_raw_transaction(
                bytes.fromhex(funding.latest.signed_tx.removeprefix("0x"))
            )
        except Exception as exc:
            logger.warning(
                "Gas funding %s not accepted: %s",
                funding.tx_hash,
                redact_urls(exc) or type(exc).__name__,
            )
            return exc
        logger.info("Gas funding resent: chain=%d tx=%s", funding.chain_id, funding.tx_hash)
        return None

    def _save_mined(self, funding: GasFunding, index: int, receipt) -> None:
        """Save the receipt of the funding's tx at ``index`` of its txs, the ones after it dropped."""
        del funding.replacements[index:]
        funding.status = receipt["status"]
        self._save_funding(funding)
        if funding.status != 1:
            raise ValueError(f"Gas funding tx reverted: {funding.tx_hash}")

    def _unsigned_fundings(self, record: SweepRecord) -> list[GasFunding]:
        """Fundings of the unsigned sweeps at the record's address and chain, its own too."""
        unsigned = {
            other.deposit_id_hex.lower()
            for other in self._records()
            if other.chain_id == record.chain_id
            and other.deposit_address.lower() == record.deposit_address.lower()
            and other.state in (SweepState.SCHEDULED, SweepState.GAS_FUNDED)
        }
        return [f for f in self._fundings() if f.deposit_id_hex.lower() in unsigned]

    async def _fund_gas_and_sign_sweep(self, record: SweepRecord) -> None:
        """Fund gas until the funded amount covers the sweep gas cost, then sign the sweep
        and save it as SWEEP_PREPARED.

        Returns with the record unsigned, and nothing saved as an error, when the gas cost is
        above the funding cap or still above the funded amount after a round: a saved error
        would let the next claim reset the deposit id and fund again. Recovery retries it.
        """
        deposit_address = record.deposit_address
        chain_id = record.chain_id
        w3 = self._get_web3(chain_id)
        is_native = record.token_address is None
        gas_cap = GAS_FUNDING_AMOUNT_WEI[chain_id]
        gas_limit = SWEEP_GAS_LIMIT_NATIVE if is_native else SWEEP_GAS_LIMIT_ERC20

        # A funding saved by an earlier pass is settled first: resent, never signed again.
        fundings = self._fundings(record.deposit_id_hex)
        if fundings and fundings[-1].status is None:
            async with self._gas_tank_lock:
                await self._settle_funding(w3, fundings[-1], gas_limit, is_native)
        funded = self._funded_amount(record.deposit_id_hex)
        if is_native and any(f.status is None for f in self._unsigned_fundings(record)):
            # It may mine during the balance read, and its gas would be swept as deposit.
            logger.warning(
                "Native sweep of %s on chain %d waits for another sweep's gas funding",
                deposit_address,
                chain_id,
            )
            return

        # After the settle: its receipt wait can take minutes.
        gas_price = await self._get_safe_gas_price(w3, chain_id)
        l1_data_fee = await estimate_l1_data_fee(w3, chain_id, is_erc20=not is_native)
        sweep_gas_cost = gas_limit * gas_price + l1_data_fee

        if sweep_gas_cost > funded:
            if sweep_gas_cost > gas_cap:
                logger.warning(
                    "Sweep gas cost %d wei exceeds the funding cap %d wei on chain %d for %s; "
                    "waiting for it to drop",
                    sweep_gas_cost,
                    gas_cap,
                    chain_id,
                    record.deposit_id_hex,
                )
                return
            # The operator pays the gas. Over-fund the expected cost: the sweep re-prices
            # after the round is mined, so exact funding could fall short. Headroom ≥ 1
            # and cost ≤ cap make the round positive, and the total stays within the cap.
            gas_amount = _gas_amount(chain_id, gas_limit, gas_price, l1_data_fee)
            gas_amount_fund = gas_amount - funded
            # Hold the gas tank lock through receipt confirmation, so the next funding
            # reads its nonce after this one is mined.
            async with self._gas_tank_lock:
                # Saved fundings the node lost are sent again first, so this one is not
                # stuck behind a gap. Their nonces are never reused: a new file at a saved
                # nonce would replace it.
                await self._resend_lost_fundings(w3, chain_id)
                saved = [f for f in self._fundings() if f.chain_id == chain_id]
                gas_tank_nonce = max(
                    [
                        await w3.eth.get_transaction_count(
                            await self._get_gas_tank_address(), "pending"
                        ),
                        *(f.nonce + 1 for f in saved),
                    ]
                )
                gas_tx = await self._accounting.generate_gas_funding_tx(
                    to_deposit_address=deposit_address,
                    chain_id=chain_id,
                    gas_amount=gas_amount_fund,
                    gas_tank_nonce=gas_tank_nonce,
                    gas_price=gas_price,
                )
                funding = GasFunding(
                    chain_id=chain_id,
                    nonce=gas_tank_nonce,
                    recipient=deposit_address,
                    deposit_id_hex=record.deposit_id_hex,
                    value=gas_amount_fund,
                    signed_tx=_to_hex(gas_tx),
                    gas_price=gas_price,
                )
                self._save_funding(funding)  # before broadcast: a restart resends, never re-funds
                if record.error:  # an error from before the funding: the record is live again
                    record.error = None
                    self._save_record(record)
                self._recheck_served(chain_id)
                await w3.eth.send_raw_transaction(gas_tx)
                logger.info("Gas funding broadcast: chain=%d tx=%s", chain_id, funding.tx_hash)
                self._save_mined(funding, 0, await self._wait_for_receipt(w3, funding.tx_hash))

            funded += gas_amount_fund
            record.state = SweepState.GAS_FUNDED
            self._save_record(record)

            # The receipt wait can take minutes: sign at the gas price and L1 fee of now.
            gas_price = await self._get_safe_gas_price(w3, chain_id)
            l1_data_fee = await estimate_l1_data_fee(w3, chain_id, is_erc20=not is_native)
            sweep_gas_cost = gas_limit * gas_price + l1_data_fee
            if sweep_gas_cost > funded:
                logger.warning(
                    "Sweep gas cost %d wei rose above the funded %d wei on chain %d for %s; "
                    "the next pass funds another round",
                    sweep_gas_cost,
                    funded,
                    chain_id,
                    record.deposit_id_hex,
                )
                return

        # The amount is decided now: the whole balance, native leaving behind the funded
        # amount of this sweep and of the address's other unsigned sweeps on this chain,
        # which still need their gas. The address lock keeps those records from moving.
        reserved = 0
        if is_native:
            reserved = sum(f.funded for f in self._unsigned_fundings(record))
        # Nonce before balance: a timed-out sweep mined between the reads leaves this one
        # on a taken nonce (deleted once stale), never on a free nonce with a pre-fee balance.
        nonce = await w3.eth.get_transaction_count(deposit_address)
        amount = await self._get_balance(w3, record.token_address, deposit_address) - reserved
        if amount <= 0:
            self._delete_record(record.deposit_id_hex)
            raise ValueError(
                f"Nothing to sweep at {deposit_address} on chain {chain_id}; claim again"
            )

        if is_native:
            signed_tx = await self._accounting.generate_sweep_native(
                beneficiary=record.beneficiary,
                chain_type=record.chain_type,
                version=record.version,
                chain_id=chain_id,
                amount=amount,
                nonce=nonce,
                gas_price=gas_price,
            )
        else:
            signed_tx = await self._accounting.generate_sweep_erc20(
                beneficiary=record.beneficiary,
                chain_type=record.chain_type,
                version=record.version,
                chain_id=chain_id,
                token_address=record.token_address,
                amount=amount,
                nonce=nonce,
                gas_price=gas_price,
            )

        record.amount = amount
        record.sweep_tx = _to_hex(signed_tx)
        record.sweep_nonce = nonce
        record.sweep_tx_hash = _to_hex(Web3.keccak(signed_tx))
        record.state = SweepState.SWEEP_PREPARED
        self._save_record(record)

    async def _broadcast_sweep(self, record: SweepRecord, *, resend: bool) -> bool:
        """Broadcast the saved sweep tx if the node does not know it, wait until it is mined.

        Runs under the address lock. Resending the same signed tx keeps its hash, amount and
        nonce, so it cannot collide with another sweep, and a node that already has it just
        says so. Re-signing could credit nothing if the first tx mines after all. Returns
        False when another tx used the nonce and is final: the sweep can never move funds,
        and the record was deleted.

        ``resend`` means the tx was signed by an earlier pass. If the address nonce is not
        its nonce (a gap below it, or the nonce taken and not final yet), the tx cannot be
        mined now: it is broadcast and this raises instead of holding the lock through the
        receipt wait on every recovery pass. A tx signed in this pass skips the check: its
        nonce was just read, and a lagging node would only delay a healthy sweep.

        Persists nothing: whether the tx reverted is decided once it is final. Not mined
        within the receipt wait → TimeoutError; the next pass sends it again.
        """
        w3 = self._get_web3(record.chain_id)
        if await self._get_receipt(w3, record.sweep_tx_hash) is not None:
            return True

        # Check if the sweep nonce is stale and can never be mined.
        latest = (await w3.eth.get_block("latest"))["number"]
        final_nonce = await w3.eth.get_transaction_count(
            record.deposit_address, latest - get_finality_depth(record.chain_id)
        )
        if record.sweep_nonce < final_nonce:
            logger.error(
                "Stale nonce for sweep tx %s on %s, chain %d - deleting the record",
                record.sweep_tx_hash,
                record.deposit_address,
                record.chain_id,
            )
            self._delete_record(record.deposit_id_hex)
            return False
        next_nonce = (
            await w3.eth.get_transaction_count(record.deposit_address)
            if resend
            else record.sweep_nonce
        )

        try:
            self._recheck_served(record.chain_id)
            await w3.eth.send_raw_transaction(bytes.fromhex(record.sweep_tx.removeprefix("0x")))
            logger.info("Sweep broadcast: chain=%d tx=%s", record.chain_id, record.sweep_tx_hash)
        except Exception as exc:
            logger.warning("Sweep tx %s not accepted: %s", record.sweep_tx_hash, exc)

        if next_nonce != record.sweep_nonce:
            if await self._get_receipt(w3, record.sweep_tx_hash) is not None:
                return True  # mined between the receipt and the nonce read
            raise ValueError(
                f"Sweep tx {record.sweep_tx_hash} has nonce {record.sweep_nonce} but "
                f"{record.deposit_address} is at nonce {next_nonce} on chain "
                f"{record.chain_id}; will retry"
            )
        await self._wait_for_receipt(w3, record.sweep_tx_hash)
        return True

    async def _wait_until_final(self, record: SweepRecord) -> bool:
        """Wait until the mined sweep tx is final and save the record as SWEPT; no lock.

        Returns False when the final tx reverted: it moved nothing, and the record was deleted.
        """
        w3 = self._get_web3(record.chain_id)
        receipt = await self._wait_for_final_receipt(w3, record)
        if receipt["status"] != 1:
            # A final reverted sweep moved nothing, but it used up the signed tx and its
            # nonce, so retrying it would fail on every pass and keep the asset IN_FLIGHT.
            # Release the record; the next claim starts clean from the balance.
            logger.error(
                "Sweep tx %s reverted on chain %d for %s - deleting the record",
                record.sweep_tx_hash,
                record.chain_id,
                record.deposit_address,
            )
            self._delete_record(record.deposit_id_hex)
            return False

        self._recheck_served(record.chain_id)
        record.state = SweepState.SWEPT
        self._save_record(record)
        return True

    async def _get_gas_tank_address(self) -> str:
        """Read gasTankAddress from the contract via public getter."""
        return await self._accounting.get_gas_tank_address()

    async def _get_erc20_balance(self, w3: AsyncWeb3, token_address: str, holder: str) -> int:
        """Read ERC20 balance for holder. Uses minimal ABI (balanceOf only)."""
        erc20_abi = [
            {
                "constant": True,
                "inputs": [{"name": "", "type": "address"}],
                "name": "balanceOf",
                "outputs": [{"name": "", "type": "uint256"}],
                "type": "function",
            }
        ]
        contract = w3.eth.contract(address=w3.to_checksum_address(token_address), abi=erc20_abi)
        return await contract.functions.balanceOf(w3.to_checksum_address(holder)).call()

    async def _idempotent_credit(
        self, beneficiary: str, token_id: bytes, amount: int, deposit_id: bytes
    ) -> None:
        """Credit deposit, treating DepositAlreadyProcessed revert as success.

        Race condition defense: two /deposits/check requests for the same deposit
        can both pass the processedDeposits pre-check. The first credits successfully;
        the second hits the on-chain DepositAlreadyProcessed revert. That's not an error —
        the deposit was credited, just by the other request.
        """
        try:
            await self._accounting.credit_deposit(
                beneficiary=beneficiary,
                token_id=token_id,
                amount=amount,
                deposit_id=deposit_id,
            )
        except TransactionRevertedError as exc:
            if exc.error_name == "DepositAlreadyProcessed":
                logger.info(
                    "Deposit already processed (concurrent race): deposit_id=%s",
                    _to_hex(deposit_id),
                )
                return  # Not an error — deposit was credited by another request
            raise

    def load_incomplete_sweeps(self) -> list[SweepRecord]:
        """Load all non-idle sweep records (for restart recovery).

        Migrates legacy address-keyed files (sweep_<address>_<chain>.json) to
        the deposit_id key, unlinking the old path so it can't resurrect on
        the next restart.
        """
        records = []
        # Materialize the glob before renaming inside the loop: a lazy
        # iterator could yield a just-migrated file a second time.
        for path in sorted(self._state_dir.glob("sweep_*.json")):
            try:
                data = json.loads(path.read_text())
                record = SweepRecord.from_dict(data)
                expected = self._record_path(record.deposit_id_hex)
                if path != expected:
                    if expected.exists():
                        # A deposit_id-keyed copy already exists; it was
                        # written by newer code, so the legacy file is the
                        # duplicate to drop — and the kept copy is loaded by
                        # its own glob entry, so don't double-count it here.
                        path.unlink()
                        continue
                    path.rename(expected)
                records.append(record)
            except Exception as exc:
                raw = path.read_text()
                logger.critical(
                    "Corrupt sweep record %s — renamed to .corrupt: %s\nRaw content: %s",
                    path,
                    exc,
                    raw,
                )
                path.rename(path.with_suffix(".corrupt"))
        # Fundings whose deposit is gone: a crash between the two deletes in _delete_record.
        live = {record.deposit_id_hex.lower() for record in records}
        for funding in self._fundings():
            if funding.deposit_id_hex.lower() not in live:
                self._delete_funding(funding)
        return records

    async def resume_incomplete_sweeps(self) -> None:
        """One recovery pass: drive every unfinished record from its saved state.

        sweep() returns at once for a record another task is driving.
        """
        await asyncio.gather(*(self._resume(r) for r in self.load_incomplete_sweeps()))

    async def _resume(self, record: SweepRecord) -> None:
        try:
            await self.sweep(bytes.fromhex(record.deposit_id_hex.removeprefix("0x")))
        except SweepCreditPendingError:
            logger.warning(
                "Recovery: credit pending for %s on chain %d - next pass will retry",
                record.deposit_address,
                record.chain_id,
            )
        except Exception as exc:
            self.persist_error(record.deposit_id_hex, str(exc))

    async def _run_recovery_loop(self) -> None:
        """Run a recovery pass at startup and then every SWEEP_RECOVERY_INTERVAL seconds."""
        while self._recovery_running:
            try:
                await self.resume_incomplete_sweeps()
            except Exception:
                logger.exception("Sweep recovery pass failed")
            await asyncio.sleep(SWEEP_RECOVERY_INTERVAL)

    def start_recovery_loop(self) -> None:
        """Start the periodic SWEPT-record recovery task."""
        if getattr(self, "_recovery_task", None) is not None:
            return
        self._recovery_running = True
        self._recovery_task = asyncio.create_task(self._run_recovery_loop())
        logger.info("Sweep recovery loop started (interval=%ds)", SWEEP_RECOVERY_INTERVAL)

    async def stop_recovery_loop(self) -> None:
        """Stop the periodic recovery task gracefully."""
        self._recovery_running = False
        task = getattr(self, "_recovery_task", None)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            self._recovery_task = None
        logger.info("Sweep recovery loop stopped")

    async def _wait_for_final_receipt(self, w3: AsyncWeb3, record: SweepRecord):
        """Poll for the receipt of the record's sweep tx until its block is ``finality_depth`` deep.

        The credit that follows a sweep cannot be undone, so it must not rest on a block
        that can still be reorged out: with the sweep final, the deposit it spends is too.
        """
        tx_hash = record.sweep_tx_hash
        chain_id = record.chain_id
        depth = get_finality_depth(chain_id)
        deadline = time.time() + depth * get_block_time_seconds(chain_id) + FINALITY_TIMEOUT_MARGIN
        last_error = None
        while time.time() < deadline:
            receipt = None
            try:
                latest = (await w3.eth.get_block("latest"))["number"]
                self._latest_block_number_cache.set(chain_id, latest)
                receipt = await w3.eth.get_transaction_receipt(tx_hash)
            except (ConnectionError, TimeoutError, OSError, ValueError, TransactionNotFound) as exc:
                last_error = exc
                logger.warning("RPC error polling receipt for %s: %s", tx_hash, exc)
            if receipt is not None:
                mined_block = receipt["blockNumber"]
                if receipt["status"] == 1 and record.sweep_block_number != mined_block:
                    record.sweep_block_number = mined_block
                    self._save_record(record)
                if latest - mined_block >= depth:
                    return receipt
            await asyncio.sleep(2)
        msg = f"Transaction {tx_hash} not final within the timeout"
        if last_error:
            msg += f" (last RPC error: {last_error})"
        raise TimeoutError(msg)

    async def get_finality_progress(self, record: SweepRecord) -> Optional[FinalityProgress]:
        """Returns the number of confirmations of the record's sweep tx.

        The number is capped with the required confirmed blocks.
        """
        if not record.sweep_tx_hash:
            return None
        required = get_finality_depth(record.chain_id)
        if record.state is SweepState.SWEPT:
            return FinalityProgress(required, required)
        if record.sweep_block_number is None:
            return FinalityProgress(0, required)
        try:
            latest = await self._latest_block_number_cache.get_or_set_async(
                record.chain_id,
                lambda: asyncio.wait_for(
                    self._get_web3(record.chain_id).eth.get_block_number(),
                    timeout=LATEST_BLOCK_NUMBER_TIMEOUT_SECONDS,
                ),
            )
        except Exception as exc:
            logger.warning(
                "Can't read finality progress of sweep tx %s on chain %d: %s",
                record.sweep_tx_hash,
                record.chain_id,
                redact_urls(exc) or type(exc).__name__,  # a timeout has no message
            )
            return None
        # The cached head can be older than the block the wait loop saw the tx in.
        confirmations = max(0, min(latest - record.sweep_block_number, required))
        return FinalityProgress(confirmations, required)

    async def _wait_for_receipt(self, w3: AsyncWeb3, tx_hash, timeout: int = 120):
        """Poll for transaction receipt with timeout."""
        deadline = time.time() + timeout
        last_error = None
        while time.time() < deadline:
            try:
                receipt = await w3.eth.get_transaction_receipt(tx_hash)
                if receipt is not None:
                    return receipt
            except (ConnectionError, TimeoutError, OSError, ValueError, TransactionNotFound) as exc:
                last_error = exc
                logger.warning("RPC error polling receipt for %s: %s", tx_hash, exc)
            await asyncio.sleep(2)
        msg = f"Transaction {tx_hash} not mined within {timeout}s"
        if last_error:
            msg += f" (last RPC error: {last_error})"
        raise TimeoutError(msg)
