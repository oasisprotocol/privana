"""Settings from the environment. The probe's key stays in memory and is never printed."""

from __future__ import annotations

import os
from dataclasses import dataclass

from eth_account import Account
from eth_account.signers.local import LocalAccount
from eth_utils.address import to_checksum_address


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    sapphire_rpc_url: str
    accounting: str
    chain_rpc_urls: dict[int, str]


@dataclass(frozen=True)
class Probe:
    api_url: str
    token_id: str
    amount: int
    account: LocalAccount


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set (see .env.example)")
    return value


def _chain_rpc_urls(value: str) -> dict[int, str]:
    urls = {}
    for pair in value.split(","):
        chain_id, _, url = pair.strip().partition("=")
        if not chain_id.isdecimal() or not url:
            raise ConfigError("CHAIN_RPC_URLS is not a list like 84532=https://…,1=https://…")
        urls[int(chain_id)] = url
    return urls


def load() -> Config:
    try:
        accounting = to_checksum_address(_require("ACCOUNTING_CONTRACT_ADDRESS"))
    except ValueError:
        raise ConfigError("ACCOUNTING_CONTRACT_ADDRESS is not an address") from None
    return Config(
        sapphire_rpc_url=_require("SAPPHIRE_RPC_URL"),
        accounting=accounting,
        chain_rpc_urls=_chain_rpc_urls(_require("CHAIN_RPC_URLS")),
    )


def load_probe() -> Probe:
    amount = _require("PROBE_AMOUNT")
    if not amount.isdecimal() or int(amount) == 0:
        raise ConfigError("PROBE_AMOUNT is not an amount in the token's base units")
    try:
        account = Account.from_key(_require("PROBE_PRIVATE_KEY"))
    except ValueError:
        raise ConfigError("PROBE_PRIVATE_KEY is not a private key") from None
    return Probe(
        api_url=_require("PRIVANA_API_URL"),
        token_id=_require("PROBE_TOKEN_ID").lower(),
        amount=int(amount),
        account=account,
    )
