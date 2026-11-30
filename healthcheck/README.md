# Privana health checks

Two checks of Privana, each run by hand. The payout check reads public chain data. The
round trip uses Privana as a user does, through the published Python SDK `oasis-privana`.

## Setup

```shell
cd healthcheck
uv sync
cp .env.example .env
```

## Payout check

Reads every withdrawal from the Accounting contract and looks up its payout on the
destination chain. It holds no key and sends nothing, so it runs on mainnet and testnet.

```shell
uv run privana-healthcheck payouts
```

`--from INDEX` starts at a later withdrawal. Each withdrawal gets one status:

- `paid`: the payout is in a block with receipt status 1 and pays the amount to the
  recipient. For a token that is its `Transfer` event. Finality is not checked.
- `failed`: the payout reverted, or it does not pay the amount to the recipient.
- `pending`: the payout is not in a block yet.
- `unverified`: the check could not tell. A read failed, `CHAIN_RPC_URLS` has no RPC for
  the chain, or the payout's hash has no receipt though the vault's nonce is used. The
  last case happens when the RPC does not serve old receipts, or when the gas price
  changed between the request and the payout.

The contract signs a payout with the gas price it stores for the destination chain at
the block it is asked at. When the payout's hash has no receipt and the vault's nonce is
used, the check asks again at the block after the withdrawal's request. There the
contract returns the payout as it was sent.

The command exits 0 when every withdrawal is `paid`.

## Round trip

One deposit and one withdrawal of `PROBE_AMOUNT` on Sapphire Testnet, with the wallet in
`PROBE_PRIVATE_KEY`. The wallet needs the token and gas on the token's chain.

```shell
uv run privana-healthcheck roundtrip
```

It prints each stage with its time: `login`, `wallet`, `deposit`, `credit`, `withdraw`,
`payout`. The first failed stage ends the run. Each transaction and each signed request
goes out once. After the deposit is sent, a read that fails is read again until its wait
runs out.

The run passes when the payout pays the probe wallet and the Privana balance shows the
credit and then the withdrawal.

Run one round trip at a time per wallet, and only when the wallet has no deposit in
flight. Two runs at once share one deposit, and each can take the other's withdrawal for
its own. An older deposit that is credited during a run fails that run.
