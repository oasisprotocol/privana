"""Deposit processor: orchestrates sweep → credit.

Called from the /deposits/check API route. Coordinates the sweep engine and the
accounting contract service.

Every asset is claimed by transfer: the final transfers of the asset to the deposit
address since the last credited sweep are swept and credited, so no tx hash or amount is
needed from the client. Each sweep
gets a random deposit_id; at most one unfinished sweep exists per asset and address.

The sweep lifecycle runs in a background task so the API responds within
the ROFL HTTP proxy timeout (~30s). Clients poll GET /deposits/status/{key}.
"""

import asyncio
import logging
from typing import Dict

from web3 import Web3
from web3.exceptions import ContractLogicError, MismatchedABI

from src.clients.kyt import KytVerdict
from src.config import load_settings
from src.config.chain_config import CHAIN_CONFIGS
from src.models.private_read import PrivateReadAuth
from src.services.accounting_contract import ChainReadError, get_accounting_contract_service
from src.services.sweep_engine import (
    BalanceClaimStatus,
    DepositAccountingProtocol,
    FinalityProgress,
    SweepCreditPendingError,
    SweepEngine,
    SweepRecord,
    _to_hex,
)

logger = logging.getLogger(__name__)


# Tasks cancelled before their claim was saved leave nothing on disk — the client saw
# "pending" but recovery has nothing to resume.
BACKGROUND_SWEEP_SHUTDOWN_TIMEOUT = 60


class DepositProcessor:
    """Orchestrates the full deposit flow: sweep → credit."""

    def __init__(
        self,
        sweep_engine: SweepEngine,
        accounting_service: DepositAccountingProtocol,
    ):
        self._sweep = sweep_engine
        self._accounting = accounting_service
        # Strong refs — asyncio.create_task returns can be GC'd without one.
        self._background_tasks: set[asyncio.Task] = set()

    @property
    def sweep_engine(self) -> SweepEngine:
        """In-flight sweep state."""
        return self._sweep

    def start_recovery_loop(self) -> None:
        """Start the recovery loop that drives unfinished sweeps from their saved state."""
        self._sweep.start_recovery_loop()

    async def stop(self) -> None:
        """Stop the recovery loop and wait for in-flight background sweeps.

        Uses asyncio.wait (NOT wait_for) — tasks must not be cancelled on
        timeout; the event loop outlives the timeout and the next recovery
        pass will pick up their persisted state.
        """
        await self._sweep.stop_recovery_loop()
        if not self._background_tasks:
            return
        in_flight = list(self._background_tasks)
        logger.info("Awaiting %d in-flight background sweep(s)...", len(in_flight))
        _, still_pending = await asyncio.wait(in_flight, timeout=BACKGROUND_SWEEP_SHUTDOWN_TIMEOUT)
        if still_pending:
            logger.warning(
                "Shutdown timeout — %d sweep(s) still in flight; "
                "state is persisted, recovery will resume on next start",
                len(still_pending),
            )

    @staticmethod
    def _deposit_response(status: str, record: SweepRecord, detail: str | None = None) -> Dict:
        resp: Dict = {
            "status": status,
            "deposit_id": record.deposit_id_hex,
            "timestamp": int(record.created_at),
            "amount": None if record.amount is None else str(record.amount),
            "token_id": record.token_id_hex,
            "incoming_txes": [{**t, "amount": str(t["amount"])} for t in record.incoming_txes],
        }
        if detail is not None:
            resp["detail"] = detail
        return resp

    async def check_and_schedule_deposits(
        self,
        version: int,
        auth: PrivateReadAuth,
        token_id: str | None,
    ) -> list[Dict]:
        """Initiate checking deposit address balance and schedule a sweep if needed.

        Returns immediately. The actual sweep runs as a background asyncio task. Clients
        poll GET /deposits/status/{deposit_id} for completion.

        ``token_id`` is the asset to claim; without it every registered asset is
        checked. Its new transfers are claimed.

        Returns:
            The in-flight deposits found or started, each as a pending status; empty when
            there is none.

        Raises:
            ValueError: If the ``token_id`` is not a configured token.
            ChainReadError: If the deposit address can't be read, or a token's check failed
                and no deposit is in flight.
        """
        try:
            deposit_address = await self._accounting.get_deposit_address("evm", version, auth.token)
        except (ContractLogicError, MismatchedABI):
            # Retrying won't help: the contract refused the token, or version is no uint256.
            raise
        except Exception as exc:
            logger.exception("Failed to read the deposit address")
            raise ChainReadError("Failed to read the deposit address") from exc

        token_ids = load_settings().token_infos
        if token_id is not None:
            if token_id not in token_ids:
                raise ValueError("Token not supported")
            token_ids = {token_id: token_ids[token_id]}

        # Read balances concurrently.
        results = await asyncio.gather(
            *(
                self._check_and_schedule_deposit(key, deposit_address, auth, version)
                for key in token_ids
            ),
            return_exceptions=True,
        )
        deposits = []
        failed = False
        for key, result in zip(token_ids, results):
            if isinstance(result, BaseException):
                logger.warning("Skipping token %s for address %s: %s", key, deposit_address, result)
                failed = True
                continue
            deposit, new_sweep = result
            if deposit is not None:
                deposits.append(deposit)
            if new_sweep is not None:
                task = asyncio.create_task(self._background_sweep(new_sweep))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

        if failed and not deposits:
            raise ChainReadError("Could not check every token for deposits")
        return deposits

    async def _check_and_schedule_deposit(
        self,
        token_id_hex: str,
        deposit_address: str,
        auth: PrivateReadAuth,
        version: int,
    ) -> tuple[Dict | None, bytes | None]:
        """Check deposit and schedule a sweep, if needed.

        Returns the in-flight deposit (None when there is none) and, for a newly
        scheduled sweep, its ``deposit_id``.
        """
        info = load_settings().token_infos[token_id_hex]
        chain_id = info["chain_id"]
        asset = Web3.to_checksum_address(info["token_address"]) if info["token_address"] else None

        if chain_id not in CHAIN_CONFIGS:
            raise ValueError(f"Unsupported chain_id {chain_id}")

        claim = await self._sweep.claim_balance(
            deposit_address=deposit_address,
            beneficiary=auth.user_address,
            chain_type="evm",
            version=version,
            chain_id=chain_id,
            token_address=asset,
            token_id_hex=token_id_hex,
        )

        record = claim.record
        if claim.status in (BalanceClaimStatus.NONE, BalanceClaimStatus.BUSY):
            return None, None

        assert record is not None
        sweep = None
        if claim.status is BalanceClaimStatus.STARTED:
            sweep = bytes.fromhex(record.deposit_id_hex.removeprefix("0x"))

        deposit = self._deposit_response("pending", record)
        return deposit, sweep

    async def _background_sweep(self, deposit_id: bytes) -> None:
        """Run sweep + credit in background. Errors are persisted to the record."""
        deposit_id_hex = _to_hex(deposit_id)
        try:
            await self._sweep.sweep(deposit_id)
            logger.info("Background sweep completed: deposit_id=%s", deposit_id_hex)
        except SweepCreditPendingError:
            logger.warning(
                "Background sweep: credit pending for deposit_id=%s — recovery loop will retry",
                deposit_id_hex,
            )
        except Exception as exc:
            logger.exception("Background sweep failed for deposit_id=%s", deposit_id_hex)
            self._sweep.persist_error(deposit_id_hex, str(exc))

    async def get_statuses_by_tx_hash(self, tx_hash: str, beneficiary: str) -> Dict[str, Dict]:
        """The status of each of the beneficiary's deposits, in flight or credited, that the
        incoming tx funded, by deposit_id. One tx can fund several, one per asset. ``tx_hash`` and
        ``beneficiary`` are lowercase."""
        statuses = {}
        # All read before the first await: a deposit finishing meanwhile must not go missing.
        for record in list(self._sweep.active_deposits(beneficiary)):
            if any(t["tx_hash"].lower() == tx_hash for t in record.incoming_txes):
                statuses[record.deposit_id_hex] = await self._sweep_status(record)

        for deposit_id, entry in self._sweep.finished_deposits(beneficiary):
            if any(t["tx_hash"].lower() == tx_hash for t in entry["incoming_txes"]):
                statuses[deposit_id] = self._finished_status(deposit_id, entry)
        return statuses

    async def get_deposits(self, beneficiary: str) -> list[Dict]:
        """Every active and finished deposit of the beneficiary. A finished one can still have its
        record on disk after a crash: the finished entry wins."""
        # All read before the first await: a deposit finishing meanwhile must not go missing.
        records = list(self._sweep.active_deposits(beneficiary))
        finished = dict(self._sweep.finished_deposits(beneficiary))
        return [
            await self._sweep_status(record)
            for record in records
            if record.deposit_id_hex.lower() not in finished
        ] + [self._finished_status(deposit_id, entry) for deposit_id, entry in finished.items()]

    async def get_status(self, deposit_id_hex: str, beneficiary: str) -> Dict | None:
        """The status of the deposit's sweep record, else of the finished deposit: credited, or
        an error if no tx passed KYT. None if the beneficiary has no such deposit."""
        record = self._sweep.get_record_by_deposit_id(deposit_id_hex)
        if record is not None:
            if record.beneficiary.lower() != beneficiary.lower():
                return None
            return await self._sweep_status(record)

        # deposit ids are public in the credit event, so only the beneficiary's own deposit counts
        for deposit_id, entry in self._sweep.finished_deposits(beneficiary):
            if deposit_id == deposit_id_hex.lower():
                return self._finished_status(deposit_id_hex, entry)
        return None

    async def _sweep_status(self, record: SweepRecord) -> Dict:
        """Status of a deposit that still has its sweep record."""
        if record.error and not record.sweep_tx_hash:
            return self._deposit_response("error", record, detail=record.error)
        if record.error:
            logger.warning(
                "Sweep record has error after sweep tx broadcast; returning pending status: "
                "deposit_id=%s sweep_tx=%s",
                record.deposit_id_hex,
                record.sweep_tx_hash,
            )
        status = self._deposit_response("pending", record)
        progress = await self._sweep.get_finality_progress(record)
        if progress is not None:
            status["finality"] = progress._asdict()
        return status

    def _finished_status(self, deposit_id_hex: str, entry: Dict) -> Dict:
        """Status of a finished deposit from its deposits file entry."""
        txes = entry["incoming_txes"]
        status = {
            "status": "credited",
            "deposit_id": deposit_id_hex,
            "timestamp": entry["created_at"],
            "token_id": entry["token_id"],
            "incoming_txes": [{**t, "amount": str(t["amount"])} for t in txes],
        }
        credited = [t for t in txes if t.get("kyt") not in (KytVerdict.FLAGGED, KytVerdict.REVIEW)]
        if credited:
            status["amount"] = str(sum(t["amount"] for t in credited))
        elif txes:
            status.update(status="error", detail="No transfer passed KYT")
        return status

    async def get_finality_progress(
        self, deposit_id_hex: str, beneficiary: str
    ) -> FinalityProgress | None:
        """Confirmations of a pending deposit's sweep tx, or None when there are none to show."""
        record = self._sweep.get_record_by_deposit_id(deposit_id_hex)
        if record is None or record.beneficiary.lower() != beneficiary.lower():
            return None
        return await self._sweep.get_finality_progress(record)


_processor_instance: DepositProcessor | None = None


def get_deposit_processor() -> DepositProcessor:
    """Return singleton processor instance, creating it on first call."""
    global _processor_instance
    if _processor_instance is None:
        settings = load_settings()
        accounting = get_accounting_contract_service()
        sweep = SweepEngine(
            accounting_service=accounting,
            chain_rpc_urls=dict(settings.chain_rpc_urls),
        )
        _processor_instance = DepositProcessor(
            sweep_engine=sweep,
            accounting_service=accounting,
        )
    return _processor_instance
