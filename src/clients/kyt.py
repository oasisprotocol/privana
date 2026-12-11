"""KYT (know your transaction) screening of incoming deposit transfers."""

from enum import Enum
from typing import Optional


class KytVerdict(str, Enum):
    CLEAN = "clean"  # swept and credited
    FLAGGED = "flagged"  # held at the deposit address
    REVIEW = "review"  # held at the deposit address until someone reviews it
    PENDING = "pending"  # no answer yet; asked again on the next pass


async def screen(
    chain_id: int, tx_hash: str, sender: str, token_address: Optional[str], amount: int
) -> KytVerdict:
    """Ask the KYT provider about one incoming transfer, without waiting for the result.

    The provider may take minutes, so this submits the transfer or reads its result and
    returns PENDING until there is one. Asking again for the same transfer is safe.
    """
    raise NotImplementedError("No KYT provider yet")
