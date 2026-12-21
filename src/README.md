# Accounting Module — Python Service

Python orchestration layer for the Accounting Module. Runs as a FastAPI app inside a ROFL TEE, verifies cross-chain deposits, manages a sweep state machine for moving funds from per-user deposit addresses to the encumbered wallet, and resolves user withdrawals to broadcastable signed transactions.

## Where to Find What

| Topic | Location |
|------|----------|
| HTTP API endpoints (request/response shapes, auth) | [`docs/api-reference.md`](../docs/api-reference.md) |
| Solidity contracts, deployment, on-chain flows | [`solidity/README.md`](../solidity/README.md) |
| **Service internals — this file** | continue below |

## Module Layout

```
src/
├── main.py                    # FastAPI app + lifespan startup/shutdown
├── api/                       # HTTP route handlers
│   ├── routes.py              #   Deposits, locks, transfers, withdrawals
│   └── auth_routes.py         #   SIWE login, OAuth-style code/token exchange
├── services/                  # Business logic
│   ├── deposit_processor.py   #   Orchestrates sweep → credit
│   ├── sweep_engine.py        #   Per-deposit state machine, persistence, recovery
│   ├── gas_tank.py            #   Per-chain gas funder (batched rounds)
│   ├── withdrawal_processor.py#   Polls Sapphire, resolves, broadcasts
│   ├── accounting_contract.py #   Sapphire client (ROFL or direct-key path)
│   ├── onramp_intent.py       #   Signed intent codec + ROFL-derived key ring
│   ├── onramp.py              #   MoonPay adapter
│   ├── transak.py             #   Bounded Transak token/session/order adapter
│   ├── rofl_signer_bootstrap.py # Publish roflSignerAddress at startup
│   ├── gas_price_bootstrap.py #   Sync per-chain gas prices at startup
│   ├── token_info_bootstrap.py #  Register configured tokens at startup
│   ├── l2_fee_estimator.py    #   OP-stack / Arbitrum L1-data-fee estimation
│   └── cache.py               #   Lightweight in-memory caches
├── clients/
│   └── rofl.py                # ROFL appd client (sign tx, fetch keypairs)
├── auth/                      # SIWE + OAuth-style auth machinery
│   ├── siwe_service.py        #   SIWE message verification
│   ├── jwt_service.py         #   JWT issuance/validation
│   ├── auth_token_service.py  #   Encrypted SIWE token via AccountingSiweAuth
│   ├── jwt_keys.py            #   ROFL-derived JWT key manager
│   ├── auth_token_keys.py     #   ROFL-derived AuthToken key manager
│   ├── client_registry.py     #   Allowed OAuth clients
│   ├── code_store.py / token_store.py / pkce.py / rate_limiter.py
│   └── ...
├── config/
│   ├── __init__.py            # Settings dataclass + env loading
│   └── chain_config.py        # Per-chain finality, min-deposit, gas-funding
├── models/                    # Pydantic request/response types
├── crypto/
│   └── deoxysii.py            # Sapphire AuthToken decryption helper
├── abi/                       # Contract ABIs (generated)
├── static/                    # Landing-page assets
└── templates/                 # FastAPI HTML templates (landing, authorize)
```

## Service Flows

### Deposit Flow

Triggered by `POST /deposits/check`. The processor returns within ~2-3 s with the in-flight deposits as a list of pending statuses with their `deposit_id` (empty when there is none); the actual sweep continues in a background task. Clients poll `GET /deposits/status/{deposit_id}`.

Every asset is claimed by transfer (the request names a registered `token_id`, which fixes the source chain and the asset; without one every configured token is checked in parallel). `claim_balance` lists the transfers of the asset to the deposit address with `alchemy_getAssetTransfers`, from the block after the last credited sweep up to `finality_depth` blocks below the head, leaving out the gas tank's funding and any transfer below the minimum deposit (exempt accounts aside) or of native dust, which stays at the address for an emergency withdraw, and saves the rest with their sum as the amount on a `SCHEDULED` record with a random `deposit_id`. Any transfer of the asset out of the address in that range other than our sweeps (and not of 0, as an ERC20 sweep also shows up in native transfers) is an emergency withdraw: the transfers up to its block count as withdrawn and are left out, so a sweep never moves funds held at the address in their place. If the rest still add up to more than the balance at that block, nothing is claimed. Before any gas is funded, each saved transfer gets a verdict from the KYT service (`src/clients/kyt.py`): `clean` ones are swept and credited and the amount becomes their sum, `flagged` and `review` ones stay at the address for an emergency withdraw. The service answers at once with what it has decided; a transfer it is still deciding is `pending` and asked about again on the next pass (as are all of them when the service can't be reached). As soon as one transfer is clean, the clean ones are swept; once they are credited, the pending ones are saved as a deposit of their own, which recovery drives like any other. While none is clean and one is pending, the deposit waits, and a claim meanwhile adds the transfers that came since to it, under the same deposit id. When none is clean and none pending, the deposit ends without a sweep and the next claim starts after its transfers. The nonce is not fixed when the sweep is scheduled: the sweep takes it when it signs, under the address lock, which it holds until its sweep transaction is mined. It signs only when the address's nonce is the same at the head and `finality_depth` blocks below it, so every transaction the address sent is old enough for `alchemy_getAssetTransfers` to list; it then runs the withdraw check again from the claim's last block to the head, and a withdraw since the claim drops the record so the next claim starts over. Sweeps of one address so follow each other `finality_depth` blocks apart. At most one unfinished sweep per (address, asset) exists, so a repeated claim reports the one in flight (or `busy` while another sweep of the address is being funded, signed or mined). The credit waits until the sweep transaction is `finality_depth` blocks deep, so neither a reorged deposit nor a reorged sweep is ever credited; that wait runs without the address lock, so another asset at the address can be claimed and funded meanwhile. Native sweeps are paid for by the operator: the record saves the funded amount (the sum of its mined funding rounds, capped per deposit), and the leftover stays at the address, never credited. Once a sweep is credited, the last block it covered and its tx hash are saved per (address, asset), so the next claim starts after it and no transfer is swept twice.

```
Client                       DepositProcessor              SweepEngine                Sapphire
  │                                 │                          │                         │
  │── /deposits/check ─────────────▶│                          │                         │
  │  (token_id, siwe)               │                          │                         │
  │                                 │── claim_balance ────────▶│ (balance,               │
  │                                 │                          │  random deposit_id,     │
  │                                 │                          │  saved as SCHEDULED)    │
  │◀── {pending, deposit_id} ───────│                          │                         │
  │                                 │── sweep ────────────────▶│                         │
  │                                 │                          │── sweep (state machine) │
  │                                 │                          │── creditDeposit ───────▶│
  │                                 │                          │                         │
  │── /deposits/status/{id} ───────▶│ (returns "credited" once on-chain, else "pending") │
```

Key files: `services/deposit_processor.py`, `services/sweep_engine.py`.

### On-Ramp Flow

`ONRAMP_PROVIDER` selects either MoonPay or Transak for new launches. Both providers are thin correlation adapters around the same signed intent and deposit authority:

1. `POST /onramp/intent` binds the authenticated user, freshly derived deposit address, registered token, chain, provider, and asset.
2. MoonPay uses `POST /onramp/sign-url`; Transak uses backend-only `POST /onramp/session` with the real client IP, sourced either from a trusted proxy-owned header (`header` mode) or from an edge-signed attestation the request carries (`attested` mode); see `TRANSAK_CLIENT_IP_MODE`. The browser must preserve `Referer` when it opens the returned opaque URL—never use `noreferrer` or `no-referrer`.
3. `GET /onramp/pending` performs bounded provider reads and returns only strictly admitted completed orders with an on-chain transaction hash.
4. The client claims the token with `/deposits/check`; only the existing sweep → ROFL credit path changes balances.

Recovery is stateless. The selected provider supplies wallet bootstrap, while explicitly supplied signed intents dispatch exact recovery to their encoded provider. Transak Partner Access Tokens are cached in memory using returned `expiresAt`, refreshed single-flight, and retried once only after an explicit `401`. Webhooks are verified, redacted observability signals and never create local order state or credit.

Key files: `services/onramp_intent.py`, `services/onramp.py`, `services/transak.py`, `api/routes.py`.

### Sweep State Machine

```
 (no record) ──▶ SCHEDULED ──▶ GAS_FUNDED ──▶ SWEEP_PREPARED ──▶ SWEPT ──▶ creditDeposit ──▶ record deleted
                     │              ▲
                     └──────────────┘
                (funded amount covers the fee: skip funding)
```

Concurrency:
- One `asyncio.Lock` per `(deposit_address, chain_id)`, held from gas funding until the sweep transaction is mined: concurrent claims and recovery passes for the same address queue, and the next sweep signs with the nonce after the mined one once that one is `finality_depth` blocks old. The finality wait and the credit run without it; each deposit is credited only after its own sweep is final.
- One driver per `deposit_id` at a time: `sweep()` for a deposit another task is already driving returns at once. A record whose sweep transaction is mined (the node's receipt decides, so a sweep reorged out takes the lock again) or `SWEPT` is finished without the lock. A driver that takes the lock re-reads the record from disk first, so a record settled meanwhile is gone and is never swept a second time.
- One gas funder per chain (`services/gas_tank.py`) owns the gas tank nonce. It sends up to `funding_batch_size` transactions at consecutive nonces, waits for the last receipt, and checks the batch.

Persistence: one JSON file per active sweep at `/data/sweep-engine/sweep_<deposit_id>.json` (matches `SweepRecord` dataclass; at most one unfinished sweep exists per asset and address, which `claim_balance` finds by scanning the records), and one `scan_<token_id>_<address>.json` per asset and address with the last block a finished deposit covered and, per finished deposit_id, its sweep tx hash and its incoming txes with their KYT verdicts, which `GET /deposits/status` returns once the record is gone.

`GET /deposits` combines both files for the authenticated beneficiary. For history the scan file
also stores the chain ID, emergency withdrawal totals by block, and transfers released from a
discarded claim. These fields never advance the scan cursor. The history view counts a transfer
once across retries and attributes withdrawals to the oldest uncredited transfers of that asset
at that address. See the [deposit API](../docs/api-reference.md) for partial withdrawals.

Recovery: the recovery loop (`SWEEP_RECOVERY_INTERVAL = 60s`, first pass at startup) calls `sweep()` for every unfinished record (one another task is already driving returns at once), so recovery follows the state on disk:
- `SCHEDULED` / `GAS_FUNDED` → ask KYT about the transfers without a verdict (a pass with no clean one yet ends there), then fund a round if the sweep fee exceeds the funded amount (the sum of the deposit's mined funding rounds, capped per deposit at `GAS_FUNDING_AMOUNT_WEI`), then sign and prepare a fresh sweep. A native sweep leaves the funded amount behind. A fee above the cap, one that rose above the funded amount during the round, a funding still in flight after 300 s, or a nonce that moved in the last `finality_depth` blocks ends the pass without saving an error, and the next pass retries. A withdraw since the claim deletes the record.
- `SWEEP_PREPARED` → the node knows the sweep tx: wait without the lock until it is `finality_depth` blocks deep. The node does not know it (under the lock): if another tx used its nonce and is final, the tx can never be mined and the record is deleted (the funds stay at the address and the next claim sweeps the same transfers); otherwise the recorded signed tx is broadcast again (same hash, amount and nonce; a node that already has it just says so) and mined within 120 s or left for the next pass. If the address nonce is not the tx's own (a gap below it, or the nonce taken but not final yet), the pass ends right after the broadcast instead of holding the lock through that wait. A sweep is never re-signed, so an attempt the node merely lost cannot end up uncredited. A final reverted sweep is logged and its record deleted; the next claim sweeps the same transfers.
- `SWEPT` → retry `creditDeposit` (idempotent via `DepositAlreadyProcessed` revert).

Key file: `services/sweep_engine.py`.

### Withdrawal Flow

Two halves: user-driven request (HTTP), then ROFL-driven resolution (background poll loop).

```
Client                       FastAPI                    Sapphire             Destination Chain
  │                            │                          │                         │
  │── /withdraw (EIP-712) ─────▶│                          │                         │
  │                            │── requestWithdrawal ────▶│                         │
  │                            │   (assigns nonce, emits  │                         │
  │                            │    Withdrawal event)     │                         │
  │◀── tx_hash ────────────────│                          │                         │
                               
WithdrawalProcessor (background, ~12s poll)
  │                            │
  │── poll pending withdrawals (per chain, sequential by index)
  │── wait 1-block delay       │
  │── resolveWithdrawal (tx) ─▶│ (marks resolved, emits WithdrawalResolved)
  │── resolveWithdrawal.call() │ → returns Sapphire-signed RLP tx
  │── eth_sendRawTransaction ─────────────────────────────────────────▶│
  │                            │                          │            (broadcast)
```

`WithdrawalProcessor` also runs a periodic catch-up (`_catch_up_missing_broadcasts`) that compares destination-chain on-chain nonces against per-chain high-water marks, re-broadcasting any signed transactions that never landed.

Withdrawals are processed **sequentially per chain** to preserve nonce ordering. A failure on one chain does not block others.

Key file: `services/withdrawal_processor.py`.

### ROFL Signer Bootstrap

At startup (`main.py:99`), after the AuthToken encryption key has been synced, `bootstrap_rofl_signer_address` runs:

1. Derive the ROFL query-signer keypair via `RoflAppdClient.get_keypair(ROFL_QUERY_SIGNER_KEY)`.
2. Read `roflSignerAddress` from the Accounting contract.
3. If they differ, submit `setRoflSignerAddress(...)` (gated by `onlyROFL`).

Idempotent: subsequent starts no-op when the address is already in sync. The published address is what `onlyROFLQuery` view-call functions check `msg.sender` against (see `solidity/README.md` → Security Considerations).

Key file: `services/rofl_signer_bootstrap.py`.

### Gas Price Bootstrap

At startup (`main.py`, right after the ROFL signer bootstrap), `bootstrap_gas_prices` runs:

1. Read desired per-chain gas prices from the `ACCOUNTING_GAS_PRICE` JSON env var (`config._build_gas_prices`).
2. For each configured chain, read `gasPrices(chainId)` from the Accounting contract.
3. If they differ, submit `setGasPrice(chainId, gasPrice)` via `RoflAppdClient` (gated by `onlyROFL` — must be ROFL-signed, not a plain admin key).

Idempotent: chains already in sync are skipped. Per-chain, not all-or-nothing — a failure syncing one chain is logged and does not block the others or abort startup. Chains omitted from the `ACCOUNTING_GAS_PRICE` mapping are left untouched.

Key file: `services/gas_price_bootstrap.py`.

### Token Info Bootstrap

At startup (`main.py`, right after the ROFL signer bootstrap, before the gas price sync), `bootstrap_token_info` runs:

1. Read the desired token list from the `ACCOUNTING_TOKEN_INFO` JSON env var (`config._build_token_infos`) — each entry is `{"chain_id": <int>}` for a native token or `{"chain_id": <int>, "token_address": "0x..."}` for an ERC20 token.
2. For each entry, compute `(data, tokenId)` via the contract's `encodeEVMNativeTokenData` / `encodeEVMErc20TokenData` + `getTokenId` helpers, then check `tokens(tokenId)` on-chain.
3. If not yet registered, submit `setTokenInfo((tokenType, data))` via `RoflAppdClient` (gated by `onlyROFL`).

Idempotent: a `tokenId` is a hash of its type+data, so an already-registered `tokenId` implies the on-chain data already matches — no update path is needed. Per-token, not all-or-nothing — a failure registering one token is logged and does not block the others or abort startup.

Key file: `services/token_info_bootstrap.py`.

## State & Persistence

| What | Where | Lifecycle |
|------|-------|-----------|
| Sweep records | `/data/sweep-engine/sweep_<deposit_id>.json` (one file per active sweep) | Created on `SCHEDULED`, atomically replaced on each transition, deleted after credit. Survives ROFL restarts. |
| Lock and transfer submissions | diskcache in `/data/accounting`, keyed by the hash of the write's calldata | Written as pending before submitting, marked executed when appd reports success, deleted when a first submission reverts. Expire after seven days. Survive ROFL restarts. |
| JWT signing key | Derived in-memory from ROFL TEE seed at startup | Re-derived on each start; deterministic per ROFL app. |
| AuthToken encryption key | Derived in-memory from ROFL TEE seed; **also synced to `AccountingSiweAuth` on Sapphire** | At first start, `auth_token_keys.sync_key_to_contract()` writes it on-chain so view-call SIWE token decryption works inside the contract. |
| On-ramp intent key ring | Derived in-memory from ROFL raw-256 key IDs at startup | Re-derived on each start; deterministic per ROFL app and key ID. |
| Withdrawal high-water marks | In-memory only (`WithdrawalProcessor._chain_high_water_mark`) | Rebuilt on restart via the catch-up pass. |
| Unresolved-withdrawal index | In-memory only (`AccountingContractService._unresolved_withdrawals`) | Rebuilt on restart by batched reads of the `withdrawals` array, then extended with each new entry. |
| Transak Partner Access Token | In-memory only (`TransakService`) | Refreshed from `expiresAt`; the current value authenticates API reads, while current and bounded previous values verify webhooks. |

## Configuration

Minimum deposits are set per token by `min_deposit` (in corresponding base units) in `ACCOUNTING_TOKEN_INFO`; a token without one has no minimum.

Per-chain settings live in **`src/config/chain_config.py`** as a `ChainConfig` dataclass:

```python
ChainConfig(
    chain_id=84532,
    block_time_seconds=0.2,                       # expected time between blocks
    funding_batch_size=16,                        # gas fundings one round sends back to back
    finality_depth=250,                           # block confirmations required
    gas_funding_amount_wei=200_000_000_000_000,   # cap on a deposit's total gas funding
    min_sweep_gas_price_wei=100_000_000,          # gas-price floor (bad-RPC backstop)
    l2_type=L2Type.OP_STACK,                      # for L1-data-fee estimation
)
```

Each funding round tops the deposit's funded amount up to a budget derived from the live gas price
(sweep gas limit × price × `GAS_FUNDING_HEADROOM` + measured L1 data fee) and
clamped to `gas_funding_amount_wei`. The sweep gas price itself is
`max(1.25 × base fee, eth_gasPrice, min_sweep_gas_price_wei)`.

Adding a new chain is a single `CHAIN_CONFIGS` entry — no parallel dicts to keep in sync.

Environment variables: see `.env.localnet`, `.env.testnet`, and `.env.localnet.secrets.example`. Notable ones:

- `SAPPHIRE_RPC_URL`, `ALCHEMY_API_KEY` — chain RPC access
- `ACCOUNTING_CONTRACT_ADDRESS` — the deployed proxy
- `ACCOUNTING_GAS_PRICE` — JSON object mapping chain_id to desired gas price (wei), synced on-chain at startup (see Gas Price Bootstrap above)
- `ACCOUNTING_TOKEN_INFO` — JSON array of token descriptors to register on-chain at startup (see Token Info Bootstrap above)
- `SIWE_DOMAINS` — comma-separated allowed SIWE domains
- `ONRAMP_INTENT_SIGNING_KEY_ID` — current ROFL key ID for provider-neutral intent signing
- `ONRAMP_INTENT_PREVIOUS_SIGNING_KEY_IDS` — comma-separated old IDs retained for intent verification
- `SAPPHIRE_PRIVATE_KEY` (local dev only) — bypasses ROFL appd; uses a direct EOA for Sapphire txs
- `DISABLE_ROFL_KEYS` (local dev only) — use non-TEE AuthToken/JWT keys and publicly derivable on-ramp intent keys; never enable in production
- `SWEEP_STATE_DIR` (default `/data/sweep-engine`) — sweep state directory
- `ACCOUNTING_STATE_DIR` (default `/data/accounting`) — lock and transfer submission records
- `ONRAMP_PROVIDER` — Credit card on-ramp provider: `transak` or `moonpay`
- `TRANSAK_API_KEY`, `TRANSAK_API_SECRET` — backend-only partner credentials
- `TRANSAK_API_BASE_URL`, `TRANSAK_GATEWAY_BASE_URL`, `TRANSAK_REFERRER_DOMAIN` — approved Transak environment/domain
- `TRANSAK_CLIENT_IP_MODE` — client-IP sourcing for widget sessions: `header` (default) or `attested`
- `TRANSAK_CLIENT_IP_HEADER` — header mode only: proxy-owned single client-IP header; leave unset until spoofing is prevented
- `TRANSAK_IP_ATTESTATION_SECRET` — attested mode only: shared HMAC secret (>= 32 chars) with the edge IP-attestation Worker
- `TRANSAK_CRYPTO_CURRENCY_CODE`, `TRANSAK_NETWORK`, `TRANSAK_CHAIN_ID`, `TRANSAK_TOKEN_ADDRESS` — the one supported Transak asset

Invalid or incomplete Transak configuration disables its endpoints with `503` without blocking application startup. Do not switch `ONRAMP_PROVIDER=transak` until the asset is registered and the client-IP source (`header` mode's spoof-proof proxy header, or `attested` mode's deployed Worker and shared secret), egress allowlist, credentials, and one-worker token-refresh topology are verified.

## Running Locally

```shell
docker compose -f compose.localnet.yaml up --build -d --wait --wait-timeout 600
```

This starts Sapphire localnet with appd, runs `hardhat deploy`, and starts the
API with `.env.localnet` at `http://localhost:8000` (`/docs`). RPC is
`http://localhost:8545`, chain ID `23293`, and the explorer is at
`http://localhost:8548`. The first build takes several minutes.

Accounts 0, 1 and 2 of the test mnemonic in `solidity/hardhat.config.ts` are the
admin, service and user. The service and user each hold 100,000 LHONOR in
Accounting. The service is exempt from per-caller rate limits. Addresses and
token ID:

```shell
docker compose -f compose.localnet.yaml exec privana cat /data/deployment.json
```

API restarts keep local state. Sapphire localnet is ephemeral, so reset the
whole stack when restarting the chain or changing contracts:

```shell
docker compose -f compose.localnet.yaml down -v
docker compose -f compose.localnet.yaml up --build -d --wait --wait-timeout 600
```

## Testing

```shell
# Pre-requisite: compiled Solidity ABI artifacts
make solidity-build

# Full Python suite
uv run pytest test/py/ -v

# A single test
uv run pytest test/py/test_sweep_engine.py::test_sweep_native_happy_path -v
```

Mocking: `services/sweep_engine.py` defines `DepositAccountingProtocol` (a runtime-checkable `Protocol`) — tests can pass any object that conforms to its methods in place of `AccountingContractService`.

Notable test files:

| File | Covers |
|------|--------|
| `test_deposit_processor.py` | Orchestration, idempotency, background-task lifecycle |
| `test_sweep_engine.py` | State machine, persistence |
| `test_gas_tank.py` | Gas funding rounds, dropped and taken nonces, failed sends |
| `test_sweep_recovery.py` | Restart recovery for each `SweepState` |
| `test_withdrawals.py` | Withdrawal poll/resolve/broadcast happy paths and catch-up |
| `test_rofl_signer_bootstrap.py` | Idempotent on-chain signer publication |
| `test_gas_price_bootstrap.py` | Idempotent per-chain gas price sync |
| `test_token_info_bootstrap.py` | Idempotent token registration |
| `test_accounting_contract_service.py` | Sapphire client (ROFL vs direct-key paths) |
| `test_transak.py` | Token lifecycle, sessions, bounded orders, strict admission, webhook verification |
| `test_transak_routes.py` | Provider selection, auth/ownership, registry binding, recovery, rate/error mapping |
