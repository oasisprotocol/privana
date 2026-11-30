from __future__ import annotations

import pytest
from fakes import ACCOUNTING, PROBE

from privana_healthcheck.config import ConfigError, load, load_probe

KEY = "0x" + "22" * 32


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "SAPPHIRE_RPC_URL": "http://sapphire",
        "ACCOUNTING_CONTRACT_ADDRESS": ACCOUNTING.lower(),
        "CHAIN_RPC_URLS": "84532=http://base?key=a=b, 1=http://eth",
        "PRIVANA_API_URL": "http://api",
        "PROBE_PRIVATE_KEY": KEY,
        "PROBE_TOKEN_ID": "0xAB",
        "PROBE_AMOUNT": "1000000",
    }.items():
        monkeypatch.setenv(name, value)


def test_load_reads_the_environment() -> None:
    config = load()
    probe = load_probe()

    assert config.accounting == ACCOUNTING
    assert config.chain_rpc_urls == {84532: "http://base?key=a=b", 1: "http://eth"}
    assert probe.account.address == PROBE.address
    assert (probe.token_id, probe.amount) == ("0xab", 1_000_000)


@pytest.mark.parametrize(
    "name, value, message",
    [
        ("ACCOUNTING_CONTRACT_ADDRESS", "0x1234", "ACCOUNTING_CONTRACT_ADDRESS is not an address"),
        ("CHAIN_RPC_URLS", "base=http://base", "CHAIN_RPC_URLS is not a list"),
        ("CHAIN_RPC_URLS", "84532", "CHAIN_RPC_URLS is not a list"),
        ("PROBE_AMOUNT", "1.5", "PROBE_AMOUNT is not an amount"),
        ("PROBE_AMOUNT", "0", "PROBE_AMOUNT is not an amount"),
        ("PROBE_PRIVATE_KEY", "0x1234", "PROBE_PRIVATE_KEY is not a private key"),
        ("PRIVANA_API_URL", " ", "PRIVANA_API_URL is not set"),
    ],
)
def test_bad_setting_is_refused(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, message: str
) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ConfigError, match=message) as error:
        load()
        load_probe()
    assert KEY.removeprefix("0x") not in str(error.value)
