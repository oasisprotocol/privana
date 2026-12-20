"""Sweep engine: state machine for sweeping deposit addresses to the encumbered wallet.

State machine per deposit (one record per token and deposit address, with a random
32-byte deposit_id):
    (no record) → SCHEDULED → GAS_FUNDED → SWEEP_PREPARED → SWEPT → (credit) → record deleted

    Before the gas funding, every incoming tx gets a KYT verdict. The provider may take
    minutes: a pass with no clean tx yet ends there and the next pass asks again. Only clean
    txes are swept and credited; flagged ones stay at the deposit address.

    Funding, signing and sending a sweep hold the per-address lock until the sweep tx is
    mined, so the next sweep of the address signs with the nonce after it. The wait until
    the tx is final and the credit run without the lock: another asset at the same address
    can be claimed and swept meanwhile. One task at a time drives a deposit_id.

    SWEPT is only set after the sweep tx is final (receipt status=1, finality_depth deep).
    On ROFL restart / periodic recovery every record is driven again from its saved state:
      - SCHEDULED / GAS_FUNDED → fund a round if the sweep gas cost exceeds the funded amount, then
        sign a fresh sweep. A cost above the funding cap or a funding still in flight ends the
        pass without an error.
      - SWEEP_PREPARED, mined → wait until final without the lock, then credit.
      - SWEEP_PREPARED the node does not know → under the lock: if another tx used its
        nonce and is final, the record is deleted; otherwise the same signed tx is
        broadcast again. The hash is never cleared and the sweep never re-signed.
      - SWEPT → retry credit (idempotent via DepositAlreadyProcessed).
    A final reverted sweep deletes the record; the next claim sweeps the same transfers.

Each claim sweeps the transfers to the deposit address since the last credited sweep, up to
a block finality_depth below the head, and saves them on the record. A per-token and address
scan file keeps the last block a credited sweep covered, so no transfer is swept twice, and
the incoming txes of each credited deposit for /deposits/status after the record is gone.

State persisted to JSON files so sweeps survive ROFL restarts.
"""

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, NamedTuple, Optional, Protocol, runtime_checkable

from web3 import AsyncWeb3, Web3
from web3.exceptions import TransactionNotFound
from web3.types import RPCEndpoint

from src.clients import kyt
from src.clients.kyt import KytVerdict
from src.clients.rofl import TransactionRevertedError
from src.clients.web3_provider import redact_urls
from src.config import load_settings
from src.config.chain_config import (
    CHAIN_CONFIGS,
    GAS_FUNDING_AMOUNT_WEI,
    GAS_FUNDING_HEADROOM,
    MIN_SWEEP_GAS_PRICE_WEI,
    SWEEP_GAS_LIMIT_ERC20,
    SWEEP_GAS_LIMIT_NATIVE,
    get_block_time_seconds,
    get_finality_depth,
    has_internal_transfers,
)
from src.services import gas_tank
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


def _to_hex(value) -> str:
    """Convert bytes or str to 0x-prefixed hex string."""
    if isinstance(value, bytes):
        return "0x" + value.hex()
    return value


def _transfer_query(
    chain_id: int, token_address: Optional[str], from_block: int, to_block: int
) -> dict[str, Any]:
    """alchemy_getAssetTransfers params for one asset in [from_block, to_block]."""
    if token_address is None:
        categories = ["external", "internal"] if has_internal_transfers(chain_id) else ["external"]
        return {"fromBlock": hex(from_block), "toBlock": hex(to_block), "category": categories}
    return {
        "fromBlock": hex(from_block),
        "toBlock": hex(to_block),
        "category": ["erc20"],
        "contractAddresses": [token_address],
    }


def _transfer_timestamp(transfer: dict) -> int | None:
    """A missing or invalid date must never prevent a transfer from being claimed."""
    metadata = transfer.get("metadata")
    if not isinstance(metadata, dict):
        return None
    try:
        date = datetime.fromisoformat(metadata["blockTimestamp"])
        return int(date.timestamp()) if date.tzinfo is not None else None
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _tx_id(tx: dict) -> tuple:
    return (tx["tx_hash"].lower(), tx["from_address"].lower(), tx["amount"])


def _tx_ids(txes: list[dict]) -> set:
    return {_tx_id(t) for t in txes}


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

    ``amount`` is the sum of the claimed transfers, or of all seen when none is claimed.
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


class TransferStatus(str, Enum):
    """Where one transfer to a deposit address stands, as the user sees it."""

    PENDING = "pending"  # waits for KYT, the sweep or the credit
    CREDITED = "credited"
    REJECTED = "rejected"  # no longer creditable, still available for emergency withdrawal
    WITHDRAWN = "withdrawn"  # taken out with an emergency withdraw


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
    amount: Optional[int] = None  # sum of the clean ``incoming_txes`` once screened
    token_id_hex: str = ""  # hex-encoded bytes32
    token_address: Optional[str] = None  # None for native
    deposit_id_hex: str = ""  # hex-encoded bytes32
    # Txes to the deposit address this sweep claimed: tx_hash, from_address, amount, block,
    # timestamp, and the KYT verdict once there is one (kyt). Only the clean ones are swept.
    incoming_txes: list[dict] = field(default_factory=list)
    scanned_to_block: int = 0  # last block the incoming txes were read up to
    sweep_tx: Optional[str] = None  # signed raw sweep tx, rebroadcast if the node loses it
    sweep_tx_hash: Optional[str] = None  # hash of sweep_tx; used for convenience
    sweep_nonce: int = 0  # nonce of sweep_tx; used for convenience
    sweep_block_number: Optional[int] = None
    gas_funding_tx_hash: Optional[str] = None  # latest funding round
    gas_funded_sum_wei: int = 0  # sum of this deposit's funding rounds mined with status 1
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
        # Per-chain gas funder: owns the gas tank nonce on its chain
        self._gas_funders: Dict[int, gas_tank.GasFunder] = {}
        # Per-deposit lock: one task at a time drives a deposit_id
        self._deposit_id_locks: Dict[str, asyncio.Lock] = {}
        # Recovery loop state
        self._recovery_running = False
        self._recovery_task: Optional[asyncio.Task] = None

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

    def _get_gas_funder(self, chain_id: int) -> gas_tank.GasFunder:
        """Get or create the chain's gas funder."""
        if chain_id not in self._gas_funders:
            self._gas_funders[chain_id] = gas_tank.GasFunder(
                chain_id,
                CHAIN_CONFIGS[chain_id].funding_batch_size,
                web3=lambda: self._get_web3(chain_id),
                tank_address=self._get_gas_tank_address,
                gas_price=lambda w3: self._get_safe_gas_price(w3, chain_id),
                sign=self._accounting.generate_gas_funding_tx,
            )
        return self._gas_funders[chain_id]

    def _get_web3(self, chain_id: int) -> AsyncWeb3:
        """Get the chain's startup-verified client (see `rpc_identity`).

        Sweeps broadcast signed transactions, so serving an excluded chain would move
        funds on a chain the signature was never meant for.
        """
        return require_verified_web3(chain_id, self._chain_rpc_urls, self._web3_cache)

    def _recheck_served(self, chain_id: int) -> None:
        """Raise if re-verification dropped ``chain_id`` while a sweep held its client.

        A sweep keeps one client across the funding and receipt waits. Checked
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
        mine and hold up the chain's gas fundings behind it.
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

    def _save_record(self, record: SweepRecord) -> None:
        path = self._record_path(record.deposit_id_hex)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record.to_dict(), indent=2))
        os.replace(str(tmp), str(path))

    def _delete_record(self, deposit_id_hex: str) -> None:
        self._record_path(deposit_id_hex).unlink(missing_ok=True)

    def _records(self) -> Iterator[SweepRecord]:
        """Every readable record on disk."""
        for path in self._state_dir.glob("sweep_*.json"):
            try:
                yield SweepRecord.from_dict(json.loads(path.read_text()))
            except Exception:
                continue  # load_incomplete_sweeps quarantines corrupt files

    def _waits_on_kyt(self, record: SweepRecord) -> bool:
        """Whether only KYT holds the deposit back: screened but no tx clean yet, so nothing is
        funded or signed, and no task is driving it right now."""
        return (
            record.state is SweepState.SCHEDULED
            and not record.error
            and any(t.get("kyt") == KytVerdict.PENDING for t in record.incoming_txes)
            and not any(t.get("kyt") == KytVerdict.CLEAN for t in record.incoming_txes)
            and not self._get_deposit_id_lock(record.deposit_id_hex).locked()
        )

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

        Keep recoverable records with a signed sweep or a pending gas funding.
        """
        record = self.get_record_by_deposit_id(deposit_id_hex)
        if record is None:
            return
        gas_funder = self._gas_funders.get(record.chain_id)
        if record.sweep_tx_hash or (gas_funder is not None and gas_funder.pending(deposit_id_hex)):
            logger.warning(
                "Keeping recoverable sweep record: deposit_id=%s sweep_tx=%s error=%s",
                deposit_id_hex,
                record.sweep_tx_hash,
                error,
            )
            return
        record.error = error
        self._save_record(record)

    def _scan_path(self, token_id_hex: str, deposit_address: str) -> Path:
        token = token_id_hex.lower().removeprefix("0x")
        address = deposit_address.lower().removeprefix("0x")
        return self._state_dir / f"scan_{token}_{address}.json"

    def _load_scan(self, token_id_hex: str, deposit_address: str) -> dict:
        """Scan file of this token and address: ``scanned_to_block``, the last block a finished
        deposit covered, and ``deposits`` with the beneficiary, incoming txes and source chain
        ``sweep_tx_hash`` (None if no tx passed KYT) of each finished deposit_id. History also keeps emergency
        withdrawals by block and transfers released from unfinished records."""
        path = self._scan_path(token_id_hex, deposit_address)
        if not path.exists():
            return {}
        return json.loads(path.read_text())

    def _save_scan(
        self,
        token_id_hex: str,
        deposit_address: str,
        block: int | None,
        finished: Optional[SweepRecord] = None,
    ) -> None:
        """Move the cursor to ``block`` and keep the incoming txes of the ``finished`` deposit,
        and its sweep tx hash if it was swept; not its txes KYT is still deciding, which move to
        a deposit of their own."""
        scan = self._load_scan(token_id_hex, deposit_address)
        if block is not None:
            scan["scanned_to_block"] = block
        deposits = scan.setdefault("deposits", {})
        if finished is not None:
            scan["chain_id"] = finished.chain_id
            if scan.get("released"):
                # A reverted sweep can be claimed again. Its finished entry replaces the copy.
                claimed = _tx_ids(finished.incoming_txes)
                scan["released"] = [tx for tx in scan["released"] if _tx_id(tx) not in claimed]
            deposits[finished.deposit_id_hex.lower()] = {
                "beneficiary": finished.beneficiary,
                "sweep_tx_hash": finished.sweep_tx_hash,
                "incoming_txes": [
                    t for t in finished.incoming_txes if t.get("kyt") != KytVerdict.PENDING
                ],
            }
        self._write_scan(token_id_hex, deposit_address, scan)

    def _write_scan(self, token_id_hex: str, deposit_address: str, scan: dict) -> None:
        path = self._scan_path(token_id_hex, deposit_address)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(scan))
        os.replace(str(tmp), str(path))

    @staticmethod
    def _track_withdrawals(scan: dict, withdraws: list[dict], *, drained: bool = False) -> bool:
        """An overlapping scan replaces each block's total instead of adding it twice.
        A finalized empty native balance also accounts for gas paid by the address."""
        if not withdraws:
            return False
        totals: dict[str, int] = {}
        for tx in withdraws:
            block = str(tx["block"])
            totals[block] = totals.get(block, 0) + tx["amount"]
        saved = scan.setdefault("withdrawals", {})
        changed = False
        for block, amount in totals.items():
            entry = {"amount": amount}
            if saved.get(block, {}).get("drained") or (
                drained and block == str(withdraws[-1]["block"])
            ):
                entry["drained"] = True
            if saved.get(block) != entry:
                saved[block] = entry
                changed = True
        return changed

    def _save_released(self, record: SweepRecord, txes: list[dict], withdraws: list[dict]) -> None:
        """Preserve transfers that are about to lose their claim without moving the cursor."""
        if not txes:
            return
        scan = self._load_scan(record.token_id_hex, record.deposit_address)
        scan["chain_id"] = record.chain_id
        self._track_withdrawals(scan, withdraws)
        saved = scan.setdefault("released", [])
        seen = _tx_ids(saved)
        # Preserve identical logs in one query but never append a retry after a crash.
        saved.extend(dict(t, beneficiary=record.beneficiary) for t in txes if _tx_id(t) not in seen)
        self._write_scan(record.token_id_hex, record.deposit_address, scan)

    def _release_record(self, record: SweepRecord, withdraws: list[dict]) -> None:
        """Keep claimed transfers visible until reclaimed or withdrawn."""
        self._save_released(record, record.incoming_txes, withdraws)
        self._delete_record(record.deposit_id_hex)

    def get_finished_deposit(self, deposit_id_hex: str, beneficiary: str) -> dict | None:
        """Local metadata of a finished deposit of ``beneficiary``, if this ROFL kept it."""
        for path in self._state_dir.glob("scan_*.json"):
            credited = json.loads(path.read_text()).get("deposits", {})
            entry = credited.get(deposit_id_hex.lower())
            if entry is not None:
                if entry["beneficiary"].lower() != beneficiary.lower():
                    return None
                return entry
        return None

    def get_deposit_ids_by_tx_hash(self, tx_hash: str, beneficiary: str) -> list[str]:
        """deposit_ids of the beneficiary's in-flight and credited deposits with this incoming
        tx: one tx can fund several of them."""
        tx_hash = tx_hash.lower()
        beneficiary = beneficiary.lower()
        deposit_ids = [
            record.deposit_id_hex
            for record in self._records()
            if record.beneficiary.lower() == beneficiary
            and any(t["tx_hash"].lower() == tx_hash for t in record.incoming_txes)
        ]
        for path in self._state_dir.glob("scan_*.json"):
            credited = json.loads(path.read_text()).get("deposits", {})
            for deposit_id_hex, entry in credited.items():
                if entry["beneficiary"].lower() == beneficiary and any(
                    t["tx_hash"].lower() == tx_hash for t in entry["incoming_txes"]
                ):
                    deposit_ids.append(deposit_id_hex)
        # A credit saves the scan entry before it deletes the record: both can be on disk.
        return list(dict.fromkeys(deposit_ids))

    def get_transfers(self, beneficiary: str) -> list[dict]:
        """Every transfer the deposits of ``beneficiary`` claimed, newest first, with its
        token_id, deposit_id (None after the claim was discarded) and status."""
        beneficiary = beneficiary.lower()
        active: dict[Path, list[SweepRecord]] = {}
        for record in self._records():
            if record.beneficiary.lower() == beneficiary:
                path = self._scan_path(record.token_id_hex, record.deposit_address)
                active.setdefault(path, []).append(record)

        transfers: list[dict] = []
        for path in set(self._state_dir.glob("scan_*.json")).union(active):
            scan = json.loads(path.read_text()) if path.exists() else {}
            token_id = "0x" + path.stem.split("_")[1]
            rows = self._history_rows(scan, active.get(path, []), beneficiary)
            self._apply_withdrawals(rows, scan.get("withdrawals", {}))
            transfers.extend(dict(t, token_id=token_id) for t in rows)
        return sorted(
            transfers,
            key=lambda t: (t.get("timestamp") or 0, t["block"], t["tx_hash"], t["token_id"]),
            reverse=True,
        )

    @staticmethod
    def _history_rows(scan: dict, records: list[SweepRecord], beneficiary: str) -> list[dict]:
        """Prefer the finished entry, then the active claim, then released txes.
        Files may overlap during crash recovery. A pending successor takes priority over
        its credited parent's copy, but the latter stays visible until it exists."""
        rows: list[dict] = []
        seen: set[tuple] = set()

        def add(
            txes: list[dict], deposit_id: str | None, chain_id: int | None, finished: bool = False
        ) -> None:
            for tx in txes:
                if _tx_id(tx) in seen:
                    continue
                # A discarded successor behind the cursor can no longer be reclaimed.
                behind_cursor = deposit_id is None and tx["block"] <= scan.get(
                    "scanned_to_block", 0
                )
                if behind_cursor or tx.get("kyt") in (KytVerdict.FLAGGED, KytVerdict.REVIEW):
                    status = TransferStatus.REJECTED
                elif finished:
                    status = TransferStatus.CREDITED
                else:
                    status = TransferStatus.PENDING
                rows.append(dict(tx, deposit_id=deposit_id, chain_id=chain_id, status=status))
            seen.update(_tx_ids(txes))

        deposits = scan.get("deposits", {})
        for deposit_id, entry in deposits.items():
            if entry["beneficiary"].lower() == beneficiary:
                add(entry["incoming_txes"], deposit_id, scan.get("chain_id"), finished=True)
        for record in sorted(records, key=lambda r: r.deposit_id_hex.lower() in deposits):
            add(record.incoming_txes, record.deposit_id_hex, record.chain_id)
        released = [
            tx for tx in scan.get("released", []) if tx["beneficiary"].lower() == beneficiary
        ]
        add(released, None, scan.get("chain_id"))
        return rows

    @staticmethod
    def _apply_withdrawals(rows: list[dict], withdrawals: dict[str, dict]) -> None:
        """Emergency withdrawals specify an asset and amount, not a deposit. Attribute
        them oldest first, never to later transfers or funds already credited."""
        if not withdrawals or not rows:
            return
        held = sorted(
            (t for t in rows if t["status"] != TransferStatus.CREDITED),
            key=lambda t: (t["block"], t["tx_hash"]),
        )
        index = 0
        outflows = sorted((int(k), v) for k, v in withdrawals.items())
        for block, outflow in outflows:
            amount = outflow["amount"]
            drained = outflow.get("drained", False)
            while (amount or drained) and index < len(held) and held[index]["block"] <= block:
                tx = held[index]
                previous = tx.get("withdrawn_amount", 0)
                remaining = tx["amount"] - previous
                taken = remaining if drained else min(amount, remaining)
                tx["withdrawn_amount"] = previous + taken
                tx["withdrawal_block"] = block
                amount = max(0, amount - taken)
                if tx["withdrawn_amount"] < tx["amount"]:
                    break
                tx["status"] = TransferStatus.WITHDRAWN
                index += 1
        # The sweep engine won't claim even the remainder of a pre-withdrawal tx.
        for tx in held[index:]:
            if tx["block"] <= outflows[-1][0]:
                tx["status"] = TransferStatus.REJECTED

    async def _get_balance(
        self, w3: AsyncWeb3, token_address: Optional[str], holder: str, block="latest"
    ) -> int:
        """Balance of ``holder`` at ``block``; ``token_address`` None is the native balance."""
        if token_address is None:
            return await w3.eth.get_balance(holder, block)
        return await self._get_erc20_balance(w3, token_address, holder, block)

    async def _collect_incoming_txes(
        self,
        w3: AsyncWeb3,
        chain_id: int,
        deposit_address: str,
        token_address: Optional[str],
        from_block: int,
        to_block: int,
    ) -> list[dict]:
        """Transfers of the asset to ``deposit_address`` in [from_block, to_block], oldest first.

        Our own gas funding is left out: it pays the sweep fee and is not a deposit.
        """
        params = _transfer_query(chain_id, token_address, from_block, to_block)
        params["toAddress"] = deposit_address
        params["withMetadata"] = True  # adds the block timestamp
        gas_tank = (await self._get_gas_tank_address()).lower()
        return [
            {
                "tx_hash": transfer["hash"],
                "from_address": transfer["from"],
                "amount": int(transfer["rawContract"]["value"], 16),
                "block": int(transfer["blockNum"], 16),
                "timestamp": _transfer_timestamp(transfer),
            }
            for transfer in await self._asset_transfers(w3, chain_id, params)
            if transfer["from"].lower() != gas_tank
        ]

    async def _collect_outgoing_txes(
        self,
        w3: AsyncWeb3,
        chain_id: int,
        deposit_address: str,
        token_address: Optional[str],
        from_block: int,
        to_block: int,
        scan: Optional[dict] = None,
    ) -> list[dict]:
        """Transfers of the asset out of ``deposit_address`` in [from_block, to_block], oldest
        first, without the sweeps saved in ``scan``: emergency withdraws, or with no scan also
        sweeps."""
        params = _transfer_query(chain_id, token_address, from_block, to_block)
        params["fromAddress"] = deposit_address
        # Not only the last one: a successor can be swept before the cursor passes the sweep of
        # the deposit it came from.
        our_sweeps = {
            (deposit.get("sweep_tx_hash") or "").lower()
            for deposit in (scan or {}).get("deposits", {}).values()
        }
        return [
            {
                "tx_hash": transfer["hash"],
                "block": int(transfer["blockNum"], 16),
                "amount": int(transfer["rawContract"]["value"], 16),
            }
            for transfer in await self._asset_transfers(w3, chain_id, params)
            # An ERC20 sweep is also listed as a native transfer of 0; it takes nothing.
            if int(transfer["rawContract"]["value"], 16) > 0
            and transfer["hash"].lower() not in our_sweeps
        ]

    async def _asset_transfers(self, w3: AsyncWeb3, chain_id: int, params: dict) -> list[dict]:
        """Every page of alchemy_getAssetTransfers for ``params``, oldest first."""
        params = {**params, "order": "asc"}
        transfers: list[dict] = []
        while True:
            response = await w3.provider.make_request(
                RPCEndpoint("alchemy_getAssetTransfers"), [params]
            )
            if "error" in response:
                raise ValueError(
                    f"alchemy_getAssetTransfers failed on chain {chain_id}: {response['error']}"
                )
            result = response["result"]
            transfers.extend(result["transfers"])
            if not result.get("pageKey"):
                return transfers
            params["pageKey"] = result["pageKey"]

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
        """Schedule a sweep of the transfers of one asset to a deposit address.

        Only transfers ``finality_depth`` blocks deep and at or above the minimum deposit are
        claimed, so a reorg can't drop one after it was saved, and each comes once: the scan
        file starts the next claim after the last finished deposit.
        """
        in_flight = self.get_record(token_id_hex, deposit_address)
        if (
            in_flight is not None
            and (not in_flight.error or in_flight.sweep_tx_hash)
            and not self._waits_on_kyt(in_flight)
        ):
            return BalanceClaim(BalanceClaimStatus.IN_FLIGHT, in_flight)

        w3 = self._get_web3(chain_id)
        to_block = await w3.eth.get_block_number() - get_finality_depth(chain_id)
        scan = self._load_scan(token_id_hex, deposit_address)
        scanned = scan.get("scanned_to_block")
        sent: list[dict] = []
        if scanned is None:
            # No scan file (first claim or storage was lost): start after the address's last
            # outgoing transfer.
            sent = await self._collect_outgoing_txes(
                w3, chain_id, deposit_address, token_address, 0, to_block
            )
            from_block = sent[-1]["block"] + 1 if sent else 1
        else:
            from_block = scanned + 1
        if to_block < from_block:
            # At exact finality the last outgoing transfer leaves no range to scan.
            if not sent or (not in_flight and not scan):
                return BalanceClaim(BalanceClaimStatus.NONE)
            incoming_txes: list[dict] = []
            withdraws = sent
        else:
            incoming_txes = await self._collect_incoming_txes(
                w3, chain_id, deposit_address, token_address, from_block, to_block
            )
            # With no cursor, an unfinished deposit's tx may have left in ``sent``.
            withdraws = sent + await self._collect_outgoing_txes(
                w3, chain_id, deposit_address, token_address, from_block, to_block, scan
            )
        if withdraws:
            # Some funds left the address via emergency withdraw. Transfers up to that withdraw's
            # block are not creditable anymore, user should use emergency withdraw to obtain
            # them; transfers arrived after it are claimed.
            incoming_txes = [t for t in incoming_txes if t["block"] > withdraws[-1]["block"]]
        total = sum(t["amount"] for t in incoming_txes)
        balance = await self._get_balance(w3, token_address, deposit_address, to_block)

        if self._get_address_lock(deposit_address, chain_id).locked():
            return BalanceClaim(BalanceClaimStatus.BUSY)

        # No await from here to the save, so no other claim can schedule the same asset
        # meanwhile.
        if self._load_scan(token_id_hex, deposit_address) != scan:
            # A sweep was credited while we read: these transfers may be in it.
            return BalanceClaim(BalanceClaimStatus.NONE)
        deposit_id_hex = _to_hex(os.urandom(32))
        existing = self.get_record(token_id_hex, deposit_address)
        if (scan or existing) and self._track_withdrawals(
            scan, withdraws, drained=token_address is None and balance == 0
        ):
            scan["chain_id"] = chain_id
            self._write_scan(token_id_hex, deposit_address, scan)
        if to_block < from_block:
            return BalanceClaim(BalanceClaimStatus.NONE)
        if existing is not None:
            if self._get_deposit_id_lock(existing.deposit_id_hex).locked():
                # A task drives it right now, maybe waiting on KYT: it would save it back.
                return BalanceClaim(BalanceClaimStatus.IN_FLIGHT, existing)
            waits_on_kyt = self._waits_on_kyt(existing)
            if not waits_on_kyt and (not existing.error or existing.sweep_tx_hash):
                return BalanceClaim(BalanceClaimStatus.IN_FLIGHT, existing)
            # Nothing on-chain to orphan: a record that failed before any sweep tx existed, or
            # one only KYT holds back, is saved over with its txes and those that came since.
            # Its txes may lie behind the cursor (passed on by a credited deposit), so they come
            # from the record, less the ones a withdraw since took.
            fresh = _tx_ids(incoming_txes)
            kept = [
                t
                for t in existing.incoming_txes
                if _tx_id(t) not in fresh and (not withdraws or t["block"] > withdraws[-1]["block"])
            ]
            verdicts = {_tx_id(t): t["kyt"] for t in existing.incoming_txes if t.get("kyt")}
            incoming_txes = kept + incoming_txes
            for tx in incoming_txes:
                if _tx_id(tx) in verdicts:
                    tx["kyt"] = verdicts[_tx_id(tx)]
            total = sum(t["amount"] for t in incoming_txes)
            if waits_on_kyt and _tx_ids(incoming_txes) == _tx_ids(existing.incoming_txes):
                return BalanceClaim(BalanceClaimStatus.IN_FLIGHT, existing)
            deposit_id_hex = existing.deposit_id_hex

        if total > balance:
            # Funds are missing that no withdraw explains: stop and leave it for a look.
            logger.warning(
                "Transfers of token %s to %s in blocks %d-%d add up to %d, above the balance %d",
                token_id_hex,
                deposit_address,
                from_block,
                to_block,
                total,
                balance,
            )
            return BalanceClaim(BalanceClaimStatus.NONE)

        # Each transfer must meet the minimum on its own: smaller ones are never claimed or
        # screened, and stay at the address for an emergency withdraw.
        settings = load_settings()
        is_exempt = Web3.to_checksum_address(beneficiary) in settings.limit_exempt_accounts
        min_amount = settings.token_infos[token_id_hex]["min_deposit"]
        incoming_txes = [
            t
            for t in incoming_txes
            if t["amount"] > 0
            and (is_exempt or t["amount"] >= min_amount)
            # Avoid infinite deposits of dust for undefined minimums and exempt accounts.
            and (token_address is not None or t["amount"] > GAS_FUNDING_AMOUNT_WEI[chain_id])
        ]

        if not incoming_txes:
            return BalanceClaim(BalanceClaimStatus.NONE, amount=total)
        amount = sum(t["amount"] for t in incoming_txes)

        record = SweepRecord(
            deposit_address=deposit_address,
            chain_id=chain_id,
            state=SweepState.SCHEDULED,
            beneficiary=beneficiary,
            chain_type=chain_type,
            version=version,
            amount=amount,
            token_id_hex=token_id_hex,
            token_address=token_address,
            deposit_id_hex=deposit_id_hex,
            incoming_txes=incoming_txes,
            scanned_to_block=to_block,
        )
        if existing is not None and withdraws:
            taken = [t for t in existing.incoming_txes if t["block"] <= withdraws[-1]["block"]]
            self._save_released(existing, taken, [])
        self._save_record(record)
        return BalanceClaim(BalanceClaimStatus.STARTED, record, amount=amount)

    async def sweep(self, deposit_id: bytes) -> None:
        """Drive a deposit from its saved state to the credit.

        Possible states and subsequent actions:
        - SCHEDULED -> screen the incoming txes, then fund gas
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
            if record.state in (
                SweepState.SCHEDULED,
                SweepState.GAS_FUNDED,
            ) and not await self._screen(record):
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
                                return  # waiting for funding, a lower gas cost or a quiet nonce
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
                    "Deposit credited after sweep: beneficiary=%s amount=%d incoming_txes=%s",
                    record.beneficiary,
                    record.amount,
                    [t["tx_hash"] for t in record.incoming_txes],
                )
                self._save_scan(
                    record.token_id_hex,
                    record.deposit_address,
                    record.scanned_to_block or None,
                    finished=record,
                )
                self._save_pending_as_successor(record)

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

    def _save_pending_as_successor(self, record: SweepRecord) -> None:
        """Save the txes of a credited deposit that KYT is still deciding as a deposit of their
        own, which recovery then drives like any other. Its id derives from the credited one, so
        after a crash before the credited record is deleted, the successor already saved is kept
        as it is, or stays finished."""
        pending = [t for t in record.incoming_txes if t.get("kyt") == KytVerdict.PENDING]
        successor_id = _to_hex(Web3.keccak(hexstr=record.deposit_id_hex))
        scan = self._load_scan(record.token_id_hex, record.deposit_address)
        if (
            not pending
            or self._record_path(successor_id).exists()
            or successor_id.lower() in scan.get("deposits", {})
        ):
            return
        self._save_record(
            SweepRecord(
                deposit_address=record.deposit_address,
                chain_id=record.chain_id,
                state=SweepState.SCHEDULED,
                beneficiary=record.beneficiary,
                chain_type=record.chain_type,
                version=record.version,
                amount=sum(t["amount"] for t in pending),
                token_id_hex=record.token_id_hex,
                token_address=record.token_address,
                deposit_id_hex=successor_id,
                incoming_txes=pending,
                scanned_to_block=record.scanned_to_block,
            )
        )

    async def _screen(self, record: SweepRecord) -> bool:
        """Get a KYT verdict for each incoming tx; True once the clean ones can be swept.

        Mark exempt transfers clean locally and send the rest to KYT in one batch.
        Save the verdicts so retries only ask about pending transfers, including those
        for which the service was unreachable.
        The clean ones are swept as soon as there is one, and the amount becomes their sum; txes
        still pending then move to a deposit of their own once it is credited. With no clean
        tx, the deposit waits while any is pending (a claim meanwhile adds new transfers to it),
        and otherwise ends here: the scan file keeps its txes and moves past them, and the
        record is deleted.
        """
        if not record.incoming_txes:
            # Claimed before the txes were saved on the record: claim them again to screen them.
            logger.warning(
                "Sweep %s has no incoming txes to screen; deleted", record.deposit_id_hex
            )
            self._delete_record(record.deposit_id_hex)
            return False
        exempt = load_settings().kyt_exempt_accounts.get(record.chain_id, ())
        undecided = [t for t in record.incoming_txes if t.get("kyt") in (None, KytVerdict.PENDING)]
        unscreened = []
        for tx in undecided:
            if exempt and Web3.to_checksum_address(tx["from_address"]) in exempt:
                tx["kyt"] = KytVerdict.CLEAN.value
            else:
                unscreened.append(tx)
        if unscreened:
            try:
                verdicts = await kyt.screen(
                    record.chain_id, record.token_address, record.beneficiary, unscreened
                )
            except Exception as exc:
                # The ones already clean are swept anyway; the rest are asked about next pass.
                logger.warning(
                    "KYT screening of %s failed: %s", record.deposit_id_hex, redact_urls(exc)
                )
                verdicts = {}
            for tx in unscreened:
                verdict = verdicts.get(tx["tx_hash"], KytVerdict.PENDING)
                logger.log(
                    logging.INFO
                    if verdict in (KytVerdict.CLEAN, KytVerdict.PENDING)
                    else logging.WARNING,
                    "KYT verdict %s for tx %s from %s of %d at %s for %s",
                    verdict.value,
                    tx["tx_hash"],
                    tx["from_address"],
                    tx["amount"],
                    record.deposit_address,
                    record.deposit_id_hex,
                )
                tx["kyt"] = verdict.value
        if undecided:
            self._save_record(record)

        amount = sum(t["amount"] for t in record.incoming_txes if t.get("kyt") == KytVerdict.CLEAN)
        if amount == 0 and any(t.get("kyt") == KytVerdict.PENDING for t in record.incoming_txes):
            return False
        if amount == 0:
            logger.info("No clean tx in %s; nothing swept", record.deposit_id_hex)
            self._save_scan(
                record.token_id_hex,
                record.deposit_address,
                record.scanned_to_block,
                finished=record,
            )
            self._delete_record(record.deposit_id_hex)
            return False
        if record.amount != amount:
            record.amount = amount
            self._save_record(record)
        return True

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

    async def _fund_gas_and_sign_sweep(self, record: SweepRecord) -> None:
        """Fund gas until the funded amount covers the sweep gas cost, then sign the sweep and
        save it as SWEEP_PREPARED.

        Returns with the record unsigned, and nothing saved as an error, when the gas cost is
        above the funding cap, its funding is still in flight, the cost is still above the
        funded amount after a round, or the address sent a tx in the last finality_depth
        blocks: a saved error would let the next claim reset the deposit id and fund again.
        Recovery retries it.
        """
        deposit_address = record.deposit_address
        chain_id = record.chain_id
        w3 = self._get_web3(chain_id)
        is_native = record.token_address is None
        gas_cap = GAS_FUNDING_AMOUNT_WEI[chain_id]

        l1_data_fee = await estimate_l1_data_fee(w3, chain_id, is_erc20=not is_native)
        gas_limit = SWEEP_GAS_LIMIT_NATIVE if is_native else SWEEP_GAS_LIMIT_ERC20
        gas_price = await self._get_safe_gas_price(w3, chain_id)
        sweep_gas_cost = gas_limit * gas_price + l1_data_fee

        gas_funder = self._get_gas_funder(chain_id)
        # A funding from an earlier pass is counted first, whatever the cost is now: it may
        # land at the address.
        pending = gas_funder.pending(record.deposit_id_hex)
        if not pending:
            gas_funder.forget(
                record.deposit_id_hex
            )  # a failed funding its sweep stopped waiting for
        if pending or sweep_gas_cost > record.gas_funded_sum_wei:
            if not pending and sweep_gas_cost > gas_cap:
                logger.warning(
                    "Sweep gas cost %d wei exceeds the funding cap %d wei on chain %d for %s; "
                    "waiting for it to drop",
                    sweep_gas_cost,
                    gas_cap,
                    chain_id,
                    record.deposit_id_hex,
                )
                return
            if record.error:
                # A claim must not replace this record once its funding can land.
                record.error = None
                self._save_record(record)
            # The operator pays the gas. Over-fund the expected cost: the sweep re-prices
            # after the round is mined, so exact funding could fall short. Headroom ≥ 1
            # and cost ≤ cap make the round positive, and the total stays within the cap.
            gas_amount = min(gas_limit * gas_price * GAS_FUNDING_HEADROOM + l1_data_fee, gas_cap)
            gas_amount_fund = gas_amount - record.gas_funded_sum_wei
            funding = await gas_funder.fund(record.deposit_id_hex, deposit_address, gas_amount_fund)
            if funding is None:
                logger.info(
                    "Gas funding for %s on chain %d still in flight, the next pass waits again",
                    record.deposit_id_hex,
                    chain_id,
                )
                return
            if funding.status is not gas_tank.FundingStatus.COMPLETED:
                gas_funder.forget(record.deposit_id_hex)
                raise ValueError(f"Gas funding failed: {funding.error}")

            record.gas_funded_sum_wei += funding.gas_amount
            record.gas_funding_tx_hash = funding.tx_hash
            record.state = SweepState.GAS_FUNDED
            self._save_record(record)
            gas_funder.forget(record.deposit_id_hex)

            # The receipt wait can take minutes: sign at the gas price and L1 fee of now.
            gas_price = await self._get_safe_gas_price(w3, chain_id)
            l1_data_fee = await estimate_l1_data_fee(w3, chain_id, is_erc20=not is_native)
            sweep_gas_cost = gas_limit * gas_price + l1_data_fee
            if sweep_gas_cost > record.gas_funded_sum_wei:
                logger.warning(
                    "Sweep gas cost %d wei rose above the funded %d wei on chain %d for %s; "
                    "the next pass funds another round",
                    sweep_gas_cost,
                    record.gas_funded_sum_wei,
                    chain_id,
                    record.deposit_id_hex,
                )
                return

        # The amount is the claimed transfers. The balance must still cover it, native
        # leaving behind the funded amount of this sweep and of the address's other unsigned
        # sweeps on this chain, which still need their gas. The address lock keeps those
        # records from moving. Nonce before balance: a timed-out sweep mined between the reads
        # leaves this one on a taken nonce (deleted once stale), never on a free nonce with a
        # pre-fee balance.
        amount = record.amount
        if amount is None:
            # Claimed before transfers were saved on the record: claim again from the scan.
            self._delete_record(record.deposit_id_hex)
            raise ValueError(f"Sweep {record.deposit_id_hex} has no claimed transfers; claim again")
        # A withdraw since the claim may have taken claimed transfers, leaving held funds in
        # their place. Sign only on a nonce unchanged for finality_depth blocks, so every tx
        # the address sent is old enough to be listed by alchemy_getAssetTransfers below.
        head = await w3.eth.get_block_number()
        nonce = await w3.eth.get_transaction_count(
            deposit_address, head - get_finality_depth(chain_id)
        )
        if await w3.eth.get_transaction_count(deposit_address, "latest") != nonce:
            logger.info(
                "%s on chain %d sent a tx in the last %d blocks; sweep %s waits",
                deposit_address,
                chain_id,
                get_finality_depth(chain_id),
                record.deposit_id_hex,
            )
            return
        withdraws = await self._collect_outgoing_txes(
            w3,
            chain_id,
            deposit_address,
            record.token_address,
            record.scanned_to_block + 1,
            head,
            self._load_scan(record.token_id_hex, deposit_address),
        )
        if withdraws:
            self._release_record(record, withdraws)
            raise ValueError(
                f"Funds left {deposit_address} on chain {chain_id} at block "
                f"{withdraws[-1]['block']} after sweep {record.deposit_id_hex} was claimed; "
                "claim again"
            )
        available = await self._get_balance(w3, record.token_address, deposit_address)
        if is_native:
            available -= sum(
                other.gas_funded_sum_wei
                for other in self._records()
                if other.chain_id == chain_id
                and other.deposit_address.lower() == deposit_address.lower()
                and other.state in (SweepState.SCHEDULED, SweepState.GAS_FUNDED)
            )
        if available < amount:
            raise ValueError(
                f"Balance {available} at {deposit_address} on chain {chain_id} is below the "
                f"claimed transfers {amount}"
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

        Whether the tx reverted is decided once it is final. Not mined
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
            self._release_record(record, [])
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
            self._release_record(record, [])
            return False

        self._recheck_served(record.chain_id)
        record.state = SweepState.SWEPT
        self._save_record(record)
        return True

    async def _get_gas_tank_address(self) -> str:
        """Read gasTankAddress from the contract via public getter."""
        return await self._accounting.get_gas_tank_address()

    async def _get_erc20_balance(
        self, w3: AsyncWeb3, token_address: str, holder: str, block="latest"
    ) -> int:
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
        return await contract.functions.balanceOf(w3.to_checksum_address(holder)).call(
            block_identifier=block
        )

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
