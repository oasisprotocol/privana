"""Shared pytest fixtures for auth tests."""

import asyncio
import os
import tempfile
from types import SimpleNamespace

# src.config runs load_dotenv() at import, which would pull in a developer's
# untracked .env and make results depend on the machine. Block it so every run
# sees what CI sees: the process environment plus .env.localnet.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
# The Accounting service opens its store at import, and /data exists only in the container.
os.environ["ACCOUNTING_STATE_DIR"] = tempfile.mkdtemp()

import pytest
from dotenv import dotenv_values

import src.auth.auth_token_keys as auth_token_keys
import src.auth.auth_token_service as auth_token_service
import src.auth.jwt_keys as jwt_keys
import src.auth.jwt_service as jwt_service
import src.auth.rate_limiter as rate_limiter
import src.auth.token_store as token_store
import src.clients.kyt as kyt
import src.config
import src.services.onramp_intent as onramp_intent
import src.services.rpc_identity as rpc_identity

# load_dotenv is disabled above; dotenv_values is not. Process env still wins.
for _key, _value in dotenv_values(".env.localnet").items():
    if _value is not None:
        os.environ.setdefault(_key, _value)


def _run_async(coro):
    """Run an async coroutine in sync context."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # If there's already a running loop, create a task
        return asyncio.ensure_future(coro)
    else:
        # Create new event loop for sync context
        return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture(autouse=True)
def reset_rpc_identity():
    """Drop the process-wide verified-RPC set between tests.

    A test that runs the identity check would otherwise leave every later test
    serving only the chains that test verified. The check itself is a startup
    step: tests that never run it opt into the pre-check fallback, so a service
    built with an injected mapping still resolves it.
    """
    rpc_identity.reset_verified_chain_rpc_urls()
    rpc_identity.allow_unverified_urls()
    yield
    rpc_identity.reset_verified_chain_rpc_urls()


@pytest.fixture
def reset_auth_singletons(monkeypatch, tmp_path):
    """Reset auth singletons so tests remain isolated."""
    jwt_keys._jwt_key_manager_instance = None
    jwt_service._jwt_service_instance = None
    token_store._token_store_instance = None
    auth_token_keys._auth_token_key_manager_instance = None
    auth_token_service._auth_token_service_instance = None
    onramp_intent._onramp_intent_key_manager_instance = None
    if rate_limiter._auth_rate_limiter_instance is not None:
        rate_limiter._auth_rate_limiter_instance.close()
    rate_limiter._auth_rate_limiter_instance = None
    src.config._settings = None

    # Use temp directory for token storage in tests
    monkeypatch.setenv("AUTH_TOKEN_STORAGE_DIR", str(tmp_path / "auth_tokens"))
    # Set SIWE domain allow-list for tests
    monkeypatch.setenv("SIWE_DOMAINS", "localhost:5173")

    yield

    jwt_keys._jwt_key_manager_instance = None
    jwt_service._jwt_service_instance = None
    token_store._token_store_instance = None
    auth_token_keys._auth_token_key_manager_instance = None
    auth_token_service._auth_token_service_instance = None
    onramp_intent._onramp_intent_key_manager_instance = None
    if rate_limiter._auth_rate_limiter_instance is not None:
        rate_limiter._auth_rate_limiter_instance.close()
    rate_limiter._auth_rate_limiter_instance = None
    src.config._settings = None


# TODO: Remove this fixture when Sapphire localnet e2e tests are available.
# Tests should run against a real Sapphire environment instead.
@pytest.fixture
def disable_rofl_keys(monkeypatch):
    """Disable ROFL keys for testing and initialize key managers."""
    monkeypatch.setenv("DISABLE_ROFL_KEYS", "1")

    # Initialize JWT key manager (required before JWTService can be used)
    jwt_key_manager = jwt_keys.get_jwt_key_manager()
    _run_async(jwt_key_manager.initialize(use_rofl=False))

    # Initialize AuthToken key manager
    auth_key_manager = auth_token_keys.get_auth_token_key_manager()
    _run_async(auth_key_manager.initialize(use_rofl=False))

    # Initialize provider-neutral on-ramp intent keys
    intent_key_manager = onramp_intent.get_onramp_intent_key_manager()
    _run_async(intent_key_manager.initialize(use_rofl=False))


@pytest.fixture(autouse=True)
def kyt_provider(monkeypatch):
    """The KYT service in tests: a tx is clean unless ``verdicts`` maps its hash to another
    verdict, or to an error the call raises. ``asked`` lists the tx hashes asked about."""
    provider = SimpleNamespace(verdicts={}, asked=[])

    async def screen(_chain_id, _token_address, _beneficiary, txes):
        provider.asked.extend(t["tx_hash"] for t in txes)
        verdicts = {
            t["tx_hash"]: provider.verdicts.get(t["tx_hash"], kyt.KytVerdict.CLEAN) for t in txes
        }
        verdicts = {h: v for h, v in verdicts.items() if v is not None}  # None: left out
        for verdict in verdicts.values():
            if isinstance(verdict, Exception):
                raise verdict
        return verdicts

    monkeypatch.setattr(kyt, "screen", screen)
    return provider
