"""Tests for accounting API routes."""

import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from web3 import AsyncWeb3, Web3
from web3.exceptions import ContractCustomError, ContractLogicError, Web3RPCError

import src.api.routes as routes
import src.auth.dependencies as auth_dependencies
from src.auth.auth_token_service import AuthTokenService
from src.clients.rofl import RoflSubmissionResult
from src.config.chain_config import get_finality_depth
from src.crypto.deoxysii import AEAD
from src.models.private_read import PrivateReadAuth
from src.services.accounting_contract import SubmissionOutcomeUnknownError, SubmissionResult
from src.services.deposit_processor import DepositProcessor
from src.services.sweep_engine import SweepEngine, SweepRecord, SweepState

BENEFICIARY = "0x" + "bb" * 20
CHECKSUM_BENEFICIARY = Web3.to_checksum_address(BENEFICIARY)
DEPOSIT_ID_HEX = "0x" + "dd" * 32
TOKEN_ID_HEX = "0x" + "11" * 32
SERVICE_ADDRESS = Web3.to_checksum_address("0x" + "22" * 20)


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def _make_authed_client(monkeypatch) -> TestClient:
    """Create a client with auth dependency returning a fixed beneficiary."""
    app = FastAPI()
    app.include_router(routes.router)

    async def _override_auth():
        return PrivateReadAuth(token=b"\x00" * 65, user_address=BENEFICIARY)

    app.dependency_overrides[routes._require_resolved_private_read_auth] = _override_auth
    app.dependency_overrides[routes._require_caller] = lambda: BENEFICIARY
    return TestClient(app)


def _make_private_read_client(token: bytes = b"\x12\x34") -> TestClient:
    """Client with _require_private_read_auth overridden to a fixed token+user."""
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes._require_private_read_auth] = lambda: PrivateReadAuth(
        token=token, user_address=BENEFICIARY
    )
    return TestClient(app)


def _make_transfer_client() -> TestClient:
    """Client with _require_caller overridden to a fixed caller."""
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes._require_caller] = lambda: BENEFICIARY
    return TestClient(app)


@pytest.fixture
def unlock_rpc(monkeypatch):
    service = routes._service
    w3 = AsyncWeb3()
    call = AsyncMock()
    monkeypatch.setattr(w3.eth, "call", call)
    reader = w3.eth.contract(address=service.contract_address, abi=service.contract.abi)
    monkeypatch.setattr(service, "contract_reader", None)
    monkeypatch.setattr(service, "_confidential_contract_reader", reader)
    submit = AsyncMock(return_value=RoflSubmissionResult(submission_id="sub-1"))
    monkeypatch.setattr(service.rofl_client, "submit_tx", submit)
    return call, submit


def test_unlock_all_skips_empty_result(unlock_rpc) -> None:
    call, submit = unlock_rpc
    call.return_value = bytes(32)

    response = _make_client().post(
        "/v1/accounting/funds/unlock-all-expired", json={"user_address": BENEFICIARY}
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "No expired locks to unlock"}
    submit.assert_not_called()


@pytest.mark.parametrize(
    "endpoint,body,result",
    [
        ("unlock", {"user_address": BENEFICIARY, "lock_id": 7}, b""),
        ("unlock-all-expired", {"user_address": BENEFICIARY}, (2).to_bytes(32, "big")),
    ],
)
def test_unlock_submits_the_checked_call_once(unlock_rpc, endpoint, body, result) -> None:
    call, submit = unlock_rpc
    call.return_value = result

    response = _make_client().post(f"/v1/accounting/funds/{endpoint}", json=body)

    assert response.status_code == 200
    assert response.json()["submission_id"] == "sub-1"
    submit.assert_awaited_once()
    assert submit.await_args.args[0]["data"] == call.await_args.args[0]["data"]


@pytest.mark.parametrize("reason", ["InvalidLockId", "LockNotExpired"])
def test_single_unlock_returns_revert_without_submitting(unlock_rpc, reason) -> None:
    call, submit = unlock_rpc
    selector = Web3.keccak(text=f"{reason}()")[:4]
    call.side_effect = ContractCustomError(data=Web3.to_hex(selector))

    response = _make_client().post(
        "/v1/accounting/funds/unlock", json={"user_address": BENEFICIARY, "lock_id": 7}
    )

    assert response.status_code == 422
    assert reason in response.json()["detail"]
    submit.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [Web3RPCError("key manager failure"), ValueError("Invalid RPC response")],
)
def test_single_unlock_reports_failed_read_without_submitting(unlock_rpc, error) -> None:
    call, submit = unlock_rpc
    call.side_effect = error

    response = _make_client().post(
        "/v1/accounting/funds/unlock", json={"user_address": BENEFICIARY, "lock_id": 7}
    )

    assert response.status_code == 500
    submit.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        ContractLogicError("execution reverted"),
        ConnectionError("RPC unavailable"),
        Web3RPCError("key manager failure"),
        ValueError("Invalid RPC response"),
    ],
)
def test_unlock_all_fails_closed_when_check_fails(unlock_rpc, error) -> None:
    call, submit = unlock_rpc
    call.side_effect = error

    response = _make_client().post(
        "/v1/accounting/funds/unlock-all-expired", json={"user_address": BENEFICIARY}
    )

    assert response.status_code == 500
    submit.assert_not_called()


def test_withdraw_from_lock_route_wires_to_service(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.withdraw_from_lock = AsyncMock(
        return_value=SubmissionResult(
            submission_id="sub-1", status="submitted", detail="chain_id=84532"
        )
    )
    monkeypatch.setattr(routes, "_service", mock_service)

    fake_token = b"\xab" * 32
    client = _make_private_read_client(token=fake_token)

    response = client.post(
        "/v1/accounting/funds/withdraw-from-lock",
        json={
            "to_address": "0x9876543210987654321098765432109876543210",
            "lock_id": 1,
            "amount": "1000",
            "nonce": "7",
            "signature": "abcd",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["submission_id"] == "sub-1"
    assert body["status"] == "submitted"
    assert body["detail"] == "chain_id=84532"
    call_args = mock_service.withdraw_from_lock.call_args
    called_payload = call_args[0][0]
    called_auth = call_args[0][1]
    assert called_payload["signature"] == "0xabcd"
    assert called_payload["amount"] == 1000
    assert called_payload["nonce"] == 7
    assert called_auth.user_address == BENEFICIARY
    assert called_auth.token == fake_token


def test_withdraw_from_lock_route_rejects_missing_auth(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.withdraw_from_lock = AsyncMock()
    monkeypatch.setattr(routes, "_service", mock_service)

    client = _make_client()
    response = client.post(
        "/v1/accounting/funds/withdraw-from-lock",
        json={
            "to_address": "0x9876543210987654321098765432109876543210",
            "lock_id": 1,
            "amount": "1000",
            "nonce": "7",
            "signature": "abcd",
        },
    )

    assert response.status_code == 401
    mock_service.withdraw_from_lock.assert_not_called()


def test_get_history_route_wires_to_service_with_private_read_auth(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.get_history = AsyncMock(
        return_value={
            "history": [
                {
                    "kind": "deposit",
                    "timestamp": 1710000000,
                    "token_id": "0x" + "11" * 32,
                    "amount": "42",
                    "counterparty": None,
                    "deposit_id": "0x" + "dd" * 32,
                    "chain_id": 84532,
                },
                {
                    "kind": "createLock",
                    "timestamp": 1710000001,
                    "token_id": "0x" + "22" * 32,
                    "amount": "7",
                    "counterparty": "0x1234567890123456789012345678901234567890",
                    "deposit_id": None,
                    "chain_id": 84532,
                },
            ],
            "total": 2,
        }
    )
    monkeypatch.setattr(routes, "_service", mock_service)

    client = _make_private_read_client()
    response = client.get("/v1/accounting/history?offset=-1&limit=2")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["history"] == [
        {
            "kind": "deposit",
            "timestamp": 1710000000,
            "token_id": "0x" + "11" * 32,
            "amount": "42",
            "counterparty": None,
            "deposit_id": "0x" + "dd" * 32,
            "chain_id": 84532,
        },
        {
            "kind": "createLock",
            "timestamp": 1710000001,
            "token_id": "0x" + "22" * 32,
            "amount": "7",
            "counterparty": "0x1234567890123456789012345678901234567890",
            "deposit_id": None,
            "chain_id": 84532,
        },
    ]
    mock_service.get_history.assert_awaited_once_with(-1, 2, b"\x12\x34")


def test_get_history_route_accepts_bearer_jwt(
    monkeypatch, reset_auth_singletons, disable_rofl_keys
) -> None:
    class _JwtService:
        def get_address_from_token(self, token: str) -> str:
            assert token == "jwt-token"
            return BENEFICIARY

    mock_service = MagicMock()
    mock_service.get_history = AsyncMock(return_value={"history": [], "total": 0})
    minted_token = b"\xab\xcd"
    mint_private_read_token = MagicMock(return_value=minted_token)

    monkeypatch.setattr(auth_dependencies, "get_jwt_service", lambda: _JwtService())
    monkeypatch.setattr(routes, "_mint_private_read_token", mint_private_read_token)
    monkeypatch.setattr(routes, "_service", mock_service)

    client = _make_client()
    response = client.get(
        "/v1/accounting/history",
        headers={"Authorization": "Bearer jwt-token"},
    )

    assert response.status_code == 200
    mint_private_read_token.assert_called_once_with(BENEFICIARY)
    mock_service.get_history.assert_awaited_once_with(-1, 50, minted_token)


def test_get_history_route_rejects_limit_above_max(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.get_history = AsyncMock(return_value={"history": [], "total": 0})
    monkeypatch.setattr(routes, "_service", mock_service)

    client = _make_private_read_client()
    response = client.get("/v1/accounting/history?limit=101")

    assert response.status_code == 422
    mock_service.get_history.assert_not_called()


def test_get_history_route_invalid_siwe_token_returns_401(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.get_history = AsyncMock(
        side_effect=ContractCustomError("Unauthorized", data="0x82b42900")
    )
    monkeypatch.setattr(routes, "_service", mock_service)

    client = _make_private_read_client()
    response = client.get("/v1/accounting/history")

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or expired SIWE token"


def test_get_history_route_preserves_empty_pages(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.get_history = AsyncMock(return_value={"history": [], "total": 9})
    monkeypatch.setattr(routes, "_service", mock_service)

    client = _make_private_read_client()
    response = client.get("/v1/accounting/history?offset=9&limit=0")

    assert response.status_code == 200
    assert response.json() == {"history": [], "total": 9}
    mock_service.get_history.assert_awaited_once_with(9, 0, b"\x12\x34")


def test_get_balance_route_passes_token_and_echoes_user(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.get_balance = AsyncMock(
        return_value={
            "token_id": TOKEN_ID_HEX,
            "balance": "7",
            "token_symbol": "TEST",
            "chain_id": "23295",
        }
    )
    monkeypatch.setattr(routes, "_service", mock_service)

    token = b"\xba\x1a"
    client = _make_private_read_client(token=token)
    response = client.get(f"/v1/accounting/balances/{TOKEN_ID_HEX}")

    assert response.status_code == 200
    assert response.json() == {
        "user_address": CHECKSUM_BENEFICIARY,
        "token_id": TOKEN_ID_HEX,
        "balance": "7",
        "token_symbol": "TEST",
        "chain_id": "23295",
    }
    mock_service.get_balance.assert_awaited_once_with(token, TOKEN_ID_HEX)


def test_get_batch_balances_route_passes_token_and_echoes_user(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.get_batch_balances = AsyncMock(
        return_value={
            "balances": [
                {
                    "token_id": TOKEN_ID_HEX,
                    "balance": "7",
                    "token_symbol": "TEST",
                    "chain_id": "23295",
                }
            ],
        }
    )
    monkeypatch.setattr(routes, "_service", mock_service)

    token = b"\xba\x7c"
    client = _make_private_read_client(token=token)
    response = client.post("/v1/accounting/balances/batch", json={"token_ids": [TOKEN_ID_HEX]})

    assert response.status_code == 200
    assert response.json() == {
        "user_address": CHECKSUM_BENEFICIARY,
        "balances": [
            {
                "token_id": TOKEN_ID_HEX,
                "balance": "7",
                "token_symbol": "TEST",
                "chain_id": "23295",
            }
        ],
    }
    mock_service.get_batch_balances.assert_awaited_once_with(token, [TOKEN_ID_HEX])


def test_get_locked_funds_route_passes_token_and_echoes_user(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.get_locked_funds = AsyncMock(
        return_value={
            "service_address": SERVICE_ADDRESS,
            "locks": [
                {
                    "lock_id": 1,
                    "service_address": SERVICE_ADDRESS,
                    "token_id": TOKEN_ID_HEX,
                    "amount": "7",
                    "expiry": 9999999999,
                    "is_expired": False,
                }
            ],
            "total_locked": "7",
        }
    )
    monkeypatch.setattr(routes, "_service", mock_service)

    token = b"\x10\xcc"
    client = _make_private_read_client(token=token)
    response = client.get(f"/v1/accounting/funds/locked?service_address={SERVICE_ADDRESS}")

    assert response.status_code == 200
    assert response.json() == {
        "user_address": CHECKSUM_BENEFICIARY,
        "service_address": SERVICE_ADDRESS,
        "locks": [
            {
                "lock_id": 1,
                "user_address": CHECKSUM_BENEFICIARY,
                "service_address": SERVICE_ADDRESS,
                "token_id": TOKEN_ID_HEX,
                "amount": "7",
                "expiry": 9999999999,
                "is_expired": False,
            }
        ],
        "total_locked": "7",
    }
    mock_service.get_locked_funds.assert_awaited_once_with(token, SERVICE_ADDRESS)


def test_get_expired_locks_route_passes_token_and_echoes_user(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.get_expired_locks = AsyncMock(
        return_value={
            "expired_locks": [
                {
                    "lock_id": 1,
                    "service_address": SERVICE_ADDRESS,
                    "token_id": TOKEN_ID_HEX,
                    "amount": "7",
                    "expiry": 1,
                    "is_expired": True,
                }
            ],
        }
    )
    monkeypatch.setattr(routes, "_service", mock_service)

    token = b"\xee\x11"
    client = _make_private_read_client(token=token)
    response = client.get("/v1/accounting/funds/expired")

    assert response.status_code == 200
    assert response.json() == {
        "user_address": CHECKSUM_BENEFICIARY,
        "expired_locks": [
            {
                "lock_id": 1,
                "user_address": CHECKSUM_BENEFICIARY,
                "service_address": SERVICE_ADDRESS,
                "token_id": TOKEN_ID_HEX,
                "amount": "7",
                "expiry": 1,
                "is_expired": True,
            }
        ],
    }
    mock_service.get_expired_locks.assert_awaited_once_with(token)


def test_get_total_locked_balance_route_passes_token_and_echoes_user(monkeypatch) -> None:
    mock_service = MagicMock()
    mock_service.get_total_locked_balance = AsyncMock(
        return_value={"token_id": TOKEN_ID_HEX, "total_locked": "7"}
    )
    monkeypatch.setattr(routes, "_service", mock_service)

    token = b"\x70\x7a\x01"
    client = _make_private_read_client(token=token)
    response = client.get(f"/v1/accounting/funds/locked/total/{TOKEN_ID_HEX}")

    assert response.status_code == 200
    assert response.json() == {
        "user_address": CHECKSUM_BENEFICIARY,
        "token_id": TOKEN_ID_HEX,
        "total_locked": "7",
    }
    mock_service.get_total_locked_balance.assert_awaited_once_with(token, TOKEN_ID_HEX)


def _siwe_token(monkeypatch, valid_for: int) -> str:
    """A real SIWE token for BENEFICIARY that expires `valid_for` seconds from now."""
    tokens = AuthTokenService()
    tokens._aead = AEAD(b"\x07" * 32)
    monkeypatch.setattr(routes, "get_auth_token_service", lambda: tokens)
    return tokens.create_and_encrypt("localhost", BENEFICIARY, int(time.time()) + valid_for).hex()


def _status_route_mocks(monkeypatch) -> tuple[MagicMock, MagicMock]:
    mock_service = MagicMock()
    mock_service.resolve_address_from_token = AsyncMock(return_value=CHECKSUM_BENEFICIARY)
    monkeypatch.setattr(routes, "_service", mock_service)

    mock_processor = MagicMock(spec=DepositProcessor)
    mock_processor.get_status = AsyncMock(
        return_value={"status": "credited", "deposit_id": DEPOSIT_ID_HEX}
    )
    monkeypatch.setattr(routes, "get_deposit_processor", lambda: mock_processor)
    return mock_service, mock_processor


def test_deposit_status_route_authenticates_siwe_token_without_a_chain_read(monkeypatch) -> None:
    """Clients poll this route, and it only reads the caller's own sweep record."""
    mock_service, mock_processor = _status_route_mocks(monkeypatch)

    response = _make_client().get(
        f"/v1/accounting/deposits/status/{DEPOSIT_ID_HEX}",
        headers={"X-SIWE-Token": _siwe_token(monkeypatch, valid_for=60)},
    )

    assert response.status_code == 200
    mock_service.resolve_address_from_token.assert_not_called()
    mock_processor.get_status.assert_awaited_once_with(DEPOSIT_ID_HEX, CHECKSUM_BENEFICIARY)


def test_deposit_status_route_rejects_expired_or_empty_siwe_token(monkeypatch) -> None:
    _, mock_processor = _status_route_mocks(monkeypatch)

    for token in (_siwe_token(monkeypatch, valid_for=-60), "0x"):
        response = _make_client().get(
            f"/v1/accounting/deposits/status/{DEPOSIT_ID_HEX}",
            headers={"X-SIWE-Token": token},
        )
        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid or expired SIWE token"
    mock_processor.get_status.assert_not_called()


def _status_processor(monkeypatch, tmp_path) -> SweepEngine:
    """A real processor with no sweep records."""
    accounting = MagicMock()
    engine = SweepEngine(accounting_service=accounting, chain_rpc_urls={}, state_dir=str(tmp_path))
    processor = DepositProcessor(sweep_engine=engine, accounting_service=accounting)
    monkeypatch.setattr(routes, "get_deposit_processor", lambda: processor)
    return engine


@pytest.mark.parametrize(
    "verdicts, status, amount",
    [
        (["clean"], "credited", "1"),
        ([None], "credited", "1"),
        (["flagged"], "error", None),
        (["review"], "error", None),
        (["clean", "flagged", "clean"], "credited", "101"),
    ],
)
def test_deposit_status_of_a_finished_deposit(
    monkeypatch, tmp_path, verdicts, status, amount
) -> None:
    """With no local record, the kept txes tell the status: an error only if none passed KYT,
    and the amount counts only those that did. A tx without a verdict was credited before KYT."""
    engine = _status_processor(monkeypatch, tmp_path)
    incoming_txes = [
        {
            "tx_hash": "0x" + f"{i:02x}" * 32,
            "from_address": "0x" + "cd" * 20,
            "amount": 10**i,
            "block": 7,
            "kyt": kyt,
        }
        for i, kyt in enumerate(verdicts)
    ]
    finished = SweepRecord(
        deposit_address="0x" + "aa" * 20,
        chain_id=84532,
        state=SweepState.SWEEP_PREPARED,
        beneficiary=BENEFICIARY,
        chain_type="evm",
        version=0,
        token_id_hex=TOKEN_ID_HEX,
        deposit_id_hex=DEPOSIT_ID_HEX,
        incoming_txes=incoming_txes,
        created_at=1700000000.75,
    )
    engine._save_deposits(finished)

    client = _make_authed_client(monkeypatch)
    response = client.get(f"/v1/accounting/deposits/status/{DEPOSIT_ID_HEX}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == status
    assert body["deposit_id"] == DEPOSIT_ID_HEX
    assert body["token_id"] == TOKEN_ID_HEX
    assert body["amount"] == amount
    assert body["timestamp"] == 1700000000
    assert body["incoming_txes"] == [{**t, "amount": str(t["amount"])} for t in incoming_txes]
    engine._save_record(finished)  # crash between saving the deposit and deleting the record
    assert client.get("/v1/accounting/deposits").json() == [body]


def test_deposit_status_hides_another_users_credit(monkeypatch, tmp_path) -> None:
    """Deposit ids are public in the credit event: another user's credited deposit is a 404."""
    engine = _status_processor(monkeypatch, tmp_path)
    credited = SweepRecord(
        deposit_address="0x" + "aa" * 20,
        chain_id=84532,
        state=SweepState.SWEEP_PREPARED,
        beneficiary="0x" + "ee" * 20,
        chain_type="evm",
        version=0,
        token_id_hex=TOKEN_ID_HEX,
        deposit_id_hex=DEPOSIT_ID_HEX,
        incoming_txes=[],
    )
    engine._save_deposits(credited)

    client = _make_authed_client(monkeypatch)
    assert client.get(f"/v1/accounting/deposits/status/{DEPOSIT_ID_HEX}").status_code == 404
    assert client.get(f"/v1/accounting/deposits/status/{'0x' + '07' * 32}").status_code == 404


@pytest.mark.parametrize(
    "funded",
    [
        [("0x" + "aa" * 20, TOKEN_ID_HEX), ("0x" + "bb" * 20, TOKEN_ID_HEX)],
        [("0x" + "aa" * 20, TOKEN_ID_HEX), ("0x" + "aa" * 20, "0x" + "22" * 32)],
    ],
    ids=["two deposit addresses", "two tokens to one address"],
)
def test_deposit_statuses_by_tx_list_every_deposit_of_the_caller_the_tx_funded(
    monkeypatch, tmp_path, funded
) -> None:
    """One tx funds two deposits of the caller and one of another user: the caller gets the
    status of both of theirs once each, even when a credited one's record is still on disk
    (then it still reads as in flight), and status takes a deposit id only."""
    engine = _status_processor(monkeypatch, tmp_path)
    incoming_tx = {
        "tx_hash": "0x" + "ab" * 32,
        "from_address": "0x" + "cd" * 20,
        "amount": 50000000,
        "block": 7,
    }
    deposits = [
        (deposit_address, token_id_hex, BENEFICIARY, "0x" + f"{n:02x}" * 32)
        for n, (deposit_address, token_id_hex) in enumerate(funded, start=1)
    ] + [("0x" + "cc" * 20, TOKEN_ID_HEX, "0x" + "ee" * 20, "0x" + "03" * 32)]
    for deposit_address, token_id_hex, beneficiary, deposit_id_hex in deposits:
        credited = SweepRecord(
            deposit_address=deposit_address,
            chain_id=84532,
            state=SweepState.SWEEP_PREPARED,
            beneficiary=beneficiary,
            chain_type="evm",
            version=0,
            token_id_hex=token_id_hex,
            deposit_id_hex=deposit_id_hex,
            incoming_txes=[incoming_tx],
        )
        engine._save_deposits(credited)
        if deposit_id_hex == "0x" + "01" * 32:
            engine._save_record(credited)  # a credit that stopped before deleting its record

    # None of the caller's lookups should open an unrelated beneficiary's file.
    (tmp_path / ("ff" * 20)).mkdir()
    (tmp_path / ("ff" * 20) / f"deposits_{'11' * 32}.json").write_text("invalid JSON")
    client = _make_authed_client(monkeypatch)
    history = client.get("/v1/accounting/deposits").json()
    assert sorted((d["deposit_id"], d["token_id"]) for d in history) == [
        (deposit_id, token) for _, token, owner, deposit_id in deposits if owner == BENEFICIARY
    ]
    second_id = deposits[1][3]
    assert client.get(f"/v1/accounting/deposits/status/{second_id}").json()["status"] == "credited"
    response = client.get(f"/v1/accounting/deposits/status-by-tx/{incoming_tx['tx_hash']}")

    assert response.status_code == 200
    statuses = response.json()
    assert all(item["deposit_id"] == deposit_id for deposit_id, item in statuses.items())
    assert {deposit_id: item["status"] for deposit_id, item in statuses.items()} == {
        "0x" + "01" * 32: "credited",  # though its record is still on disk
        "0x" + "02" * 32: "credited",
    }
    credited = statuses["0x" + "02" * 32]
    assert credited["token_id"] == funded[1][1]  # which asset it was, though its record is gone
    assert statuses["0x" + "01" * 32]["token_id"] == funded[0][1]
    assert credited["amount"] == "50000000"
    assert credited["incoming_txes"] == [{**incoming_tx, "amount": "50000000", "kyt": None}]
    response = client.get(f"/v1/accounting/deposits/status/{incoming_tx['tx_hash']}")
    assert response.status_code == 404


def test_deposits_lists_only_the_callers_active_deposits(monkeypatch, tmp_path) -> None:
    engine = _status_processor(monkeypatch, tmp_path)
    tx = {
        "tx_hash": "0x" + "ab" * 32,
        "from_address": "0x" + "cd" * 20,
        "amount": 5,
        "block": 7,
        "kyt": "pending",
    }
    for n, beneficiary in enumerate([BENEFICIARY, "0x" + "ee" * 20], start=1):
        record = SweepRecord(
            deposit_address="0x" + f"{n:02x}" * 20,
            chain_id=84532,
            state=SweepState.SCHEDULED,
            beneficiary=beneficiary,
            chain_type="evm",
            version=0,
            token_id_hex=TOKEN_ID_HEX,
            deposit_id_hex="0x" + f"{n:02x}" * 32,
            incoming_txes=[tx],
            created_at=1700000000.75,
        )
        engine._save_record(record)
        if n == 2:
            engine._save_deposits(record)

    url = "/v1/accounting/deposits"
    client = _make_client()
    assert client.get(url).status_code == 401
    response = client.get(url, headers={"X-SIWE-Token": _siwe_token(monkeypatch, valid_for=60)})
    assert response.headers["cache-control"] == "no-store"
    (deposit,) = response.json()
    assert deposit["status"] == "pending"
    assert deposit["deposit_id"] == "0x" + "01" * 32
    assert deposit["timestamp"] == 1700000000
    assert deposit["incoming_txes"] == [{**tx, "amount": "5"}]
    other_users = client.get(
        f"/v1/accounting/deposits/status/{'0x' + '02' * 32}",
        headers={"X-SIWE-Token": _siwe_token(monkeypatch, valid_for=60)},
    )
    assert other_users.status_code == 404


def test_each_credited_deposit_of_a_shared_tx_reports_its_own_token(monkeypatch, tmp_path) -> None:
    """One tx funds deposits of several tokens, addresses and users. Each credited deposit,
    found by the shared tx or by its own id, reports its own token, never one
    of another deposit that shares the tx, and nothing of another user's shows."""
    engine = _status_processor(monkeypatch, tmp_path)
    native, usdc, link = TOKEN_ID_HEX, "0x" + "22" * 32, "0x" + "33" * 32
    address_1, address_2, other_users_address = ("0x" + c * 20 for c in ("a1", "a2", "b1"))
    shared = {
        "tx_hash": "0x" + "ab" * 32,
        "from_address": "0x" + "cd" * 20,
        "amount": 50,
        "block": 7,
    }
    only_usdc = {**shared, "tx_hash": "0x" + "ef" * 32, "amount": 5, "block": 8}
    other_user = "0x" + "ee" * 20
    deposits = {
        "0x" + "01" * 32: (BENEFICIARY, address_1, native, [shared]),
        "0x" + "02" * 32: (BENEFICIARY, address_1, usdc, [shared, only_usdc]),  # same address
        "0x" + "03" * 32: (BENEFICIARY, address_2, link, [shared]),  # another address of theirs
        "0x" + "04" * 32: (other_user, other_users_address, native, [shared]),  # another user's
    }
    for deposit_id, (beneficiary, address, token, txes) in deposits.items():
        credited = SweepRecord(
            deposit_address=address,
            chain_id=84532,
            state=SweepState.SWEEP_PREPARED,
            beneficiary=beneficiary,
            chain_type="evm",
            version=0,
            token_id_hex=token,
            deposit_id_hex=deposit_id,
            incoming_txes=txes,
        )
        engine._save_deposits(credited)

    client = _make_authed_client(monkeypatch)
    by_tx = client.get(f"/v1/accounting/deposits/status-by-tx/{shared['tx_hash']}").json()
    assert {deposit_id: item["token_id"] for deposit_id, item in by_tx.items()} == {
        "0x" + "01" * 32: native,
        "0x" + "02" * 32: usdc,
        "0x" + "03" * 32: link,
    }
    assert all(item["status"] == "credited" for item in by_tx.values())
    only_usdc_tx = client.get(f"/v1/accounting/deposits/status-by-tx/{only_usdc['tx_hash']}").json()
    assert {i: item["token_id"] for i, item in only_usdc_tx.items()} == {"0x" + "02" * 32: usdc}
    for deposit_id, (beneficiary, _, token, _) in deposits.items():
        response = client.get(f"/v1/accounting/deposits/status/{deposit_id}")
        if beneficiary == BENEFICIARY:
            assert response.json()["token_id"] == token
        else:
            assert response.status_code == 404


def test_deposit_statuses_by_tx_of_an_unknown_tx_is_an_empty_dict(monkeypatch, tmp_path) -> None:
    """A tx nothing has claimed yet (it may not be final) is not an error."""
    _status_processor(monkeypatch, tmp_path)

    client = _make_authed_client(monkeypatch)
    response = client.get(f"/v1/accounting/deposits/status-by-tx/{'0x' + 'ab' * 32}")

    assert response.status_code == 200
    assert response.json() == {}


def test_deposit_statuses_by_tx_requires_authentication(monkeypatch, tmp_path) -> None:
    _status_processor(monkeypatch, tmp_path)

    response = _make_client().get(f"/v1/accounting/deposits/status-by-tx/{'0x' + 'ab' * 32}")

    assert response.status_code == 401


def test_deposit_status_pending_in_memory(monkeypatch) -> None:
    """When a sweep record exists in memory, return pending."""
    mock_processor = MagicMock(spec=DepositProcessor)
    mock_processor.get_status = AsyncMock(
        return_value={
            "status": "pending",
            "deposit_id": DEPOSIT_ID_HEX,
            "amount": "50000000",
            "token_address": "0x" + "cc" * 20,
        }
    )
    monkeypatch.setattr(routes, "get_deposit_processor", lambda: mock_processor)

    client = _make_authed_client(monkeypatch)
    response = client.get(f"/v1/accounting/deposits/status/{DEPOSIT_ID_HEX}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending"
    assert body["amount"] == "50000000"


def test_deposit_status_reports_confirmations_while_the_sweep_awaits_finality(
    monkeypatch, tmp_path
) -> None:
    """While the sweep tx waits for finality, status shows how deep it is as the chain advances."""
    engine = SweepEngine(
        accounting_service=MagicMock(),
        chain_rpc_urls={84532: "http://rpc.invalid"},
        state_dir=str(tmp_path),
    )
    engine._save_record(
        SweepRecord(
            deposit_address="0x" + "aa" * 20,
            chain_id=84532,
            state=SweepState.SWEEP_PREPARED,
            beneficiary=BENEFICIARY,
            chain_type="evm",
            version=0,
            token_id_hex=TOKEN_ID_HEX,
            deposit_id_hex=DEPOSIT_ID_HEX,
            sweep_tx_hash="0x" + "ee" * 32,
            sweep_block_number=100,  # saved while the sweep waits for finality
        )
    )
    w3 = AsyncMock()
    monkeypatch.setattr(engine, "_get_web3", lambda chain_id: w3)
    processor = DepositProcessor(sweep_engine=engine, accounting_service=MagicMock())
    monkeypatch.setattr(routes, "get_deposit_processor", lambda: processor)
    client = _make_authed_client(monkeypatch)

    finality = []
    for head in (160, 200):
        w3.eth.get_block_number = AsyncMock(return_value=head)
        engine._latest_block_number_cache.clear()  # the chain head is cached for a couple of seconds
        body = client.get(f"/v1/accounting/deposits/status/{DEPOSIT_ID_HEX}").json()
        assert body["status"] == "pending"
        finality.append(body["finality"])
        assert client.get("/v1/accounting/deposits").json() == [body]

    assert finality == [
        {"confirmations": 60, "required": 250},  # Base Sepolia needs 250
        {"confirmations": 100, "required": 250},
    ]


def test_deposit_status_not_found(monkeypatch, tmp_path) -> None:
    """Neither an unfinished nor a finished deposit: 404."""
    _status_processor(monkeypatch, tmp_path)

    client = _make_authed_client(monkeypatch)
    response = client.get(f"/v1/accounting/deposits/status/{DEPOSIT_ID_HEX}")

    assert response.status_code == 404


def _deposit_address_body(monkeypatch, chain_rpc_urls, token_infos=None) -> dict:
    """POST /deposits/address with the given verified chains and minimums."""
    mock_service = MagicMock()
    mock_service.get_deposit_address = AsyncMock(return_value="0x" + "aa" * 20)
    monkeypatch.setattr(routes, "_service", mock_service)

    fake_settings = MagicMock()
    fake_settings.chain_rpc_urls = chain_rpc_urls
    fake_settings.token_infos = token_infos or {}
    monkeypatch.setattr(routes, "load_settings", lambda: fake_settings)

    client = _make_private_read_client(token=b"\xab" * 32)
    response = client.post(
        "/v1/accounting/deposits/address",
        json={"chain_type": "evm", "version": 0},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_get_deposit_address_returns_minimums_per_token(monkeypatch) -> None:
    """Clients gate deposits on the per-token minimums; unlisted tokens have none."""
    body = _deposit_address_body(
        monkeypatch,
        chain_rpc_urls={84532: "https://base-sepolia.g.alchemy.com/v2/test"},
        token_infos={
            "0x" + "11" * 32: {"min_deposit": 1_000_000},
            "0x" + "22" * 32: {"min_deposit": 2_000},
            "0x" + "33" * 32: {"min_deposit": 0},
        },
    )
    assert body["deposit_address"] == "0x" + "aa" * 20
    assert body["min_deposit"] == {"0x" + "11" * 32: "1000000", "0x" + "22" * 32: "2000"}


def test_get_deposit_address_omits_chain_without_verified_rpc(monkeypatch) -> None:
    """A chain with no verified RPC gets no confirmation depth."""
    body = _deposit_address_body(
        monkeypatch, chain_rpc_urls={84532: "https://base-sepolia.g.alchemy.com/v2/test"}
    )
    assert set(body["finality_depth"]) == {"84532"}
    assert body["finality_depth"]["84532"] == get_finality_depth(84532)


@pytest.mark.parametrize(
    "path, method, body",
    [
        (
            "lock",
            "lock_funds",
            {
                "service_address": SERVICE_ADDRESS,
                "token_id": "0x" + "aa" * 32,
                "amount": "1000",
                "expiry": 9999999999,
            },
        ),
        ("modify-lock", "modify_lock", {"lock_id": 1, "amount": "0", "new_expiry": 9999999999}),
        (
            "transfer",
            "transfer_funds",
            {"to_address": BENEFICIARY, "token_id": "0x" + "aa" * 32, "amount": "1000"},
        ),
        (
            "transfer-locked",
            "transfer_locked_funds",
            {
                "user_address": BENEFICIARY,
                "lock_id": 1,
                "to_address": BENEFICIARY,
                "amount": "1000",
                "service_address": SERVICE_ADDRESS,
            },
        ),
    ],
)
def test_signed_write_route_maps_unknown_outcome_to_409(monkeypatch, path, method, body) -> None:
    mock_service = MagicMock()
    setattr(
        mock_service,
        method,
        AsyncMock(
            side_effect=SubmissionOutcomeUnknownError("submitted and its outcome is unknown")
        ),
    )
    monkeypatch.setattr(routes, "_service", mock_service)
    _set_limit_exempt_accounts(monkeypatch, ())
    monkeypatch.setattr(routes, "get_auth_rate_limiter", lambda: _RecordingRateLimiter())

    response = _make_transfer_client().post(
        f"/v1/accounting/funds/{path}", json={**body, "nonce": 0, "signature": "0xabcd"}
    )

    assert response.status_code == 409
    assert "outcome is unknown" in response.json()["detail"]


TRANSFER_BODY = {
    "to_address": "0x9876543210987654321098765432109876543210",
    "token_id": TOKEN_ID_HEX,
    "amount": "1000",
    "nonce": 3,
    "signature": "abcd",
}


class _RecordingRateLimiter:
    def __init__(self, retry_after: int | None = None) -> None:
        self.retry_after = retry_after
        self.calls: list[dict[str, object]] = []

    def hit(self, **kwargs) -> int | None:
        self.calls.append(kwargs)
        return self.retry_after


def _mock_transfer_service(monkeypatch) -> MagicMock:
    mock_service = MagicMock()
    mock_service.transfer_funds = AsyncMock(
        return_value=SubmissionResult(submission_id="sub-1", status="submitted")
    )
    monkeypatch.setattr(routes, "_service", mock_service)
    return mock_service


def _set_limit_exempt_accounts(monkeypatch, exempt: tuple[str, ...]) -> None:
    fake_settings = MagicMock()
    fake_settings.limit_exempt_accounts = exempt
    monkeypatch.setattr(routes, "load_settings", lambda: fake_settings)


def test_transfer_route_rejects_missing_auth(monkeypatch) -> None:
    mock_service = _mock_transfer_service(monkeypatch)

    response = _make_client().post("/v1/accounting/funds/transfer", json=TRANSFER_BODY)

    assert response.status_code == 401
    mock_service.transfer_funds.assert_not_called()


def test_transfer_route_rate_limits_per_caller(monkeypatch) -> None:
    mock_service = _mock_transfer_service(monkeypatch)
    _set_limit_exempt_accounts(monkeypatch, ())
    limiter = _RecordingRateLimiter()
    monkeypatch.setattr(routes, "get_auth_rate_limiter", lambda: limiter)

    response = _make_transfer_client().post("/v1/accounting/funds/transfer", json=TRANSFER_BODY)

    assert response.status_code == 200
    assert [(call["limit"], call["window_seconds"]) for call in limiter.calls] == list(
        routes._TRANSFER_RATE_LIMITS
    )
    assert {call["key"] for call in limiter.calls} == {BENEFICIARY}
    mock_service.transfer_funds.assert_awaited_once()


def test_transfer_route_returns_429_over_the_limit(monkeypatch) -> None:
    mock_service = _mock_transfer_service(monkeypatch)
    _set_limit_exempt_accounts(monkeypatch, ())
    monkeypatch.setattr(routes, "get_auth_rate_limiter", lambda: _RecordingRateLimiter(30))

    response = _make_transfer_client().post("/v1/accounting/funds/transfer", json=TRANSFER_BODY)

    assert response.status_code == 429
    assert response.headers["retry-after"] == "30"
    mock_service.transfer_funds.assert_not_called()


def test_transfer_route_skips_rate_limit_for_exempt_caller(monkeypatch) -> None:
    mock_service = _mock_transfer_service(monkeypatch)
    _set_limit_exempt_accounts(monkeypatch, (CHECKSUM_BENEFICIARY,))
    limiter = _RecordingRateLimiter(30)
    monkeypatch.setattr(routes, "get_auth_rate_limiter", lambda: limiter)

    response = _make_transfer_client().post("/v1/accounting/funds/transfer", json=TRANSFER_BODY)

    assert response.status_code == 200
    assert limiter.calls == []
    mock_service.transfer_funds.assert_awaited_once()
