"""privana-healthcheck payouts | roundtrip. Exit 0 when every check passed."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path

import httpx
from dotenv import load_dotenv
from privana import PrivanaClient

from .chain import ChainError, Rpc
from .config import Config, ConfigError, Probe, load, load_probe
from .payout import Payout, PayoutCheck, Status
from .roundtrip import SAPPHIRE_TESTNET, RoundTrip

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
RPC_TIMEOUT_S = 30.0
# Above the ROFL proxy's limit of about 30 s, so the probe never gives up before the proxy.
API_TIMEOUT_S = 90.0
PARALLEL_READS = 8


def _chains(config: Config, http: httpx.AsyncClient) -> dict[int, Rpc]:
    return {chain_id: Rpc(url, http) for chain_id, url in config.chain_rpc_urls.items()}


async def _payouts(config: Config, first: int) -> int:
    async with httpx.AsyncClient(timeout=RPC_TIMEOUT_S) as http:
        sapphire = Rpc(config.sapphire_rpc_url, http)
        check = PayoutCheck(sapphire, config.accounting, _chains(config, http))
        gate = asyncio.Semaphore(PARALLEL_READS)

        async def verify(index: int) -> Payout:
            async with gate:
                return await check.verify(index)

        count = await check.withdrawal_count()
        payouts = await asyncio.gather(*(verify(index) for index in range(first, count)))
    for payout in payouts:
        print(payout.index, payout.status, payout.chain_id, payout.tx_hash, payout.detail)
    counts = Counter(payout.status for payout in payouts)
    print(
        f"{len(payouts)} withdrawals:", ", ".join(f"{n} {status}" for status, n in counts.items())
    )
    return 0 if all(payout.status is Status.PAID for payout in payouts) else 1


async def _roundtrip(config: Config, probe: Probe) -> int:
    async with httpx.AsyncClient(timeout=RPC_TIMEOUT_S) as http:
        sapphire = Rpc(config.sapphire_rpc_url, http)
        chain_id = int(await sapphire.call("eth_chainId"), 16)
        if chain_id != SAPPHIRE_TESTNET:
            raise ConfigError(
                f"the round trip runs on Sapphire Testnet only, not on chain {chain_id}"
            )
        async with PrivanaClient(base_url=probe.api_url, timeout=API_TIMEOUT_S) as client:
            trip = RoundTrip(client, sapphire, _chains(config, http), config.accounting, probe)
            passed = False
            async for stage in trip.run():
                passed = stage.ok
                result = "ok" if stage.ok else "FAILED"
                print(f"{stage.name} {result} {stage.seconds:.1f} s {stage.detail}", flush=True)
    print("PASS" if passed else "FAIL")
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="privana-healthcheck")
    parser.add_argument("--env-file", type=Path, default=ENV_FILE)
    commands = parser.add_subparsers(dest="command", required=True)
    payouts = commands.add_parser("payouts", help="check that withdrawals were paid, read-only")
    payouts.add_argument("--from", dest="first", type=int, default=0, metavar="INDEX")
    commands.add_parser("roundtrip", help="one deposit and one withdrawal on testnet")
    args = parser.parse_args(argv)
    if args.command == "payouts" and args.first < 0:
        payouts.error("--from takes an index of 0 or more")
    # The environment wins over the file.
    load_dotenv(args.env_file)
    try:
        config = load()
        if args.command == "payouts":
            return asyncio.run(_payouts(config, args.first))
        return asyncio.run(_roundtrip(config, load_probe()))
    except (ConfigError, ChainError) as exc:
        print(f"privana-healthcheck: {exc}", file=sys.stderr)
        return 2
