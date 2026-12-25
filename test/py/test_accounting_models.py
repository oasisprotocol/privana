"""Tests for accounting request/response models."""

import pytest
from pydantic import ValidationError

from src.models.accounting import (
    CreateOnRampSessionRequest,
    LockFundsRequest,
    WithdrawalRequest,
    WithdrawFromLockRequest,
)


@pytest.mark.parametrize("amount", [None, 1, 12.5])
def test_onramp_quote_default_accepts_optional_positive_numbers(amount) -> None:
    model = CreateOnRampSessionRequest(transaction_id="intent", default_crypto_amount=amount)

    assert model.default_crypto_amount == amount
    assert CreateOnRampSessionRequest(transaction_id="intent").default_crypto_amount is None


@pytest.mark.parametrize(
    "amount", [True, False, "12.5", "", 0, -1, float("inf"), float("-inf"), float("nan")]
)
def test_onramp_quote_default_rejects_nonpositive_nonfinite_and_coerced_values(amount) -> None:
    with pytest.raises(ValidationError):
        CreateOnRampSessionRequest(transaction_id="intent", default_crypto_amount=amount)


@pytest.mark.parametrize(
    "model, field, other_fields",
    [
        (
            LockFundsRequest,
            "expiry",
            {"service_address": "0x" + "11" * 20, "token_id": "0xdeadbeef", "nonce": 0},
        ),
        (WithdrawalRequest, "nonce", {"token_id": "0xdeadbeef"}),
        (WithdrawFromLockRequest, "nonce", {"to_address": "0x" + "11" * 20, "lock_id": 1}),
    ],
)
def test_rejects_oversized_expiry_and_nonces(model, field, other_fields) -> None:
    with pytest.raises(ValidationError) as exc:
        model.model_validate({**other_fields, "amount": 1, "signature": "abcd", field: 2**256})
    assert exc.value.errors()[0]["loc"] == (field,)


def test_withdraw_from_lock_request_parses_amount_and_normalizes_signature() -> None:
    model = WithdrawFromLockRequest(
        to_address="0x9876543210987654321098765432109876543210",
        lock_id=1,
        amount="1e3",
        nonce="2",
        signature="ABCD",
    )

    assert model.amount == 1000
    assert model.nonce == 2
    assert model.signature == "0xabcd"
