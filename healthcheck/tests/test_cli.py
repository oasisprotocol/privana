from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes import (
    ACCOUNTING,
    AMOUNT,
    CHAIN_ID,
    CHAIN_URL,
    PROBE,
    SAPPHIRE_URL,
    TOKEN_ID,
    Chains,
    Privana,
)

from privana_healthcheck import cli


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch, chains: Chains) -> None:
    for name, value in {
        "SAPPHIRE_RPC_URL": SAPPHIRE_URL,
        "ACCOUNTING_CONTRACT_ADDRESS": ACCOUNTING,
        "CHAIN_RPC_URLS": f"{CHAIN_ID}={CHAIN_URL}",
        "PRIVANA_API_URL": "http://api",
        "PROBE_PRIVATE_KEY": "0x" + "22" * 32,
        "PROBE_TOKEN_ID": TOKEN_ID,
        "PROBE_AMOUNT": str(AMOUNT),
    }.items():
        monkeypatch.setenv(name, value)

    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(chains.handle))

    monkeypatch.setattr(cli.httpx, "AsyncClient", client)
    monkeypatch.setattr(cli, "PrivanaClient", lambda **kwargs: Privana(chains))


def _main(tmp_path: Path, *args: str) -> int:
    return cli.main(["--env-file", str(tmp_path / "none"), *args])


def test_payouts_exits_0_when_every_withdrawal_is_paid(
    tmp_path: Path, chains: Chains, capsys: pytest.CaptureFixture[str]
) -> None:
    for _ in range(2):
        chains.pay(chains.request(PROBE.address, 5))

    assert _main(tmp_path, "payouts") == 0
    assert capsys.readouterr().out.splitlines()[-1] == "2 withdrawals: 2 paid"


def test_payouts_exits_1_when_a_withdrawal_is_not_paid(
    tmp_path: Path, chains: Chains, capsys: pytest.CaptureFixture[str]
) -> None:
    chains.pay(chains.request(PROBE.address, 5))
    chains.request(PROBE.address, 5)

    assert _main(tmp_path, "payouts") == 1
    assert _main(tmp_path, "payouts", "--from", "1") == 1
    assert capsys.readouterr().out.splitlines()[-1] == "1 withdrawals: 1 pending"


def test_payouts_refuses_a_negative_index(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exit:
        _main(tmp_path, "payouts", "--from=-1")

    assert exit.value.code == 2


def test_env_file_fills_what_the_environment_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SAPPHIRE_RPC_URL")
    monkeypatch.setenv("CHAIN_RPC_URLS", "1=http://unused")
    env_file = tmp_path / ".env"
    env_file.write_text(f"SAPPHIRE_RPC_URL={SAPPHIRE_URL}\nCHAIN_RPC_URLS=not-a-list\n")

    assert cli.main(["--env-file", str(env_file), "payouts"]) == 0


def test_missing_setting_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CHAIN_RPC_URLS")

    assert _main(tmp_path, "payouts") == 2
    assert "CHAIN_RPC_URLS is not set" in capsys.readouterr().err


def test_roundtrip_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _main(tmp_path, "roundtrip") == 0
    assert capsys.readouterr().out.splitlines()[-1] == "PASS"


def test_roundtrip_exits_1_on_a_failed_stage(
    tmp_path: Path, chains: Chains, capsys: pytest.CaptureFixture[str]
) -> None:
    chains.probe_wei = 0

    assert _main(tmp_path, "roundtrip") == 1
    out = capsys.readouterr().out.splitlines()
    assert out[-2].startswith("wallet FAILED")
    assert out[-1] == "FAIL"


def test_roundtrip_stops_before_privana_off_sapphire_testnet(
    tmp_path: Path,
    chains: Chains,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def client(**kwargs: Any) -> None:
        raise AssertionError("the round trip reached Privana")

    monkeypatch.setattr(cli, "PrivanaClient", client)
    chains.sapphire_chain_id = 23294

    assert _main(tmp_path, "roundtrip") == 2
    assert "Sapphire Testnet only" in capsys.readouterr().err
    assert chains.sent == []
