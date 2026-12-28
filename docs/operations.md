# Operations — hybrid-rag-wiki on CT 108

The operator's view: how it is deployed, what each credential is and where it
lives, how to check it is healthy, and what to do when it is not. Commands run
from the workstation or the agent box (CT 109) unless they say otherwise.

## What runs where

| piece | where | notes |
|---|---|---|
| `api` | CT 108 :8080 → `https://wiki.example.internal` | the wiki (static), search, ask, graph and crawl APIs; accepts connections from Caddy (192.0.2.5) only |
| `worker` | CT 108 | Hatchet pool `zara-main`: ingest, site builds, staleness, evaluation, the embedding sweep |
| `worker-cpu` | CT 108 | Hatchet pool `zara-cpu`, **one slot**: embedding batches and chat generation |
| `watch` | CT 108 | polls Gitea every 2 min, triggers ingest, tails `lab.git.>` |
| Postgres | CT 201, database `zara` | schemas `zara` (rebuildable) and `ledger` (not) |
| Hatchet | CT 101, tenant `wiki` | dashboard `https://workflows.example.internal` → tenant switcher |
| NATS | CT 101, user `zara`, stream `ZARA_EVENTS` | plus `lab.wiki.*` into the lab's `LAB_EVENTS` |

## First deployment, in order

Least risky first. **Nothing below is irreversible except where it says so.**

**Run once, 2026-09-23**, from the workstation and by hand: an agent session's
permission classifier refuses every step that changes a host. The order that
worked was 1, 2, 3, 4 (Gitea, Hatchet), 6 (NATS, then its password), 5, 7.
The *2026-09-23* notes below are what that run corrected.

1. **The guest** — infra-docs `lab/provision.sh hybrid-rag-wiki`, on hypervisor-01:
   ```bash
   git -C infra-docs archive HEAD lab | ssh root@192.0.2.2 'rm -rf /root/zara-staging/lab && mkdir -p /root/zara-staging/lab && tar -x -C /root/zara-staging/lab --strip-components=1'
   ssh root@192.0.2.2 'cd /root/zara-staging/lab && ./provision.sh hybrid-rag-wiki'
   ```
   CT 108, 4 cores at cpulimit 3, 8 GB, 40 GB, Docker. Staged outside
   `/root/lab` so lab-drift keeps comparing against the lab's real deploy.
   *2026-09-23:* `git archive`, not rsync. That ships only the committed tree,
   so no untracked `.env` from a workstation checkout goes with it; macOS's
   rsync also has no `--mkpath`. Check the new host key through the trusted
   path before trusting it:
   `pct exec 128 -- ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`.
   *Undo:* `pct stop 128 && pct destroy 128`.

2. **Files on the guest** — `deploy/deploy.sh --init` creates
   `/opt/zara/{.env,zara.yaml,known_hosts}` from the examples and builds the
   image. It then **fails at `migrating the schema`** with `Role "zara" does
   not exist`. That is expected on the first run, and the image is kept for
   step 5.

3. **The database** — `deploy/setup-db.sh`. Role `zara` (CONNECTION LIMIT 12,
   statement/lock/idle timeouts), database `zara` owned by postgres, `vector`
   and `pg_trgm` in `public`, schemas `zara` and `ledger`, and two `pg_hba`
   lines above the LAN catch-all: the narrow allow for 192.0.2.28, and
   `host all zara all reject` so the role cannot reach any other database.
   The password is generated on the guest and piped to 290 as SQL on stdin.
   The role gets **no CREATE on the database**. Postgres checks that
   privilege even for `CREATE SCHEMA IF NOT EXISTS`, so a migration must never
   ask for it; the first deploy's migration did, fixed in 83b71b3.
   *2026-09-23:* the script's last check pulls `postgres:18-alpine` through
   registry.example.internal. On a cold cache that pull can time out after
   everything else has succeeded. The fix is to re-run it: it is idempotent.
   *Undo:* remove the two `pg_hba` lines and reload; `DROP DATABASE zara;
   DROP ROLE zara;` — **the DROP is irreversible for `ledger`**.

4. **Credentials** — each minted where it lives and piped straight into
   `/opt/zara/.env` on the guest, never printed. Print only a fingerprint
   (`sha256sum | cut -c1-12`) and, for the Hatchet token, its expiry. The
   pattern for each, where `store VAR` on the guest is
   `umask 077; read -r v; sed -i "/^VAR=/d" .env; echo "VAR=$v" >> .env`:

   - **Gitea** (read-only): on 260, `gitea admin user generate-access-token
     --username your-org --token-name zara-read-<date> --scopes read:repository
     --raw` → `ZARA_GITEA_TOKEN`. Scopes are per category and your-org is the only
     (admin) user, so this reads every repository: read-only is the whole of
     its safety. The tighter replacement is a **read-only deploy key** on
     infra-docs added in the Gitea UI, with `uri: gitea@192.0.2.60:your-org/infra-docs.git`
     and `ssh_key_env` in `zara.yaml`; `known_hosts` already pins the host key.
   - **Hatchet**: create tenant `wiki` in the dashboard as your-org (the
     creator becomes OWNER), or through the API as the seeded admin — log in at
     `https://workflows.example.internal/api/v1/users/login` (NOT the loopback port: the
     session cookie is `Domain=workflows.example.internal; Secure`), then `POST
     /api/v1/tenants {"name":"hybrid-rag-wiki","slug":"hybrid-rag-wiki","engineVersion":"V1"}`.
     Mint with `/hatchet-admin token create --config /config --tenant-id <id>
     --name zara-worker --expiresIn 87600h` inside the `hatchet` container on
     117 → `HATCHET_CLIENT_TOKEN`. Ten years, because the SDK default of 90 days
     stops everything one quiet Tuesday. Record the expiry in infra-docs
     `docs/expiries.tsv`. *2026-09-23:* the dashboard appends a random suffix
     to the slug; this tenant's is `<tenant-slug>`. The token carries the
     id, so nothing depends on the slug. **Mint once.** Each run creates
     another valid ten-year token and replaces the one in `.env`, which
     leaves the earlier token valid and held by nobody. An API token cannot
     list or revoke tokens (401 `Not authorized to perform this operation`).
     Revoke a stray one from the dashboard, or on 290 with
     `update "APIToken" set revoked = true where id = '<id>'`.
   - **NATS**: after infra-docs's `nats.conf` change is live (below), copy
     `NATS_ZARA_PASSWORD` from `/opt/nats/.env` on 117 → `ZARA_NATS_PASSWORD`.

   As run on 2026-09-23. Each command prints only `stored, sha256 <12 hex>`:
   ```bash
   STORE='cd /opt/zara && umask 077 && read -r v && [ -n "$v" ] && sed -i "/^$VAR=/d" .env && echo "$VAR=$v" >> .env && echo "stored, sha256 $(printf %s "$v" | sha256sum | cut -c1-12)"'
   ssh root@192.0.2.60 "su -s /bin/sh gitea -c 'cd /var/lib/gitea && GITEA_WORK_DIR=/var/lib/gitea HOME=/var/lib/gitea/data /usr/local/bin/gitea --config /etc/gitea/app.ini admin user generate-access-token --username your-org --token-name zara-read-<date> --scopes read:repository --raw'" | ssh root@192.0.2.28 "VAR=ZARA_GITEA_TOKEN; $STORE"
   ssh root@192.0.2.10 "cd /opt/hatchet && docker compose exec -T hatchet /hatchet-admin token create --config /config --tenant-id <id> --name zara-worker --expiresIn 87600h" | tr -d '\r' | grep -E '^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.' | tail -1 | ssh root@192.0.2.28 "VAR=HATCHET_CLIENT_TOKEN; $STORE"
   ssh root@192.0.2.10 'sed -n "s/^NATS_ZARA_PASSWORD=//p" /opt/nats/.env' | ssh root@192.0.2.28 "VAR=ZARA_NATS_PASSWORD; $STORE"
   ```

   > A credential that crosses a terminal is in its scrollback, and in an
   > agent session in its transcript forever (infra-docs docs/gitea.md). Pipe
   > host to host.

5. **Deploy** — `deploy/deploy.sh`: `git archive HEAD` to `/opt/zara/src`,
   build, `zara db migrate`, start, wait for `/healthz/api`. The first ingest
   starts by itself within two minutes (the watcher sees a head with no
   watermark). Watch it in the Hatchet dashboard or `docker compose logs -f
   worker`.

6. **NATS** (infra-docs change, one short spine restart) — the `zara` user
   and the `ZARA_EVENTS` stream. On 117: add `NATS_ZARA_PASSWORD` to the LIVE
   `/opt/nats/.env` (never deploy the Mac's copy — it lacks the `read` and `rc`
   passwords), install the new `nats.conf` and `docker-compose.yml`,
   `docker compose config -q`, then `docker compose up -d nats` **once** (a HUP
   cannot pick up a new variable). Daytime, outside 00:30–01:30 and
   02:30–04:00 Pacific, inside `lab-disruption start --kind maintenance` on
   hypervisor-01. There is no `nats-restart` kind. Then `bootstrap.sh` creates the
   stream. Verify as `zara`: a publish to `lab.x` is refused,
   `zara.test.pinged` is accepted. *2026-09-23:* the password was generated
   in the live `.env` on 117 and never shown. Test the new config in a
   throwaway container before the recreate:
   `docker compose run --rm --no-deps -T nats --config /etc/nats/nats.conf -t`.
   The window lasted 14 seconds, and all four existing clients reconnected
   on their own.

7. **Caddy** (infra-docs change) — the `wiki.example.internal` block, deployed with
   `caddy_lxc/deploy.sh` (it refuses on drift and validates before reloading).
   Optional `basic_auth` via `import wiki-auth.conf`, the `cam-auth.conf`
   pattern: the wiki republishes a private repository to the LAN and, through
   119's subnet route, the tailnet. That is a decision, not a default.
   *Decided 2026-09-23: gated, user `your-org`.* The hash is made on 103 from a
   typed password. `caddy hash-password` prompts, so this needs a real
   terminal (`ssh -t`), not a pipe:
   ```bash
   ssh -t root@192.0.2.5 'h=$(caddy hash-password) && [ -n "$h" ] && umask 027 && printf "basic_auth @gated {\n\tyour-org %s\n}\n" "$h" > /etc/caddy/wiki-auth.conf && chgrp caddy /etc/caddy/wiki-auth.conf && chmod 640 /etc/caddy/wiki-auth.conf'
   ```
   Then uncomment the import and deploy. infra-docs's CI validates with a
   stub built from `wiki-auth.conf.example` (d71c8d2). On 103 a missing file
   still fails validation, and that is deliberate.

## Health

```bash
curl -fsS https://wiki.example.internal/healthz          # static build.json -- the page still reads without Postgres
curl -fsS https://wiki.example.internal/healthz/api      # database reachable, an active embedding space, chunks > 0
curl -fsS https://wiki.example.internal/healthz/ingest   # 503 if the watcher has not polled for 20 min,
                                                  # or a source is > 1 h behind its Gitea head
ssh root@192.0.2.28 'cd /opt/zara && docker compose ps && docker compose logs --tail=50 worker'
```

Gatus checks for all three belong in the `apps` group with **no `alerts:`
block**: a `type: custom` alert starts `gatus_escalate`, which pages at
priority 1 after 15 minutes, and wiki rot is not a 3am problem.

## Degradation, by what is down

| down | wiki pages | search | ask | ingest |
|---|---|---|---|---|
| Postgres (290) | **up** (static) | down; titles-only fallback in the browser | down | down (Hatchet is down too: its broker is on 290) |
| Hatchet (117) | up | up | extractive only | stops; resumes when Hatchet is back |
| NATS (117) | up | up | up | up — events are the record, not the trigger |
| model runtime | up | lexical + literal + entities | extractive only | embeddings queue; the hourly sweep catches up |
| Gitea (260) | up | up | up | paused; never tombstones on a failed fetch |
| CT 108 | **down** | down | down | down |

The last row is the one to fix next if it matters: the static site can be
mirrored to `/srv/wiki` on 103 and served by Caddy with only `/api/*` proxied
here — the `assistant.example.internal` pattern.

## Everyday commands (inside the api container: `docker compose exec api …`)

```bash
zara search "where does postgres live"        # ranking with its reasons
zara ask "how do I mint a hatchet token"      # extractive + generated, with validation
zara spaces list                              # embedding spaces and their backlogs
zara eval --split dev --worst                 # retrieval metrics against evals/golden.yaml
zara report freshness                         # docs that carry what rots but say `never`
zara ingest --full                            # rebuild everything from git (safe: derived data)
```

## Backups

`ledger` is the only thing git does not hold: answers, queries, feedback,
evaluations, model-call history, embedding-space decisions. CT 201's
`pg-dump-all.timer` (00:30, every database, 14 days) covers it. The `zara`
schema can be truncated and rebuilt with `zara ingest --full` at any time.

## Past ~50k chunks per space

Exact vector scans stay fast to roughly there. After that, per space:

```sql
CREATE INDEX CONCURRENTLY chunk_embedding_hnsw_<space> ON zara.chunk_embedding
  USING hnsw ((embedding::halfvec(384)) halfvec_cosine_ops) WHERE space = '<space>';
```

…and generate the query per space with the key and typmod as **literals**
(a partial index cannot serve a generic plan with `space = $1`), with
`SET LOCAL hnsw.ef_search` at least the LIMIT and `hnsw.iterative_scan =
relaxed_order` when other filters apply.
