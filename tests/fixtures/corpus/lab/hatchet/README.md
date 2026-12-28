# Hatchet — the durable task engine

LXC 101, dashboard at `https://workflows.example.internal`, gRPC on `192.0.2.10:7077`.

## ⚠️ The `config` volume is not a cache

`hatchet-admin quickstart` generates the encryption keysets into `/config` on
first boot. Lose that volume and every encrypted row is undecryptable.

## Tokens

Mint one with `./mint-token.sh`; the SDK default expiry is 90 days, so ask for
ten years. The token encodes the tenant and the gRPC address.

See [the Postgres doc](../../docs/postgres.md#pg_hbaconf) for the database side.
