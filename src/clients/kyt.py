"""Client of the KYT service, which screens the incoming transfers of a deposit."""

from enum import Enum
from typing import Optional

import httpx

from src.config import load_settings

_HTTP_TIMEOUT = httpx.Timeout(connect=5, read=10, write=5, pool=5)


class KytVerdict(str, Enum):
    PENDING = "pending"  # no answer yet; asked again on the next pass
    CLEAN = "clean"  # swept and credited
    FLAGGED = "flagged"  # stays at the deposit address
    REVIEW = "review"  # the KYT provider refused to screen it; stays like a flagged one


async def screen(
    chain_id: int, token_address: Optional[str], beneficiary: str, txes: list[dict]
) -> dict[str, KytVerdict]:
    """The KYT service's verdict per tx hash on ``txes`` (each with its tx_hash,
    from_address and amount). It never waits for its provider: a tx without an answer yet is
    PENDING, and asking again is safe."""
    settings = load_settings()
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=False) as client:
        response = await client.post(
            f"{settings.kyt_api_url}/screen",
            json={
                "chain_id": chain_id,
                "token_address": token_address,
                "beneficiary": beneficiary,
                "txes": [{k: t[k] for k in ("tx_hash", "from_address", "amount")} for t in txes],
            },
            # The ROFL proxy drops idle connections.
            headers={"Authorization": f"Bearer {settings.kyt_api_key}", "Connection": "close"},
        )
    response.raise_for_status()
    return {tx_hash: KytVerdict(v) for tx_hash, v in response.json()["verdicts"].items()}
